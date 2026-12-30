"""Campaign dates are stored as naive UTC. Only the API interprets local wall time."""
import math
from datetime import datetime, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from rq.scheduler import RQScheduler

from app.services.queue import get_queue

GENERATION = "_campaign_generation"
TASK = "app.workers.campaign_worker.process_campaign"


def parse_schedule(value):
    if value is None or value == "":
        return None
    try:
        if not isinstance(value, str) or ("T" not in value and " " not in value):
            raise ValueError
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=ZoneInfo("America/Sao_Paulo"))
        utc = instant.astimezone(timezone.utc).replace(tzinfo=None)
    except (TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(422, "Horário de campanha inválido") from exc
    if utc <= datetime.utcnow():
        raise HTTPException(400, "Agendamento deve estar no futuro")
    return utc


def metadata(values):
    return {k: v for k, v in values.items() if k != GENERATION} if isinstance(values, dict) else {}


def publish(db, campaign, *, commit=True):
    """Caller owns the campaign row lock. Rolled-back publications cannot match."""
    generation = str(uuid4())
    campaign.metadata_json = {**metadata(campaign.metadata_json), GENERATION: generation}
    now = datetime.utcnow()
    future = campaign.scheduled_at and campaign.scheduled_at > now
    if campaign.status == "draft" and campaign.scheduled_at and not future:
        raise HTTPException(400, "Reagende a campanha para um horário futuro")
    campaign.status = "scheduled" if future else "running"
    if not future:
        campaign.started_at = campaign.started_at or now
    campaign.updated_at = now
    db.flush()
    args = (TASK, str(campaign.id), str(campaign.tenant_id), generation)
    try:
        queue = get_queue("normal", timeout=3)
        if future:
            if queue.connection.ttl(RQScheduler.get_locking_key(queue.name)) <= 0:
                raise RuntimeError("scheduler unavailable")
            # RQ 1.16 stores whole seconds. Never round down into an early send.
            stamp = math.ceil(campaign.scheduled_at.replace(tzinfo=timezone.utc).timestamp())
            queue.enqueue_at(datetime.fromtimestamp(stamp, timezone.utc), *args, job_timeout=600)
        else:
            queue.enqueue(*args, job_timeout=600)
    except Exception as exc:
        db.rollback()
        raise HTTPException(503, "Fila indisponível. A campanha não foi iniciada.") from exc
    if commit:
        db.commit()
        db.refresh(campaign)
