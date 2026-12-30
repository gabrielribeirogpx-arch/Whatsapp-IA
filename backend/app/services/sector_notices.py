"""Operator-requested notices. RQ carries only a durable operation ID."""
import asyncio
import hashlib
import json
import os
import re
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select, text

from app.db.session import SessionLocal
from app.integrations.meta.meta_cloud_client import MetaCloudClient
from app.models import Conversation, TenantWhatsAppProvider
from app.models.inbox_sector import Movement, Sector, Ticket, now
from app.models.whatsapp_message_template import WhatsAppMessageTemplate
from app.services import contract_meter, dispatch_authority, inbox_intent, queue, sector_calendar, sector_policy, sector_survey
from app.services.whatsapp_message_service import resolve_active_meta_provider_credentials


def enabled():
    return (sector_policy.enabled() and os.getenv("WAZZA_SECTOR_NOTICES") == "1"
            and os.getenv("WAZZA_WEBHOOK_CAPTURE_MODE") == "hold"
            and os.getenv("WAZZA_STATUS_RECEIPTS") == "1"
            and dispatch_authority.enabled() and dispatch_authority.receipts_enabled())


def require(condition):
    if not condition:
        raise HTTPException(409, "Aviso indisponível. Revise atendimento, autorização e conteúdo.")


def audit(db, op, event):
    db.execute(text("INSERT INTO inbox_notice_events(operation_id,event) VALUES (:op,:event)"),
               dict(op=op, event=event))


