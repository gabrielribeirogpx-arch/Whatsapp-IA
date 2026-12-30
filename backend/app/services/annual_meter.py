"""Annual sector-notice capacity at dispatch, settlement only on scoped delivery."""
from datetime import datetime, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.services.contract_meter import NoCapacity

ZONE = ZoneInfo("America/Sao_Paulo")
SCOPE = "tenant_id=:tenant AND start_month=:start AND item=:item"
MONTH = "date_trunc('month',delivered_at AT TIME ZONE 'America/Sao_Paulo')::date"


def lock_plan(db, tenant):
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
               {"key": "annual-plan/" + str(tenant)})


def select_tier(base, reserve, held, paid):
    # An uncertain attempt ties up capacity but cannot justify dipping into another tier.
    if held < base:
        return "base"
    if paid < base:
        raise NoCapacity("pending_base")
    if held < base + reserve:
        return "reserve"
    if paid < base + reserve:
        raise NoCapacity("pending_reserve")
    return "addendum"


def claim(db, tenant, operation, notice, month):
    lock_plan(db, tenant)
    args = dict(tenant=tenant, month=month, source=notice.kind, operation=operation,
                provider=notice.provider_id, line=notice.line, protocol=notice.protocol)
    term = db.execute(text("""
        SELECT * FROM inbox_annual_items WHERE tenant_id=:tenant AND start_month<=:month
          AND start_month + interval '1 year'>:month AND :source=ANY(actions) FOR UPDATE
    """), args).one_or_none()
    if term is None:
        if db.scalar(text("SELECT 1 FROM inbox_annual_items WHERE tenant_id=:tenant AND start_month<=:month LIMIT 1"), args):
            raise NoCapacity("annual_unmapped_or_expired")
        return False
    args.update(start=term.start_month, item=term.item)
    held, paid = db.execute(text(f"""
        SELECT count(*),count(*) FILTER(WHERE outcome='paid') FROM inbox_annual_events
        WHERE {SCOPE} AND outcome NOT IN ('free','waived')
    """), args).one()
    tier = select_tier(term.base_units, term.reserve_units, held, paid)
    reference = None
    if tier != "base":
        reference = db.scalar(text(f"""
            WITH used AS (
                SELECT reference,count(*) n FROM inbox_annual_events WHERE {SCOPE}
                    AND outcome NOT IN ('free','waived') GROUP BY reference
            )
            SELECT o.reference FROM inbox_annual_orders o LEFT JOIN used u USING(reference)
            WHERE {SCOPE} AND tier=:tier AND revoked_at IS NULL AND o.units>coalesce(u.n,0)
            ORDER BY o.authorized_at,o.reference LIMIT 1
        """), dict(**args, tier=tier))
        if not reference:
            raise NoCapacity("annual_authorization_required")
    db.execute(text("""
        INSERT INTO inbox_annual_events(tenant_id,start_month,item,operation,protocol,provider,line,source,reference)
        VALUES (:tenant,:start,:item,:operation,:protocol,:provider,:line,:source,:reference)
    """), dict(**args, reference=reference))
    return True


def classify(status, item, reserved_at, now, allowance_left):
    # Synthetic pricing contract. Never infer chargeability from a template or ACK.
    pricing = status.get("pricing")
    try:
        raw = status["timestamp"]
        if not isinstance(raw, str) or not raw.isascii() or not raw.isdecimal() or len(raw)>11:
            return None
        when = datetime.fromtimestamp(int(raw), timezone.utc)
    except (KeyError, ValueError, OverflowError, OSError):
        return None
    if (when < reserved_at.replace(microsecond=0) or when > now or not isinstance(pricing, dict)
            or pricing.get("category") != item or type(pricing.get("billable")) is not bool):
        return None
    billed = pricing["billable"]
    return when, billed, ("free" if not billed else "waived" if allowance_left else "paid")


