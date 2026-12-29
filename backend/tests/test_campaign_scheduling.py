from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import HTTPException

from app.integrations.meta import meta_cloud_client
from app.services import campaign_schedule as schedule
from app.services import whatsapp_message_service
from app.workers import campaign_worker


@pytest.mark.parametrize("value", [
    "2090-05-14T09:10", "2090-05-14T09:10:00-03:00", "2090-05-14T12:10:00Z",
    "2090-05-14T13:10:00+01:00",
])
def test_equivalent_instants_use_utc(value):
    assert schedule.parse_schedule(value) == datetime(2090, 5, 14, 12, 10)


@pytest.mark.parametrize("value,status", [
    ("2020-05-14T09:10", 400), ("2090-13-01T00:00", 422), ("bad", 422), ("2090-12-01", 422)
])
def test_invalid_or_past_schedule(value, status):
    with pytest.raises(HTTPException) as rejected:
        schedule.parse_schedule(value)
    assert rejected.value.status_code == status


def future():
    return SimpleNamespace(metadata_json={"field": 1}, scheduled_at=datetime(2090, 5, 14, 12, 10, 0, 1),
                           id="campaign", tenant_id="tenant", status="draft")


def test_schedule_never_rounds_down_and_hides_generation(monkeypatch):
    queue = MagicMock()
    queue.connection.ttl.return_value = 45
    monkeypatch.setattr(schedule, "get_queue", lambda *a, **kw: queue)
    campaign = future()
    schedule.publish(MagicMock(), campaign)
    assert campaign.status == "scheduled"
    queue.enqueue_at.assert_called_once_with(
        datetime(2090, 5, 14, 12, 10, 1, tzinfo=timezone.utc),
        schedule.TASK, "campaign", "tenant", campaign.metadata_json[schedule.GENERATION], job_timeout=600,
    )
    assert schedule.metadata(campaign.metadata_json) == {"field": 1}


@pytest.mark.parametrize("ttl", [-2, 10])
def test_unavailable_queue_or_scheduler_rolls_back(monkeypatch, ttl):
    queue = MagicMock()
    queue.connection.ttl.return_value = ttl
    queue.enqueue_at.side_effect = TimeoutError
    monkeypatch.setattr(schedule, "get_queue", lambda *a, **kw: queue)
    db = MagicMock()
    with pytest.raises(HTTPException) as error:
        schedule.publish(db, future())
    assert error.value.status_code == 503
    assert queue.enqueue_at.call_count == int(ttl > 0)
    db.rollback.assert_called_once()
    db.commit.assert_not_called()


@pytest.mark.parametrize("status,generation", [
    ("paused", "new"), ("cancelled", "new"), ("running", "old"), ("running", None),
])
def test_old_or_inactive_job_cannot_restart_dispatch(monkeypatch, status, generation):
    factory = MagicMock()
    db = factory.return_value.__enter__.return_value
    db.scalar.return_value = SimpleNamespace(status=status, metadata_json={schedule.GENERATION: "new"})
    monkeypatch.setattr(campaign_worker, "SessionLocal", factory)
    send = MagicMock()
    monkeypatch.setattr(campaign_worker, "send_template_message", send)
    campaign_worker.process_campaign("id", "tenant", generation)
    campaign_worker.process_campaign_recipient("rid", generation)
    db.commit.assert_not_called()
    send.assert_not_called()


@pytest.mark.parametrize("status", ["sent", "sending", "uncertain", "delivered"])
def test_recipient_claim_rejects_replay(monkeypatch, status):
    factory = MagicMock()
    db = factory.return_value.__enter__.return_value
    db.scalar.side_effect = [
        SimpleNamespace(id="campaign", status="running", metadata_json={schedule.GENERATION: "current"}),
        SimpleNamespace(status=status),
    ]
    monkeypatch.setattr(campaign_worker, "SessionLocal", factory)
    send = MagicMock()
    monkeypatch.setattr(campaign_worker, "send_template_message", send)
    campaign_worker.process_campaign_recipient("rid", "current")
    db.commit.assert_not_called()
    send.assert_not_called()


def test_template_response_lost_does_not_retry_either_http_layer(monkeypatch):
    db = MagicMock()
    provider = SimpleNamespace(access_token_encrypted="fixture", phone_number_id="line")
    template = SimpleNamespace(name="fixture", body_text="fixture")
    db.execute.return_value.scalars.return_value.first.side_effect = [provider, template]
    monkeypatch.setattr(meta_cloud_client, "check_circuit", lambda key: {})
    monkeypatch.setattr(meta_cloud_client, "record_failure", MagicMock())
    request = AsyncMock(side_effect=httpx.ReadTimeout("response lost"))
    monkeypatch.setattr(httpx.AsyncClient, "request", request)
    with pytest.raises(meta_cloud_client.MetaApiError):
        whatsapp_message_service.send_template_message(
            db, tenant_id="tenant", provider_id="provider", template_id="template",
            to="000", variables={}, single_attempt=True,
        )
    request.assert_awaited_once()
