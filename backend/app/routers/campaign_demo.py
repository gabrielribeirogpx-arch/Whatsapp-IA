"""Synthetic obligations in the existing campaign scheduler. No file paths or public links."""
import json
from collections import Counter
from datetime import datetime, timezone
from typing import Literal
from types import SimpleNamespace
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, UUID4
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import WhatsAppCampaign as Campaign, WhatsAppCampaignRecipient as Recipient
from app.routers.sector_inbox import operator
from app.routers.sia_demo import lock
from app.services import campaign_demo as demo, campaign_schedule, sia_fixture as sia

router = APIRouter(prefix="/sia-demo/{contract}/campaigns",tags=["synthetic"])


def access(contract: UUID, actor=Depends(operator)):
    if not demo.enabled() or actor.role not in ("owner","admin"):
        raise HTTPException(404)
    return sia.profile(actor.tenant_id,contract,actor.id), actor.id


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Import(Strict):
    series: UUID4
    template: UUID
    csv: str = Field(min_length=1,max_length=131072)
    mapping: dict[str,str]
    first: datetime
    occurrences: int = Field(ge=1,le=8)
    days: int = Field(ge=7,le=90)
    opens: int = Field(ge=8,lt=20)
    closes: int = Field(gt=8,le=20)
    check: str | None = None


def add_rows(db, campaign, validated):
    for doc, revision, binding in validated:
        op=uuid4()
        db.add(Recipient(id=op,campaign_id=campaign.id,phone="demo-"+op.hex[:24],
                         status="pending",template_category="UTILITY",variables_json={}))
        db.execute(text("""INSERT INTO sia_campaign_targets(operation,run,document,consent,binding,marker)
            VALUES(:op,:run,:doc,:consent,:binding,:marker)"""),
            dict(op=op,run=campaign.id,doc=doc,consent=revision,
                 binding=binding,marker=uuid4()))


@router.post("/import/{mode}")
def schedule(mode: Literal["preview","confirm"], body: Import, ctx=Depends(access), db: Session=Depends(get_db)):
    p,actor=ctx
    refs=demo.parse(body.csv.encode(),body.mapping)
    demo.ensure(len(refs)*body.occurrences<=1000,"volume")
    lock(db,"series",p.tenant,p.contract,body.series)
    fingerprint=demo.digest([p.tenant,p.contract,actor,body.model_dump(exclude={"check"})])
    args=dict(**p.scope,actor=actor,series=body.series)
    existing=db.execute(text("""SELECT id,actor,fingerprint FROM sia_campaign_runs
        WHERE tenant_id=:tenant AND contract=:contract AND series=:series ORDER BY occurrence"""),args).all()
    if existing:
        demo.ensure(mode=="confirm" and all(r.actor==actor and r.fingerprint==fingerprint for r in existing),"series")
        return dict(runs=[r.id for r in existing])
    dates=demo.dates(p,body.first,body.occurrences,body.days,body.opens,body.closes)
    demo.ensure(dates[0]>datetime.now(timezone.utc),"past")
    t=demo.template(db,p.tenant,actor,body.template)
    health=demo.quality(db,p.tenant,t.provider_id,t.line)
    demo.ensure(not health.last_drop or health.latest>health.last_drop,"quality")
    template_hash=demo.digest(dict(t._mapping))
    valid, errors, phones=[],[],set()
    for n,(bill,holder,doc) in enumerate(refs,2):
        try:
            row=demo.document(db,p,doc,t)
            demo.ensure((row.bill,row.holder)==(bill,holder),"mismatch")
            demo.ensure(row.phone not in phones,"duplicate")
            phones.add(row.phone)
            valid.append((row.document, row.revision, demo.binding(row)))
        except HTTPException as exc:
            errors.append(dict(row=n,reason=exc.detail))
    check=demo.digest([fingerprint,template_hash,dates,p.zone,health.latest,[r[2] for r in valid]])
    if mode=="preview":
        return dict(accepted=len(valid),errors=errors,check=check if not errors else None,
                    dates=dates,category="utility",line=t.line,label=t.name)
    demo.ensure(not errors and body.check==check,"preview_changed")
    result = create_runs(db, p, actor, args, body, dates, fingerprint, t, health, valid)
    db.commit()
    return dict(runs=result)


