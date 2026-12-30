"""Opt-in first reply in a menu-created unassigned queue. Never take ownership."""
import json
import os
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select, text

from app.db.session import SessionLocal
from app.models.inbox_sector import Sector, Ticket, now
from app.services import contract_meter, inbox_lines, sector_calendar, sector_notices as notices, sector_policy as policy


def delegate(tenant, sector, scope, kind):
    try:
        rules = json.loads(os.getenv("WAZZA_SECTOR_AUTOMATION", "[]"))
        if not isinstance(rules, list):
            return None
        matches = [r for r in rules if
                   (UUID(r["tenant"]), UUID(r["provider"]), r["account"], r["line"], UUID(r["sector"])) ==
                   (tenant, scope["provider"], scope["account"], scope["line"], sector)]
        if len(matches) == 1 and matches[0].get(kind) is True and kind in ("guide", "survey", "away"):
            return UUID(matches[0]["actor"])
    except (KeyError, TypeError, ValueError, AttributeError):
        pass
    return None


def current(db, scope, receipt):
    # No later event (including opt-out) and no event-time ties or delayed questions.
    row = db.execute(text(f"""
        SELECT receipt,event_time FROM inbox_signals WHERE {policy.SCOPE}
        ORDER BY receipt DESC LIMIT 1
    """), scope).first()
    if not row or row.receipt != receipt or row.event_time is None:
        return False
    prior = db.scalar(text(f"""
        SELECT max(event_time) FROM inbox_signals WHERE {policy.SCOPE} AND receipt<:id
    """), dict(**scope, id=receipt))
    stamp = policy.utc_seconds()
    return stamp-600 <= row.event_time <= stamp and (prior is None or prior < row.event_time)


def choose(db, tenant, question):
    from app.routers import institutional
    if not 4 <= len(question.strip()) <= 300:
        return "human_review", None, None
    institutional.serialize(db, tenant, shared=True)
    result = institutional.resolve(db, tenant, question.strip())
    guide = result[1]
    if guide and (not guide.for_contact or institutional.sensitive(guide.title)
                  or institutional.sensitive(guide.excerpt)):
        return "internal_only", None, None
    return result


def quotation(db, ticket, c, actor, scope):
    # Called at reservation, worker validation and inside the final transport guard.
    tenant = ticket.tenant_id
    row = db.execute(text("""
        SELECT a.*,m.text AS question FROM inbox_auto_turns a
        JOIN messages m ON m.tenant_id=a.tenant_id AND m.id=a.message_id
        WHERE a.tenant_id=:tenant AND a.protocol=:protocol AND a.kind='guide'
          AND m.conversation_id=:conv AND NOT m.from_me AND m.sender_type='customer'
        FOR SHARE OF m
    """), dict(tenant=tenant, protocol=ticket.protocol, conv=c.id)).first()
    notices.require(row and row.actor == actor and row.revision == ticket.revision
                    and row.sector_id == ticket.sector_id and row.decision == "quoted"
                    and current(db, scope, row.receipt))
    decision, guide, index = choose(db, tenant, row.question)
    notices.require(decision == "quoted" and (guide.topic, guide.version) == (row.topic, row.version))
    return f"{guide.excerpt}\nFonte: {guide.title} · trecho {index+1} · versão {guide.version}"


def authorized(db, tenant, scope, ticket, actor, kind):
    from app.services import sector_menu
    return (inbox_lines.selected(tenant) and sector_menu.enabled()
            and actor == delegate(tenant, ticket.sector_id, scope, kind)
            and db.scalar(text("""
                SELECT 1 FROM tenant_users WHERE tenant_id=:tenant AND id=:actor
                AND status='active' AND role IN ('admin','owner') FOR SHARE
            """), dict(tenant=tenant, actor=actor)) == 1)


