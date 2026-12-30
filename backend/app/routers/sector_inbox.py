"""Pilot for human support queues. Notices require a separate opt-in."""
from datetime import date, datetime
import os
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, delete, exists, select, func
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Conversation, Tenant, TenantUser
from app.models.inbox_sector import Membership, MenuEvent, Movement, Sector, Ticket, now
from app.routers.account import get_current_user
from app.security.workspace_rbac import WorkspacePermission, require_permission, require_same_tenant
from app.services import dispatch_authority, sector_calendar, sector_menu, sector_policy, sector_survey
from app.services.tenant_service import get_current_tenant

router = APIRouter(prefix="/inbox", tags=["inbox"])
MANAGERS = ("owner", "admin")
AGENTS = (*MANAGERS, "member")


def enabled():
    return os.getenv("WAZZA_SECTOR_INBOX") == "1"


def legacy_only():
    if enabled():
        raise HTTPException(409, "Use a fila de atendimento")


def operator(user: TenantUser = Depends(get_current_user), tenant: Tenant = Depends(get_current_tenant)):
    if not enabled():
        raise HTTPException(404, "Fila indisponível")
    require_same_tenant(user, tenant.id)
    if user.status != "active" or user.role not in AGENTS:
        raise HTTPException(403, "Operador sem permissão")
    if not dispatch_authority.enabled() or not dispatch_authority.receipts_enabled():
        raise HTTPException(503, "Proteção de envio indisponível")
    return user


def member_sectors(actor):
    return select(Membership.sector_id).where(
        Membership.tenant_id == actor.tenant_id, Membership.user_id == actor.id,
    )


def active(tenant_id, conversation_id):
    return and_(Ticket.tenant_id == tenant_id, Ticket.conversation_id == conversation_id,
                Ticket.closed_at.is_(None))


def visible(actor, conversation_id):
    """Apply to the same SQL statement that reads a preview or message."""
    if not enabled():
        return True
    if actor.status != "active" or actor.role not in AGENTS:
        raise HTTPException(403, "Operador sem permissão")
    current = active(actor.tenant_id, conversation_id)
    linked = exists().where(current, Ticket.sector_id.in_(member_sectors(actor)))
    if actor.role in MANAGERS:
        return linked | ~exists().where(current)
    return linked


def require_member(db, tenant, user, sector):
    member = db.scalar(select(Membership.user_id).join(TenantUser, TenantUser.id == Membership.user_id).where(
        Membership.tenant_id == tenant, Membership.sector_id == sector, Membership.user_id == user,
        TenantUser.tenant_id == tenant, TenantUser.status == "active", TenantUser.role.in_(AGENTS),
    ).with_for_update(read=True))
    if not member:
        raise HTTPException(403, "Vínculo de atendimento indisponível")


def check_sender(db, actor, conversation, protocol, revision):
    if not enabled():
        return
    ticket = db.scalar(select(Ticket).where(active(actor.tenant_id, conversation.id)))
    if (not ticket or actor.status != "active" or actor.role not in AGENTS
            or conversation.mode != "human" or conversation.assigned_user_id != actor.id):
        raise HTTPException(403, "Assuma o atendimento na sua fila")
    require_member(db, actor.tenant_id, actor.id, ticket.sector_id)
    if not protocol or ticket.protocol != protocol or ticket.revision != revision:
        raise HTTPException(409, "Atualize o protocolo e a revisão antes de responder")


class SectorIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=80)
    agents: list[UUID] = Field(min_length=1, max_length=100)


class Team(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected: set[UUID] = Field(min_length=1, max_length=100)
    agents: set[UUID] = Field(min_length=1, max_length=100)


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kind: Literal["open", "claim", "transfer", "close"]
    operation_id: UUID
    revision: int = Field(ge=0)
    protocol: UUID | None = None
    sector_id: UUID | None = None
    reason: str | None = Field(default=None, min_length=1, max_length=400)


def commit(db):
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "Operação em conflito") from exc
    except DBAPIError as exc:
        db.rollback()
        if getattr(exc.orig, "pgcode", None) == "WZ001":
            raise HTTPException(409, "Envio em curso. Atualize a fila.") from exc
        raise


def validate_team(db, actor, agents):
    eligible = db.scalars(select(TenantUser.id).where(
        TenantUser.tenant_id == actor.tenant_id, TenantUser.id.in_(agents),
        TenantUser.status == "active", TenantUser.role.in_(AGENTS),
    ).with_for_update(read=True)).all()
    if set(eligible) != agents:
        raise HTTPException(422, "Equipe inválida")