def body_hash(payload, template):
    body = json.dumps([payload, template], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


def approved(remote, template):
    items = remote.get("data") if isinstance(remote, dict) else None
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        return False
    item = items[0]
    paging = remote.get("paging", {})
    return (not remote.get("error") and isinstance(paging, dict) and not paging.get("next")
            and item.get("id") == template["id"] and item.get("status") == "APPROVED"
            and item.get("language") == "pt_BR" and item.get("category") == "UTILITY"
            and item.get("name") == "retomada_atendimento"
            and item.get("components") == [{"type": "BODY", "text": template["body"]}])


def catalog(credentials, template):
    account = credentials["waba_id"]
    require(re.fullmatch(r"[a-zA-Z0-9_-]+", account))
    try:
        client = MetaCloudClient(credentials["token"], timeout_seconds=3)
        result = asyncio.run(client.get(f"/{account}/message_templates", params={
            "name": "retomada_atendimento", "fields": "id,name,language,category,status,components",
        }))
    except Exception:
        raise HTTPException(503, "Não foi possível confirmar o modelo") from None
    require(approved(result, template))


def ticket_for(db, tenant, protocol, actor):
    row = db.execute(select(Ticket, Conversation, Sector)
                     .join(Conversation, Conversation.id == Ticket.conversation_id)
                     .join(Sector, Sector.id == Ticket.sector_id)
                     .where(Ticket.tenant_id == tenant, Ticket.protocol == protocol,
                            Conversation.tenant_id == tenant, Sector.tenant_id == tenant)
                     .with_for_update(read=True).execution_options(populate_existing=True)).first()
    if not row or not db.scalar(text("""
        SELECT 1 FROM inbox_memberships m JOIN tenant_users u ON u.id=m.user_id AND u.tenant_id=m.tenant_id
         WHERE m.tenant_id=:tenant AND m.sector_id=:sector AND m.user_id=:actor
           AND u.status='active' AND u.role IN ('owner','admin','member') FOR SHARE OF m,u
    """), dict(tenant=tenant, sector=row[0].sector_id, actor=actor)):
        raise HTTPException(404, "Atendimento indisponível")
    return row


def plan(db, tenant, protocol, actor, kind, revision):
    require(enabled())
    ticket, c, sector = ticket_for(db, tenant, protocol, actor)
    require(ticket.revision == revision and c.mode == "human")
    require((ticket.closed_at is not None) == (kind == "survey"))
    require(c.assigned_user_id == (actor if kind == "resume" else None))
    db.scalars(select(TenantWhatsAppProvider).where(TenantWhatsAppProvider.tenant_id == tenant)
               .with_for_update(read=True).limit(2)).all()
    scope = sector_policy.resolve(db, tenant, c.phone_number, c.id)
    require(scope)
    sector_policy.serialize(db, scope)
    last = sector_policy.latest(db, scope)
    stamp = sector_policy.utc_seconds()
    require(last and last <= stamp and sector_policy.window(last, stamp) == (kind != "resume"))
    grant = sector_policy.grant(db, scope, "service" if kind in ("away", "menu", "guide") else kind)
    require(grant)
    template = None
    payload = {"messaging_product": "whatsapp", "to": c.phone_number}
    if kind == "resume":
        item = db.scalars(select(WhatsAppMessageTemplate).where(
            WhatsAppMessageTemplate.tenant_id == tenant, WhatsAppMessageTemplate.provider_id == scope["provider"],
            WhatsAppMessageTemplate.name == "retomada_atendimento", WhatsAppMessageTemplate.language == "pt_BR",
            WhatsAppMessageTemplate.status == "approved",
            WhatsAppMessageTemplate.last_synced_at.is_not(None)).limit(2).with_for_update(read=True)).first()
        require(item and item.external_status and item.external_status.upper() == "APPROVED"
                and item.body_text and not item.footer_text)
        spec = sector_policy.template_preview(db, scope)
        require(spec)
        template = dict(id=item.external_template_id, body=item.body_text, model=str(item.id))
        payload.update(type="template", template=spec)
    else:
        if kind == "survey":
            require(db.scalar(select(Movement.actor_id).where(
                Movement.tenant_id == tenant, Movement.protocol == protocol,
                Movement.revision == revision, Movement.kind == "close")) == actor)
            require(not db.scalar(select(Ticket.protocol).where(
                Ticket.tenant_id == tenant, Ticket.conversation_id == c.id,
                Ticket.protocol != protocol, Ticket.queued_at >= ticket.closed_at)))
            content = sector_survey.preview(db, ticket, c.phone_number)
        elif kind == "guide":
            from app.services.sector_auto import quotation
            content = quotation(db, ticket, c, actor, scope)
        elif kind == "menu":
            from app.services import sector_menu
            require(sector_menu.enabled())
            content = sector_menu.render(sector_menu.current(db, tenant, protect=True), sector_menu.active_names(db, tenant))
        else:
            require(kind == "away")
            entry = {"owner": None, "sector": sector.id, "protocol": protocol}
            sector_calendar.annotate([entry], [sector], now())
            content = entry.get("preview")
        require(content)
        payload.update(type="text", text={"body": content})
    return dict(scope=scope, permission=grant, payload=payload, template=template, conv=c.id,
                sector=ticket.sector_id, digest=body_hash(payload, template))


def credentials(db, tenant, config):
    scope = config["scope"]
    result = resolve_active_meta_provider_credentials(db, tenant_id=str(tenant),
                                                      provider_id=str(scope["provider"]))
    require(result and result["waba_id"] == scope["account"] and result["phone_number_id"] == scope["line"])
    if config["template"]:
        catalog(result, config["template"])
    return result


def read(db, operation):
    return db.execute(text("""
        SELECT n.*, o.provider_id, o.conversation_id, o.line, o.superseded_at,
               EXISTS(SELECT 1 FROM inbox_auto_turns x WHERE x.operation=n.operation_id) AS automatic,
               n.created_at > clock_timestamp()-interval '10 minutes' AS fresh,
               a.state, a.delivery_state
        FROM inbox_notices n JOIN whatsapp_dispatch_origin o USING(operation_id,tenant_id)
        LEFT JOIN whatsapp_outbound_attempt a USING(operation_id,tenant_id)
        WHERE n.operation_id=:op
    """), {"op":operation}).first()


def terminal(row):
    if row.state == "unknown":
        return "reconciling"
    if row.state == "accepted":
        return row.delivery_state or "accepted"
    if row.superseded_at or not row.fresh:
        return "superseded"
    return None


def validate(db, row):
    require(row and not terminal(row))
    config = plan(db, row.tenant_id, row.protocol, row.actor_id, row.kind, row.revision)
    scope = config["scope"]
    if row.automatic or row.kind == "guide":
        from app.services.sector_auto import authorized
        require(row.automatic and authorized(db, row.tenant_id, scope, row, row.actor_id, row.kind))
    require((row.tenant_id, row.provider_id, row.line, row.account, row.destination, row.permission,
             row.conversation_id, row.sector_id, row.content_hash) ==
            (scope["tenant"], scope["provider"], scope["line"], scope["account"], scope["phone"], config["permission"],
             config["conv"], config["sector"], config["digest"]))
    return config


def reserve(db, tenant, actor, protocol, revision, kind, *, enqueue, stage_only=False):
    if not enabled():
        raise HTTPException(404, "Avisos inativos")
    db.execute(text("SET LOCAL lock_timeout='3s'"))
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
               {"key": f"sector-notice/{tenant}/{protocol}/{kind}"})
    ticket, c, _ = ticket_for(db, tenant, protocol, actor)
    operation = db.scalar(text("""
        SELECT operation_id FROM inbox_notices WHERE tenant_id=:tenant AND protocol=:protocol AND kind=:kind
    """), dict(tenant=tenant, protocol=protocol, kind=kind))
    if not operation:
        if not enqueue:
            return {"state": "absent"}
        config = plan(db, tenant, protocol, actor, kind, revision)
        if config["template"]:
            credentials(db, tenant, config)
            require(plan(db, tenant, protocol, actor, kind, revision) == config)
        operation = uuid4()
        scope = config["scope"]
        args = dict(**scope, op=operation, protocol=protocol, revision=revision, actor=actor,
                    sector=ticket.sector_id, conv=c.id, kind=kind, digest=config["digest"],
                    grant=config["permission"])
        db.execute(text("""
            INSERT INTO whatsapp_dispatch_origin(operation_id,tenant_id,conversation_id,provider_id,line,epoch,sector_notice)
            SELECT :op,:tenant,:conv,:provider,:line,dispatch_epoch,true FROM conversations
            WHERE id=:conv AND tenant_id=:tenant
        """), args)
        db.execute(text("""
            INSERT INTO inbox_notices(operation_id,tenant_id,protocol,revision,sector_id,actor_id,kind,
                                       permission,destination,account,content_hash)
            VALUES(:op,:tenant,:protocol,:revision,:sector,:actor,:kind,:grant,:phone,:account,:digest)
        """), args)
        audit(db, operation, "reserved")
        if stage_only:
            return operation
        db.commit()
    require(not stage_only)
    inbox_intent.lock_intent(db, operation)
    row = read(db, operation)
    require(row and row.actor_id == actor and row.revision == revision)
    state = terminal(row)
    if not state:
        try:
            rq = queue.get_queue(timeout=2)
            state = inbox_intent.queued(rq, operation)
            if not state and enqueue:
                job = rq.enqueue("app.workers.send_worker.send_sector_notice", str(operation),
                                 job_id=str(operation), job_timeout=60, result_ttl=0, failure_ttl=86400)
                state = "queued" if job.id == str(operation) else "unconfirmed"
                audit(db, operation, state)
        except Exception:
            state = "unconfirmed"
    if not state and db.scalar(text("""
        SELECT event FROM inbox_notice_events WHERE operation_id=:op ORDER BY id DESC LIMIT 1
    """), {"op": operation}) == "contract_blocked":
        state = "contract_blocked"
    db.commit()
    return {"operation": operation, "state": state or "registered"}


