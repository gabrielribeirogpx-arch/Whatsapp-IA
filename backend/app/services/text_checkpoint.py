"""Recovery of a captured, prepared, text-only V2 turn; never repeat inbound preparation."""
import json
import os
from uuid import uuid4

from sqlalchemy import event, select, text

from app.models import Conversation, Flow, FlowVersion, Message, TenantWhatsAppProvider
from app.services import text_outbox
from app.services.flow_runtime_selector import FlowRuntimeSelector
from app.services.receipt_text_turn import seal
from app.utils.phone import normalize_phone


def enabled():
    return os.getenv("WAZZA_V2_TEXT_CHECKPOINT") == "1" and text_outbox.enabled()


def text_version(version):
    nodes = (version.snapshot or {}).get("nodes", []) if version else []
    wait_keys = ("wait_for_reply", "waitForReply", "await_reply", "awaitReply")
    return bool(nodes and version.v2_snapshot_hash) and all(
        n.get("type") == "message" and (n.get("data") or {}).get("type", "message")=="message"
        and not (n.get("data") or {}).get("ai_system_internal_type") and not any(n.get(k) or (n.get("data") or {}).get(k) for k in wait_keys)
        for n in nodes
    )


def eligible_reservation(db, tenant):
    """Conservative eligibility only. The actual selection and authority are checked again."""
    versions = db.scalars(select(FlowVersion).join(Flow, Flow.published_version_id == FlowVersion.id)
        .where(Flow.tenant_id == tenant, Flow.is_active.is_(True), Flow.is_deleted.is_(False),
               Flow.deleted_at.is_(None), Flow.runtime == "v2").limit(2)).all()
    return len(versions) == 1 and text_version(versions[0])


def reserve(db, rid, previous):
    token = str(uuid4())
    row = db.scalar(text("""
        UPDATE whatsapp_ingress.receipt r SET state='unknown',
        data=data||jsonb_build_object('v2_phase','reserved','v2_owner',CAST(:token AS text))
        WHERE id=:rid AND (state='held' OR (state='unknown' AND data->>'v2_phase'='reserved'
          AND data->>'v2_owner'=:previous)) AND NOT EXISTS (
          SELECT FROM whatsapp_ingress.receipt p WHERE p.tenant=r.tenant AND p.line=r.line
          AND p.id<r.id AND p.state<>'done') RETURNING id
    """), dict(rid=rid, previous=previous, token=token))
    return token if row else None


def start_preparation(db, rid, token):
    return db.scalar(text("""
        UPDATE whatsapp_ingress.receipt SET data=jsonb_set(data,'{v2_phase}','"preparing"')
        WHERE id=:rid AND state='unknown' AND data->>'v2_phase'='reserved'
          AND data->>'v2_owner'=:token RETURNING id
    """), dict(rid=rid, token=token)) is not None


def epoch(db,conversation):
    return db.scalar(text("SELECT dispatch_epoch FROM conversations WHERE tenant_id=:tenant AND id=:id"),
                     dict(tenant=conversation.tenant_id,id=conversation.id))


class ImpureExecution(RuntimeError):
    pass


def has_active_session(db, tenant, phone):
    return db.scalar(text("""SELECT EXISTS(SELECT FROM flow_v2_sessions WHERE tenant_id=:tenant
                         AND external_user_id=:phone AND status IN ('running','waiting'))"""),
                 dict(tenant=tenant,phone=phone))


def execute_or_dispatch(inbound, dispatch, **args):
    """Existing callers retain their dispatch+seal contract unless they own a protected claim."""
    rid, db, flow, conv = args.get("turn_receipt"), args["db"], args["flow"], args["conversation"]
    version = db.get(FlowVersion, flow.published_version_id) if rid and enabled() else None
    if (text_version(version) and args["metadata"].get("message_type") == "text"
            and not has_active_session(db, inbound.tenant_id, conv.phone_number)):
        data = dict(message=str(inbound.id), conversation=str(conv.id), epoch=epoch(db,conv),
                    contact=str(conv.contact_id), flow=str(flow.id), version=str(version.id),
                    snapshot=version.v2_snapshot_hash, source=args["metadata"]["source"],
                    selection=args["metadata"].get("selected_flow_reason"))
        ready = db.scalar(text("""
            UPDATE whatsapp_ingress.receipt SET data=data||jsonb_build_object(
              'v2_phase','prepared','v2_checkpoint',CAST(:descriptor AS jsonb))
            WHERE id=:rid AND tenant=:tenant AND external_id=:mid AND kind='message'
              AND state='unknown' AND data->>'v2_phase'='preparing' RETURNING id
        """), dict(rid=rid, tenant=inbound.tenant_id, mid=args["input_message_id"],
                   descriptor=json.dumps(data)))
        if ready:
            db.execute(text("SET LOCAL synchronous_commit=on"))
            db.commit()
            return run_prepared(db, rid)
    result = dispatch(**args)
    if rid is not None:
        seal(db, rid, args["input_message_id"], inbound, flow, result)
    return result