def create_runs(db, p, actor, args, body, dates, fingerprint, t, health, valid):
    template_hash = demo.digest(dict(t._mapping))
    result=[]
    for n,dt in enumerate(dates,1):
        cid=uuid4()
        campaign=Campaign(id=cid,tenant_id=p.tenant,provider_id=t.provider_id,template_id=t.id,
             name=f"Simulação SIA · {n}",scheduled_at=dt.replace(tzinfo=None),
             status="draft",metadata_json={"_sia_demo":True})
        db.add(campaign)
        db.flush()
        db.execute(text("""INSERT INTO sia_campaign_runs
            (armed,id,tenant_id,contract,actor,series,occurrence,fingerprint,template_hash,line,waba,opens,closes,spacing,zone)
            VALUES(:armed,:id,:tenant,:contract,:actor,:series,:n,:digest,:tpl,:line,:waba,:opens,:closes,:days,:zone)"""),
            dict(**args,armed=health.latest,id=cid,n=n,digest=fingerprint,tpl=template_hash,line=t.line,waba=t.waba,
                 opens=body.opens,closes=body.closes,days=body.days,zone=p.zone))
        add_rows(db,campaign,valid)
        sia.audit(db,p,"campaign_scheduled",actor=actor,operation=cid,total=len(valid))
        campaign_schedule.publish(db,campaign,commit=False)
        result.append(cid)
    return result


class Change(Strict):
    revision: int = Field(ge=1)
    first: datetime | None = None
    csv: str | None = Field(default=None,max_length=131072)
    mapping: dict[str,str] | None = None


@router.post("/{run}/{action}")
def change(run: UUID, action: Literal["cancel","reschedule","recover"], body: Change,
           ctx=Depends(access),db: Session=Depends(get_db)):
    p,actor=ctx
    args=dict(**p.scope,id=run,actor=actor)
    c=db.scalar(select(Campaign).where(Campaign.tenant_id==p.tenant,Campaign.id==run).with_for_update())
    s=db.execute(text("""SELECT * FROM sia_campaign_runs WHERE id=:id AND tenant_id=:tenant
        AND contract=:contract AND actor=:actor FOR UPDATE"""),args).one_or_none()
    if not c or not s:
        raise HTTPException(404)
    demo.ensure(c.status in ("scheduled","running","paused") and s.revision==body.revision,"revision")
    pending=db.scalars(select(Recipient).where(Recipient.campaign_id==run,
        Recipient.status.in_(["pending","queued"])).with_for_update()).all()
    demo.ensure(pending,"terminal")
    if action=="cancel":
        c.status="cancelled"
        for r in pending:
            r.status="cancelled"
    else:
        health=demo.quality(db,p.tenant,c.provider_id,s.line)
        if health.last_drop>s.armed:
            demo.ensure(action=="recover" and health.latest>health.last_drop,"quality")
            db.execute(text("UPDATE sia_campaign_runs SET armed=:armed WHERE id=:id"),
                       dict(armed=health.latest,id=run))
        if action=="reschedule":
            demo.ensure(c.status=="scheduled" and body.first is not None,"already_started")
            dt=demo.dates(p,body.first,1,s.spacing,s.opens,s.closes)[0]
            demo.ensure(dt>datetime.now(timezone.utc),"past")
            c.scheduled_at=dt.replace(tzinfo=None)
            if body.csv is not None:
                demo.ensure(not db.scalar(text("SELECT 1 FROM sia_series_receipts WHERE run=:id"), args),
                            "immutable_list")
                t=demo.template(db,p.tenant,actor,c.template_id)
                demo.ensure(demo.digest(dict(t._mapping))==s.template_hash,"template_changed")
                targets=[]
                for bill,holder,doc in demo.parse(body.csv.encode(),body.mapping or {}):
                    row=demo.document(db,p,doc,t)
                    demo.ensure((row.bill,row.holder)==(bill,holder),"mismatch")
                    targets.append(row)
                demo.ensure(len({r.phone for r in targets})==len(targets),"duplicate")
                for r in pending:
                    r.status="replaced"
                add_rows(db,c,[(r.document,r.revision,demo.binding(r)) for r in targets])
                pending=[]
        for r in pending:
            r.status="pending"
        campaign_schedule.publish(db,c,commit=False)
    db.execute(text("UPDATE sia_campaign_runs SET revision=revision+1 WHERE id=:id"),args)
    sia.audit(db,p,"campaign_"+action,actor=actor,operation=run)
    db.commit()
    return dict(revision=body.revision+1)


