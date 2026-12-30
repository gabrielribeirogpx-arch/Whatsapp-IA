"""Tenant-wide portability for explicitly granted synthetic owners only."""
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, UUID4
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.database import get_db
from app.routers.sector_inbox import operator
from app.services import queue, tenant_export as archive

router = APIRouter(prefix="/inbox/portability", tags=["inbox"])


def context(operation: UUID4, actor=Depends(operator)):
    if not archive.enabled(actor.tenant_id):
        raise HTTPException(404, "Recurso indisponível")
    return dict(tenant=actor.tenant_id, actor=actor.id, op=operation)


def read(db, args, create=False, *, observe=False):
    if create:
        revision = archive.grant(db,args)
        if not revision:
            raise HTTPException(403, "Permissão de exportação ausente")
        inserted = db.scalar(text("""INSERT INTO inbox_export_jobs(tenant_id,operation,actor,revision,state,multipart)
            VALUES (:tenant,:op,:actor,:revision,'pending',true) ON CONFLICT DO NOTHING RETURNING operation"""),
            dict(**args, revision=revision))
        if inserted:
            archive.log(db,args,"requested")
    row = db.execute(text("""SELECT *,expires_at<=clock_timestamp() AS expired
        FROM inbox_export_jobs WHERE tenant_id=:tenant AND operation=:op AND actor=:actor""" + ("" if observe else " FOR UPDATE")),
        args).one_or_none()
    if not row:
        raise HTTPException(404, "Solicitação indisponível")
    if archive.grant(db,args)!=row.revision:
        archive.log(db,args,"access_denied")
        db.commit()
        raise HTTPException(403, "Autorização alterada")
    if row.expired:
        if row.state in ("pending","ready","partial"):
            db.execute(text("""UPDATE inbox_export_jobs SET state='expired',sealed=NULL
                WHERE tenant_id=:tenant AND operation=:op"""),args)
            archive.log(db,args,"expired")
            db.commit()
        raise HTTPException(410, "Prazo expirado")
    return row


def summary(row):
    return dict(state=row.state, issues=row.issues, expires=row.expires_at, digest=row.digest, multipart=row.multipart, confirmed_at=row.confirmed_at)


@router.put("/{operation}", status_code=202)
def request_or_resume(args=Depends(context), db: Session = Depends(get_db)):
    row = read(db,args,create=True)
    attempt = db.scalar(text("""UPDATE inbox_export_jobs SET last_queue=clock_timestamp()
        WHERE tenant_id=:tenant AND operation=:op AND state='pending'
        AND (last_queue IS NULL OR last_queue<clock_timestamp()-interval '10 seconds')
        RETURNING operation"""),args)
    if attempt:
        archive.log(db,args,"queue_requested")
    db.commit()
    if attempt:
        try:
            queue.get_queue(timeout=2).enqueue("app.services.tenant_export.generate", str(args["tenant"]),
                str(args["op"]), job_id=str(uuid4()), job_timeout=480, result_ttl=0)
        except Exception:
            raise HTTPException(503, "Pedido persistido. Retome com o mesmo identificador após 10 segundos.") from None
    return summary(row)


