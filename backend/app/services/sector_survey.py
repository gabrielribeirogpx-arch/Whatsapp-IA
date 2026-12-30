"""Closed-ticket satisfaction. No external transport or operator-entered scores."""
from datetime import datetime, time, timedelta
import os
import re
from uuid import UUID

from sqlalchemy import text

from app.services import sector_policy as policy
from app.services.sector_calendar import LOCAL


def permission(db, tenant, phone, conversation):
    if os.getenv("WAZZA_WEBHOOK_CAPTURE_MODE") != "hold":
        return None
    params = policy.resolve(db, tenant, phone, conversation)
    if not params:
        return None
    policy.serialize(db, params)
    if not policy.window(policy.latest(db, params), policy.utc_seconds()):
        return None
    return policy.grant(db, params, "survey")


def close(db, ticket, phone):
    grant = permission(db, ticket.tenant_id, phone, ticket.conversation_id)
    if grant:
        db.execute(text("""
            INSERT INTO inbox_surveys (tenant_id,protocol,permission)
            VALUES (:tenant,:protocol,:permission)
        """), dict(tenant=ticket.tenant_id, protocol=ticket.protocol, permission=grant))


def preview(db, ticket, phone):
    grant = permission(db, ticket.tenant_id, phone, ticket.conversation_id)
    if not grant:
        return None
    survey = db.execute(text("""
        SELECT csat,nps FROM inbox_surveys WHERE tenant_id=:tenant AND protocol=:protocol
            AND permission=:permission
    """), dict(tenant=ticket.tenant_id, protocol=ticket.protocol, permission=grant)).first()
    if not survey:
        return None
    lines = []
    if survey.csat is None:
        lines.append(f"Satisfação de 1 a 5. Responda CSAT {ticket.protocol} seguido da nota.")
    if survey.nps is None:
        lines.append(f"Recomendação de 0 a 10. Responda NPS {ticket.protocol} seguido da nota.")
    return " ".join(lines) or None


def parse(value):
    event = value["messages"][0]
    if event.get("type") != "text" or not isinstance(event.get("text"), dict):
        return None
    body = event["text"].get("body")
    if not isinstance(body, str):
        return None
    parts = body.strip().split(maxsplit=2)
    if len(parts) != 3 or parts[0].upper() not in ("CSAT", "NPS"):
        return None
    try:
        protocol = UUID(parts[1])
    except ValueError:
        return None
    kind = parts[0].upper()
    pattern = r"[1-5]" if kind == "CSAT" else r"(?:[0-9]|10)"
    return kind, protocol, int(parts[2]) if re.fullmatch(pattern, parts[2]) else None


def consume(db, provider, receipt, value):
    result = parse(value)
    if not result:
        return False
    kind, protocol, score = result
    # Keep the sealed receipt even for refused or duplicate survey commands.
    policy.record(db, provider, receipt, value)
    if score is not None:
        phone = value["messages"][0].get("from")
        conv = db.scalar(text("SELECT conversation_id FROM inbox_tickets WHERE tenant_id=:tenant AND protocol=:protocol"),
                         dict(tenant=provider.tenant_id, protocol=protocol))
        if isinstance(phone, str) and policy.resolve(db, provider.tenant_id, phone, conv) == policy.scope(provider, phone):
            params = policy.scope(provider, phone)
            grant = policy.grant(db, params, "survey")
            if grant:
                field = "csat" if kind == "CSAT" else "nps"
                db.execute(text(f"""
                    UPDATE inbox_surveys s SET {field}=:score, {field}_receipt=:receipt
                    FROM inbox_tickets t
                    JOIN conversations c ON c.id=t.conversation_id AND c.tenant_id=t.tenant_id
                    JOIN inbox_signals answer ON answer.receipt=:receipt AND answer.tenant_id=t.tenant_id
                    WHERE s.protocol=:protocol AND s.protocol=t.protocol AND s.tenant_id=t.tenant_id
                      AND s.tenant_id=:tenant AND s.permission=:permission AND s.{field} IS NULL
                      AND c.phone_number=:phone AND answer.phone=:phone
                      AND answer.provider_id=:provider AND answer.line=:line AND answer.account=:account
                      AND t.closed_at IS NOT NULL AND to_timestamp(answer.event_time) >= t.closed_at
                """), {**params, "protocol":protocol, "score":score, "receipt":receipt, "permission":grant})
    db.execute(text("""
        UPDATE whatsapp_ingress.receipt SET state='done',
            data=data||jsonb_build_object('completion',jsonb_build_object('kind','sector_survey'))
        WHERE id=:receipt AND tenant=:tenant AND state='held'
    """),
               {"receipt":receipt, "tenant":provider.tenant_id})
    return True


def report(db, tenant, sector, start, end):
    # Withdrawn permissions stay excluded even if a new grant is later recorded.
    row = db.execute(text("""
        SELECT count(*) AS eligible, count(csat) AS csat_count,
            count(*) FILTER (WHERE csat >= 4) AS satisfied,
            count(nps) AS nps_count, count(*) FILTER (WHERE nps >= 9) AS promoters,
            count(*) FILTER (WHERE nps <= 6) AS detractors
        FROM inbox_surveys s JOIN inbox_tickets t
          ON s.tenant_id=t.tenant_id AND s.protocol=t.protocol
        JOIN inbox_signals g ON g.receipt=s.permission AND g.tenant_id=s.tenant_id
        WHERE t.tenant_id=:tenant AND t.sector_id=:sector
          AND t.closed_at>=:start AND t.closed_at<:stop
          AND NOT EXISTS (SELECT 1 FROM inbox_signals r WHERE r.tenant_id=g.tenant_id
            AND r.provider_id=g.provider_id AND r.line=g.line AND r.account=g.account AND r.phone=g.phone
            AND r.purpose IN ('all','survey') AND r.granted IS FALSE
            AND (r.event_time IS NULL OR r.event_time>=g.event_time))
    """), dict(tenant=tenant, sector=sector, start=datetime.combine(start, time.min, LOCAL),
               stop=datetime.combine(end + timedelta(days=1), time.min, LOCAL))).one()
    return {
        "eligible": row.eligible, "csat_count": row.csat_count, "nps_count": row.nps_count,
        "csat_percent": round(100 * row.satisfied / row.csat_count, 1) if row.csat_count else None,
        "nps": round(100 * (row.promoters - row.detractors) / row.nps_count, 1) if row.nps_count else None,
    }