@router.put("/sectors/{sector_id}/members")
def update_team(sector_id: UUID, body: Team, actor: TenantUser = Depends(operator),
                db: Session = Depends(get_db)):
    require_permission(actor, WorkspacePermission.MANAGE_USERS)
    tenant = actor.tenant_id
    sector = db.scalar(select(Sector.id).where(Sector.id == sector_id, Sector.tenant_id == tenant)
                       .with_for_update(key_share=True))
    if not sector:
        raise HTTPException(404, "Setor não encontrado")
    scope = (Membership.tenant_id == tenant, Membership.sector_id == sector)
    current = set(db.scalars(select(Membership.user_id).where(*scope)))
    if current != body.expected:
        raise HTTPException(409, "Equipe alterada. Atualize antes de salvar.")
    validate_team(db, actor, body.agents)
    removed = current - body.agents
    released = 0
    if removed:
        # Lock unclaimed conversations too. A concurrent claim must either become
        # visible to this transaction or observe the revoked membership.
        rows = db.scalars(select(Conversation).join(Ticket, Ticket.conversation_id == Conversation.id)
                          .where(Conversation.tenant_id == tenant, Ticket.tenant_id == tenant,
                                 Ticket.sector_id == sector, Ticket.closed_at.is_(None))
                          .order_by(Conversation.id).with_for_update(of=Conversation)).all()
        db.execute(delete(Membership).where(*scope, Membership.user_id.in_(removed)))
        for c in rows:
            if c.assigned_user_id not in removed:
                continue
            ticket = db.scalar(select(Ticket).where(active(tenant, c.id), Ticket.sector_id == sector).execution_options(autoflush=False))
            if not ticket:
                continue
            if c.mode != "human":
                raise HTTPException(409, "Atendimento fora do modo humano")
            c.assigned_user_id = c.assigned_user_name = None
            c.updated_at = datetime.utcnow()
            ticket.revision += 1
            ticket.queued_at = now()
            # This is a transfer back to the same human queue, recorded by the manager.
            db.add(Movement(tenant_id=tenant, protocol=ticket.protocol, operation_id=uuid4(),
                            revision=ticket.revision, sector_id=sector, actor_id=actor.id,
                            kind="transfer", reason="Devolvido à fila por revogação de vínculo"))
            released += 1
    db.add_all(Membership(tenant_id=tenant, sector_id=sector, user_id=uid)
               for uid in body.agents - current)
    commit(db)
    return {"released": released}


@router.post("/sectors", status_code=201)
def create_sector(body: SectorIn, actor: TenantUser = Depends(operator), db: Session = Depends(get_db)):
    require_permission(actor, WorkspacePermission.MANAGE_USERS)
    agents = set(body.agents)
    validate_team(db, actor, agents)
    key = uuid4()
    db.add(Sector(id=key, name=body.name, tenant_id=actor.tenant_id))
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "Setor já existe") from exc
    db.add_all(Membership(tenant_id=actor.tenant_id, sector_id=key, user_id=uid) for uid in agents)
    commit(db)
    return {"id": key}


@router.put("/sectors/{sector_id}/calendar")
def calendar(sector_id: UUID, body: sector_calendar.Calendar, actor: TenantUser = Depends(operator),
             db: Session = Depends(get_db)):
    require_permission(actor, WorkspacePermission.MANAGE_USERS)
    sector = db.scalar(select(Sector).where(Sector.id == sector_id, Sector.tenant_id == actor.tenant_id)
                       .with_for_update())
    if not sector:
        raise HTTPException(404, "Setor não encontrado")
    if (sector.service_calendar or {}).get("revision", 0) != body.revision:
        raise HTTPException(409, "Expediente alterado. Atualize a fila.")
    sector.service_calendar = {**body.model_dump(mode="json"), "revision": body.revision + 1}
    commit(db)
    return {"revision": body.revision + 1}


