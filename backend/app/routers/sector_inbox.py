"""Pilot for human support queues. No delivery or background jobs."""
from datetime import datetime
import os
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, exists, select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Conversation, Tenant, TenantUser
from app.models.inbox_sector import Membership, Movement, Sector, Ticket, now
from app.routers.account import get_current_user
from app.security.workspace_rbac import WorkspacePermission, require_permission, require_same_tenant
from app.services import dispatch_authority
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


def check_sender(db, actor, conversation):
    if not enabled():
        return
    sector = db.scalar(select(Ticket.sector_id).where(
        active(actor.tenant_id, conversation.id), Ticket.sector_id.in_(member_sectors(actor))))
    if (not sector or actor.status != "active" or actor.role not in AGENTS
            or conversation.mode != "human" or conversation.assigned_user_id != actor.id):
        raise HTTPException(403, "Assuma o atendimento na sua fila")


class SectorIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=80)
    agents: list[UUID] = Field(min_length=1, max_length=100)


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


@router.post("/sectors", status_code=201)
def create_sector(body: SectorIn, actor: TenantUser = Depends(operator), db: Session = Depends(get_db)):
    require_permission(actor, WorkspacePermission.MANAGE_USERS)
    agents = set(body.agents)
    eligible = db.scalars(select(TenantUser.id).where(
        TenantUser.tenant_id == actor.tenant_id, TenantUser.id.in_(agents),
        TenantUser.status == "active", TenantUser.role.in_(AGENTS),
    ).with_for_update(read=True)).all()
    if set(eligible) != agents:
        raise HTTPException(422, "Equipe inválida")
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


@router.get("/sectors")
def board(actor: TenantUser = Depends(operator), db: Session = Depends(get_db)):
    tenant = actor.tenant_id
    sectors = db.scalars(select(Sector).where(Sector.tenant_id == tenant).order_by(Sector.name))
    rows = db.execute(select(Ticket, Conversation).join(Conversation, Conversation.id == Ticket.conversation_id)
                      .where(Conversation.tenant_id == tenant, Ticket.tenant_id == tenant,
                             Ticket.closed_at.is_(None), Ticket.sector_id.in_(member_sectors(actor)))
                      .order_by(Ticket.queued_at, Ticket.protocol))
    waiting = []
    if actor.role in MANAGERS:
        waiting = db.scalars(select(Conversation).where(
            Conversation.tenant_id == tenant, Conversation.assigned_user_id.is_(None),
            ~exists().where(active(tenant, Conversation.id)),
        ).order_by(Conversation.updated_at, Conversation.id).limit(100)).all()
    return {
        "agent": actor.id, "manage": actor.role in MANAGERS,
        "sectors": [{"id": s.id, "name": s.name} for s in sectors],
        "triage": [{"id": c.id, "name": c.name or c.phone_number} for c in waiting],
        "tickets": [{"id": c.id, "name": c.name or c.phone_number, "sector": t.sector_id,
                     "protocol": t.protocol, "revision": t.revision, "owner": c.assigned_user_id,
                     "queued_at": t.queued_at} for t, c in rows],
    }


@router.get("/tickets/{protocol}/history")
def history(protocol: UUID, actor: TenantUser = Depends(operator), db: Session = Depends(get_db)):
    events = db.scalars(select(Movement).join(Ticket, Movement.protocol == Ticket.protocol).where(
        Ticket.protocol == protocol, Ticket.tenant_id == actor.tenant_id, Movement.tenant_id == actor.tenant_id,
        Ticket.sector_id.in_(member_sectors(actor)),
    ).order_by(Movement.revision)).all()
    if not events:
        raise HTTPException(404, "Atendimento não encontrado")
    return [{"revision": m.revision, "at": m.created_at, "sector": m.sector_id,
             "actor": m.actor_id, "kind": m.kind, "reason": m.reason} for m in events]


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
    result = receipt(movement)
    commit(db)
    return result
