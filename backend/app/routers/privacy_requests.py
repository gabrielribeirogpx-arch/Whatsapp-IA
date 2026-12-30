"""Narrow, metadata-only, tenant-scoped export of one active Inbox conversation."""
import hashlib
import io
import json
import os
from typing import Literal

from zipfile import ZipFile, ZIP_DEFLATED

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, UUID4
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.database import get_db
from app.routers.sector_inbox import operator
from app.services import inbox_lines

router = APIRouter(prefix="/inbox/privacy", tags=["inbox"])
MAX_EVENTS = 5000


def policy(actor=Depends(operator)):
    try:
        config = json.loads(os.getenv("WAZZA_PRIVACY_RETENTION_YEARS", "{}"))
        years = config[str(actor.tenant_id)]
        if (actor.role == "owner" and type(years) is int and 1 <= years <= 20
                and inbox_lines.selected(actor.tenant_id) and inbox_lines.ready()):
            return actor, years
    except (KeyError, ValueError, TypeError):
        pass
    raise HTTPException(403, "Gestão de solicitações indisponível")


class RequestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["export", "erasure"]
    protocol: UUID4


def scope(db, args):
    row = db.execute(text("""
        SELECT t.revision,c.id AS conversation,c.inbox_provider AS provider,
               c.inbox_account AS account,c.inbox_line AS line
        FROM inbox_tickets t JOIN conversations c ON c.id=t.conversation_id AND c.tenant_id=t.tenant_id
        JOIN inbox_memberships m ON m.tenant_id=t.tenant_id AND m.sector_id=t.sector_id AND m.user_id=:actor
        JOIN tenant_whatsapp_providers p ON p.id=c.inbox_provider AND p.tenant_id=t.tenant_id
            AND p.waba_id=c.inbox_account AND p.phone_number_id=c.inbox_line AND p.is_active
            AND p.provider_type='meta_cloud'
        WHERE t.tenant_id=:tenant AND t.protocol=:protocol AND t.closed_at IS NULL
        FOR SHARE OF t,c,m,p
    """), args).one_or_none()
    if not row:
        raise HTTPException(404, "Escopo indisponível")
    return row


def record(db, args, event):
    db.execute(text("""INSERT INTO inbox_privacy_log(tenant_id,operation,actor,action)
        VALUES (:tenant,:op,:actor,:event)"""), dict(**args, event=event))


def read_job(db, args):
    job = db.execute(text("""
        SELECT protocol,revision,kind,state,created_at,expires_at,keep_until,digest,event_count,
               expires_at <= clock_timestamp() AS expired
        FROM inbox_privacy_jobs WHERE tenant_id=:tenant AND operation=:op AND owner_id=:actor FOR UPDATE
    """), args).one_or_none()
    if not job:
        raise HTTPException(404, "Solicitação indisponível")
    return job


def public(job):
    return dict(operation_state="expired" if job.expired and job.state == "requested" else job.state,
                expires=job.expires_at, retention_review=job.keep_until, digest=job.digest,
                events=job.event_count, kind=job.kind, protocol=job.protocol,
                holds=["active_case", "contract_review", "manual_decision"] if job.state == "held" else [])


@router.put("/{operation}")
def create(operation: UUID4, body: RequestIn, ctx=Depends(policy), db: Session = Depends(get_db)):
    actor, years = ctx
    args = dict(tenant=actor.tenant_id, actor=actor.id, op=operation, protocol=body.protocol)
    current = scope(db, args)
    state = "requested" if body.kind == "export" else "held"
    inserted = db.scalar(text("""
        INSERT INTO inbox_privacy_jobs(tenant_id,operation,owner_id,protocol,revision,kind,state,
                                       created_at,expires_at,keep_until)
        VALUES(:tenant,:op,:actor,:protocol,:revision,:kind,:state,statement_timestamp(),
               CASE WHEN :kind='export' THEN statement_timestamp()+interval '15 minutes' END,
               statement_timestamp()+make_interval(years=>:years))
        ON CONFLICT DO NOTHING RETURNING operation
    """), dict(**args, kind=body.kind, years=years, state=state, revision=current.revision))
    if inserted:
        record(db, args, state)
    job = read_job(db, args)
    if job.protocol != body.protocol or job.kind != body.kind:
        raise HTTPException(409, "Referência divergente")
    db.commit()
    return public(job)


