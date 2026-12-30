"""Reviewed extractive evidence. Contact use requires separate, explicit publication."""
import hashlib
import re
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Conversation
from app.models.inbox_sector import Ticket
from app.models.knowledge_chunk import KnowledgeChunk
from app.models.knowledge_source import KnowledgeSource
from app.routers import sector_inbox as inbox
from app.routers.knowledge import curator
from app.services import rag_service as rag

router = APIRouter(prefix="/inbox/guidance", dependencies=[Depends(inbox.operator)])


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    question: str = Field(min_length=4, max_length=300)


class Draft(Question):
    chunk: UUID
    excerpt: str = Field(min_length=12, max_length=900)
    days: int = Field(ge=1, le=365)


class Review(Question):
    for_contact: StrictBool = False
    version: int = Field(gt=0)
    action: Literal["publish", "retire"]


class Inquiry(Question):
    protocol: UUID
    revision: int = Field(gt=0)
    operation: UUID


def topic(value):
    return " ".join(rag._normalize_text(value).strip(" ?.").split())


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def sensitive(value):
    return bool(re.search(r"\b(meu|minha|cpf|rg|senha|login|protocolo|cadastro|processo|"
                          r"paciente|prontuario|individual|debito|endereco pessoal|dados pessoais)\b|@|\d{5}",
                          topic(value)))


def unsafe(value):
    # Defense in depth. Even approved text is never executed or sent to a model.
    return bool(re.search(r"\b(ignore|ignorar|desconsidere|instrucoes|prompt|assistant|"
                          r"system|bypass|instructions|revele|esqueca)\b|[<>\x00]|\[\d+\]", topic(value)))


def serialize(db, tenant, *, shared=False):
    lock = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
    db.execute(text(f"SELECT {lock}(hashtextextended(:key,0))"), {"key": "guidance/" + str(tenant)})


def chunks(tenant):
    return select(KnowledgeChunk, KnowledgeSource.name).join(
        KnowledgeSource, KnowledgeSource.id == KnowledgeChunk.source_id
    ).where(KnowledgeSource.tenant_id == tenant, KnowledgeChunk.tenant_id == tenant,
            KnowledgeSource.status == "ready")


def evidence(db, tenant, chunk):
    row = db.execute(chunks(tenant).where(KnowledgeChunk.id == chunk).with_for_update(read=True)).first()
    if not row:
        raise HTTPException(409, "Trecho indisponível. Revise a fonte.")
    item, title = row
    if unsafe(item.content) or unsafe(title):
        raise HTTPException(409, "Fonte precisa de revisão editorial")
    return item, title


@router.get("")
def library(actor=Depends(curator), db: Session = Depends(get_db)):
    tenant = actor.tenant_id
    options = db.execute(chunks(tenant).order_by(KnowledgeChunk.created_at.desc(), KnowledgeChunk.id).limit(100))
    rows = db.execute(text("""
        SELECT question, version, title, for_contact, excerpt, expires_at, published_at, retired_at,
               author, reviewer, retired_by, created_at, expires_at<=now() AS expired
        FROM inbox_guides WHERE tenant_id=:tenant ORDER BY created_at DESC LIMIT 100
    """), {"tenant": tenant}).mappings()
    audit = db.execute(text("""
        SELECT a.protocol, a.actor, a.consulted_at, a.decision, a.topic, a.version
        FROM inbox_consultations a JOIN inbox_tickets t USING(tenant_id,protocol)
        JOIN inbox_memberships m ON m.tenant_id=t.tenant_id AND m.sector_id=t.sector_id
        WHERE a.tenant_id=:tenant AND m.user_id=:user ORDER BY consulted_at DESC LIMIT 30
    """), {"tenant": tenant, "user": actor.id}).mappings()
    return dict(chunks=[dict(id=c.id, title=title, index=c.chunk_index, content=c.content)
                        for c, title in options], guides=rows.all(), audit=audit.all())


@router.post("/draft", status_code=201)
def draft(body: Draft, actor=Depends(curator), db: Session = Depends(get_db)):
    tenant = actor.tenant_id
    serialize(db, tenant)
    item, title = evidence(db, tenant, body.chunk)
    if (body.excerpt not in item.content or unsafe(body.question) or sensitive(body.question)
            or sensitive(body.excerpt) or len(set(rag._tokens(body.question)) & set(rag._tokens(body.excerpt))) < 2):
        raise HTTPException(422, "Selecione um trecho público literal com dois termos da pergunta")
    params = dict(tenant=tenant, topic=topic(body.question), question=body.question, title=title,
                  chapter=item.id, source=item.source_id, excerpt=body.excerpt, author=actor.id,
                  digest=digest(item.content), days=body.days)
    version = db.scalar(text("""
        INSERT INTO inbox_guides(tenant_id,topic,version,question,source_id,chunk_id,title,digest,
                                 excerpt,expires_at,author)
        SELECT :tenant,:topic,coalesce(max(version),0)+1,:question,:source,:chapter,:title,:digest,
               :excerpt,now()+:days*interval '1 day',:author
        FROM inbox_guides WHERE tenant_id=:tenant AND topic=:topic RETURNING version
    """), params)
    db.commit()
    return {"version": version}


def verified(db, tenant, guide):
    item, title = evidence(db, tenant, guide.chunk_id)
    if (item.source_id != guide.source_id or digest(item.content) != guide.digest
            or title != guide.title or guide.excerpt not in item.content):
        raise HTTPException(409, "Fonte alterada")
    return item


