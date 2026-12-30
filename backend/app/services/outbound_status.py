"""Apply signed provider evidence inside the capture transaction."""
import hashlib
import json
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

# Order of evidence, independent of arrival time. Failure cannot erase delivery.
STRENGTH = {"sent": 1, "failed": 2, "delivered": 3, "read": 4}


def unpack(projected):
    entry = json.loads(projected)["entry"][0]
    return entry.get("id"), entry["changes"][0]["value"]["statuses"][0]


def conflicting_pairs(items):
    """A single signed batch cannot assign two references to one tag or vice versa."""
    tags, refs = {}, {}
    for line, kind, _, projected in items:
        if not kind.startswith("status/"):
            continue
        waba, event = unpack(projected)
        marker, reference = event.get("biz_opaque_callback_data"), event.get("id")
        if all(isinstance(v, str) and v for v in (waba, marker, reference)):
            tags.setdefault((line, waba, marker), set()).add(reference)
            refs.setdefault((line, waba, reference), set()).add(marker)
    return {(line, waba, marker, ref) for (line, waba, marker), values in tags.items()
            for ref in values if len(values) > 1 or len(refs[line, waba, ref]) > 1}


def apply_status(db, owner, line, projected, conflicts):
    waba, status = unpack(projected)
    marker = status.get("biz_opaque_callback_data")
    reference = status.get("id")
    name = status["status"]
    identity = [str(owner.id), waba, reference, marker, name, status.get("timestamp")]
    digest = hashlib.sha256(json.dumps(identity, separators=(",", ":"), sort_keys=True).encode()).hexdigest()
    args = dict(tenant=owner.tenant_id, provider=owner.id, line=line, waba=waba, ref=reference, name=name)
    receipt = db.scalar(text("""
        INSERT INTO whatsapp_ingress.receipt (tenant,line,kind,external_id,data,state)
        VALUES (:tenant,:line,'outbound-status',:digest,'{}','done')
        ON CONFLICT (tenant,line,kind,external_id) DO NOTHING RETURNING id
    """), {**args, "digest": digest})
    if receipt is None:
        return db.scalar(text("""SELECT data->>'history_operation' FROM whatsapp_ingress.receipt
            WHERE tenant=:tenant AND line=:line AND kind='outbound-status' AND external_id=:digest"""),
                         {**args,"digest":digest})
    operation = None
    reason = "missing_or_invalid_marker"
    try:
        marker_valid = isinstance(marker, str) and str(UUID(marker)) == marker
    except ValueError:
        marker_valid = False
    if not waba or waba != owner.waba_id:
        reason = "account_mismatch"
    elif not isinstance(reference, str) or not reference.strip():
        reason = "missing_reference"
    elif name not in STRENGTH:
        reason = "unsupported_status"
    elif marker_valid and (line, waba, marker, reference) in conflicts:
        reason = "ambiguous_envelope"
    elif marker_valid:
        args["tag"] = marker
        row = db.execute(text("""
            SELECT operation_id,state,provider_message_id,delivery_state FROM whatsapp_outbound_attempt
            WHERE tenant_id=:tenant AND provider_id=:provider AND waba_id=:waba AND line=:line
              AND callback_tag=:tag FOR UPDATE
        """), args).one_or_none()
        if row is None:
            reason = "no_scoped_attempt"
            if reference.startswith("synthetic-f-"):
                from app.services.campaign_demo import reconcile
                if reconcile(db, owner, line, marker, status, receipt):
                    reason = "campaign_demo"
        elif row.state == "ready":
            reason = "attempt_not_dispatched"
        elif row.provider_message_id and row.provider_message_id != reference:
            reason = "conflicting_reference"
        elif STRENGTH.get(row.delivery_state, 0) >= STRENGTH[name]:
            reason = "already_observed_or_weaker"
        else:
            try:
                with db.begin_nested():
                    db.execute(text("""
                        UPDATE whatsapp_outbound_attempt SET state='accepted',provider_message_id=:ref,
                            delivery_state=:name,updated_at=clock_timestamp()
                        WHERE callback_tag=:tag AND tenant_id=:tenant AND provider_id=:provider
                            AND line=:line AND waba_id=:waba
                    """), args)
                reason = "applied"
                if name in ("delivered","read"):
                    operation = str(row.operation_id)
            except IntegrityError as exc:
                if exc.orig.diag.constraint_name != "whatsapp_outbound_provider_ref":
                    raise
                reason = "reference_already_bound"
        if name == "delivered" and reason in ("applied", "already_observed_or_weaker"):
            # Delivery can follow a stronger read. Only the scoped, non-conflicting
            # attempt above can settle, and only once for this operation.
            from app.services.annual_meter import delivered
            delivered(db, owner, line, row.operation_id, status, receipt)
    evidence = {"outcome": reason, "status": name, "provider": str(owner.id)}
    if operation:
        evidence["history_operation"] = operation
    for key, value in (("tag", marker), ("reference", reference)):
        if isinstance(value, str) and value:
            evidence[key + "_sha256"] = hashlib.sha256(value.encode()).hexdigest()
    db.execute(text("UPDATE whatsapp_ingress.receipt SET data=CAST(:data AS jsonb) WHERE id=:id"),
               {"id": receipt, "data": json.dumps(evidence)})
    return operation
