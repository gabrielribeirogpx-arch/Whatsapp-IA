"""Item F fixture. This module cannot call the WhatsApp transport."""
import csv
import hashlib
import io
import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import select, text

from app.models import WhatsAppCampaign as Campaign, WhatsAppCampaignRecipient as Recipient
from app.services import annual_meter, contract_meter, sector_policy, sia_fixture as sia

BUTTONS = [{"type":"URL","url":"https://example.invalid/boleto/{{1}}"},
           {"type":"QUICK_REPLY","text":"SAIR"}]
BODY = "Olá {{1}}, documento de {{2}} centavos, vencimento {{3}}. Para recusar, responda SAIR."
FIELDS = ("bill", "holder", "document")


def digest(value):
    return hashlib.sha256(json.dumps(value, default=str, sort_keys=True).encode()).hexdigest()


def ensure(condition, reason):
    if not condition:
        raise HTTPException(409, reason)


def enabled():
    from app.services import inbox_lines
    return (os.getenv("WAZZA_F_DEMO") == "synthetic" and os.getenv("WAZZA_SIA_MODE") == "synthetic"
            and inbox_lines.ready())


def quality(db, tenant, provider, line):
    # Sequence belongs to the trusted fixture producer. Recovery never auto-arms older runs.
    return db.execute(text("""
        SELECT coalesce(max(sequence),0) AS latest,
               coalesce(max(sequence) FILTER(WHERE degraded),0) AS last_drop
        FROM sia_campaign_quality WHERE tenant_id=:tenant AND provider=:provider AND line=:line
    """),dict(tenant=tenant,provider=provider,line=line)).one()


def parse(raw, mapping):
    if (len(raw)>131072 or set(mapping)!=set(FIELDS) or len(set(mapping.values()))!=3
            or not all(re.fullmatch(r"[A-Za-z][a-zA-Z0-9_]{0,36}", v) for v in mapping.values())):
        raise HTTPException(422, "Mapeamento ou tamanho inválido")
    results, seen = [], set()
    number = 1
    try:
        reader = csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), delimiter=";", strict=True)
        header = next(reader)
        if sorted(header)!=sorted(mapping.values()):
            raise ValueError
        for number, row in enumerate(reader, 2):
            if number>501 or len(row)!=3:
                raise ValueError
            values = dict(zip(header,row))
            refs = tuple(UUID(values[mapping[key]]) for key in FIELDS)
            if any(v.version!=4 or str(v)!=values[mapping[k]] or v in seen for k,v in zip(FIELDS,refs)):
                raise ValueError
            seen.update(refs)
            results.append(refs)
        if not results:
            raise ValueError
        return results
    except (ValueError, StopIteration, UnicodeError, csv.Error):
        raise HTTPException(422, f"Registro {number} inválido ou duplicado") from None


def template(db, tenant, actor, template_id):
    row = db.execute(text("""
        SELECT t.id,t.name,t.external_template_id,t.provider_id,t.body_text,t.buttons_json,t.header_json,
               p.phone_number_id AS line,p.waba_id AS waba
        FROM whatsapp_message_templates t
        JOIN tenant_whatsapp_providers p ON p.id=t.provider_id AND p.tenant_id=t.tenant_id
        JOIN tenant_users u ON u.tenant_id=t.tenant_id AND u.id=:actor
        WHERE t.tenant_id=:tenant AND t.id=:template AND u.status='active' AND u.role IN ('admin','owner')
          AND p.is_active AND p.provider_type='meta_cloud' AND p.connection_status='connected'
          AND t.status='approved' AND t.external_status='APPROVED' AND t.category='UTILITY'
          AND t.language='pt_BR' AND t.last_synced_at BETWEEN
              (clock_timestamp() AT TIME ZONE 'UTC')-interval '24 hours' AND (clock_timestamp() AT TIME ZONE 'UTC')
        FOR SHARE OF t,p,u
    """), dict(actor=actor,tenant=tenant,template=template_id)).one_or_none()
    ensure(row and row.external_template_id and row.line and row.waba and row.body_text==BODY
           and row.buttons_json==BUTTONS and row.header_json=={"type":"DOCUMENT"}, "template")
    return row


