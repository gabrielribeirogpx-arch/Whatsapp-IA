"""A unit is reserved in the same transaction as transport claim or curated response."""
import os

from sqlalchemy import text

CATEGORIES = {
    "meta.away": "Aviso de ausência",
    "meta.survey": "Convite de pesquisa",
    "meta.resume": "Retomada por modelo",
    "meta.guide": "Resposta institucional",
    "meta.menu": "Menu de setores",
    "ai.guidance": "Orientação com fonte",
}


class NoCapacity(RuntimeError):
    pass


def enabled(tenant):
    return str(tenant) in {x.strip() for x in os.getenv("WAZZA_CONTRACT_TENANTS", "").split(",") if x.strip()}


def required(db, tenant):
    # A worker missing its flag cannot silently bypass an existing contract.
    return enabled(tenant) or bool(db.scalar(text("""
        SELECT 1 FROM inbox_contract_terms WHERE tenant_id=:tenant
            AND period<=date_trunc('month',clock_timestamp() AT TIME ZONE 'America/Sao_Paulo')::date LIMIT 1
    """), dict(tenant=tenant)))


def period(db):
    return db.scalar(text("SELECT date_trunc('month',clock_timestamp() AT TIME ZONE 'America/Sao_Paulo')::date"))


def threshold(used, ceiling):
    return used * 5 >= ceiling * 4


def reserve(db, tenant, category, operation, protocol, provider=None, line=None):
    args = dict(tenant=tenant, category=category, month=period(db), op=operation,
                protocol=protocol, provider=provider, line=line)
    base = db.scalar(text("""
        SELECT base_units FROM inbox_contract_terms
         WHERE tenant_id=:tenant AND period=:month AND category=:category FOR UPDATE
    """), args)
    if base is None:
        raise NoCapacity("contract_missing")
    # Count under the same row lock as order extensions. Never recycle an uncertain attempt.
    used, extra = db.execute(text("""
        SELECT (SELECT count(*) FROM inbox_contract_events
                 WHERE tenant_id=:tenant AND period=:month AND category=:category),
               (SELECT coalesce(sum(extra),0) FROM inbox_contract_orders
                 WHERE tenant_id=:tenant AND period=:month AND category=:category)
    """), args).one()
    if used >= base + extra:
        raise NoCapacity("contract_exhausted")
    db.execute(text("""
        INSERT INTO inbox_contract_events(tenant_id,period,category,operation,protocol,provider,line)
        VALUES(:tenant,:month,:category,:op,:protocol,:provider,:line)
    """), args)
    if threshold(used+1, base+extra):
        db.execute(text("""
            INSERT INTO inbox_contract_alerts(tenant_id,period,category,allocated,ceiling)
            VALUES(:tenant,:month,:category,:allocated,:ceiling) ON CONFLICT DO NOTHING
        """), {**args, "allocated": used+1, "ceiling": base+extra})


def claim(db, tenant, operation):
    row = db.execute(text("""
        SELECT n.kind,n.protocol,o.provider_id,o.line FROM inbox_notices n
         JOIN whatsapp_dispatch_origin o USING(tenant_id,operation_id)
         WHERE n.tenant_id=:tenant AND n.operation_id=:op AND o.sector_notice
    """), dict(tenant=tenant, op=operation)).first()
    if row:
        from app.services import annual_meter
        if annual_meter.claim(db, tenant, operation, row, period(db)):
            return
    if row and required(db, tenant):
        reserve(db, tenant, "meta."+row.kind, operation, row.protocol, row.provider_id, row.line)


# Positive signed delivery evidence is independent of transport acceptance.
EVENTS = """
    SELECT e.category,e.operation,e.protocol,e.provider,e.line,e.reserved_at,
           CASE WHEN e.category='ai.guidance' OR a.delivery_state IN ('delivered','read') THEN 'confirmed'
                WHEN a.delivery_state='failed' THEN 'failed_review'
                ELSE 'pending' END AS outcome
      FROM inbox_contract_events e
      LEFT JOIN whatsapp_outbound_attempt a ON e.category LIKE 'meta.%'
          AND a.operation_id=e.operation AND a.tenant_id=e.tenant_id
          AND a.provider_id=e.provider AND a.line=e.line
     WHERE e.tenant_id=:tenant AND e.period=:month
"""


def summary(db, tenant, month):
    args = dict(tenant=tenant, month=month)
    entries = db.execute(text(f"""
        WITH units AS ({EVENTS}), counts AS (
            SELECT category,count(*) allocated,count(*) FILTER (WHERE outcome='confirmed') confirmed,
                count(*) FILTER (WHERE outcome='failed_review') failed
            FROM units GROUP BY category
        )
        SELECT t.category,t.contract,t.unit,t.base_units,t.unit_price,
               t.base_units + coalesce((SELECT sum(extra) FROM inbox_contract_orders o
                  WHERE o.tenant_id=t.tenant_id AND o.period=t.period AND o.category=t.category),0) AS ceiling,
               coalesce(c.allocated,0) allocated, coalesce(c.confirmed,0) confirmed,
               coalesce(c.failed,0) failed, t.unit_price*coalesce(c.confirmed,0) AS estimated,
               a.created_at AS alerted_at
        FROM inbox_contract_terms t LEFT JOIN counts c ON c.category=t.category
        LEFT JOIN inbox_contract_alerts a ON a.tenant_id=t.tenant_id AND a.period=t.period AND a.category=t.category
        WHERE t.tenant_id=:tenant AND t.period=:month ORDER BY t.category
    """), args).mappings().all()
    # Never gate an inbound ticket or a human response on optional automation quota.
    exempt = db.execute(text("""
        SELECT (SELECT count(*) FROM inbox_menu_events WHERE tenant_id=:tenant AND revision IS NOT NULL
                    AND date_trunc('month',created_at AT TIME ZONE 'America/Sao_Paulo')::date=:month) AS other_routing,
               (SELECT count(*) FROM whatsapp_dispatch_origin o JOIN whatsapp_outbound_attempt a USING(tenant_id,operation_id)
                 JOIN messages m ON m.id=o.inbox_message AND m.tenant_id=o.tenant_id
                 WHERE o.tenant_id=:tenant AND o.inbox_message IS NOT NULL AND a.state IN ('unknown','accepted')
                   AND date_trunc('month',m.created_at AT TIME ZONE 'UTC' AT TIME ZONE 'America/Sao_Paulo')::date=:month) AS meta_human
    """), args).mappings().one()
    rows = [dict(r, name=CATEGORIES[r.category], unit_price=str(r.unit_price), estimated=str(r.estimated),
                 warning=threshold(r.allocated,r.ceiling)) for r in entries]
    return dict(period=month, categories=CATEGORIES, rows=rows, exempt=dict(exempt))
