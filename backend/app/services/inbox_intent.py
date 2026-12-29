"""Retry a persisted Inbox message without minting a second outbound operation."""
from fastapi import HTTPException
from rq.job import Job
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from app.services import queue


def lock_intent(db, intent):
    db.execute(text("SET LOCAL lock_timeout='2s'"))
    try:
        db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('wazza/inbox/' || CAST(:id AS text), 0))"),
                   {"id":str(intent)})
    except OperationalError as exc:
        if getattr(exc.orig, "pgcode", None) == "55P03":
            raise HTTPException(503, detail={"reason":"inbox_intent_busy","message_id":str(intent)}) from exc
        raise


def registered(db, intent):
    return db.scalar(text("SELECT EXISTS(SELECT 1 FROM messages WHERE id=:intent)"), {"intent":intent})


def origin(db, tenant, conversation, actor, intent, body):
    row = db.execute(text("""
        SELECT m.text, c.phone_number, c.contact_id, c.dispatch_epoch, c.mode, c.assigned_user_id,
               o.epoch, o.provider_id, o.superseded_at, a.state, a.delivery_state, a.history_hold_reason
        FROM whatsapp_dispatch_origin o
        JOIN conversations c ON c.id=o.conversation_id AND c.tenant_id=o.tenant_id
        JOIN messages m ON m.id=o.inbox_message AND m.conversation_id=c.id AND m.tenant_id=o.tenant_id
        LEFT JOIN whatsapp_outbound_attempt a ON a.tenant_id=o.tenant_id AND a.operation_id=o.operation_id
        WHERE o.tenant_id=:tenant AND o.conversation_id=:conversation AND o.actor_id=:actor
          AND o.operation_id=:intent AND o.inbox_message=:intent AND m.from_me AND m.sender_type='human_agent'
    """), dict(tenant=tenant, conversation=conversation, actor=actor, intent=intent)).one_or_none()
    if row is None or (body is not None and body != row.text):
        raise HTTPException(409, "inbox_intent_mismatch")
    return row


def delivery(row, actor):
    if row.delivery_state == "failed":
        return "failed"
    if row.state == "unknown" or row.history_hold_reason:
        return "reconciling"
    if row.state == "accepted":
        return row.delivery_state or "accepted"
    if row.superseded_at or row.epoch != row.dispatch_epoch or row.mode != "human" or row.assigned_user_id != actor:
        return "superseded"
    return None


def queued(rq, intent):
    status = rq.connection.hget(Job.key_for(str(intent)), "status")
    if isinstance(status, bytes):
        status = status.decode("ascii")
    if status in ("queued", "scheduled", "deferred", "started"):
        return "queued"
    return "reconciling" if status else None


def inspect_state(db, tenant, conversation, actor, intent):
    row = origin(db, tenant, conversation, actor, intent, None)
    state = delivery(row, actor)
    if state:
        return state
    try:
        return queued(queue.get_queue(timeout=2), intent) or "registered"
    except Exception:
        return "unconfirmed"


def resume(db, tenant, conversation, actor, intent, body):
    lock_intent(db, intent)
    row = origin(db, tenant, conversation, actor, intent, body)
    state = delivery(row, actor)
    if state:
        return state
    try:
        rq = queue.get_queue(timeout=2)
        status = queued(rq, intent)
        if status:
            return status
        job = dict(tenant_id=str(tenant),conversation_id=str(conversation),provider_id=str(row.provider_id),
                   contact_id=str(row.contact_id), phone=row.phone_number, text=row.text)
        if queue.enqueue_send_message(job, inbox_operation=intent, dispatch_queue=rq) != str(intent):
            raise RuntimeError("inbox_job_unconfirmed")
        return "queued"
    except Exception as exc:
        raise HTTPException(503, detail={"reason":"inbox_enqueue_unconfirmed","message_id":str(intent)}) from exc