def document(db,p,doc,t):
    args = dict(**p.scope, doc=doc, line=t.line, provider=t.provider_id, account=t.waba)
    row = db.execute(text("""
        SELECT d.document,d.bill,d.holder,d.protocol,d.content,d.sha256,d.label,d.proof_until,
               b.handle,b.sealed,c.phone_number AS phone,g.revision
        FROM sia_campaign_documents d
        JOIN sia_demo_bills b USING(tenant_id,contract,bill,holder)
        JOIN sia_demo_permissions g USING(tenant_id,contract,holder)
        JOIN inbox_tickets i ON i.tenant_id=d.tenant_id AND i.protocol=d.protocol
        JOIN conversations c ON c.id=i.conversation_id AND c.tenant_id=i.tenant_id
        WHERE d.tenant_id=:tenant AND d.contract=:contract AND d.document=:doc AND b.state='open'
          AND d.proof_until>clock_timestamp() AND d.permitted AND g.granted
          AND c.inbox_provider=:provider AND c.inbox_line=:line AND c.inbox_account=:account
        FOR SHARE OF d,b,g,i,c
    """),args).one_or_none()
    ensure(row and re.fullmatch(r"[0-9]{8,15}",row.phone or ""), "identity_or_consent")
    ensure(row.content and bytes(row.content[:5])==b"%PDF-" and bytes(row.content[-16:]).rstrip().endswith(b"%%EOF")
           and hashlib.sha256(row.content).hexdigest()==row.sha256, "pdf")
    args.update(phone=row.phone,holder=row.holder)
    sector_policy.campaign_optout_lock(db,p.tenant,row.phone)
    ambiguous = db.scalar(text("""
        SELECT 1 FROM sia_campaign_documents d JOIN inbox_tickets i
          ON d.tenant_id=i.tenant_id AND d.protocol=i.protocol JOIN conversations c
          ON i.tenant_id=c.tenant_id AND c.id=i.conversation_id
        WHERE d.tenant_id=:tenant AND d.permitted AND d.proof_until>clock_timestamp()
          AND c.phone_number=:phone AND d.holder<>:holder LIMIT 1
    """),args)
    ensure(not ambiguous,"ambiguous")
    ensure(not db.scalar(text("""SELECT 1 FROM inbox_signals WHERE tenant_id=:tenant AND phone=:phone
        AND purpose='all' AND granted=false LIMIT 1"""),args),"opt_out")
    return row


def binding(row):
    return digest([row.document,row.bill,row.holder,row.protocol,row.phone,row.revision,
                   row.label,row.sha256,row.sealed])


def inside(p, instant, start, end):
    local = instant.astimezone(ZoneInfo(p.zone))
    return local.weekday()<5 and local.date() not in p.holidays and start<=local.hour<end


def dates(p, first, count, spacing, start, end):
    ensure(8<=start<end<=20 and 7<=spacing<=90 and 1<=count<=8, "calendar")
    ensure(first.tzinfo is not None, "timezone")
    here = first.astimezone(ZoneInfo(p.zone))
    result = []
    for n in range(count):
        ensure(inside(p,here,start,end), "outside_hours")
        result.append(here.astimezone(timezone.utc))
        if n+1<count:
            here += timedelta(days=spacing)
            for _ in range(31):
                if inside(p,here,start,end) and here.astimezone(timezone.utc)-result[-1]>=timedelta(days=spacing):
                    break
                here += timedelta(days=1)
            else:
                raise HTTPException(409,"calendar")
    return result


def attempt_without_commit(db,c,r):
    from app.routers.sia_demo import lock
    ensure(enabled() and (c.metadata_json or {}).get("_sia_demo"),"disabled")
    target = db.execute(text("""
        SELECT s.*,a.document,a.marker,a.consent,a.binding FROM sia_campaign_runs s
        JOIN sia_campaign_targets a ON s.id=a.run WHERE s.id=:run AND s.tenant_id=:tenant
            AND a.operation=:recipient FOR UPDATE OF s,a
    """),dict(run=c.id,tenant=c.tenant_id,recipient=r.id)).one_or_none()
    ensure(target,"scope")
    p = sia.profile(c.tenant_id,target.contract,target.actor)
    t = template(db,p.tenant,target.actor,c.template_id)
    ensure(t.provider_id==c.provider_id and digest(dict(t._mapping))==target.template_hash,"template_changed")
    ensure(quality(db,p.tenant,c.provider_id,t.line).last_drop<=target.armed,"quality")
    holder = db.scalar(text("""SELECT holder FROM sia_campaign_documents
        WHERE tenant_id=:tenant AND contract=:contract AND document=:doc"""),dict(**p.scope,doc=target.document))
    lock(db,"holder",p.tenant,holder)
    row = document(db,p,target.document,t)
    ensure(row.holder==holder and binding(row)==target.binding and target.consent==row.revision,"changed")
    data = sia.detail(p,row)
    previous = db.scalar(text("""SELECT max(simulated_at) FROM sia_demo_notices
        WHERE tenant_id=:tenant AND holder=:holder"""), dict(tenant=p.tenant,holder=holder))
    ensure(contract_meter.enabled(p.tenant),"meter")
    month = contract_meter.period(db)
    annual_meter.lock_plan(db,p.tenant)
    ensure(db.scalar(text("""SELECT 1 FROM inbox_annual_items WHERE tenant_id=:tenant AND contract=:contract
        AND start_month<=:month AND start_month+interval '1 year'>:month
        AND item='utility' AND 'campaign_demo'=ANY(actions)"""),
        dict(tenant=p.tenant,contract=str(p.contract),month=month)), "contract")
    notice = SimpleNamespace(kind="campaign_demo",protocol=row.protocol,provider_id=t.provider_id,line=t.line)
    ensure(annual_meter.claim(db,p.tenant,r.id,notice,month),"meter")
    ensure(quality(db,p.tenant,c.provider_id,t.line).last_drop<=target.armed,"quality")
    stamp = db.scalar(text("SELECT clock_timestamp()"))
    ensure(row.proof_until>stamp and target.zone==p.zone and inside(p,stamp,target.opens,target.closes)
           and sia.allowed(p,stamp,date.fromisoformat(data['due']),previous)
           and (not previous or stamp-previous>=timedelta(days=target.spacing))
           and contract_meter.period(db)==month,"window_or_interval")
    packet = dict(to=row.phone,template=t.external_template_id,language="pt_BR",header=row.sha256,
                  variables=[row.label,data["cents"],data["due"]],callback=target.marker,
                  url=BUTTONS[0]["url"].replace("{{1}}",str(row.document)), opt_out="SAIR")
    db.execute(text("""INSERT INTO sia_demo_notices(tenant_id,contract,bill,holder,operation,actor,consent,state,simulated_at)
        VALUES(:tenant,:contract,:bill,:holder,:op,:actor,:consent,'simulated',:stamp)"""),
        dict(**p.scope,bill=row.bill,holder=holder,op=r.id,actor=target.actor,consent=row.revision,stamp=stamp))
    sia.audit(db,p,"campaign_attempt",actor=target.actor,handle=row.handle,operation=r.id)
    # Single local acceptance and claim in one transaction. There is no real transport fallback.
    ref = simulate(db,r.id,packet,bytes(row.content))
    r.status = "uncertain"
    return ref


