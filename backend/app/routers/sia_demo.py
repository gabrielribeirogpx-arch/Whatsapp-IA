"""Opt-in fixture adapter. No network dispatch, payment or account lookup."""
from datetime import date
from hashlib import sha256
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, UUID4
from sqlalchemy import text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.database import get_db
from app.routers.sector_inbox import operator
from app.services import sia_fixture as sia

router = APIRouter(prefix="/sia-demo", tags=["synthetic"])


def access(contract: UUID, actor=Depends(operator)):
    return sia.profile(actor.tenant_id, contract, actor.id), actor.id


@router.get("/contracts")
def contracts(actor=Depends(operator)):
    from app.services.campaign_demo import enabled
    return [dict(id=p.contract, zone=p.zone, campaign=enabled() and actor.role in ("owner","admin"), columns=list(p.columns.values()), delimiter=p.delimiter)
            for p in sia.profiles() if actor.tenant_id == p.tenant and actor.id in p.operators]


@router.get("/{contract}/report")
def report(response: Response, ctx=Depends(access), db: Session = Depends(get_db)):
    p, _ = ctx
    response.headers["Cache-Control"] = "no-store"
    rows = db.execute(text("""
        SELECT handle, state FROM sia_demo_bills WHERE tenant_id=:tenant AND contract=:contract
        ORDER BY imported_at DESC, handle LIMIT 100
    """), p.scope).mappings()
    counts = db.execute(text("""
        SELECT state, count(*) AS total FROM sia_demo_bills WHERE tenant_id=:tenant AND contract=:contract
        GROUP BY state
    """), p.scope).all()
    events = db.execute(text("""
        SELECT event, sum(total)::bigint AS total, min(keep_until) AS keep_until FROM sia_demo_audit
        WHERE tenant_id=:tenant AND contract=:contract GROUP BY event ORDER BY event
    """), p.scope).mappings()
    return dict(items=[dict(r) for r in rows], totals=dict(counts), events=[dict(r) for r in events])


def lock(db, *parts):
    key = "sia-demo:" + ":".join(map(str, parts))
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"), {"key": key})


def ingest(raw, phase, check, ctx, db):
    p, actor = ctx
    try:
        rows = sia.parse(raw, p)
        identity = (p.tenant, p.contract, actor, p.delimiter, sorted(p.columns.items()))
        digest = sha256(repr(identity).encode() + raw).hexdigest()
        if phase == "import" and check != digest:
            raise HTTPException(409, "Valide novamente o arquivo")
        lock(db, "file", p.tenant, p.contract)
        existing = db.execute(text("""
            SELECT bill, holder, sealed FROM sia_demo_bills
            WHERE tenant_id=:tenant AND contract=:contract AND bill=ANY(:ids)
        """), dict(**p.scope, ids=list(rows))).all()
        for current in existing:
            values = rows.pop(current.bill)
            if values != dict(holder=current.holder, **sia.detail(p, current)):
                raise HTTPException(409, "Identificador em conflito. Nenhuma linha importada.")
        if phase == "import" and rows:
            db.execute(text("""
                INSERT INTO sia_demo_bills(tenant_id,contract,bill,holder,handle,sealed)
                VALUES (:tenant,:contract,:bill,:holder,:handle,:sealed)
            """), [dict(**p.scope, bill=bill, holder=row["holder"], handle=uuid4(),
                        sealed=sia.seal(p, bill, row)) for bill, row in rows.items()])
        sia.audit(db, p, phase, actor=actor, total=len(rows))
        if existing and phase == "import":
            sia.audit(db, p, "duplicate", actor=actor, total=len(existing))
        db.commit()
        return dict(check=digest, new=len(rows), duplicates=len(existing))
    except HTTPException:
        db.rollback()
        sia.audit(db, p, "rejected", actor=actor)
        db.commit()
        raise


@router.post("/{contract}/file/{phase}")
async def upload(request: Request, phase: Literal["validate", "import"], check: str = "",
                 ctx=Depends(access), db: Session = Depends(get_db)):
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "text/csv":
        raise HTTPException(415, "Use CSV de demonstração")
    raw = bytearray()
    async for block in request.stream():
        if len(raw) + len(block) > sia.MAX_BYTES:
            raise HTTPException(413, "Arquivo acima de 128 KiB")
        raw.extend(block)
    return await run_in_threadpool(ingest, bytes(raw), phase, check, ctx, db)


def locked_bill(db, p, holder, bill):
    lock(db, "holder", p.tenant, holder)
    row = db.execute(text("""
        SELECT bill, holder, handle, sealed, state FROM sia_demo_bills
        WHERE tenant_id=:tenant AND contract=:contract AND bill=:bill AND holder=:holder FOR UPDATE
    """), dict(**p.scope, bill=bill, holder=holder)).one_or_none()
    if row is None:
        raise HTTPException(404, "Registro indisponível")
    return row


