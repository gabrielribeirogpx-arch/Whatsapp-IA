"""Pilot policy. Only a fresh authenticated receipt may append contact evidence."""
import os
import re
from datetime import datetime, timezone

from sqlalchemy import select, text

from app.models import Conversation, TenantWhatsAppProvider
from app.models.whatsapp_message_template import WhatsAppMessageTemplate
from app.utils.phone import normalize_phone

COMMANDS = {
    "AUTORIZO ATENDIMENTO": ("service", True),
    "AUTORIZO RETOMADA": ("resume", True),
    "AUTORIZO PESQUISA": ("survey", True),
    "CANCELAR ATENDIMENTO": ("service", False),
    "CANCELAR RETOMADA": ("resume", False),
    "CANCELAR PESQUISA": ("survey", False),
    "SAIR": ("all", False),
    "STOP": ("all", False),
}
SCOPE = """tenant_id=:tenant AND provider_id=:provider AND line=:line
           AND account=:account AND phone=:phone"""


def enabled():
    return os.getenv("WAZZA_SECTOR_INBOX") == "1"


def utc_seconds():
    return int(datetime.now(timezone.utc).timestamp())


def evidence(event, now):
    # Missing or implausible dates cannot start a window or grant consent.
    raw = event.get("timestamp")
    stamp = int(raw) if isinstance(raw, str) and re.fullmatch(r"[1-9][0-9]{0,9}", raw) else None
    if stamp is not None and stamp > now:
        stamp = None
    content = event.get("text")
    body = content.get("body") if isinstance(content, dict) and event.get("type") == "text" else None
    if not isinstance(body, str) or not body.strip():
        return None
    purpose, grant = COMMANDS.get(body.strip().upper(), (None, None))
    if stamp is None and grant is not False:
        return None
    return dict(event_time=stamp, purpose=purpose, granted=grant)


def scope(provider, phone):
    return dict(tenant=provider.tenant_id, provider=provider.id, line=provider.phone_number_id,
                account=provider.waba_id, phone=phone)


def serialize(db, params):
    # Shared by signed admission and the final guard around transport.
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:scope,0))"),
               {"scope": f"inbox-consent/{params['tenant']}/{params['provider']}/{params['phone']}"})


def campaign_optout_lock(db, tenant, phone):
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
               {"key": f"campaign-refusal/{tenant}/{phone}"})


def record(db, provider, receipt, value):
    event = value["messages"][0]
    phone = event.get("from")
    if not isinstance(phone, str) or not re.fullmatch(r"[0-9]{8,15}", phone) or normalize_phone(phone) != phone:
        return
    signal = evidence(event, utc_seconds())
    if not signal:
        return
    params = scope(provider, phone)
    if signal["purpose"] == "all" and signal["granted"] is False:
        campaign_optout_lock(db, provider.tenant_id, phone)
    serialize(db, params)
    db.execute(text("""
        INSERT INTO inbox_signals(receipt,tenant_id,provider_id,line,account,phone,event_time,purpose,granted)
        VALUES (:receipt,:tenant,:provider,:line,:account,:phone,:event_time,:purpose,:granted)
    """), {**params, **signal, "receipt": receipt})


def resolve(db, tenant, phone, conversation=None):
    from app.services import inbox_lines
    if inbox_lines.selected(tenant):
        owner = inbox_lines.binding(db, tenant, conversation, phone)
        return scope(owner, phone) if owner else None
    # Conversation has no reliable line discriminator in multi-account workspaces.
    providers = db.scalars(select(TenantWhatsAppProvider).where(
        TenantWhatsAppProvider.tenant_id == tenant).limit(2)).all()
    if len(providers) != 1:
        return None
    p = providers[0]
    if not p.is_active or p.provider_type != "meta_cloud" or not p.waba_id or not p.phone_number_id:
        return None
    conversations = db.scalars(select(Conversation.id).where(
        Conversation.tenant_id == tenant, Conversation.phone_number == phone,
        Conversation.inbox_provider.is_(None)).limit(2)).all()
    return scope(p, phone) if len(conversations) == 1 else None


def grant(db, params, purpose):
    # An undated opt-out needs manual reconciliation. At equal times a refusal wins.
    row = db.execute(text(f"""
        SELECT receipt, granted FROM inbox_signals WHERE {SCOPE} AND purpose IN (:purpose,'all')
        ORDER BY event_time DESC NULLS FIRST, granted ASC, receipt DESC LIMIT 1
    """), {**params, "purpose": purpose}).first()
    return row.receipt if row and row.granted else None


def window(last, now):
    return last is not None and last <= now < last + 86400


def latest(db, params):
    return db.scalar(text(f"SELECT max(event_time) FROM inbox_signals WHERE {SCOPE}"), params)


def service_permission(db, tenant, phone, provider, conversation=None):
    params = resolve(db, tenant, phone, conversation)
    if (not params or str(params["provider"]) != str(provider)
            or os.getenv("WAZZA_WEBHOOK_CAPTURE_MODE") != "hold"):
        return None
    serialize(db, params)
    if window(latest(db, params), utc_seconds()):
        return grant(db, params, "service")
    return None


def template_preview(db, params):
    # Restricted to an unparameterized utility template and local approval evidence.
    candidates = db.scalars(select(WhatsAppMessageTemplate).where(
        WhatsAppMessageTemplate.tenant_id == params["tenant"],
        WhatsAppMessageTemplate.provider_id == params["provider"],
        WhatsAppMessageTemplate.status == "approved",
        WhatsAppMessageTemplate.name == "retomada_atendimento",
        WhatsAppMessageTemplate.language == "pt_BR",
        WhatsAppMessageTemplate.last_synced_at.is_not(None),
    ).limit(2)).all()
    if len(candidates) != 1:
        return None
    item = candidates[0]
    if ((item.category or "").lower() != "utility" or not (item.external_template_id or "").strip()
            or (item.external_status or "").lower() != "approved"
            or item.buttons_json or item.header_json or item.variables_json or "{{" in item.body_text):
        return None
    return {"name": item.name, "language": {"code": item.language}, "components": []}


def describe(db, tenant, phone, conversation=None):
    params = resolve(db, tenant, phone, conversation)
    if not params or os.getenv("WAZZA_WEBHOOK_CAPTURE_MODE") != "hold":
        return {"allowed": False, "window": "unverified", "permissions": {}, "events": [], "template": None}
    serialize(db, params)
    last = latest(db, params)
    now = utc_seconds()
    opened = window(last, now)
    expired = last is not None and now >= last + 86400
    rights = {k: bool(grant(db, params, k)) for k in ("service", "resume", "survey")}
    events = db.execute(text(f"""
        SELECT receipt, purpose, granted, event_time FROM inbox_signals
        WHERE {SCOPE} AND purpose IS NOT NULL ORDER BY receipt DESC LIMIT 10
    """), params).mappings().all()
    return {
        "allowed": opened and rights["service"],
        "window": "open" if opened else ("expired" if expired else "unverified"),
        "expires_at": last + 86400 if last else None,
        "permissions": rights,
        "events": [dict(row) for row in events],
        "template": template_preview(db, params) if expired and rights["resume"] else None,
    }