def simulate(db, operation, packet, pdf):
    ensure(hashlib.sha256(pdf).hexdigest()==packet["header"],"pdf")
    ref = "synthetic-f-"+str(uuid4())
    db.execute(text("""INSERT INTO sia_campaign_simulator(operation,reference,pdf_hash,payload_hash)
        VALUES(:id,:ref,:sha,:payload)"""),dict(id=operation,ref=ref,sha=packet["header"],payload=digest(packet)))
    return ref


def acknowledge(db, recipient_id, ref):
    r = db.get(Recipient,recipient_id,with_for_update=True)
    if r.status=="uncertain":
        r.provider_message_id,r.status=ref,"accepted"
    db.commit()


def finish(db,c):
    db.flush()
    if not db.scalar(select(Recipient.id).where(Recipient.campaign_id==c.id,
            Recipient.status.in_(["pending","queued"])).limit(1)):
        c.status="completed"
        c.completed_at=datetime.utcnow()


def dispatch(db,c,r):
    rid = r.id
    try:
        with db.begin_nested():
            ref = attempt_without_commit(db,c,r)
    except (HTTPException, contract_meter.NoCapacity) as exc:
        reason = exc.detail if isinstance(exc,HTTPException) else "capacity"
        if reason=="quality":
            c.status="paused"
        else:
            r.status,r.error_message="blocked",reason
            finish(db,c)
        db.commit()
        return
    finish(db,c)
    db.commit()
    acknowledge(db,rid,ref)


def reconcile(db,owner,line,marker,status,receipt):
    if not enabled():
        return False
    row = db.execute(text("""
        SELECT a.operation FROM sia_campaign_targets a JOIN sia_campaign_runs s ON s.id=a.run
        JOIN sia_campaign_simulator x ON x.operation=a.operation
        JOIN whatsapp_campaigns c ON c.id=s.id AND c.tenant_id=s.tenant_id
        WHERE s.tenant_id=:tenant AND c.provider_id=:provider AND s.line=:line AND s.waba=:waba
          AND a.marker=:marker AND x.reference=:ref
    """),dict(tenant=owner.tenant_id,provider=owner.id,line=line,waba=owner.waba_id,marker=marker,ref=status["id"])).one_or_none()
    if not row:
        return False
    r = db.get(Recipient,row.operation,with_for_update=True)
    name = status["status"]
    rank = {"uncertain":0,"accepted":1,"sent":2,"failed":3,"delivered":4,"read":5}
    if r.status not in rank or r.provider_message_id not in (None,status["id"]):
        return False
    try:
        stamp = datetime.fromtimestamp(int(status["timestamp"]),timezone.utc)
    except (KeyError,ValueError,TypeError,OverflowError,OSError):
        return False
    if not db.scalar(text("""SELECT 1 FROM sia_campaign_simulator WHERE operation=:op
        AND date_trunc('second',accepted_at)<=:stamp AND :stamp<=clock_timestamp()"""),
        dict(op=r.id,stamp=stamp)):
        return False
    if rank[name]>rank[r.status]:
        r.status,r.provider_message_id=name,status["id"]
    field = name+"_at"
    if getattr(r,field) is None and (name!="failed" or r.status=="failed"):
        setattr(r,field,stamp.replace(tzinfo=None))
    if name=="delivered":
        annual_meter.delivered(db,owner,line,r.id,status,receipt)
    return True