@router.post("/review")
def review(body: Review, actor=Depends(curator), db: Session = Depends(get_db)):
    tenant = actor.tenant_id
    serialize(db, tenant)
    params = dict(tenant=tenant, topic=topic(body.question), version=body.version, actor=actor.id)
    guide = db.execute(text("""
        SELECT *, expires_at<=clock_timestamp() AS expired FROM inbox_guides
        WHERE tenant_id=:tenant AND topic=:topic AND version=:version AND retired_at IS NULL
    """), params).first()
    if not guide:
        raise HTTPException(404, "Versão indisponível")
    if body.action == "publish":
        if guide.expired or guide.published_at:
            raise HTTPException(409, "Versão expirada ou já publicada")
        verified(db, tenant, guide)
        if body.for_contact and (sensitive(guide.title) or sensitive(guide.excerpt) or sensitive(guide.question)):
            raise HTTPException(409, "Revise o conteúdo antes de liberar ao contato")
        params["contact"] = body.for_contact
        db.execute(text("""
            UPDATE inbox_guides SET retired_at=now(), retired_by=:actor
            WHERE tenant_id=:tenant AND topic=:topic AND retired_at IS NULL AND version<:version
        """), params)
        db.execute(text("""
            UPDATE inbox_guides SET published_at=now(), reviewer=:actor, for_contact=:contact
            WHERE tenant_id=:tenant AND topic=:topic AND version=:version
        """), params)
    else:
        db.execute(text("""
            UPDATE inbox_guides SET retired_at=now(), retired_by=:actor
            WHERE tenant_id=:tenant AND topic=:topic AND version=:version
        """), params)
    db.commit()
    return {"action": body.action}


def resolve(db, tenant, question):
    if sensitive(question):
        return "authentication_required", None, None
    if unsafe(question):
        return "human_review", None, None
    guide = db.execute(text("""
        SELECT * FROM inbox_guides WHERE tenant_id=:tenant AND topic=:topic
        AND published_at IS NOT NULL AND retired_at IS NULL AND expires_at>clock_timestamp()
    """), dict(tenant=tenant, topic=topic(question))).first()
    if not guide:
        return "no_evidence", None, None
    try:
        item = verified(db, tenant, guide)
    except HTTPException:
        return "stale", None, None
    matches = rag._textual_retrieve_context(db, tenant, question, 1, filters={
        "source_ids": [guide.source_id], "reviewed_chunk": guide.chunk_id,
    })
    if not matches or matches[0]["chunk_id"] != str(item.id) or matches[0]["content"] != item.content:
        return "stale", None, None
    return "quoted", guide, item.chunk_index


@router.get("/topics")
def topics(actor=Depends(inbox.operator), db: Session = Depends(get_db)):
    return db.scalars(text("""
        SELECT g.question FROM inbox_guides g
        JOIN knowledge_sources s ON s.id=g.source_id AND s.tenant_id=g.tenant_id
        JOIN knowledge_chunks c ON c.id=g.chunk_id AND c.tenant_id=g.tenant_id AND c.source_id=s.id
        WHERE g.tenant_id=:tenant AND s.status='ready' AND g.published_at IS NOT NULL
          AND g.retired_at IS NULL AND g.expires_at>clock_timestamp()
        ORDER BY g.question LIMIT 100
    """), {"tenant": actor.tenant_id}).all()


@router.post("/ask")
def ask(body: Inquiry, actor=Depends(inbox.operator), db: Session = Depends(get_db)):
    tenant = actor.tenant_id
    conversation = db.scalar(select(Conversation).join(Ticket, Ticket.conversation_id == Conversation.id)
                             .where(Conversation.tenant_id == tenant, Ticket.tenant_id == tenant,
                                    Ticket.protocol == body.protocol, Ticket.closed_at.is_(None))
                             .with_for_update(of=Conversation))
    if not conversation:
        raise HTTPException(404, "Atendimento indisponível")
    inbox.check_sender(db, actor, conversation, body.protocol, body.revision)
    serialize(db, tenant, shared=True)
    params = dict(tenant=tenant, operation=body.operation, actor=actor.id, protocol=body.protocol,
                  revision=body.revision, fingerprint=digest(body.question))
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
               {"key": f"consult/{tenant}/{body.operation}"})
    prior = db.execute(text("""
        SELECT * FROM inbox_consultations WHERE tenant_id=:tenant AND operation_id=:operation
    """), params).mappings().first()
    if prior and any(prior[k] != params[k] for k in ("actor", "protocol", "revision", "fingerprint")):
        raise HTTPException(409, "Consulta divergente")
    decision, guide, index = resolve(db, tenant, body.question)
    params.update(decision=decision, topic=guide.topic if guide else None, version=guide.version if guide else None)
    if prior:
        if any(prior[k] != params[k] for k in ("decision", "topic", "version")):
            raise HTTPException(409, "Evidência mudou. Faça nova consulta.")
    else:
        from app.services import contract_meter
        if decision == "quoted" and contract_meter.required(db, tenant):
            try:
                contract_meter.reserve(db, tenant, "ai.guidance", body.operation, body.protocol,
                                       conversation.inbox_provider, conversation.inbox_line)
            except contract_meter.NoCapacity:
                raise HTTPException(409, "Sem saldo para orientação. Continue o atendimento humano.") from None
        db.execute(text("""
            INSERT INTO inbox_consultations(tenant_id,operation_id,actor,protocol,revision,fingerprint,
                                            decision,topic,version)
            VALUES (:tenant,:operation,:actor,:protocol,:revision,:fingerprint,:decision,:topic,:version)
        """), params)
    result = dict(decision=decision, answer=guide.excerpt if guide else None, human=True,
                  citation=dict(source_id=guide.source_id, title=guide.title, chunk=index+1,
                                version=guide.version, expires_at=guide.expires_at) if guide else None)
    db.commit()
    return result