def delivered(db, owner, line, op, status, receipt):
    args = dict(tenant=owner.tenant_id, provider=owner.id, line=line, op=op)
    row = db.execute(text("""
        SELECT * FROM inbox_annual_events WHERE tenant_id=:tenant AND operation=:op
            AND provider=:provider AND line=:line FOR UPDATE
    """), args).one_or_none()
    if not row or row.outcome != "pending":
        return
    args.update(start=row.start_month, item=row.item, receipt=receipt)
    term = db.execute(text(f"SELECT * FROM inbox_annual_items WHERE {SCOPE} FOR UPDATE"), args).one()
    evidence = classify(status, row.item, row.reserved_at, db.scalar(text("SELECT clock_timestamp()")), False)
    if evidence:
        when, billed, outcome = evidence
        month = when.astimezone(ZONE).date().replace(day=1)
        if not term.start_month <= month < term.start_month.replace(year=term.start_month.year+1):
            evidence = None
    if not evidence:
        db.execute(text("""UPDATE inbox_annual_events SET outcome='review',receipt=:receipt
            WHERE tenant_id=:tenant AND operation=:op"""), args)
        return
    allowance = term.allowance.get(line, 0)
    if billed and allowance:
        used = db.scalar(text(f"""
            SELECT count(*) FROM inbox_annual_events WHERE {SCOPE} AND line=:line
              AND {MONTH}=:month AND outcome IN ('free','waived')
        """), dict(**args, month=month))
        if used < allowance:
            outcome = "waived"
    db.execute(text("""
        UPDATE inbox_annual_events SET outcome=:outcome,delivered_at=:stamp,receipt=:receipt,billed=:billed
        WHERE tenant_id=:tenant AND operation=:op
    """), dict(**args, stamp=when, outcome=outcome, billed=billed))
    if outcome == "paid":
        units = db.scalar(text(f"SELECT count(*) FROM inbox_annual_events WHERE {SCOPE} AND outcome='paid'"), args)
        if units * 5 >= term.base_units * 4:
            body = f"Contrato {term.contract} · {term.item} · consumo de {units}/{term.base_units}. Limite de 80% atingido."
            db.execute(text("""
                INSERT INTO inbox_annual_outbox(tenant_id,start_month,item,notice,units,body)
                VALUES (:tenant,:start,:item,:notice,:units,:body) ON CONFLICT DO NOTHING
            """), dict(**args, notice=uuid4(), units=units, body=body))


def overview(db, tenant, month):
    args = dict(tenant=tenant, month=month)
    rows = db.execute(text(f"""
        WITH stats AS (
            SELECT start_month,item,
              count(*) FILTER(WHERE outcome='paid') AS consumed,
              count(*) FILTER(WHERE outcome IN ('pending','review')) AS held,
              count(*) FILTER(WHERE outcome='paid' AND {MONTH}=:month) AS monthly,
              count(*) FILTER(WHERE outcome='free' AND {MONTH}=:month) AS free,
              count(*) FILTER(WHERE outcome='waived' AND {MONTH}=:month) AS waived
            FROM inbox_annual_events WHERE tenant_id=:tenant GROUP BY start_month,item
        )
        SELECT t.contract,t.start_month,t.item,t.actions,t.base_units,t.reserve_units,t.allowance,
               coalesce(s.consumed,0) consumed,coalesce(s.held,0) held,coalesce(s.monthly,0) monthly,
               coalesce(s.free,0) free,coalesce(s.waived,0) waived,
               (t.unit_price * coalesce(s.monthly,0))::text AS invoice, t.unit_price::text AS rate,
               o.notice,o.body,o.created_at AS warning_at,
               coalesce(s.consumed,0)*5>=t.base_units*4 AS warning
        FROM inbox_annual_items t LEFT JOIN stats s USING(start_month,item)
        LEFT JOIN inbox_annual_outbox o ON o.tenant_id=t.tenant_id AND o.start_month=t.start_month AND o.item=t.item
        WHERE t.tenant_id=:tenant AND t.start_month<=:month AND t.start_month+interval '1 year'>:month
        ORDER BY t.item
    """), args).mappings()
    return [dict(r) for r in rows]
