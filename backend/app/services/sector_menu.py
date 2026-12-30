"""Versioned routing for explicit sector choices on the authenticated single-line Inbox."""
import os
import re
from datetime import datetime
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select, text

from app.models import Conversation, Message, TenantWhatsAppProvider
from app.models.inbox_sector import Sector, Ticket, now
from app.services import dispatch_authority, sector_policy as policy
from app.utils.phone import normalize_phone


def enabled():
    return (os.getenv("WAZZA_SECTOR_MENU") == "1" and policy.enabled()
            and os.getenv("WAZZA_WEBHOOK_CAPTURE_MODE") == "hold"
            and dispatch_authority.enabled() and dispatch_authority.receipts_enabled())


def current(db, tenant, *, protect=False):
    if protect:
        db.execute(text("SELECT pg_advisory_xact_lock_shared(hashtextextended(:key,0))"), {"key":f"menu/{tenant}"})
    return db.execute(text("""
        SELECT revision,enabled,options,fallback,created_at FROM inbox_menus
        WHERE tenant_id=:tenant ORDER BY revision DESC LIMIT 1
    """), dict(tenant=tenant)).first()


def active_names(db, tenant):
    return dict(db.execute(text("""
        SELECT DISTINCT s.id,s.name FROM inbox_sectors s
        JOIN inbox_memberships m ON s.id=m.sector_id AND m.tenant_id=s.tenant_id
        JOIN tenant_users u ON u.id=m.user_id AND u.tenant_id=s.tenant_id
        WHERE s.tenant_id=:tenant AND u.status='active' AND u.role IN ('owner','admin','member')
    """), dict(tenant=tenant)).all())


def describe(db, tenant):
    rule = current(db, tenant)
    if not rule:
        return dict(revision=0, enabled=False, options=[], fallback=None)
    return dict(revision=rule.revision, enabled=rule.enabled, options=rule.options, fallback=rule.fallback)


def save(db, actor, body):
    tenant = actor.tenant_id
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"), {"key":f"menu/{tenant}"})
    old = current(db, tenant)
    if body.revision != (old.revision if old else 0):
        raise HTTPException(409, "Menu alterado. Atualize antes de salvar.")
    eligible = active_names(db, tenant) if body.enabled else set(db.scalars(
        select(Sector.id).where(Sector.tenant_id == tenant)))
    if (len(set(body.options)) != 6 or body.fallback not in body.options
            or not set(body.options).issubset(eligible)):
        raise HTTPException(422, "Indique seis setores distintos com equipe e uma triagem entre eles.")
    db.execute(text("""
        INSERT INTO inbox_menus (tenant_id,revision,editor,enabled,options,fallback)
        VALUES (:tenant,:revision,:editor,:enabled,:options,:fallback)
    """), dict(tenant=tenant, revision=body.revision+1, editor=actor.id, enabled=body.enabled,
               options=body.options, fallback=body.fallback))
    return describe(db, tenant)


def render(rule, names):
    if not rule or not rule.enabled or not set(rule.options).issubset(names):
        return None
    options = [f"SETOR {rule.revision}.{i} · {' '.join(names[s].split())}"
               for i, s in enumerate(rule.options, 1)]
    return "\n".join(["Responda com o código do setor desejado.", *options,
                      "SETOR HUMANO · Falar com a triagem"])


def choose(rule, names, command):
    parts = command.upper().split()
    if not parts or parts[0] != "SETOR":
        return None
    match = re.fullmatch(r"([1-9][0-9]{0,9})\.([1-6])", parts[1]) if len(parts) == 2 else None
    if match and match[1] == str(rule.revision):
        target = rule.options[int(match[2])-1]
        if target in names:
            return target, "Escolha do contato"
    reason = "Triagem solicitada" if parts[1:] == ["HUMANO"] else "Opção inválida ou indisponível"
    return (rule.fallback if rule.fallback in names else None), reason


