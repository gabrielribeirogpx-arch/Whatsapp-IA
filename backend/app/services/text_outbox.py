"""Committed V2 text operations. RQ transports durable operation references."""
import json
import os
from uuid import uuid4
from sqlalchemy import text
from app.db.session import SessionLocal
from app.services import dispatch_authority, receipt_text_turn
from app.utils.encryption import encrypt_secret, decrypt_secret

def enabled():
    return (os.getenv('WAZZA_V2_TEXT_OUTBOX')=='1' and os.getenv('WAZZA_V2_TEXT_TURNS')=='1'
            and dispatch_authority.enabled() and dispatch_authority.receipts_enabled()
            and os.getenv('WAZZA_HISTORY_REPAIR')=='1')

def stage(db,rid,payload):
    if not enabled():raise RuntimeError('turn_outbox_disarmed')
    op=str(uuid4())
    dispatch_authority.bind(db,op,payload)
    receipt_text_turn.bind(db,rid,op,payload)
    # Keep only the text-send contract. Resolve credentials again at transport.
    body={key:payload.get(key) for key in ('tenant_id','conversation_id','contact_id','phone','text','provider_id',
          'flow_id','flow_version_id','session_id','node_id','node_type','flow_send_source','correlation_id')}
    body['send_operation_id']=op
    stored=db.execute(text("""UPDATE whatsapp_ingress.receipt SET data=data||jsonb_build_object('outbox',CAST(:box AS text))
       WHERE tenant=:tenant AND kind='v2-text-operation' AND external_id=:op AND data->>'receipt'=CAST(:rid AS text)"""),
       dict(op=op,rid=rid,tenant=body['tenant_id'],box=encrypt_secret(json.dumps(body,default=str))))
    if stored.rowcount != 1:
        raise RuntimeError("outbox_operation_not_persisted")
    return op

# Both the relay and the workhorse resolve the immutable operation from PostgreSQL.
# The ordinal check prevents RQ worker scheduling from reversing two effects.
ELIGIBLE="""
    FROM whatsapp_ingress.receipt l
    JOIN whatsapp_ingress.receipt r ON r.id=(l.data->>'receipt')::bigint AND r.tenant=l.tenant AND r.line=l.line
    JOIN whatsapp_dispatch_origin o ON o.operation_id::text=l.external_id AND o.tenant_id=l.tenant AND o.line=l.line
    JOIN conversations c ON c.id=o.conversation_id AND c.tenant_id=o.tenant_id
    JOIN LATERAL jsonb_array_elements_text(r.data->'v2_turn'->'ops') WITH ORDINALITY this(op,seq)
      ON this.op=l.external_id
    LEFT JOIN whatsapp_outbound_attempt a ON a.tenant_id=l.tenant AND a.operation_id=o.operation_id
    WHERE l.kind='v2-text-operation' AND l.data ? 'outbox' AND r.state='unknown' AND r.kind='message'
      AND l.data->>'session'=r.data->'v2_turn'->>'session'
      AND l.data->>'revision'=r.data->'v2_turn'->>'version'
      AND r.data->'v2_turn'->>'conversation'=o.conversation_id::text
      AND r.data->>'provider'=o.provider_id::text AND o.epoch=c.dispatch_epoch
      AND c.mode IS DISTINCT FROM 'human' AND c.assigned_user_id IS NULL AND o.actor_id IS NULL
      AND o.superseded_at IS NULL AND (a.state IS NULL OR (a.state='ready' AND a.history_hold_reason IS NULL))
      AND NOT EXISTS (
        SELECT FROM jsonb_array_elements_text(r.data->'v2_turn'->'ops') WITH ORDINALITY prior(op,seq)
        WHERE prior.seq<this.seq AND NOT EXISTS (
          SELECT FROM whatsapp_ingress.receipt p JOIN whatsapp_outbound_attempt pa
          ON pa.operation_id::text=p.external_id AND pa.tenant_id=p.tenant AND pa.line=p.line
          WHERE p.kind=l.kind AND p.tenant=l.tenant AND p.line=l.line AND p.external_id=prior.op
            AND p.data->>'receipt'=l.data->>'receipt' AND p.data ? 'history' AND pa.state='accepted'
            AND pa.delivery_state IS DISTINCT FROM 'failed'))
"""

def publish_due():
    """Lease in PostgreSQL, release the DB transaction, then enqueue. Lease expiry recovers lost ACKs."""
    if not enabled():return 0
    from app.services.queue import get_queue,SEND_QUEUE_NAME
    with SessionLocal.begin() as db:
        rows=db.execute(text("SELECT l.id,l.external_id "+ELIGIBLE+"""
          AND coalesce((l.data->>'publish_after')::timestamptz,'-infinity')<=clock_timestamp()
          ORDER BY l.id LIMIT 16 FOR UPDATE OF l SKIP LOCKED""")).all()
        for rid,op in rows:
            db.execute(text("""UPDATE whatsapp_ingress.receipt SET data=data||jsonb_build_object(
                     'publish_after',clock_timestamp()+interval '15 seconds') WHERE id=:id"""),dict(id=rid))
    for rid,op in rows:
        get_queue(SEND_QUEUE_NAME,timeout=2).enqueue("app.services.text_outbox.deliver",rid,op,
                                                    job_timeout=90,result_ttl=300,failure_ttl=86400)
    return len(rows)

def deliver(link,operation):
    if not enabled():return 'disarmed'
    with SessionLocal() as db:
        row=db.execute(text("SELECT l.data->>'outbox',l.tenant::text,o.conversation_id::text "+ELIGIBLE+
                            " AND l.id=:id AND l.external_id=:op"),dict(id=link,op=operation)).first()
    if not row:return 'held_or_resolved'
    body=json.loads(decrypt_secret(row[0]))
    if (body['send_operation_id'],body['tenant_id'],body['conversation_id'])!=(operation,row[1],row[2]):
        raise RuntimeError('outbox_scope_mismatch')
    from app.workers.send_worker import send_whatsapp_message
    return send_whatsapp_message(message_data=body)
