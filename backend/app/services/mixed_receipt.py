"""One signed receipt -> one normal mixed V2 dispatch. No automatic replay after claim."""
import json
import os
from sqlalchemy import select, text
from app.core.database import SessionLocal
from app.models import Flow, FlowVersion, TenantWhatsAppProvider
from app.services import text_checkpoint
from app.utils.encryption import decrypt_secret


def binding(db, owner):
    if not owner or os.getenv("WAZZA_V2_FIRST_PROVIDER") != str(owner.id):
        return None
    flows = db.scalars(select(Flow).where(Flow.tenant_id == owner.tenant_id,
        Flow.is_active.is_(True), Flow.deleted_at.is_(None), Flow.is_deleted.is_(False)).limit(2)).all()
    if len(flows) != 1 or flows[0].runtime != "v2" or not flows[0].published_version_id:
        return None
    v = db.get(FlowVersion, flows[0].published_version_id)
    if not v or v.flow_id != flows[0].id or not v.v2_snapshot_hash or not (v.snapshot or {}).get("nodes"):
        return None
    if text_checkpoint.text_version(v):
        return None
    if db.scalars(select(TenantWhatsAppProvider.id).where(
            TenantWhatsAppProvider.tenant_id == owner.tenant_id).limit(2)).all() != [owner.id]:
        raise ValueError("mixed_account_ambiguous")
    if (not text_checkpoint.enabled() or os.getenv("WAZZA_WEBHOOK_RECOVERY_MODE") != "compatible"
            or os.getenv("WAZZA_STATUS_RECEIPTS") != "1"):
        raise ValueError("mixed_consumer_disabled")
    return dict(flow=str(v.flow_id), version=str(v.id), snapshot=v.v2_snapshot_hash)


def admit(db, owner, rid, projected):
    bound = binding(db, owner)
    if not bound:
        return
    msg = json.loads(projected)["entry"][0]["changes"][0]["value"]["messages"][0]
    if not isinstance(msg.get("from"),str) or not msg["from"].isascii() or not msg["from"].isdigit():
        raise ValueError("invalid mixed sender")
    changed = db.execute(text("""
        UPDATE whatsapp_ingress.receipt SET state='unknown',data=data||jsonb_build_object(
            'mixed',CAST(:bound AS jsonb),'v2_phase','mixed_ready')
        WHERE id=:id AND tenant=:tenant AND kind='message' AND state='held'
    """),dict(id=rid,tenant=owner.tenant_id,bound=json.dumps(bound)))
    if changed.rowcount != 1:
        raise ValueError("mixed_admission_failed")


class Claim:
    def __init__(self, rid, row):
        self.bound = row["data"]["mixed"]
        self.scope = dict(id=rid,tenant=row["tenant"],line=row["line"],mid=row["external_id"],
                          provider=row["data"]["provider"])

    def begin(self, tenant, provider, line, mid):
        if (tenant,provider,line,mid) != tuple(self.scope[k] for k in ("tenant","provider","line","mid")):
            raise RuntimeError("mixed_owner_mismatch")
        with SessionLocal.begin() as db:
            db.execute(text("SET LOCAL synchronous_commit=on"))
            return db.scalar(text("""
                UPDATE whatsapp_ingress.receipt r SET data=data||'{"v2_phase":"mixed_started"}'::jsonb
                WHERE r.id=:id AND r.tenant=:tenant AND r.line=:line AND r.kind='message'
                    AND r.external_id=:mid AND r.data->>'provider'=:provider AND r.state='unknown'
                    AND r.data->>'v2_phase'='mixed_ready'
                    AND NOT EXISTS (SELECT FROM whatsapp_ingress.receipt p WHERE p.tenant=r.tenant
                        AND p.line=r.line AND p.kind='message' AND p.id<r.id AND p.state<>'done')
                RETURNING id
            """), self.scope) is not None

    def finish(self, db, inbound, conversation, result):
        proof=dict(message=str(inbound.id),conversation=str(conversation.id))
        if result is None:
            if conversation.mode != "human":
                raise RuntimeError("mixed_authority_changed")
            from app.services.message_router import handle_incoming_message
            log = handle_incoming_message(db,inbound,conversation,return_human_log=True)
            if not log or log.mode != "human":
                raise RuntimeError("mixed_handoff_unverified")
            db.flush()
            proof.update(kind="mixed_human_history",router_event=str(log.id))
        else:
            worker = result.worker_result
            if (not result.processed_by_v2 or not worker or
                    any(d.get("status") in ("skipped","failed","mocked") for d in worker.deliveries)):
                raise RuntimeError("mixed_dispatch_unconfirmed")
            proof.update(kind="mixed_dispatched",session=str(worker.runtime_output.session_id),
                         status=worker.runtime_output.status)
        if db.execute(text("""
            UPDATE whatsapp_ingress.receipt SET state='done',data=data||jsonb_build_object(
                'v2_phase',CAST(:phase AS text),'completion',CAST(:proof AS jsonb))
            WHERE id=:id AND state='unknown' AND tenant=:tenant AND line=:line AND kind='message'
                AND external_id=:mid AND data->>'provider'=:provider AND data->>'v2_phase'='mixed_started'
        """),dict(**self.scope,phase=proof["kind"],proof=json.dumps(proof))).rowcount != 1:
            raise RuntimeError("mixed_claim_lost")


def run(db, rid, row):
    from app.workers.message_worker import ConversationLockContendedError, process_incoming_message
    owner=db.scalars(select(TenantWhatsAppProvider).where(
        TenantWhatsAppProvider.phone_number_id==row["line"],
        TenantWhatsAppProvider.provider_type=="meta_cloud",
        TenantWhatsAppProvider.is_active.is_(True)).with_for_update(read=True)).one_or_none()
    projected=json.loads(decrypt_secret(row["data"]["sealed"]))
    if (not owner or owner.tenant_id!=row["tenant"] or str(owner.id)!=row["data"]["provider"]
            or owner.waba_id != projected["entry"][0]["id"]
            or binding(db,owner)!=row["data"]["mixed"]):
        raise RuntimeError("mixed_binding_changed")
    try:
        process_incoming_message(projected,mixed=Claim(rid,row))
    except ConversationLockContendedError:
        return "busy"
    if db.scalar(text("SELECT state FROM whatsapp_ingress.receipt WHERE id=:id"),dict(id=rid))=="done":
        return "done"
    raise RuntimeError("mixed_pending_or_uncertain")
