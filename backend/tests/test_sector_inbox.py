"""HTTP contracts. PostgreSQL row locking is exercised separately."""
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.models import Conversation, Message, TenantUser
from app.models.inbox_sector import Membership, Movement, Sector, Ticket
from app.routers import chat

BOARD = "/api/inbox/sectors"


@pytest.fixture
def pilot(monkeypatch):
    for flag in ("WAZZA_SECTOR_INBOX", "WAZZA_DISPATCH_AUTHORITY", "WAZZA_SEND_RECEIPTS"):
        monkeypatch.setenv(flag, "1")
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    monkeypatch.setattr(engine.dialect.type_compiler, "visit_JSONB", lambda *a, **kw: "JSON", raising=False)
    for model in (TenantUser, Conversation, Message, Sector, Membership, Ticket, Movement):
        model.__table__.create(engine)
    tenant, other, cid = uuid4(), uuid4(), uuid4()
    with Session(engine, expire_on_commit=False) as db:
        users = [TenantUser(tenant_id=other if i == 4 else tenant, role=role,
                            full_name=f"Agente {i}", email=f"agent{i}@example.invalid",
                            password_hash="unused", status="inactive" if i == 6 else "active")
                 for i, role in enumerate(("owner", "member", "member", "member", "owner", "viewer", "member"))]
        db.add_all(users)
        for scope, key in ((tenant, cid), (other, uuid4())):
            db.add(Conversation(id=key, tenant_id=scope, phone_number="5511999991000", mode="bot"))
            db.flush()
            db.add(Message(tenant_id=scope, conversation_id=key, text="Teste", from_me=False))
        db.commit()

    def session():
        with Session(engine) as db:
            yield db

    app = FastAPI()
    app.include_router(chat.router, prefix="/api")
    app.dependency_overrides[chat.get_db] = session
    actor = users[0]
    app.dependency_overrides[chat.get_current_user] = lambda: actor
    app.dependency_overrides[chat.get_current_tenant] = lambda: SimpleNamespace(id=actor.tenant_id)
    with TestClient(app) as client:
        def call(i, path=BOARD, payload=None, code=200, method=None):
            nonlocal actor
            actor = users[i]
            response = client.request(method or ("GET" if payload is None else "POST"), path, json=payload)
            assert response.status_code == code, response.text
            return response.json()

        def sector(i, name, members, code=201):
            return call(i, BOARD, {"name": name, "agents": [str(users[j].id) for j in members]}, code)

        a = sector(0, "Triagem", [1, 2])["id"]
        b = sector(0, "Suporte", [3])["id"]

        def move(i, kind, previous=None, code=200, **fields):
            return call(i, f"/api/inbox/conversations/{cid}/actions", {
                "kind": kind, "operation_id": str(uuid4()), "revision": previous["revision"] if previous else 0,
                "protocol": previous["protocol"] if previous else None, **fields,
            }, code)

        yield SimpleNamespace(engine=engine, users=users, cid=cid, call=call, sector=sector, move=move, a=a, b=b)
    engine.dispose()


def test_membership_permissions_and_isolation(pilot):
    p = pilot
    for target in (4, 5, 6):
        p.sector(0, "Inválido", [1, target], 422)
    p.sector(1, "Outro", [1], 403)
    for i in (5, 6):
        p.call(i, code=403)
    p.move(1, "open", sector_id=p.a, code=403)
    p.move(4, "open", sector_id=p.a, code=404)
    assert p.call(4)["sectors"] == []
    assert p.call(0)["triage"][0]["id"] == str(p.cid)
    opened = p.move(0, "open", sector_id=p.a)
    for i in (0, 3, 4):
        assert not p.call(i)["tickets"]
        assert not p.call(i, f"/api/messages/conversation/{p.cid}")
        p.call(i, "/api/inbox/tickets/" + opened["protocol"] + "/history", code=404)
    assert p.call(3, "/api/conversations") == []
    p.move(3, "claim", opened, 404)
    p.call(1, f"/api/conversations/{p.cid}/mode?mode=bot", code=409, method="PATCH")


def test_revision_transfer_replay_and_protocol_lifecycle(pilot):
    p = pilot
    initial = p.move(0, "open", sector_id=p.a)
    p.move(0, "open", sector_id=p.a, code=409)
    claimed = p.move(1, "claim", initial)
    p.move(2, "claim", initial, 409)
    p.move(2, "transfer", claimed, 403, sector_id=p.b, reason="Teste")
    p.move(1, "transfer", claimed, 422, sector_id=p.b, reason="  ")
    command = dict(sector_id=p.b, reason="Revisar", operation_id=str(uuid4()))
    moved = p.move(1, "transfer", claimed, **command)
    assert p.call(1)["tickets"] == [] and p.call(1, "/api/messages/5511999991000") == []
    assert p.call(3)["tickets"][0]["owner"] is None
    assert p.call(3, f"/api/messages/conversation/{p.cid}")[0]["content"] == "Teste"
    new = p.move(3, "claim", moved)
    assert p.move(1, "transfer", claimed, **command) == moved
    p.move(1, "transfer", claimed, 409, **dict(command, reason="Outro"))
    assert new["protocol"] == initial["protocol"]
    history = p.call(3, "/api/inbox/tickets/" + new["protocol"] + "/history")
    assert [h["kind"] for h in history] == ["open", "claim", "transfer", "claim"]
    assert history[2]["reason"] == "Revisar"
    with Session(p.engine) as db:
        c = db.get(Conversation, p.cid)
        assert c.mode == "human" and c.assigned_user_id == p.users[3].id
    p.move(3, "close", new)
    assert p.move(0, "open", sector_id=p.b)["protocol"] != initial["protocol"]
    p.move(3, "claim", moved, 404)


def test_pilot_requires_dispatch_protection(pilot, monkeypatch):
    monkeypatch.delenv("WAZZA_SECTOR_INBOX")
    pilot.call(1, code=404)
    monkeypatch.setenv("WAZZA_SECTOR_INBOX", "1")
    monkeypatch.setenv("WAZZA_SEND_RECEIPTS", "0")
    pilot.call(1, code=503)
