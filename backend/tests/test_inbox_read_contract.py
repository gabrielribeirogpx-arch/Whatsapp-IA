"""Inbox HTTP read contracts with synthetic, isolated workspaces."""
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.models import Conversation, Message
from app.routers import chat


@pytest.fixture
def inbox(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    compiler = engine.dialect.type_compiler
    monkeypatch.setattr(compiler, "visit_JSONB", lambda *a, **kw: "JSON", raising=False)
    for model in (Conversation, Message):
        model.__table__.create(engine)
    app = FastAPI()
    for prefix in ("/api", "/api/api"):
        app.include_router(chat.router, prefix=prefix)
    tenant = SimpleNamespace(id=uuid4())
    actor = SimpleNamespace(tenant_id=tenant.id)
    other = uuid4()
    own = uuid4()
    with Session(engine) as db:
        for scope, conversation, label in ((tenant.id, own, "local"), (other, uuid4(), "outra")):
            db.add(Conversation(id=conversation, tenant_id=scope, phone_number="5511999991000"))
            db.flush()
            db.add(Message(tenant_id=scope, conversation_id=conversation, text=label, from_me=False))
        # Simulate an inconsistent historical row. The preview and the
        # history must apply the same scope, even for a matching parent ID.
        db.add(Message(tenant_id=other, conversation_id=own, text="inconsistente", from_me=False))
        db.commit()

    def db_session():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[chat.get_db] = db_session
    app.dependency_overrides[chat.get_current_tenant] = lambda: tenant
    app.dependency_overrides[chat.get_current_user] = lambda: actor
    try:
        yield app, actor, own
    finally:
        engine.dispose()


@pytest.mark.parametrize("prefix", ["/api", "/api/api"])
def test_history_matches_preview_for_same_phone_in_two_workspaces(inbox, prefix):
    app, actor, own = inbox
    with TestClient(app) as client:
        response = client.get(prefix + "/conversations")
        assert response.status_code == 200
        assert [(c["id"], c["last_message"]) for c in response.json()] == [(str(own), "local")]
        assert client.get(prefix + "/conversations?limit=0").status_code == 422
        for suffix in ("conversation/" + str(own), "5511999991000"):
            history = client.get(prefix + "/messages/" + suffix)
            assert history.status_code == 200
            assert [m["content"] for m in history.json()] == ["local"]
        actor.tenant_id = uuid4()
        assert client.get(prefix + "/conversations").status_code == 404
        assert client.get(prefix + "/messages/conversation/" + str(own)).status_code == 404
        del app.dependency_overrides[chat.get_current_user]
        assert client.get(prefix + "/conversations").status_code == 401


def test_storage_failure_is_distinct_from_empty_inbox(inbox, caplog):
    app, _, _ = inbox

    class Unavailable:
        def execute(self, statement):
            raise OperationalError("fixture-sql", {}, Exception("fixture-unavailable"))

    app.dependency_overrides[chat.get_db] = Unavailable
    response = TestClient(app).get("/api/conversations")
    assert response.status_code == 503
    assert "event=inbox_read_failed" in caplog.text
    for detail in ("fixture-sql", "fixture-unavailable"):
        assert detail not in response.text + caplog.text