@router.get("/{operation}")
def status(response: Response, args=Depends(context), db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "private, no-store"
    return summary(read(db,args,observe=True))


@router.post("/{operation}/download")
def download(args=Depends(context), db: Session = Depends(get_db)):
    row = read(db,args)
    if row.multipart:
        raise HTTPException(409, "Use o manifesto e as partes desta operação")
    if row.state not in ("ready","partial"):
        raise HTTPException(409, "Arquivo indisponível")
    raw = archive.cipher().decrypt(bytes(row.sealed))
    if archive.digest(raw) != row.digest:
        raise HTTPException(409, "Arquivo sem integridade")
    saved = db.scalar(text("""UPDATE inbox_export_jobs SET sealed=NULL,state='released'
        WHERE tenant_id=:tenant AND operation=:op AND expires_at>clock_timestamp() RETURNING operation"""),args)
    if not saved:
        raise HTTPException(410, "Prazo expirado")
    archive.log(db,args,"released")
    db.commit()
    return Response(raw, media_type="application/zip", headers={"Cache-Control":"private, no-store",
        "Content-Disposition":'attachment; filename="portabilidade.zip"', "X-Content-SHA256":row.digest,
        "X-Export-State":row.state})


@router.post("/{operation}/simulate-erasure")
def simulate(args=Depends(context), db: Session = Depends(get_db)):
    # Independent review cannot erase, remove a hold, or shorten the retention clock.
    if not archive.grant(db,args):
        raise HTTPException(403)
    job = db.execute(text("""SELECT h.simulated_at,h.reviewed_by,
        h.legal_hold OR h.transferred_at>clock_timestamp() OR j.keep_until>clock_timestamp()
          OR t.closed_at IS NULL AS blocked
        FROM inbox_privacy_jobs j JOIN inbox_erasure_hold h USING(tenant_id,operation)
        JOIN inbox_tickets t ON t.tenant_id=j.tenant_id AND t.protocol=j.protocol
        WHERE j.tenant_id=:tenant AND j.operation=:op AND j.kind='erasure' AND j.state='held'
          AND j.owner_id<>:actor FOR UPDATE OF j,h,t"""),args).one_or_none()
    if not job or job.blocked or (job.reviewed_by and job.reviewed_by!=args["actor"]):
        raise HTTPException(409, "Revisão independente, transferência e retenção obrigatórias")
    if not job.simulated_at:
        db.execute(text("""UPDATE inbox_erasure_hold SET reviewed_by=:actor,simulated_at=clock_timestamp()
            WHERE tenant_id=:tenant AND operation=:op"""),args)
        db.execute(text("""INSERT INTO inbox_privacy_log(tenant_id,operation,actor,action)
            VALUES(:tenant,:op,:actor,'simulation_only')"""),args)
        db.commit()
    return {"simulated":True,"deleted":0}


def require_parts(row):
    if not row.multipart or row.state not in ("ready", "partial"):
        raise HTTPException(409, "Partes indisponíveis")


@router.get("/{operation}/manifest")
def manifest(args=Depends(context), db: Session = Depends(get_db)):
    row = read(db, args)
    require_parts(row)
    raw = archive.cipher().decrypt(bytes(row.sealed))
    if archive.digest(raw) != row.digest:
        raise HTTPException(409, "Manifesto inválido")
    archive.log(db, args, "manifest_requested")
    db.commit()
    return Response(raw, media_type="application/json", headers={
        "Cache-Control":"private, no-store", "X-Content-SHA256":row.digest})


@router.get("/{operation}/parts/{number}")
def part(number: int, args=Depends(context), db: Session = Depends(get_db)):
    row = read(db, args)
    require_parts(row)
    if not 1 <= number <= 4096:
        raise HTTPException(404)
    item = db.execute(text("""
        UPDATE inbox_export_parts SET requested_at=clock_timestamp()
        WHERE tenant_id=:tenant AND operation=:op AND ordinal=:number AND sealed IS NOT NULL
        RETURNING sealed,bytes,digest,challenge
    """), dict(**args, number=number)).one_or_none()
    if not item:
        raise HTTPException(404, "Parte indisponível")
    raw = archive.cipher().decrypt(bytes(item.sealed))
    if len(raw) != item.bytes or archive.digest(raw) != item.digest:
        raise HTTPException(409, "Parte inválida")
    archive.log(db, args, "part_requested")
    db.commit()
    return Response(raw, media_type="application/octet-stream", headers={
        "Cache-Control":"private, no-store", "X-Content-SHA256":item.digest,
        "X-Export-Challenge":str(item.challenge)})


class PartReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    number: int = Field(ge=1, le=4096)
    proof: str = Field(pattern="^[a-f0-9]{64}$")


class Reconciliation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    manifest: str = Field(pattern="^[a-f0-9]{64}$")
    parts: list[PartReceipt] = Field(max_length=4096)


@router.post("/{operation}/reconcile")
def reconcile(body: Reconciliation, args=Depends(context), db: Session = Depends(get_db)):
    row = read(db, args)
    signature = archive.digest(archive.encode(body.model_dump()))
    if row.multipart and row.state == "released" and row.confirmation == signature:
        return dict(state=row.state, confirmed_at=row.confirmed_at)
    if not row.multipart or row.state != "ready" or row.issues or row.digest != body.manifest:
        raise HTTPException(409, "Snapshot indisponível ou incompleto")
    import json
    raw = archive.cipher().decrypt(bytes(row.sealed))
    if archive.digest(raw) != row.digest:
        raise HTTPException(409, "Manifesto inválido")
    index = json.loads(raw)
    stored = db.execute(text("""SELECT ordinal,proof,bytes,digest FROM inbox_export_parts
        WHERE tenant_id=:tenant AND operation=:op AND requested_at IS NOT NULL ORDER BY ordinal
    """), args).all()
    if (not index["complete_in_scope"] or len(stored) != len(index["parts"]) or len(stored) != len(body.parts)
            or any((r.ordinal, r.proof, r.bytes, r.digest) != (ack.number, ack.proof, meta["size"], meta["sha256"])
                   or r.ordinal != meta["number"]
                   for r, ack, meta in zip(stored, body.parts, index["parts"]))):
        raise HTTPException(409, "Confira as partes e tente novamente")
    confirmed = db.scalar(text("""UPDATE inbox_export_jobs SET sealed=NULL,state='released',
        confirmed_at=clock_timestamp(),confirmation=:signature
        WHERE tenant_id=:tenant AND operation=:op AND expires_at>clock_timestamp() RETURNING confirmed_at"""),
        dict(**args, signature=signature))
    if confirmed is None:
        raise HTTPException(410, "Prazo expirado")
    archive.log(db, args, "reconciled")
    db.commit()
    return dict(state="released", confirmed_at=confirmed)