def run_prepared(db, rid):
    """Keep the receipt lock until the real caller commits both manifest and outbox."""
    if not enabled():
        return "checkpoint_disarmed"
    row = db.execute(text("""
        SELECT tenant,line,external_id,state,data FROM whatsapp_ingress.receipt
        WHERE id=:rid AND kind='message' FOR UPDATE SKIP LOCKED
    """), dict(rid=rid)).mappings().first()
    if row is None:
        return "checkpoint_busy"
    if row["data"].get("v2_turn"):
        return "checkpoint_already_committed"
    if row["state"] != "unknown" or row["data"].get("v2_phase") != "prepared":
        return "requires_reconciliation"
    d = row["data"]["v2_checkpoint"]
    def hold(reason):
        db.execute(text("""UPDATE whatsapp_ingress.receipt SET data=data||jsonb_build_object(
                     'v2_phase','scope_hold','v2_hold_reason',CAST(:reason AS text)) WHERE id=:rid"""),
                   dict(rid=rid,reason=reason))
        return reason
    # Revalidate under row locks. A changed publication or owner never selects another flow.
    tenant, provider = row["tenant"], row["data"]["provider"]
    providers = db.scalars(select(TenantWhatsAppProvider).where(TenantWhatsAppProvider.tenant_id==tenant)
                           .with_for_update(read=True)).all()
    if len(providers)!=1 or str(providers[0].id)!=provider or providers[0].phone_number_id!=row["line"] or not providers[0].is_active:
        return hold("checkpoint_account_changed")
    conv = db.scalar(select(Conversation).where(Conversation.id==d["conversation"], Conversation.tenant_id==tenant).with_for_update())
    if not conv or epoch(db,conv)!=d["epoch"] or conv.mode=="human" or conv.assigned_user_id or str(conv.contact_id)!=d["contact"]:
        return hold("checkpoint_authority_changed")
    flow = db.scalar(select(Flow).where(Flow.id==d["flow"],Flow.tenant_id==tenant).with_for_update(read=True))
    if (not flow or flow.runtime!="v2" or not flow.is_active or flow.is_deleted or flow.deleted_at
            or str(flow.published_version_id)!=d["version"] or str(conv.current_flow_id)!=d["flow"]):
        return hold("checkpoint_publication_changed")
    version = db.scalar(select(FlowVersion).where(FlowVersion.id==d["version"],FlowVersion.flow_id==flow.id).with_for_update(read=True))
    if not text_version(version) or version.v2_snapshot_hash!=d["snapshot"]:
        return hold("checkpoint_snapshot_changed")
    msg = db.scalar(select(Message).where(Message.id==d["message"], Message.tenant_id==tenant,
                    Message.conversation_id==conv.id, Message.from_me.is_(False), Message.sender_type=="customer").with_for_update(read=True))
    # The sealed original is the source of text and contact identity, including after edits.
    from app.utils.encryption import decrypt_secret
    payload=json.loads(decrypt_secret(row["data"]["sealed"]))
    value=payload["entry"][0]["changes"][0]["value"]
    original=value["messages"][0]
    if (not msg or original["id"]!=row["external_id"] or msg.text!=original["text"]["body"]
            or normalize_phone(original["from"])!=conv.phone_number or value["metadata"]["phone_number_id"]!=row["line"]):
        return hold("checkpoint_input_changed")
    if has_active_session(db, tenant, conv.phone_number):
        return hold("checkpoint_active_session")
    db.execute(text("SET LOCAL synchronous_commit=on"))
    from app.flow_v2.executor import CompletedWithoutRestart
    interrupted = False
    try:
        with db.begin_nested() as boundary:
            def guard_commit(session):
                nonlocal interrupted
                if session.get_nested_transaction() in (None, boundary):
                    interrupted = True
                    raise ImpureExecution("intermediate_commit")
            event.listen(db,"before_commit",guard_commit)
            db.info["v2_text_only"] = True
            db.info["v2_record_no_restart"] = (
                os.getenv("WAZZA_V2_FIRST_PROVIDER") == provider and bool(row["data"].get("prep"))
            )
            try:
                result=FlowRuntimeSelector().dispatch(db=db,flow=flow,tenant_id=tenant,phone=conv.phone_number,
                    message_text=msg.text,conversation=conv,contact_id=conv.contact_id,input_message_id=row["external_id"],
                    turn_receipt=rid,strict_text=True,metadata=dict(source=d["source"],selected_flow_reason=d["selection"],
                    provider_id=provider,phone_number_id=row["line"],message_type="text",message_text=msg.text))
                seal(db,rid,row["external_id"],msg,flow,result)
                if not db.scalar(text("SELECT data ? 'v2_turn' FROM whatsapp_ingress.receipt WHERE id=:rid"),dict(rid=rid)):
                    raise ImpureExecution("terminal_missing")
                if interrupted:
                    raise ImpureExecution("intermediate_commit")
            finally:
                db.info.pop("v2_text_only",None)
                db.info.pop("v2_record_no_restart",None)
                event.remove(db,"before_commit",guard_commit)
    except CompletedWithoutRestart as skipped:
        # The execution savepoint has rolled back. Only an already-confirmed terminal
        # session for this conversation and publication proves the intentional no-op.
        terminal = skipped.args[0]
        verified = db.scalar(text("""
            SELECT s.id FROM flow_v2_sessions s
            JOIN whatsapp_ingress.receipt p ON p.data->'v2_turn'->>'session'=s.id::text
            WHERE p.tenant=:tenant AND p.line=:line AND p.kind='message' AND p.state='done'
              AND p.data->>'provider'=:provider AND p.id<:rid
              AND s.id=:session AND s.tenant_id=p.tenant AND s.status='completed'
              AND s.flow_version_id=:version AND s.conversation_id=:conv
              AND s.contact_id=:contact AND s.external_user_id=:phone
              AND NOT EXISTS (SELECT 1 FROM whatsapp_ingress.receipt l WHERE l.tenant=p.tenant
                  AND l.kind='v2-text-operation' AND l.data->>'receipt'=CAST(:rid AS text))
            LIMIT 1 FOR SHARE OF s
        """), dict(tenant=tenant, line=row["line"], provider=provider, rid=rid, session=terminal,
                   version=version.id, conv=conv.id, contact=conv.contact_id, phone=conv.phone_number))
        if not verified or interrupted:
            return hold("checkpoint_no_restart_unverified")
        proof = dict(kind="v2_no_restart", session=str(terminal), message=str(msg.id),
                     conversation=str(conv.id), version=str(version.id))
        changed = db.execute(text("""
            UPDATE whatsapp_ingress.receipt SET state='done',data=data||jsonb_build_object(
                'completion',CAST(:proof AS jsonb),'v2_phase','no_restart')
            WHERE id=:rid AND tenant=:tenant AND state='unknown' AND data->>'v2_phase'='prepared'
              AND NOT (data ? 'v2_turn')
        """), dict(proof=json.dumps(proof),rid=rid,tenant=tenant))
        if changed.rowcount != 1:
            raise RuntimeError("no_restart_fence_lost")
        return "no_restart"
    except ImpureExecution as exc:
        db.execute(text("""UPDATE whatsapp_ingress.receipt SET data=data||jsonb_build_object('v2_phase','contract_hold','v2_hold_reason',CAST(:reason AS text))
                        WHERE id=:rid"""),dict(rid=rid, reason=str(exc)))
        return "checkpoint_contract_hold"
    return "checkpoint_committed"