@router.get("/sectors")
def board(actor: TenantUser = Depends(operator), db: Session = Depends(get_db),
          page: int | None = None, sector: UUID | None = None):
    if page is not None and not 1 <= page <= 100000:
        raise HTTPException(422, "Página inválida")
    tenant = actor.tenant_id
    sectors = db.scalars(select(Sector).where(Sector.tenant_id == tenant).order_by(Sector.name)).all()
    order = (Ticket.queued_at, Ticket.protocol)
    owner = Conversation.assigned_user_id
    # Compute rank over the authorized sector before slicing. The legacy API still
    # returns the full board when no page is requested.
    stmt = select(Ticket.protocol, Ticket.sector_id, Ticket.revision, Ticket.queued_at,
                  Conversation.id, Conversation.name, Conversation.phone_number, Conversation.inbox_line,
                  owner, func.count(owner).over(partition_by=Ticket.sector_id).label("busy"),
                  func.count().filter(owner.is_(None)).over(
                      partition_by=Ticket.sector_id, order_by=order).label("rank_waiting")
                  ).select_from(Ticket).join(Conversation, Conversation.id == Ticket.conversation_id).where(
                      Conversation.tenant_id == tenant, Ticket.tenant_id == tenant,
                      Ticket.closed_at.is_(None), Ticket.sector_id.in_(member_sectors(actor))).order_by(*order)
    if sector is not None:
        stmt = stmt.where(Ticket.sector_id == sector)
    if page is not None:
        stmt = stmt.offset((page-1)*100).limit(101)
    rows = db.execute(stmt).all()
    more = page is not None and len(rows) > 100
    if more:
        rows = rows[:100]
    waiting = []
    teams = {}
    if actor.role in MANAGERS:
        for link in db.scalars(select(Membership).where(Membership.tenant_id == tenant)):
            teams.setdefault(link.sector_id, []).append(link.user_id)
        waiting = db.scalars(select(Conversation).where(
            Conversation.tenant_id == tenant, Conversation.assigned_user_id.is_(None),
            # Materialize the non-null active IDs once, even before statistics
            # catch up after a large import of open tickets.
            Conversation.id.not_in(select(Ticket.conversation_id).where(
                Ticket.tenant_id == tenant, Ticket.closed_at.is_(None))),
        ).order_by(Conversation.updated_at, Conversation.id).limit(100)).all()
    tickets = [{"id": r.id, "name": r.name or r.phone_number, "line": r.inbox_line, "sector": r.sector_id,
                "protocol": r.protocol, "revision": r.revision, "owner": r.assigned_user_id,
                "queued_at": r.queued_at} for r in rows]
    from app.services import contract_meter, sector_notices, sia_fixture, person_history
    sector_calendar.annotate(tickets, sectors, now(), ranks={r.protocol: (r.rank_waiting, r.busy) for r in rows})
    from app.services import sector_auto
    sector_auto.annotate(db, tenant, tickets)
    menu = sector_menu.describe(db, tenant) if sector_menu.enabled() else None
    return {
        "meter_enabled": actor.role == "owner" and contract_meter.enabled(tenant),
        "person_history": person_history.enabled(tenant),
        "sia_enabled": any(p.tenant == tenant and actor.id in p.operators for p in sia_fixture.profiles()),
        "menu": menu if actor.role in MANAGERS else None,
        "menu_enabled": bool(menu and menu["enabled"]),
        "notices_enabled": sector_notices.enabled(),
        "calendars": {s.id: s.service_calendar for s in sectors if s.service_calendar} if actor.role in MANAGERS else {},
        "teams": teams, "agent": actor.id, "manage": actor.role in MANAGERS,
        "sectors": [{"id": s.id, "name": s.name} for s in sectors],
        "triage": [{"id": c.id, "name": c.name or c.phone_number, "line": c.inbox_line} for c in waiting],
        "tickets": tickets, "page": page, "more": more,
    }


@router.get("/tickets/{protocol}/policy")
def policy(protocol: UUID, actor: TenantUser = Depends(operator), db: Session = Depends(get_db)):
    conversation = db.scalar(select(Conversation).join(Ticket, Ticket.conversation_id == Conversation.id)
                      .where(Conversation.tenant_id == actor.tenant_id, Ticket.tenant_id == actor.tenant_id,
                             Ticket.protocol == protocol, Ticket.closed_at.is_(None),
                             Ticket.sector_id.in_(member_sectors(actor))))
    if not conversation:
        raise HTTPException(404, "Atendimento não encontrado")
    return sector_policy.describe(db, actor.tenant_id, conversation.phone_number, conversation.id)