def guard(db, operation, payload):
    config = validate(db, read(db, operation))
    require(config["payload"] == {k: v for k,v in payload.items() if k != "biz_opaque_callback_data"})
    require(payload.get("biz_opaque_callback_data"))


def deliver(operation):
    with SessionLocal.begin() as db:
        row = read(db, operation)
        if not row or terminal(row):
            return
        try:
            config = validate(db, row)
            auth = credentials(db, row.tenant_id, config)
        except HTTPException as error:
            if error.status_code == 503:
                audit(db, operation, "catalog_unavailable")
                return
            db.execute(text("UPDATE whatsapp_dispatch_origin SET superseded_at=now() WHERE operation_id=:op"),
                       {"op":operation})
            audit(db, operation, "blocked")
            return
        context = {k: auth[k] for k in ("tenant_id", "provider_id", "phone_number_id", "waba_id")}
        context.update(send_operation_id=str(operation), sector_notice=True)
        if config["payload"]["type"] == "text":
            context["history_origin"] = {"conversation":str(config["conv"]), "author":"system"}
        audit(db, operation, "validated")
    try:
        client = MetaCloudClient(auth["token"])
        asyncio.run(client.post("/" + auth["phone_number_id"] + "/messages",
                                payload=config["payload"], context=context))
    except contract_meter.NoCapacity:
        with SessionLocal.begin() as db:
            audit(db, operation, "contract_blocked")
        return
    except Exception:
        # A committed transport claim, not the RQ result, determines replay safety.
        with SessionLocal.begin() as db:
            audit(db, operation, terminal(read(db, operation)) or "held_before_claim")
        return
    with SessionLocal.begin() as db:
        audit(db, operation, terminal(read(db, operation)) or "unconfirmed")