def recover_due():
    """Schedule the oldest safely resumable receipt on each line, including a sealed turn awaiting reconciliation."""
    if not enabled():
        return
    from app.db.session import SessionLocal
    from app.services.queue import get_queue
    with SessionLocal.begin() as db:
        from app.services.text_preparation import same_lane, enabled as prep_enabled
        rows = db.scalars(text("""
            SELECT r.id FROM whatsapp_ingress.receipt r WHERE kind='message' AND state='unknown'
            AND (data->>'v2_phase' IN ('reserved','prepared','mixed_ready') OR (:prep AND data->>'v2_phase'='admitted'))
            AND coalesce((data->>'resume_after')::timestamptz,'-infinity')<=clock_timestamp()
            AND NOT EXISTS (SELECT FROM whatsapp_ingress.receipt p WHERE p.tenant=r.tenant
                            AND p.line=r.line AND p.id<r.id AND p.state<>'done'
                            AND (NOT (r.data ? 'mixed') OR p.kind='message') AND """+same_lane('p','r')+""" )
            ORDER BY r.id LIMIT 16 FOR UPDATE OF r SKIP LOCKED
        """),{"prep":prep_enabled()}).all()
        for rid in rows:
            db.execute(text("""UPDATE whatsapp_ingress.receipt SET data=data||jsonb_build_object(
                        'resume_after',clock_timestamp()+interval '15 seconds') WHERE id=:rid"""), dict(rid=rid))
    for rid in rows:
        get_queue(os.getenv("INCOMING_MESSAGE_QUEUE","high_priority"),timeout=2).enqueue("app.services.webhook_capture.release_line",rid)