def stage(db, c, kind, *, receipt=None, message=None, closed=None, closer=None):
    if not os.getenv("WAZZA_SECTOR_AUTOMATION") or not notices.enabled():
        return
    tenant = c.tenant_id
    if not inbox_lines.selected(tenant) or c.assigned_user_id or c.mode != "human":
        return
    ticket = closed or db.scalar(select(Ticket).where(Ticket.tenant_id == tenant,
        Ticket.conversation_id == c.id, Ticket.closed_at.is_(None), Ticket.revision == 1))
    if not ticket:
        return
    scope = policy.resolve(db, tenant, c.phone_number, c.id)
    if not scope or not c.inbox_provider:
        return
    actor = delegate(tenant, ticket.sector_id, scope, kind)
    if not actor or not authorized(db, tenant, scope, ticket, actor, kind):
        return
    params = dict(tenant=tenant, protocol=ticket.protocol, sector=ticket.sector_id,
                  actor=actor, revision=ticket.revision, kind=kind, receipt=receipt,
                  message=message.id if message else None, topic=None, version=None, decision="requested")
    if not db.scalar(text("""
        SELECT 1 FROM inbox_menu_events WHERE tenant_id=:tenant AND protocol=:protocol
          AND sector_id=:sector AND revision=1 AND reason='Escolha do contato'
    """), params):
        return
    if kind == "survey":
        if closer != actor:
            return
    elif not current(db, scope, receipt):
        return
    if kind == "away":
        sector = db.get(Sector, ticket.sector_id)
        entry = dict(owner=None, sector=ticket.sector_id, protocol=ticket.protocol)
        sector_calendar.annotate([entry], [sector], now())
        if not entry.get("preview"):
            return
    if kind == "guide":
        if message.text.strip().upper() in policy.COMMANDS:
            return
        if db.scalar(text("""
            SELECT 1 FROM inbox_auto_turns WHERE tenant_id=:tenant AND protocol=:protocol
            AND (kind='guide' OR (kind='away' AND operation IS NOT NULL))
        """), params):
            return
        if not policy.grant(db, scope, "service"):
            params.update(decision="no_consent")
        else:
            decision, guide, _ = choose(db, tenant, message.text)
            params.update(decision=decision)
            if guide:
                params.update(topic=guide.topic, version=guide.version)
    registered = db.scalar(text("""
        INSERT INTO inbox_auto_turns(tenant_id,protocol,sector_id,actor,revision,kind,receipt,
                                     message_id,topic,version,decision)
        VALUES(:tenant,:protocol,:sector,:actor,:revision,:kind,:receipt,:message,:topic,:version,:decision)
        ON CONFLICT DO NOTHING RETURNING true
    """), params)
    if not registered or params["decision"] not in ("quoted", "requested"):
        return
    try:
        with db.begin_nested():
            if kind == "guide" and contract_meter.required(db, tenant):
                contract_meter.reserve(db, tenant, "ai.guidance", message.id, ticket.protocol,
                                       scope["provider"], scope["line"])
            op = notices.reserve(db, tenant, actor, ticket.protocol, ticket.revision, kind,
                                 enqueue=True, stage_only=True)
    except (HTTPException, contract_meter.NoCapacity) as error:
        params["decision"] = "capacity" if isinstance(error, contract_meter.NoCapacity) else "manual"
        db.execute(text("""UPDATE inbox_auto_turns SET decision=:decision
            WHERE tenant_id=:tenant AND protocol=:protocol AND kind=:kind"""), params)
        return
    db.execute(text("""UPDATE inbox_auto_turns SET operation=:op
        WHERE tenant_id=:tenant AND protocol=:protocol AND kind=:kind"""), dict(**params, op=op))


def publish_due():
    if not notices.enabled():
        return
    with SessionLocal.begin() as db:
        batch = db.execute(text("""
            WITH due AS (
                SELECT operation FROM inbox_auto_turns WHERE operation IS NOT NULL
                  AND publish_after<=clock_timestamp()
                ORDER BY publish_after LIMIT 8 FOR UPDATE SKIP LOCKED
            )
            UPDATE inbox_auto_turns a SET publish_after=clock_timestamp()+interval '20 seconds'
            FROM due WHERE a.operation=due.operation RETURNING a.*
        """)).all()
    for row in batch:
        with SessionLocal() as db:
            # The worker may have exited after validation. Let a human review any
            # failed gate or ambiguous result. Only repair pre-dispatch publication.
            last = db.scalar(text("""SELECT event FROM inbox_notice_events WHERE operation_id=:op
                                     ORDER BY id DESC LIMIT 1"""), dict(op=row.operation))
            try:
                if last not in ("reserved", "queued"):
                    state = "observed"
                else:
                    state = notices.reserve(db, row.tenant_id, row.actor, row.protocol, row.revision,
                                            row.kind, enqueue=True)["state"]
            except HTTPException:
                db.rollback()
                state = "blocked"
            if state not in ("unconfirmed", "queued", "started", "registered"):
                db.execute(text("UPDATE inbox_auto_turns SET publish_after=NULL WHERE operation=:op"),
                           dict(op=row.operation))
                db.commit()


def annotate(db, tenant, tickets):
    """Only project decisions onto the caller's existing, sector-filtered board."""
    visible = {(t["protocol"], t["sector"]): t for t in tickets}
    if not visible or not inbox_lines.selected(tenant):
        return
    rows = db.execute(text("""
        SELECT x.protocol,x.sector_id,x.decision,a.state,a.delivery_state,o.superseded_at,
               x.created_at<=clock_timestamp()-interval '10 minutes' AS expired
        FROM inbox_auto_turns x
        LEFT JOIN whatsapp_dispatch_origin o ON x.operation=o.operation_id AND x.tenant_id=o.tenant_id
        LEFT JOIN whatsapp_outbound_attempt a ON a.operation_id=x.operation AND a.tenant_id=x.tenant_id
        WHERE x.tenant_id=:tenant AND x.protocol=ANY(:protocols) AND x.kind='guide'
    """),
        dict(tenant=tenant, protocols=[p for p, _ in visible]))
    for row in rows:
        target = visible.get((row.protocol, row.sector_id))
        if target is None:
            continue
        state = row.decision
        if row.state == "unknown":
            state = "reconciling"
        elif row.state == "accepted":
            state = row.delivery_state or "accepted"
        elif row.decision == "quoted" and (row.superseded_at or row.expired):
            state = "blocked"
        target["guidance"] = state
