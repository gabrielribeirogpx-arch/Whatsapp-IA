"""Durable handoff for a single named WhatsApp send. No upstream idempotency assumed."""
import hashlib
import json

from sqlalchemy import text
from app.db.session import SessionLocal


class ReconciliationRequired(RuntimeError):
    pass


def prepare(tenant_id, operation_id, line, payload, *, provider_id=None, waba_id=None, enable_tag=False, history=None):
    if enable_tag and not (provider_id and waba_id):
        raise ReconciliationRequired("provider_scope_missing")
    fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    params = dict(tenant=tenant_id, operation=operation_id, line=line, digest=fingerprint,
                  provider=provider_id, waba=waba_id, enable=enable_tag)
    with SessionLocal.begin() as db:
        db.execute(text("SET LOCAL synchronous_commit = on"))
        inserted = db.scalar(text("""
            INSERT INTO whatsapp_outbound_attempt (tenant_id,operation_id,line,payload_hash,state,provider_id,waba_id,callback_tag)
            VALUES (:tenant,:operation,:line,:digest,'ready',:provider,:waba,
                    CASE WHEN :enable THEN gen_random_uuid() END) ON CONFLICT DO NOTHING RETURNING operation_id
        """), params)
        if inserted and history is not None:
            from app.services.outbound_history import freeze
            snapshot, hold = freeze(db, tenant_id, provider_id, line, history["conversation"],
                              payload, history["author"])
            db.execute(text("""UPDATE whatsapp_outbound_attempt
                               SET history_origin=:snapshot,history_hold_reason=:hold,
                                   history_origin_at=timezone('UTC',clock_timestamp())
                               WHERE tenant_id=:tenant AND operation_id=:operation"""),
                       {**params, "snapshot":snapshot, "hold":hold})
        row = db.execute(text("""
            SELECT line,payload_hash,state,provider_message_id,callback_tag,provider_id,waba_id,delivery_state,history_hold_reason
            FROM whatsapp_outbound_attempt
            WHERE tenant_id=:tenant AND operation_id=:operation
        """), params).one()
    if row.line != line or row.payload_hash != fingerprint:
        raise ReconciliationRequired("conflicting_destination_or_payload")
    if row.callback_tag and (str(row.provider_id) != str(provider_id) or row.waba_id != waba_id):
        raise ReconciliationRequired("provider_scope_changed")
    if row.history_hold_reason:
        raise ReconciliationRequired(row.history_hold_reason)
    if row.delivery_state == "failed":
        raise ReconciliationRequired("provider_reported_failure")
    if row.state == "unknown":
        raise ReconciliationRequired("delivery_outcome_unknown")
    return row.provider_message_id, row.callback_tag


def claim(tenant_id, operation_id):
    with SessionLocal.begin() as db:
        db.execute(text("SET LOCAL lock_timeout = '1s'"))
        db.execute(text("SET LOCAL statement_timeout = '3s'"))
        db.execute(text("SET LOCAL synchronous_commit = on"))
        row = db.execute(text("""
            UPDATE whatsapp_outbound_attempt SET state='unknown',updated_at=clock_timestamp()
            WHERE tenant_id=:tenant AND operation_id=:operation AND state='ready'
              AND history_hold_reason IS NULL RETURNING operation_id
        """), dict(tenant=tenant_id, operation=operation_id)).first()
        from app.services import contract_meter, inbox_wait
        if row:
            contract_meter.claim(db, tenant_id, operation_id)
        if row and inbox_wait.enabled():
            db.execute(text("""UPDATE whatsapp_ingress.receipt SET state='done',data=NULL
                       WHERE tenant=:tenant AND external_id=CAST(:op AS text)
                       AND kind='inbox-text-wait' AND state='held'"""),dict(tenant=tenant_id,op=operation_id))
    if row is None:
        raise ReconciliationRequired("delivery_already_claimed")


def confirm(tenant_id, operation_id, response):
    messages = response.get("messages") if isinstance(response, dict) else None
    if (not isinstance(messages, list) or len(messages) != 1 or not isinstance(messages[0], dict)
            or not isinstance(messages[0].get("id"), str) or not messages[0]["id"].strip()
            or response.get("error") or response.get("status") == "failed"):
        raise ReconciliationRequired("provider_receipt_missing")
    with SessionLocal.begin() as db:
        db.execute(text("SET LOCAL synchronous_commit = on"))
        row = db.execute(text("""
            UPDATE whatsapp_outbound_attempt SET state='accepted',provider_message_id=:ref,updated_at=clock_timestamp()
            WHERE tenant_id=:tenant AND operation_id=:operation AND delivery_state IS DISTINCT FROM 'failed'
              AND (state='unknown' OR (state='accepted' AND provider_message_id=:ref))
            RETURNING operation_id
        """), dict(tenant=tenant_id, operation=operation_id, ref=messages[0]["id"])).first()
        if row is None:
            raise ReconciliationRequired("provider_receipt_conflict")