def permission(db, p, holder):
    return db.execute(text("""
        SELECT granted, revision, changed_at FROM sia_demo_permissions
        WHERE tenant_id=:tenant AND contract=:contract AND holder=:holder
    """), dict(**p.scope, holder=holder)).one_or_none()


@router.post("/evidence/{action}")
def evidence(request: Request, response: Response,
             action: Literal["grant", "withdraw", "view", "settled", "cancelled"],
             db: Session = Depends(get_db)):
    if not sia.profiles():
        raise HTTPException(404)
    response.headers["Cache-Control"] = "no-store"
    p, bill, holder, issued = sia.proof(request.headers.get("Authorization"), action)
    if p.tenant != getattr(request.state, "tenant_id", None):
        raise HTTPException(404, "Contrato indisponível")
    row = locked_bill(db, p, holder, bill)
    params = dict(**p.scope, bill=bill, holder=holder)
    result = {"state": action}
    if action in ("settled", "cancelled"):
        if row.state == action:
            return result
        if row.state != "open":
            raise HTTPException(409, "Estado final divergente")
        db.execute(text("""
            UPDATE sia_demo_bills SET state=:state
            WHERE tenant_id=:tenant AND contract=:contract AND bill=:bill
        """), dict(**params, state=action))
    else:
        prior = permission(db, p, holder)
        if action == "view":
            if not prior or not prior.granted or issued < prior.changed_at:
                sia.audit(db, p, "denied", handle=row.handle)
                db.commit()
                raise HTTPException(403, "Consulta indisponível")
            result = sia.detail(p, row)
        else:
            if action == "grant" and prior and issued <= prior.changed_at:
                raise HTTPException(409, "Confirmação superada")
            db.execute(text("""
                INSERT INTO sia_demo_permissions(tenant_id,contract,holder,granted,revision)
                VALUES (:tenant,:contract,:holder,:granted,:revision)
                ON CONFLICT(tenant_id,contract,holder) DO UPDATE
                SET changed_at=clock_timestamp(), granted=excluded.granted, revision=excluded.revision
            """), dict(**params, granted=action == "grant", revision=uuid4()))
    sia.audit(db, p, action, handle=row.handle)
    db.commit()
    return result


class Intent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    handle: UUID4
    operation: UUID4


@router.post("/{contract}/notice/{step}")
def notice(step: Literal["reserve", "simulate"], body: Intent, ctx=Depends(access),
           db: Session = Depends(get_db)):
    p, actor = ctx
    target = db.execute(text("""
        SELECT holder,bill FROM sia_demo_bills WHERE tenant_id=:tenant AND contract=:contract AND handle=:handle
    """), dict(**p.scope, handle=body.handle)).one_or_none()
    if target is None:
        raise HTTPException(404, "Registro indisponível")
    lock(db, "intent", p.tenant, p.contract, body.operation)
    row = locked_bill(db, p, target.holder, target.bill)
    params = dict(**p.scope, op=body.operation, bill=row.bill, actor=actor, holder=row.holder)
    previous = db.execute(text("""
        SELECT state,bill,actor,consent FROM sia_demo_notices
        WHERE tenant_id=:tenant AND contract=:contract AND operation=:op
    """), params).one_or_none()
    if previous:
        if previous.actor != actor or previous.bill != row.bill:
            raise HTTPException(409, "Intenção divergente")
        if step == "reserve" or previous.state != "reserved":
            return {"state": previous.state}
    elif step != "reserve":
        raise HTTPException(409, "Reserve a intenção")
    consent = permission(db, p, row.holder)
    last = db.scalar(text("""
        SELECT max(simulated_at) FROM sia_demo_notices WHERE tenant_id=:tenant AND holder=:holder
    """), params)
    due = date.fromisoformat(sia.detail(p, row)["due"])
    now = db.scalar(text("SELECT clock_timestamp()"))
    eligible = (row.state == "open" and consent and consent.granted
                and (not previous or previous.consent == consent.revision)
                and sia.allowed(p, now, due, last))
    state = ("simulated" if previous else "reserved") if eligible else "blocked"
    if previous:
        db.execute(text("""
            UPDATE sia_demo_notices SET state=:state, simulated_at=:stamp
            WHERE tenant_id=:tenant AND contract=:contract AND operation=:op
        """), dict(**params, state=state, stamp=now if eligible else None))
    else:
        db.execute(text("""
            INSERT INTO sia_demo_notices(tenant_id,contract,bill,holder,operation,actor,consent,state)
            VALUES (:tenant,:contract,:bill,:holder,:op,:actor,:consent,:state)
        """), dict(**params, consent=consent.revision if consent else None, state=state))
    sia.audit(db, p, state, actor=actor, handle=row.handle, operation=body.operation)
    db.commit()
    return {"state": state}