@router.get("/sectors/{sector_id}/satisfaction")
def satisfaction(sector_id: UUID, start: date, end: date, actor: TenantUser = Depends(operator),
                 db: Session = Depends(get_db)):
    require_permission(actor, WorkspacePermission.MANAGE_USERS)
    require_member(db, actor.tenant_id, actor.id, sector_id)
    if not (0 <= (end - start).days < 366) or end == date.max or start.year < 1970:
        raise HTTPException(422, "Informe até 366 dias em ordem cronológica")
    return sector_survey.report(db, actor.tenant_id, sector_id, start, end)


@router.get("/tickets/{protocol}/survey")
def survey_preview(protocol: UUID, actor: TenantUser = Depends(operator), db: Session = Depends(get_db)):
    row = db.execute(select(Ticket, Conversation.phone_number)
                     .join(Conversation, Conversation.id == Ticket.conversation_id)
                     .where(Conversation.tenant_id == actor.tenant_id, Ticket.tenant_id == actor.tenant_id,
                            Ticket.protocol == protocol, Ticket.closed_at.is_not(None),
                            Ticket.sector_id.in_(member_sectors(actor)))).first()
    if not row:
        raise HTTPException(404, "Protocolo encerrado indisponível")
    return {"preview": sector_survey.preview(db, row[0], row[1])}


@router.get("/tickets/{protocol}/history")
def history(protocol: UUID, actor: TenantUser = Depends(operator), db: Session = Depends(get_db)):
    events = db.scalars(select(Movement).join(Ticket, Movement.protocol == Ticket.protocol).where(
        Ticket.protocol == protocol, Ticket.tenant_id == actor.tenant_id, Movement.tenant_id == actor.tenant_id,
        Ticket.sector_id.in_(member_sectors(actor)),
    ).order_by(Movement.revision)).all()
    movements = [{"revision": m.revision, "at": m.created_at, "sector": m.sector_id,
                  "actor": m.actor_id, "kind": m.kind, "reason": m.reason} for m in events]
    choices = db.scalars(select(MenuEvent).join(Ticket, MenuEvent.protocol == Ticket.protocol).where(
        Ticket.protocol == protocol, Ticket.tenant_id == actor.tenant_id, MenuEvent.tenant_id == actor.tenant_id,
        MenuEvent.revision.is_not(None), Ticket.sector_id.in_(member_sectors(actor)),
    ))
    movements.extend(dict(revision=e.revision, at=e.created_at, sector=e.sector_id, actor=None,
                          kind="menu", reason=e.reason) for e in choices)
    if not movements:
        raise HTTPException(404, "Atendimento não encontrado")
    return sorted(movements, key=lambda row: row["revision"])


def receipt(move):
    return {"protocol": move.protocol, "revision": move.revision, "kind": move.kind}