def consume(db, provider, receipt, value, *, bound=None):
    if not enabled():
        return False
    event = value["messages"][0]
    phone = event.get("from")
    body = (event.get("text") or {}).get("body") if isinstance(event.get("text"), dict) else None
    if (event.get("type") != "text" or not isinstance(body, str)
            or body.strip().upper().split(maxsplit=1)[:1] != ["SETOR"]
            or not isinstance(phone, str) or not re.fullmatch(r"[0-9]{8,15}", phone)
            or normalize_phone(phone) != phone):
        return False
    tenant = provider.tenant_id
    rule = current(db, tenant, protect=True)
    if not rule or not rule.enabled:
        return False
    # Admission already owns the per-line transaction lock. Multi-line history is ambiguous.
    c = bound
    if c is None:
        providers = db.scalars(select(TenantWhatsAppProvider.id).where(
            TenantWhatsAppProvider.tenant_id == tenant).limit(2)).all()
        if providers != [provider.id]:
            return False
        conversations = db.scalars(select(Conversation).where(
            Conversation.tenant_id == tenant, Conversation.phone_number == phone
        ).limit(2).with_for_update()).all()
        if len(conversations) > 1:
            return False
        c = conversations[0] if conversations else Conversation(
            id=uuid4(), tenant_id=tenant, phone_number=phone, mode="human", conversation_state="inicio")
        if not conversations:
            db.add(c)
            db.flush()
    if policy.resolve(db, tenant, phone, c.id) != policy.scope(provider, phone):
        raise HTTPException(409, "Linha de atendimento divergente")
    ticket = db.scalar(select(Ticket).where(Ticket.tenant_id == tenant,
                       Ticket.conversation_id == c.id, Ticket.closed_at.is_(None)))
    target, reason = choose(rule, active_names(db, tenant), body)
    scope = policy.scope(provider, phone)
    policy.serialize(db, scope)
    previous = policy.latest(db, scope)
    stamp = policy.utc_seconds()
    event_time = (policy.evidence(event, stamp) or {}).get("event_time")
    closed = db.scalar(select(Ticket.closed_at).where(Ticket.tenant_id == tenant,
        Ticket.conversation_id == c.id, Ticket.closed_at.is_not(None)).order_by(Ticket.closed_at.desc()).limit(1))
    fresh = (event_time is not None and stamp-600 <= event_time and (not previous or previous < event_time)
             and event_time >= int(rule.created_at.timestamp()) and (not closed or event_time > closed.timestamp()))
    policy.record(db, provider, receipt, value)
    message = Message(id=uuid4(), tenant_id=tenant, conversation_id=c.id,
                      from_me=False, sender_type="customer", text=body)
    db.add(message)
    changed = False
    if c.assigned_user_id or (ticket and c.mode != "human"):
        reason = "Atendimento preservado"
    elif not fresh:
        reason = "Escolha desatualizada"
    elif not target:
        reason = "Triagem manual sem equipe disponível"
        c.mode = "human"
    elif not ticket:
        ticket = Ticket(protocol=uuid4(), tenant_id=tenant, conversation_id=c.id, sector_id=target, revision=1)
        db.add(ticket)
        c.mode = "human"
        changed = True
    elif ticket.sector_id != target:
        transferred = db.scalar(text("""
            SELECT 1 FROM inbox_movements WHERE protocol=:protocol AND tenant_id=:tenant AND kind='transfer'
        """), dict(protocol=ticket.protocol, tenant=tenant))
        if transferred:
            reason = "Transferência humana preservada"
        else:
            ticket.sector_id = target
            ticket.queued_at = now()
            ticket.revision += 1
            changed = True
    c.updated_at = datetime.utcnow()
    db.flush()
    db.execute(text("""
        INSERT INTO inbox_menu_events (receipt,tenant_id,menu,message_id,protocol,revision,sector_id,reason)
        VALUES (:receipt,:tenant,:menu,:message,:protocol,:revision,:sector,:reason)
    """), dict(receipt=receipt, tenant=tenant, menu=rule.revision, message=message.id,
               protocol=ticket.protocol if ticket else None, revision=ticket.revision if changed else None,
               sector=ticket.sector_id if ticket else None, reason=reason))
    db.execute(text("""
        UPDATE whatsapp_ingress.receipt SET state='done',
            data=data||jsonb_build_object('completion',jsonb_build_object('kind','sector_menu'))
        WHERE id=:receipt AND tenant=:tenant AND state='held'
    """), dict(receipt=receipt, tenant=tenant))
    if bound is not None and changed and ticket.revision == 1 and reason == "Escolha do contato":
        from app.services import sector_auto
        sector_auto.stage(db, c, "away", receipt=receipt)
    return True