@router.get("")
def report(response: Response,ctx=Depends(access),db: Session=Depends(get_db)):
    p,actor=ctx
    response.headers["Cache-Control"]="no-store"
    runs=db.execute(text("""SELECT s.id,s.line,s.occurrence,s.revision,c.scheduled_at,c.status,c.provider_id,s.armed
        FROM sia_campaign_runs s JOIN whatsapp_campaigns c ON c.id=s.id AND c.tenant_id=s.tenant_id
        WHERE s.tenant_id=:tenant AND s.contract=:contract AND s.actor=:actor
        ORDER BY c.created_at DESC,s.occurrence LIMIT 50"""),dict(**p.scope,actor=actor)).all()
    templates=db.execute(text("""SELECT id,name FROM whatsapp_message_templates WHERE tenant_id=:tenant
        AND status='approved' AND body_text=:body AND category='UTILITY'"""),
        dict(tenant=p.tenant,body=demo.BODY)).mappings()
    items=[]
    for s in runs:
        events=db.execute(text("""SELECT a.operation,r.status,r.error_message AS reason,x.accepted_at,
              r.sent_at,r.delivered_at,r.read_at,r.failed_at,e.outcome
            FROM sia_campaign_targets a JOIN whatsapp_campaign_recipients r
                ON a.operation=r.id AND r.campaign_id=a.run
            LEFT JOIN sia_campaign_simulator x ON x.operation=r.id
            LEFT JOIN inbox_annual_events e ON e.operation=r.id AND e.tenant_id=:tenant
            WHERE a.run=:run ORDER BY a.operation"""),dict(run=s.id,tenant=p.tenant)).mappings().all()
        counts=Counter(r.status for r in events)
        quality=demo.quality(db,p.tenant,s.provider_id,s.line)
        items.append(dict(paused=quality.last_drop>s.armed,low=quality.last_drop>0 and quality.latest==quality.last_drop,id=s.id,line=s.line,category="utility",occurrence=s.occurrence,
            revision=s.revision,at=s.scheduled_at.replace(tzinfo=timezone.utc),counts=counts,
            can_change=bool(counts["pending"]+counts["queued"]),events=[dict(e) for e in events]))
    return dict(templates=[dict(t) for t in templates],runs=items)


class BulkPage(Strict):
    pages: int = Field(ge=1, le=20, strict=True)
    mapping: dict[str, str]
    template: UUID
    digest: str = Field(pattern="^[0-9a-f]{64}$")
    csv: str = Field(min_length=1, max_length=131072)


def import_args(ctx, operation):
    profile, actor = ctx
    return dict(**profile.scope, actor=actor, op=operation)


@router.post("/bulk/{operation}/pages/{page}")
def upload(operation: UUID4, page: int, body: BulkPage, ctx=Depends(access), db: Session=Depends(get_db)):
    import json
    from app.services import bulk_campaign as bulk
    args = import_args(ctx, operation)
    demo.ensure(1 <= page <= body.pages, "volume")
    data = body.csv.encode()
    rows = bulk.page_check(data, body.mapping, body.digest)
    db.execute(text("""INSERT INTO sia_campaign_imports
        (tenant_id, contract, operation, actor, pages, mapping, template)
        VALUES(:tenant,:contract,:op,:actor,:pages,CAST(:mapping AS jsonb),:template)
        ON CONFLICT DO NOTHING"""), dict(**args, pages=body.pages, mapping=json.dumps(body.mapping),
                                         template=body.template))
    job = bulk.load(db, args, lock=True)
    demo.ensure((job.pages, job.mapping, job.template) == (body.pages, body.mapping, body.template), "scope")
    prior = db.scalar(text(f"SELECT digest FROM sia_campaign_pages WHERE {bulk.SCOPE} AND page=:page"),
                      dict(**args, page=page))
    if prior:
        demo.ensure(prior == body.digest, "changed")
    else:
        demo.ensure(job.state == "uploading", "closed")
        demo.template(db, args["tenant"], args["actor"], body.template)
        db.execute(text("""INSERT INTO sia_campaign_pages(tenant_id,contract,operation,page,rows,digest,sealed)
            VALUES(:tenant,:contract,:op,:page,:rows,:digest,:sealed)"""),
            dict(**args, page=page, rows=len(rows), digest=body.digest, sealed=sia.cipher().encrypt(data)))
        db.commit()
    return dict(page=page, rows=len(rows), digest=body.digest)


@router.post("/bulk/{operation}/validate", status_code=202)
def validate_import(operation: UUID4, ctx=Depends(access), db: Session=Depends(get_db)):
    from app.services import bulk_campaign as bulk, queue
    args = import_args(ctx, operation)
    job = bulk.load(db, args, lock=True)
    digest = bulk.seal_manifest(job, bulk.inventory(db, args))
    demo.ensure(not job.digest or job.digest == digest, "changed")
    launch = db.scalar(text(f"""UPDATE sia_campaign_imports SET state='pending',digest=:digest,last_queue=clock_timestamp()
        WHERE {bulk.SCOPE} AND state IN ('uploading','pending')
          AND (last_queue IS NULL OR last_queue<clock_timestamp()-interval '15 seconds') RETURNING true"""),
        dict(**args, digest=digest))
    db.commit()
    if launch:
        try:
            queue.get_queue(timeout=2).enqueue("app.services.bulk_campaign.validate",
                *(str(args[key]) for key in ("tenant","contract","actor","op")),
                job_timeout=480, result_ttl=0)
        except Exception:
            raise HTTPException(503, "Retome esta operação após 15 segundos.") from None
    return dict(operation=operation, digest=digest)


