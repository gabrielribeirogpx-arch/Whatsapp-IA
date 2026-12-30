"""Optional read projection across verified Inbox lines. Never used by senders."""
import json
import os
from datetime import timezone

from fastapi import HTTPException
from sqlalchemy import text

from app.services import inbox_lines


def enabled(tenant):
    return (inbox_lines.selected(tenant) and inbox_lines.ready() and
            str(tenant) in os.getenv("WAZZA_PERSON_HISTORY_TENANTS", "").split(","))


def previews(tenant, source, lines):
    """Simulated menu choices only. An option is never a change of ownership."""
    try:
        rules = json.loads(os.getenv("WAZZA_LINE_PREVIEW_FIXTURES", "{}"))[str(tenant)][source]
        return [dict(option=str(i), line=line, warning=rating == "low")
                for i, (line, rating) in enumerate(rules.items(), 1)
                if line != source and line in lines and rating in ("ok", "low")]
    except (KeyError, TypeError, ValueError, AttributeError):
        return []


def timeline(db, actor, protocol):
    if not enabled(actor.tenant_id):
        raise HTTPException(404, "Visão indisponível")
    # A single snapshot rechecks access to both the selected ticket and every peer.
    rows = db.execute(text("""
        WITH permitted AS (
            SELECT c.id,c.inbox_account,c.inbox_line,c.inbox_provider,c.phone_number,t.protocol
            FROM conversations c
            JOIN inbox_tickets t ON t.tenant_id=c.tenant_id AND t.conversation_id=c.id AND t.closed_at IS NULL
            JOIN inbox_memberships m ON m.tenant_id=c.tenant_id AND m.sector_id=t.sector_id AND m.user_id=:actor
            JOIN tenant_whatsapp_providers p ON p.tenant_id=c.tenant_id AND p.id=c.inbox_provider
                 AND p.waba_id=c.inbox_account AND p.phone_number_id=c.inbox_line
                 AND p.provider_type='meta_cloud' AND p.is_active
            WHERE c.tenant_id=:tenant AND c.inbox_account<>'' AND c.phone_number<>''
        )
        SELECT a.inbox_line AS source,b.inbox_line AS line,b.inbox_provider AS provider,
               b.id AS conversation,h.id,h.created_at,h.sender_type,h.text
        FROM permitted a JOIN permitted b ON a.phone_number=b.phone_number AND a.inbox_account=b.inbox_account
        LEFT JOIN messages h ON h.tenant_id=:tenant AND h.conversation_id=b.id
        WHERE a.protocol=:protocol
        ORDER BY h.created_at DESC NULLS LAST, h.id DESC LIMIT 201
    """), dict(tenant=actor.tenant_id, actor=actor.id, protocol=protocol)).all()
    if not rows:
        raise HTTPException(404, "Atendimento indisponível")
    source = rows[0].source
    events = [dict(id=r.id, conversation=r.conversation, line=r.line, provider=r.provider,
                   at=r.created_at.replace(tzinfo=timezone.utc), sender=r.sender_type, content=r.text)
              for r in reversed(rows[:200]) if r.id]
    return dict(source=source, events=events, limited=len(rows)>200,
                choices=previews(actor.tenant_id, source, {r.line for r in rows[:200]}))