@router.post("/conversations/{conversation_id}/actions")
def move_ticket(conversation_id: UUID, body: Action, actor: TenantUser = Depends(operator),
                db: Session = Depends(get_db)):
    tenant = actor.tenant_id
    opening = body.kind == "open"
    if (opening != (body.protocol is None) or opening != (body.revision == 0)
            or (body.kind in ("open", "transfer")) != (body.sector_id is not None)
            or (body.kind == "transfer") != (body.reason is not None)):
        raise HTTPException(422, "Operação incompleta")
    if opening:
        require_permission(actor, WorkspacePermission.MANAGE_USERS)
    # All transitions for the same conversation serialize here, including initial admission.
    c = db.scalar(select(Conversation).where(
        Conversation.tenant_id == tenant, Conversation.id == conversation_id,
    ).with_for_update().execution_options(populate_existing=True))
    if not c:
        raise HTTPException(404, "Atendimento não encontrado")
    prior = db.get(Movement, (tenant, body.operation_id))
    if prior:
        saved = db.get(Ticket, prior.protocol)
        if (prior.actor_id != actor.id or saved.conversation_id != c.id or prior.kind != body.kind
                or prior.revision != body.revision + 1 or prior.reason != body.reason
                or (not opening and prior.protocol != body.protocol)
                or (body.sector_id and body.sector_id != prior.sector_id)):
            raise HTTPException(409, "Identificador de operação reutilizado")
        # Return only the original command receipt, never subsequent queue contents.
        return receipt(prior)

    ticket = db.scalar(select(Ticket).where(active(tenant, c.id)))
    if body.sector_id:
        destination = db.scalar(select(Sector.id).where(
            Sector.tenant_id == tenant, Sector.id == body.sector_id,
        ))
        if not destination:
            raise HTTPException(404, "Setor não encontrado")
    if opening:
        if ticket or c.assigned_user_id:
            raise HTTPException(409, "Atendimento já iniciado")
        ticket = Ticket(protocol=uuid4(), tenant_id=tenant, conversation_id=c.id,
                        sector_id=body.sector_id, revision=1)
        db.add(ticket)
        try:
            db.flush()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(409, "Atendimento já iniciado") from exc
    else:
        if (not ticket or ticket.protocol != body.protocol
                or ticket.sector_id not in db.scalars(member_sectors(actor)).all()):
            raise HTTPException(404, "Atendimento não encontrado")
        require_member(db, tenant, actor.id, ticket.sector_id)
        if ticket.revision != body.revision or c.mode != "human":
            raise HTTPException(409, "Atendimento alterado. Atualize a fila.")
        if body.kind == "claim":
            if c.assigned_user_id:
                raise HTTPException(409, "Atendimento já assumido")
            c.assigned_user_id = actor.id
            c.assigned_user_name = actor.full_name
        else:
            if c.assigned_user_id != actor.id:
                raise HTTPException(403, "Apenas o responsável pode realizar esta operação")
            if body.kind == "transfer":
                if ticket.sector_id == destination:
                    raise HTTPException(422, "Escolha outro setor")
                ticket.sector_id = destination
                ticket.queued_at = now()
            else:
                ticket.closed_at = now()
                sector_survey.close(db, ticket, c.phone_number)
        ticket.revision += 1
    # Never return to the bot implicitly. The existing dispatch_epoch trigger
    # invalidates stale outbound operations when mode or ownership changes.
    c.mode = "human"
    c.updated_at = datetime.utcnow()
    if body.kind != "claim":
        c.assigned_user_id = c.assigned_user_name = None
    movement = Movement(tenant_id=tenant, protocol=ticket.protocol, operation_id=body.operation_id,
                        revision=ticket.revision, sector_id=ticket.sector_id, actor_id=actor.id,
                        kind=body.kind, reason=body.reason)
    db.add(movement)
    if body.kind == "close":
        from app.services import sector_auto
        db.flush()
        sector_auto.stage(db, c, "survey", closed=ticket, closer=actor.id)
    result = receipt(movement)
    commit(db)
    return result


@router.get("/tickets/{protocol}/notices/{kind}")
@router.post("/tickets/{protocol}/notices/{kind}")
def notice(protocol: UUID, kind: Literal["away", "resume", "survey", "menu"], revision: int, request: Request,
           actor: TenantUser = Depends(operator), db: Session = Depends(get_db)):
    from app.services import sector_notices
    return sector_notices.reserve(db, actor.tenant_id, actor.id, protocol, revision, kind,
                                  enqueue=request.method == "POST")


class MenuIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    revision: int = Field(ge=0)
    options: list[UUID] = Field(min_length=6, max_length=6)
    fallback: UUID


class Simulation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(gt=0)
    message: str = Field(min_length=1, max_length=120)


def menu_manager(actor: TenantUser = Depends(operator)):
    require_permission(actor, WorkspacePermission.MANAGE_USERS)
    if not sector_menu.enabled():
        raise HTTPException(404, "Menu indisponível")
    return actor


@router.put("/sector-menu")
def publish_menu(body: MenuIn, actor: TenantUser = Depends(menu_manager), db: Session = Depends(get_db)):
    result = sector_menu.save(db, actor, body)
    commit(db)
    return result


@router.post("/sector-menu/simulate")
def simulate_menu(body: Simulation, actor: TenantUser = Depends(menu_manager), db: Session = Depends(get_db)):
    rule = sector_menu.current(db, actor.tenant_id)
    if not rule or not rule.enabled or body.revision != rule.revision:
        raise HTTPException(409, "Atualize o menu publicado")
    names = sector_menu.active_names(db, actor.tenant_id)
    result = sector_menu.choose(rule, names, body.message)
    return {"prompt": sector_menu.render(rule, names),
            "destination": names.get(result[0], "Triagem manual") if result else None,
            "reason": result[1] if result else "Fora do menu"}


@router.get("/tickets/{protocol}/person")
def person(protocol: UUID, response: Response, actor=Depends(operator), db: Session = Depends(get_db)):
    from app.services.person_history import timeline
    response.headers["Cache-Control"] = "private, no-store"
    return timeline(db, actor, protocol)
