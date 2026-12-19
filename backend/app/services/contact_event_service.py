from __future__ import annotations

from datetime import datetime

from app.models.contact_event import ContactEvent
from app.services.contact_scoring_service import apply_event_score
from app.services.realtime_service import publish_contact_event


def register_contact_event(db, *, tenant_id, contact_id, event_type: str, title: str, description: str | None = None, metadata: dict | None = None, contact=None, publish=True):
    event = ContactEvent(tenant_id=tenant_id, contact_id=contact_id, type=event_type, title=title, description=description, metadata_json=metadata or {}, created_at=datetime.utcnow())
    db.add(event)
    if contact is not None:
        contact.last_interaction_at = datetime.utcnow()
        apply_event_score(contact, event_type)

    if publish:
        publish_contact_event(tenant_id=tenant_id, contact_id=contact_id, event=event)
    return event
