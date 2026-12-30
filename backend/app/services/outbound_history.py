"""Materialize the original outbound text without dispatching any events."""
import json

from sqlalchemy import select, text
from app.db.session import SessionLocal
from app.models import Conversation, Message, TenantWhatsAppProvider
from app.services.idempotency_service import register_processed_message
from app.utils.encryption import decrypt_secret, encrypt_secret


def freeze(db, tenant, provider, line, conversation, payload, author):
    """A conservative bridge while conversations do not carry a durable account ID."""
    providers = db.execute(select(TenantWhatsAppProvider.id, TenantWhatsAppProvider.phone_number_id)
                           .where(TenantWhatsAppProvider.tenant_id == tenant)
                           .with_for_update(read=True)).all()
    from app.services import inbox_lines
    if inbox_lines.selected(tenant):
        owner = inbox_lines.binding(db, tenant, conversation, payload["to"])
        providers = [owner] if owner else []
    if len(providers) != 1 or str(providers[0].id) != str(provider) or providers[0].phone_number_id != line:
        return None, "history_account_ambiguous"
    if not conversation:
        return None, "history_conversation_unverified"
    match = db.scalar(select(Conversation.id).where(Conversation.id == conversation,
                      Conversation.tenant_id == tenant, Conversation.phone_number == payload["to"])
                      .with_for_update(read=True))
    if match is None:
        return None, "history_conversation_unverified"
    return encrypt_secret(json.dumps(dict(conversation=str(match), phone=payload["to"],
                                          body=payload["text"]["body"], author=author))), None


def add_message(db, *, tenant, conversation, body, author, created_at=None):
    msg = Message(tenant_id=tenant, conversation_id=conversation, text=body,
                  from_me=True, sender_type=author)
    if created_at is not None:
        msg.created_at = created_at
    db.add(msg)
    return msg


def project(db, tenant, operation, *, require_delivery=True):
    """Caller owns commit. Return managed flag and optional newly created message."""
    row = db.execute(text("""
        SELECT history_origin, history_origin_at, state, delivery_state
        FROM whatsapp_outbound_attempt WHERE tenant_id=:tenant AND operation_id=:op FOR UPDATE
    """), {"tenant":tenant,"op":operation}).one_or_none()
    if db.scalar(text("""
        SELECT inbox_message FROM whatsapp_dispatch_origin
        WHERE tenant_id=:tenant AND operation_id=:op AND inbox_message IS NOT NULL
    """), {"tenant":tenant, "op":operation}):
        if row and row.state == "accepted":
            db.execute(text("""UPDATE whatsapp_outbound_attempt SET history_origin=NULL
                               WHERE tenant_id=:tenant AND operation_id=:op"""), {"tenant":tenant, "op":operation})
        return True, None
    if row is None or row.history_origin_at is None:
        return False, None
    if (row.history_origin is None or row.state != "accepted" or row.delivery_state == "failed"
            or (require_delivery and row.delivery_state not in ("delivered","read"))):
        return True, None
    plain = decrypt_secret(row.history_origin)
    if not plain:
        raise ValueError("history_origin_unavailable")
    source = json.loads(plain)
    match = db.scalar(select(Conversation.id).where(Conversation.id == source["conversation"],
                      Conversation.tenant_id == tenant, Conversation.phone_number == source["phone"])
                      .with_for_update(read=require_delivery))
    if match is None:
        raise ValueError("history_origin_no_longer_matches")
    if not register_processed_message(db, tenant, "outbound:" + str(operation)):
        raise ValueError("history_legacy_marker_requires_review")
    msg = add_message(db, tenant=tenant, conversation=match, body=source["body"],
                      author=source["author"], created_at=row.history_origin_at)
    db.flush()
    from os import getenv
    if getenv("WAZZA_V2_TEXT_TURNS") == "1":
        db.execute(text("""
            UPDATE whatsapp_ingress.receipt l SET data=l.data||jsonb_build_object('history',CAST(:msg AS text))
            FROM whatsapp_outbound_attempt a WHERE a.tenant_id=:tenant AND a.operation_id=:op AND l.tenant=a.tenant_id
              AND l.line=a.line AND l.kind='v2-text-operation' AND l.external_id=a.operation_id::text
        """),dict(msg=str(msg.id),tenant=tenant,op=operation))
    if not require_delivery:
        db.execute(text("""UPDATE conversations SET updated_at=:at
                           WHERE id=:id AND tenant_id=:tenant AND (updated_at IS NULL OR updated_at<:at)"""),
                   {"id":match, "tenant":tenant, "at":row.history_origin_at})
    db.execute(text("""UPDATE whatsapp_outbound_attempt SET history_origin=NULL
                       WHERE tenant_id=:tenant AND operation_id=:op"""), {"tenant":tenant,"op":operation})
    return True, msg


def repair(tenant, operation):
    with SessionLocal.begin() as db:
        db.execute(text("SET LOCAL synchronous_commit = on"))
        _, msg = project(db, tenant, operation)
        return msg is not None
