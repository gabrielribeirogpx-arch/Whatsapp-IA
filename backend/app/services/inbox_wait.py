"""Deferred Inbox text sends. The original attempt is the sole transport claim."""
import os
from sqlalchemy import text
from app.db.session import SessionLocal

KIND = 'inbox-text-wait'
def enabled():
    return all(os.getenv(key)=='1' for key in ('WAZZA_INBOX_WAIT_RECOVERY','WAZZA_DISPATCH_AUTHORITY','WAZZA_SEND_RECEIPTS','WAZZA_STATUS_RECEIPTS'))

def remember(db,params,line,predecessor):
    db.execute(text("SET LOCAL synchronous_commit = on"))
    db.execute(text("""
        INSERT INTO whatsapp_ingress.receipt(tenant,line,kind,external_id,data,state)
        VALUES(:tenant,:line,:kind,CAST(:op AS text),
               jsonb_build_object('predecessor',CAST(:prior AS text)),'held')
        ON CONFLICT (tenant,line,kind,external_id) DO NOTHING
    """),{**params,'line':line,'kind':KIND,'prior':predecessor})
    # permit() raises before transport. Preserve the wait record across its rollback.
    db.commit()

JOINS = """
    FROM whatsapp_ingress.receipt w
    JOIN whatsapp_dispatch_origin b ON b.tenant_id=w.tenant AND b.operation_id::text=w.external_id
      AND b.line=w.line AND b.inbox_message=b.operation_id AND b.actor_id IS NOT NULL
    JOIN whatsapp_dispatch_origin a ON a.tenant_id=b.tenant_id AND a.provider_id=b.provider_id
      AND a.line=b.line AND a.conversation_id=b.conversation_id AND a.operation_id::text=w.data->>'predecessor'
    JOIN whatsapp_outbound_attempt predecessor ON predecessor.operation_id=a.operation_id
      AND predecessor.tenant_id=a.tenant_id AND predecessor.provider_id=a.provider_id AND predecessor.line=a.line
    JOIN whatsapp_outbound_attempt target ON target.operation_id=b.operation_id AND target.tenant_id=b.tenant_id
      AND target.provider_id=b.provider_id AND target.line=b.line
    JOIN conversations c ON c.id=b.conversation_id AND c.tenant_id=b.tenant_id
    JOIN messages m ON m.id=b.inbox_message AND m.tenant_id=b.tenant_id AND m.conversation_id=c.id
    WHERE w.kind='inbox-text-wait' AND w.state='held' AND b.superseded_at IS NULL
      AND b.epoch=c.dispatch_epoch AND c.mode='human' AND c.assigned_user_id=b.actor_id
      AND m.from_me AND m.sender_type='human_agent'
      AND predecessor.state='accepted' AND predecessor.delivery_state IN ('sent','delivered','read')
      AND predecessor.provider_message_id IS NOT NULL AND predecessor.callback_tag IS NOT NULL
      AND target.state='ready' AND target.history_hold_reason IS NULL
"""
def publish_due():
    from app.services.queue import get_queue,SEND_QUEUE_NAME
    with SessionLocal.begin() as db:
        rows=db.execute(text("SELECT w.id "+JOINS+"""
          AND coalesce((w.data->>'publish_after')::timestamptz,'-infinity') <= clock_timestamp()
          ORDER BY w.id LIMIT 16 FOR UPDATE OF w SKIP LOCKED""")).scalars().all()
        for rid in rows:
            db.execute(text("""UPDATE whatsapp_ingress.receipt SET data=data||jsonb_build_object(
                  'publish_after', clock_timestamp()+interval '15 seconds') WHERE id=:id"""),{'id':rid})
    for rid in rows:
        get_queue(SEND_QUEUE_NAME,timeout=2).enqueue('app.services.inbox_wait.deliver',rid,job_timeout=90)

def deliver(rid):
    if not enabled():return 'disarmed'
    with SessionLocal() as db:
        row=db.execute(text("""SELECT b.tenant_id,b.conversation_id,b.provider_id,b.operation_id,
                                     c.contact_id,c.phone_number,m.text """+JOINS+" AND w.id=:id"),{'id':rid}).one_or_none()
    if not row:return 'held_or_resolved'
    from app.workers.send_worker import send_whatsapp_message
    return send_whatsapp_message(message_data=dict(tenant_id=str(row.tenant_id),conversation_id=str(row.conversation_id),
        provider_id=str(row.provider_id),send_operation_id=str(row.operation_id),contact_id=str(row.contact_id),
        phone=row.phone_number,text=row.text))
