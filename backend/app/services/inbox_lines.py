"""Direct authenticated Inbox only. A contact shared by two lines is not a conversation."""
import os
import re
from datetime import datetime
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select, text

from app.models import Conversation, Message, TenantWhatsAppProvider
from app.utils.phone import normalize_phone
from app.services import dispatch_authority, sector_policy as policy


def selected(tenant):
    return str(tenant) in {x.strip() for x in os.getenv("WAZZA_INBOX_LINE_TENANTS", "").split(",") if x.strip()}


def ready():
    return (policy.enabled() and dispatch_authority.enabled() and dispatch_authority.receipts_enabled()
            and os.getenv("WAZZA_WEBHOOK_CAPTURE_MODE") == "hold"
            and os.getenv("WAZZA_STATUS_RECEIPTS") == "1")


def binding(db, tenant, conversation, phone):
    if not conversation or not ready():
        return None
    return db.scalar(select(TenantWhatsAppProvider).join(
        Conversation, Conversation.inbox_provider == TenantWhatsAppProvider.id).where(
        Conversation.id == conversation, Conversation.phone_number == phone, Conversation.tenant_id == tenant,
        Conversation.inbox_account == TenantWhatsAppProvider.waba_id,
        Conversation.inbox_line == TenantWhatsAppProvider.phone_number_id,
        TenantWhatsAppProvider.tenant_id == tenant, TenantWhatsAppProvider.provider_type == "meta_cloud",
        TenantWhatsAppProvider.is_active.is_(True)).with_for_update(read=True, of=TenantWhatsAppProvider)
        .execution_options(populate_existing=True))


def choice(event):
    if event.get("type") != "interactive" or not isinstance(event.get("interactive"), dict):
        return None
    obj = event["interactive"]
    key = obj.get("type")
    part = obj.get(key) if key in ("button_reply", "list_reply") else None
    code = part.get("id") if isinstance(part, dict) else None
    return code if isinstance(code, str) and 0 < len(code) <= 256 else None


def consume(db, provider, receipt, value):
    from app.services import sector_menu, sector_survey
    tenant = provider.tenant_id
    if not selected(tenant):
        if policy.enabled() and db.scalar(select(Conversation.id).where(
                Conversation.tenant_id == tenant, Conversation.inbox_provider.is_not(None)).limit(1)):
            raise HTTPException(503, "Linha vinculada sem piloto ativo")
        return False
    if not ready():
        raise HTTPException(503, "Proteção de linha indisponível")
    event = value["messages"][0]
    phone = event.get("from")
    body = event.get("text", {}).get("body") if isinstance(event.get("text"), dict) and event.get("type") == "text" else None
    code = choice(event)
    # A quick reply can only withdraw. Never infer a grant from a button title.
    if os.getenv("WAZZA_F_DEMO") == "synthetic" and os.getenv("WAZZA_SIA_MODE") == "synthetic":
        button = event.get("button")
        if ((event.get("type") == "button" and isinstance(button,dict) and button.get("payload") == "SAIR")
                or code == "SAIR"):
            event = {**event,"type":"text","text":{"body":"SAIR"}}
            value = {**value,"messages":[event]}
            body,code = "SAIR",None
    if (value.get("messaging_product") != "whatsapp" or not isinstance(phone, str)
            or not re.fullmatch(r"[0-9]{8,15}", phone) or normalize_phone(phone) != phone
            or (not code and (not isinstance(body, str) or not body.strip()))):
        # Never release unsupported input to a phone-only bot.
        db.execute(text("""UPDATE whatsapp_ingress.receipt SET data=data||'{"line_hold":true}'::jsonb
                           WHERE tenant=:tenant AND id=:id"""), dict(tenant=tenant,id=receipt))
        return True
    # The enclosing transaction already owns the admission lock for this line.
    identity = dict(tenant_id=tenant, inbox_provider=provider.id, inbox_account=provider.waba_id,
                    inbox_line=provider.phone_number_id, phone_number=phone)
    c = db.scalar(select(Conversation).filter_by(**identity).with_for_update())
    if c is None:
        c = Conversation(id=uuid4(), mode="human", conversation_state="inicio", **identity)
        db.add(c)
        db.flush()
    if body and sector_survey.consume(db, provider, receipt, value):
        return True
    # Only the stable option ID can select a sector. Titles cannot grant consent.
    menu_value = value if not code else {"messages":[{**event,"type":"text","text":{"body":code}}]}
    if sector_menu.consume(db, provider, receipt, menu_value, bound=c):
        return True
    policy.record(db, provider, receipt, value)
    message = Message(id=uuid4(), tenant_id=tenant, conversation_id=c.id, text=code or body,
                      sender_type="customer", from_me=False)
    c.updated_at = datetime.utcnow()
    db.add(message)
    db.flush()
    if body and not code:
        from app.services import sector_auto
        sector_auto.stage(db, c, "guide", receipt=receipt, message=message)
    db.execute(text("""
        UPDATE whatsapp_ingress.receipt SET state='done',
            data=data||jsonb_build_object('completion',jsonb_build_object('kind','line_inbox',
                'conversation',CAST(:conv AS text),'message',CAST(:message AS text)))
        WHERE tenant=:tenant AND id=:id AND state='held'
    """), dict(conv=c.id, message=message.id, tenant=tenant, id=receipt))
    return True
