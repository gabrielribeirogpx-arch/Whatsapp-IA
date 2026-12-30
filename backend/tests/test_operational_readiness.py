import logging
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.observability import readiness


@pytest.fixture
def checks(monkeypatch):
    redis = MagicMock()
    monkeypatch.setattr(readiness, "_redis", lambda: redis)
    monkeypatch.setattr(readiness, "check_database_revision", lambda: {"at_head": True})
    from app.main import app
    return TestClient(app), redis.__enter__.return_value


def test_live_is_independent_of_database_head_and_redis(checks, monkeypatch, caplog):
    client, redis = checks
    redis.ping.return_value = True
    assert client.get("/health/ready").status_code == 200
    redis.ping.side_effect = ConnectionError("sensitive-test-value")
    assert client.get("/health/ready").status_code == 503
    monkeypatch.setattr(readiness, "check_database_revision", lambda: {"at_head": False})
    response = client.get("/health/ready")
    assert response.status_code == 503
    assert "component=schema" in caplog.text
    assert "sensitive-test-value" not in caplog.text + response.text
    assert client.get("/health").json() == {"status": "ok"}


@pytest.mark.parametrize("lease,overdue,status", [(15, 0, 200), (-2, 0, 503), (30, 1, 503)])
def test_scheduler_lease_and_backlog(checks, lease, overdue, status):
    client, redis = checks
    pipe = redis.pipeline.return_value
    pipe.execute.return_value = [lease, overdue]
    assert client.get("/health/ready/scheduler").status_code == status
    pipe.ttl.assert_called_once_with("rq:scheduler-lock:normal")
    assert pipe.zcount.call_args.args[0] == "rq:scheduled:normal"
    assert [c[0] for c in pipe.method_calls] == ["ttl", "zcount", "execute"]


def test_log_uses_route_template_and_never_raw_target(caplog):
    app = FastAPI()
    app.add_middleware(readiness.HTTPFailureEvents)

    @app.get("/api/items/{item}")
    def reject(item: str):
        raise HTTPException(400)

    caplog.set_level(logging.WARNING, logger=readiness.__name__)
    client = TestClient(app)
    assert client.get("/api/items/private-example?query=private-example").status_code == 400
    assert client.get("/private-example").status_code == 404
    events = [r.getMessage() for r in caplog.records if r.name == readiness.__name__]
    assert events == [
        "event=http_failure status=400 family=api route=/api/items/{item}",
        "event=http_failure status=404 family=other route=unmatched",
    ]
