"""Synthetic CSV intake and immutable page checks. Validation never authorizes a send."""
import hashlib
import json
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text

from app.database import SessionLocal
from app.services import campaign_demo as demo, sia_fixture as sia

SCOPE = "tenant_id=:tenant AND contract=:contract AND operation=:op"


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def page_check(raw, mapping, expected):
    if digest(raw) != expected:
        raise HTTPException(422, "Arquivo divergente")
    return demo.parse(raw, mapping)


def load(db, args, *, lock=False):
    row = db.execute(text(f"""SELECT *,expires_at<=clock_timestamp() AS expired
        FROM sia_campaign_imports WHERE {SCOPE} AND actor=:actor""" + (" FOR UPDATE" if lock else "")),
        args).one_or_none()
    if not row:
        raise HTTPException(404)
    if row.expired:
        raise HTTPException(410)
    return row


def inventory(db, args):
    return [dict(r) for r in db.execute(text(f"""SELECT page,rows,digest FROM sia_campaign_pages
        WHERE {SCOPE} ORDER BY page"""), args).mappings()]


def seal_manifest(row, parts):
    if [r["page"] for r in parts] != list(range(1, row.pages+1)):
        raise HTTPException(409, "Partes faltantes")
    return demo.digest([row.tenant_id, row.contract, row.actor, row.operation, row.template, row.mapping, parts])


def expire():
    with SessionLocal.begin() as db:
        db.execute(text("""
            WITH expired AS (
                UPDATE sia_campaign_imports SET state='expired'
                WHERE state IN ('uploading','pending') AND expires_at<=clock_timestamp()
                RETURNING tenant_id,contract,operation)
            UPDATE sia_campaign_pages p SET sealed=NULL FROM expired s
            WHERE (p.tenant_id,p.contract,p.operation)=(s.tenant_id,s.contract,s.operation)
        """))


def validate(tenant, contract, actor, operation):
    if not demo.enabled():
        return
    args = dict(tenant=UUID(tenant), contract=UUID(contract), actor=UUID(actor), op=UUID(operation))
    p = sia.profile(args["tenant"], args["contract"], args["actor"])
    with SessionLocal.begin() as db:
        db.execute(text("SET LOCAL lock_timeout='3s'"))
        job = load(db, args, lock=True)
        if job.state != "pending":
            return
        parts = inventory(db, args)
        demo.ensure(job.digest == seal_manifest(job, parts), "manifest")
        seen, phones = set(), set()
        report = []
        for part in parts:
            # No long-lived locks on 10,000 contacts. Scheduling must check everything again.
            with SessionLocal.begin() as batch:
                batch.execute(text("SET LOCAL lock_timeout='3s'"))
                t = demo.template(batch, p.tenant, job.actor, job.template)
                health = demo.quality(batch, p.tenant, t.provider_id, t.line)
                demo.ensure(not health.last_drop or health.latest > health.last_drop, "quality")
                sealed = batch.scalar(text(f"""SELECT sealed FROM sia_campaign_pages
                    WHERE {SCOPE} AND page=:page"""), dict(**args, page=part["page"]))
                rows = page_check(sia.cipher().decrypt(bytes(sealed)), job.mapping, part["digest"])
                demo.ensure(len(rows) == part["rows"], "count")
                verified, errors = [], {}
                for refs in rows:
                    try:
                        duplicate = not seen.isdisjoint(refs)
                        seen.update(refs)
                        demo.ensure(not duplicate, "duplicate")
                        bill, holder, doc = refs
                        target = demo.document(batch, p, doc, t)
                        demo.ensure((target.bill, target.holder) == (bill, holder), "mismatch")
                        demo.ensure(target.phone not in phones, "duplicate")
                        phones.add(target.phone)
                        verified.append(demo.binding(target))
                    except HTTPException as exc:
                        code = str(exc.detail)
                        errors[code] = errors.get(code, 0) + 1
                if not errors:
                    db.execute(text(f"""UPDATE sia_campaign_pages SET bindings=:hashes
                        WHERE {SCOPE} AND page=:page"""),
                        dict(**args, hashes=verified, page=part["page"]))
                report.append(dict(**part, accepted=len(verified), errors=errors,
                                   binding=demo.digest([dict(t._mapping), health.latest, verified])))
        total = sum(r["accepted"] for r in report)
        status = "rejected" if any(r["errors"] for r in report) else "validated"
        demo.template(db, p.tenant, job.actor, job.template)
        updated = db.scalar(text(f"""UPDATE sia_campaign_imports SET state=:status,report=CAST(:report AS jsonb)
             WHERE {SCOPE} AND expires_at>clock_timestamp() RETURNING true"""),
             dict(**args, status=status, report=json.dumps(dict(pages=report,accepted=total,
                 total=sum(r["rows"] for r in report), fingerprint=demo.digest(report)))))
        if updated:
            db.execute(text(f"UPDATE sia_campaign_pages SET sealed=NULL WHERE {SCOPE}"), args)
            sia.audit(db, p, "bulk_" + status, actor=job.actor, operation=job.operation, total=total)