@router.get("/bulk/{operation}")
def bulk_report(operation: UUID4, response: Response, ctx=Depends(access), db: Session=Depends(get_db)):
    from app.services import bulk_campaign as bulk
    args = import_args(ctx, operation)
    job = bulk.load(db, args)
    response.headers["Cache-Control"] = "private, no-store"
    return dict(operation=operation, state=job.state, expires=job.expires_at, digest=job.digest,
                pages=bulk.inventory(db,args), report=job.report, series=receipts(db, args))


class ConfirmPage(Strict):
    manifest: str = Field(pattern="^[0-9a-f]{64}$")
    fingerprint: str = Field(pattern="^[0-9a-f]{64}$")
    first: datetime
    csv: str = Field(min_length=1, max_length=131072)


def receipts(db, args):
    from app.services.bulk_campaign import SCOPE
    return [dict(r) for r in db.execute(text(f"""SELECT page,run,scheduled_at,accepted,rejected,blocked,issues
        FROM sia_series_receipts WHERE {SCOPE} ORDER BY page"""), args).mappings()]


@router.post("/bulk/{operation}/schedule/{page}")
def schedule_page(operation: UUID4, page: int, body: ConfirmPage, ctx=Depends(access), db: Session=Depends(get_db)):
    """Explicit confirmation of one bounded series. Resume by replaying identical parts."""
    from app.services import bulk_campaign as bulk
    p, actor = ctx
    args = import_args(ctx, operation)
    db.execute(text("SET LOCAL lock_timeout='8s'"))
    job = bulk.load(db, args, lock=True)
    parts = bulk.inventory(db, args)
    demo.ensure(job.state == "validated" and 1 <= page <= job.pages and
                body.manifest == job.digest == bulk.seal_manifest(job, parts), "manifest")
    pages = job.report["pages"]
    demo.ensure(body.fingerprint == job.report["fingerprint"] == demo.digest(pages), "review")
    refs = bulk.page_check(body.csv.encode(), job.mapping, parts[page-1]["digest"])
    prior = receipts(db, args)
    demo.ensure(body.first.tzinfo is not None and all(r["scheduled_at"] == body.first for r in prior), "date")
    if page <= len(prior):
        return prior[page-1]
    demo.ensure(page == len(prior)+1, "sequence")
    dt = demo.dates(p, body.first, 1, 7, 8, 20)[0]
    demo.ensure(dt > datetime.now(timezone.utc), "past")
    t = demo.template(db, p.tenant, actor, job.template)
    health = demo.quality(db, p.tenant, t.provider_id, t.line)
    demo.ensure(not health.last_drop or health.latest > health.last_drop, "quality")
    hashes = db.scalar(text(f"""SELECT bindings FROM sia_campaign_pages WHERE {bulk.SCOPE}
        AND page=:page"""), dict(**args, page=page))
    demo.ensure(hashes and len(hashes) == len(refs) and
                demo.digest([dict(t._mapping), health.latest, hashes]) == pages[page-1]["binding"], "revalidate")
    valid, issues = [], Counter()
    for (bill,holder,doc), expected in zip(refs, hashes, strict=True):
        try:
            row = demo.document(db, p, doc, t)
            demo.ensure((row.bill,row.holder)==(bill,holder) and demo.binding(row)==expected, "changed")
            # Do not accumulate 500 PDF bodies while creating the recipients.
            valid.append((doc, row.revision, expected))
        except HTTPException as exc:
            if exc.status_code != 409 or exc.detail not in {
                "identity_or_consent","ambiguous","opt_out","changed","pdf"
            }:
                raise
            issues[exc.detail] += 1
    rejected = issues["pdf"] + issues["changed"]
    run = None
    if valid:
        run, = create_runs(db, p, actor, dict(**p.scope, actor=actor, series=uuid4()),
            SimpleNamespace(opens=8, closes=20, days=7), [dt], demo.digest([job.digest, body.fingerprint, dt, page]), t, health, valid)
    counts = dict(accepted=len(valid), rejected=rejected, blocked=sum(issues.values())-rejected)
    saved = db.scalar(text("""INSERT INTO sia_series_receipts
        (tenant_id,contract,operation,page,manifest,fingerprint,scheduled_at,run,accepted,rejected,blocked,issues)
        SELECT :tenant,:contract,:op,:page,:manifest,:fp,:dt,:run,:accepted,:rejected,:blocked,CAST(:issues AS jsonb)
        WHERE clock_timestamp()<:expires RETURNING true"""),
        dict(**args, **counts, page=page, manifest=job.digest, fp=body.fingerprint, dt=dt, run=run,
             issues=json.dumps(issues), expires=job.expires_at))
    demo.ensure(saved, "expired")
    sia.audit(db, p, "series_confirmed", actor=actor, operation=operation, total=len(refs))
    receipt = receipts(db, args)[-1]
    db.commit()
    return receipt