def get_scope(db, actor, operation):
    args = dict(tenant=actor.tenant_id, actor=actor.id, op=operation)
    job = read_job(db, args)
    args.update(protocol=job.protocol)
    current = scope(db, args)
    return args, current, job


@router.get("/{operation}")
def status(operation: UUID4, response: Response, ctx=Depends(policy), db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    return public(get_scope(db, ctx[0], operation)[2])


@router.post("/{operation}/cancel")
def cancel(operation: UUID4, ctx=Depends(policy), db: Session = Depends(get_db)):
    args, _, job = get_scope(db, ctx[0], operation)
    if job.state not in ("held", "requested") or job.expired:
        raise HTTPException(409, "Solicitação encerrada")
    db.execute(text("""UPDATE inbox_privacy_jobs SET state='cancelled'
        WHERE tenant_id=:tenant AND operation=:op"""), args)
    record(db, args, "cancelled")
    db.commit()
    return {"operation_state": "cancelled"}


def package(args, current, rows, cutoff):
    # Deliberately project metadata, never arbitrary message strings, URLs or provider data.
    manifest = dict(version=1, scope="conversation_metadata", tenant=args["tenant"], protocol=args["protocol"],
                    conversation=current.conversation, provider=current.provider, line=current.line,
                    account=current.account, through=cutoff, events=len(rows),
                    attachments={"state": "not_indexed", "files_included": False})
    stream = io.BytesIO()
    events = [dict(id=r.id, at=r.created_at, sender=r.sender_type, line=current.line,
                   outbound=r.from_me, interactive=r.interactive) for r in rows]
    with ZipFile(stream, "w", compression=ZIP_DEFLATED) as z:
        for path, obj in (("manifest.json", manifest), ("history.json", events)):
            z.writestr(path, json.dumps(obj, default=str, sort_keys=True))
    return stream.getvalue()


@router.post("/{operation}/package")
def download(operation: UUID4, ctx=Depends(policy), db: Session = Depends(get_db)):
    args, current, job = get_scope(db, ctx[0], operation)
    if job.expired:
        raise HTTPException(410, "Prazo encerrado")
    if job.kind != "export" or job.state != "requested" or job.revision != current.revision:
        raise HTTPException(409, "Solicitação indisponível ou atendimento alterado")
    rows = db.execute(text("""
        SELECT id,created_at AT TIME ZONE 'UTC' AS created_at,sender_type,from_me,
               interactive_title IS NOT NULL AS interactive
        FROM messages WHERE tenant_id=:tenant AND conversation_id=:conversation
          AND created_at <= (:cutoff AT TIME ZONE 'UTC') ORDER BY created_at,id LIMIT :max
    """), dict(**args, conversation=current.conversation, cutoff=job.created_at, max=MAX_EVENTS+1)).all()
    if len(rows)>MAX_EVENTS:
        raise HTTPException(409, "Escopo superior a 5000 eventos. Encaminhe para revisão.")
    raw = package(args, current, rows, job.created_at)
    digest = hashlib.sha256(raw).hexdigest()
    if not db.scalar(text("""
        UPDATE inbox_privacy_jobs SET state='prepared',digest=:digest,event_count=:n
        WHERE tenant_id=:tenant AND operation=:op AND expires_at>clock_timestamp() RETURNING operation
    """), dict(**args, digest=digest, n=len(rows))):
        raise HTTPException(410, "Prazo encerrado")
    record(db, args, "prepared")
    db.commit()
    return Response(raw, media_type="application/zip", headers={"Cache-Control": "private, no-store",
                    "Content-Disposition": 'attachment; filename="historico.zip"', "X-Content-SHA256": digest})
