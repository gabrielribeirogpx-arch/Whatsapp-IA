"""HTTP contracts. PostgreSQL row locking is exercised separately."""
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.models import Conversation, Message, TenantUser
from app.models.inbox_sector import Membership, MenuEvent, Movement, Sector, Ticket
from app.routers import chat

BOARD = "/api/inbox/sectors"


@pytest.fixture
def pilot(monkeypatch):
    for flag in ("WAZZA_SECTOR_INBOX", "WAZZA_DISPATCH_AUTHORITY", "WAZZA_SEND_RECEIPTS"):
        monkeypatch.setenv(flag, "1")
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    monkeypatch.setattr(engine.dialect.type_compiler, "visit_JSONB", lambda *a, **kw: "JSON", raising=False)
    for model in (TenantUser, Conversation, Message, Sector, Membership, Ticket, Movement, MenuEvent):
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


def test_team_change_releases_to_human_queue_and_preserves_receipts(pilot):
    p = pilot
    ticket = p.move(0, "open", sector_id=p.a)
    claimed = p.move(1, "claim", ticket)
    endpoint = BOARD + "/" + p.a + "/members"
    team = {"expected": p.call(0)["teams"][p.a], "agents": [str(p.users[2].id)]}
    assert not p.call(1)["teams"]
    p.call(1, endpoint, team, 403, method="PUT")
    p.call(4, endpoint, team, 404, method="PUT")
    for invalid in ([], [str(p.users[4].id)], [str(p.users[5].id)], [str(p.users[6].id)]):
        p.call(0, endpoint, dict(team, agents=invalid), 422, method="PUT")
    assert p.call(0, endpoint, team, method="PUT") == {"released": 1}
    p.call(0, endpoint, team, 409, method="PUT")
    assert not p.call(1)["tickets"]
    assert not p.call(1, f"/api/messages/conversation/{p.cid}")
    p.move(1, "close", claimed, 404)
    next_ticket = p.call(2)["tickets"][0]
    assert next_ticket["protocol"] == ticket["protocol"] and next_ticket["owner"] is None
    assert next_ticket["revision"] == claimed["revision"] + 1
    history = p.call(2, "/api/inbox/tickets/" + ticket["protocol"] + "/history")
    assert "revogação" in history[-1]["reason"]
    assert history[-1]["actor"] == str(p.users[0].id)
    p.move(2, "claim", next_ticket)
    with Session(p.engine) as db:
        c = db.get(Conversation, p.cid)
        assert c.mode == "human" and c.assigned_user_id == p.users[2].id


def test_old_screen_cannot_reply_after_round_trip(pilot):
    p = pilot
    ticket = p.move(0, "open", sector_id=p.a)
    first = p.move(1, "claim", ticket)
    moved = p.move(1, "transfer", first, sector_id=p.b, reason="Encaminhar")
    other = p.move(3, "claim", moved)
    back = p.move(3, "transfer", other, sector_id=p.a, reason="Devolver")
    current = p.move(1, "claim", back)
    path = f"/api/inbox/conversations/{p.cid}/outbound/{uuid4()}?protocol={ticket['protocol']}&revision="
    p.call(1, path + str(first["revision"]), code=409)
    p.call(2, path + str(current["revision"]), code=403)
    p.call(4, path + str(current["revision"]), code=404)
    with Session(p.engine) as db:
        c = db.get(Conversation, p.cid)
        from app.routers import sector_inbox
        from fastapi import HTTPException
        with pytest.raises(HTTPException) as error:
            sector_inbox.check_sender(db, p.users[1], c, None, None)
        assert error.value.status_code == 409
        sector_inbox.check_sender(db, p.users[1], c, db.query(Ticket).one().protocol, current["revision"])


@pytest.mark.parametrize("status", ["queued", b"started", b"scheduled", "deferred"])
def test_receipt_observation_never_enqueues(monkeypatch, status):
    from app.services import inbox_intent

    actor = uuid4()
    row = SimpleNamespace(state="unknown", delivery_state=None, history_hold_reason=None, superseded_at=None,
                          mode="human", epoch=4, dispatch_epoch=4, assigned_user_id=actor)
    reads = []
    monkeypatch.setattr(inbox_intent, "origin", lambda *args: row)
    redis = SimpleNamespace(hget=lambda key, field: reads.append(field) or status)
    monkeypatch.setattr(inbox_intent.queue, "get_queue", lambda **kw: SimpleNamespace(connection=redis))
    ids = (None, uuid4(), uuid4(), actor, uuid4())
    assert inbox_intent.inspect_state(*ids) == "reconciling"
    assert not reads
    row.state = "ready"
    assert inbox_intent.inspect_state(*ids) == "queued"
    assert reads == ["status"]
    row.dispatch_epoch = 5
    assert inbox_intent.inspect_state(*ids) == "superseded"
    row.state = "accepted"
    row.delivery_state = "delivered"
    assert inbox_intent.inspect_state(*ids) == "delivered"
    assert reads == ["status"]


def test_calendar_scope_holiday_and_fifo_without_dispatch(pilot, monkeypatch):
    from datetime import datetime, timezone
    from app.routers import sector_inbox

    p = pilot
    # Friday evening UTC, Friday after closing in Brasilia. Monday is a holiday.
    monkeypatch.setattr(sector_inbox, "now", lambda: datetime(2026, 9, 4, 22, tzinfo=timezone.utc))
    url = BOARD + "/" + p.a + "/calendar"
    body = dict(revision=0, weekdays=[0, 1, 2, 3, 4], start="09:00", end="17:00",
                holidays=["2026-09-07"], minutes=20, away="Voltamos no próximo dia útil.")
    p.call(1, url, body, 403, method="PUT")
    p.call(4, url, body, 404, method="PUT")
    for invalid in (dict(start="17:00"), dict(weekdays=[7]), dict(holidays=["2026-02-30"]), dict(minutes=0)):
        p.call(0, url, {**body, **invalid}, 422, method="PUT")
    assert p.call(0, url, body, method="PUT") == {"revision": 1}
    p.call(0, url, body, 409, method="PUT")
    assert p.call(4)["calendars"] == p.call(1)["calendars"] == {}
    assert p.call(0)["calendars"][p.a]["revision"] == 1
    first = p.move(0, "open", sector_id=p.a)
    second = uuid4()
    with Session(p.engine) as db:
        db.add(Conversation(tenant_id=p.users[0].tenant_id, id=second, phone_number="5511999991001"))
        db.commit()
    p.call(0, f"/api/inbox/conversations/{second}/actions",
           dict(kind="open", sector_id=p.a, revision=0, operation_id=str(uuid4())))
    a, b = p.call(2)["tickets"]
    assert a["outside"] and a["position"] == 1 and b["position"] == 2
    assert a["protocol"] == first["protocol"] and a["protocol"] in a["preview"]
    assert a["estimate"] == "2026-09-08T09:00:00-03:00"
    assert b["estimate"] == "2026-09-08T09:20:00-03:00"
    p.move(1, "claim", first)
    a, b = p.call(2)["tickets"]
    assert a["position"] is None and "preview" not in a and b["position"] == 1
    with Session(p.engine) as db:
        assert db.query(Message).filter(Message.from_me.is_(True)).count() == 0


def test_sector_calendar_boundary_and_carry():
    from datetime import datetime, timezone
    from app.services.sector_calendar import Calendar, next_slot

    schedule = Calendar(revision=0, weekdays=[0, 1, 2, 3, 4], start="09:00", end="17:00",
                        holidays=[], minutes=20, away="Fechado")
    instant = datetime(2026, 9, 4, 19, 50, tzinfo=timezone.utc)
    assert next_slot(schedule, instant, 0) == instant
    assert next_slot(schedule, instant, 10).isoformat() == "2026-09-07T09:00:00-03:00"
    assert next_slot(schedule, instant, 20).isoformat() == "2026-09-07T09:10:00-03:00"
    assert next_slot(schedule, instant.replace(hour=20, minute=0), 0).isoformat() == "2026-09-07T09:00:00-03:00"


def test_sector_survey_report_requires_both_membership_and_management(pilot):
    p = pilot
    url = f"{BOARD}/{p.a}/satisfaction?start=2027-01-01&end=2027-01-31"
    for actor in (0, 1, 3, 4):
        p.call(actor, url, code=403)
    linked = p.sector(0, "Escuta", [0])["id"]
    for start, end in [("2027-01-02", "2027-01-01"), ("2027-01-01", "2028-01-02")]:
        p.call(0, f"{BOARD}/{linked}/satisfaction?start={start}&end={end}", code=422)


def test_sector_survey_preview_requires_closure_scope_and_direct_capture(pilot, monkeypatch):
    monkeypatch.setenv("WAZZA_WEBHOOK_CAPTURE_MODE", "off")
    p = pilot
    opened = p.move(0, "open", sector_id=p.a)
    claimed = p.move(1, "claim", opened)
    url = "/api/inbox/tickets/" + claimed["protocol"] + "/survey"
    p.call(1, url, code=404)
    p.move(1, "close", claimed)
    p.call(3, url, code=404)
    p.call(4, url, code=404)
    assert p.call(1, url) == {"preview": None}
    with Session(p.engine) as db:
        assert db.get(Conversation, p.cid).mode == "human"
        assert db.query(Message).filter(Message.from_me.is_(True)).count() == 0


def test_contact_movement_readable_without_active_menu_only_by_queue_member(pilot):
    p = pilot
    with Session(p.engine) as db:
        ticket = Ticket(protocol=uuid4(), tenant_id=p.users[0].tenant_id, conversation_id=p.cid,
                        sector_id=UUID(p.a), revision=1)
        db.add(ticket)
        db.flush()
        db.add(MenuEvent(receipt=1, menu=1, tenant_id=ticket.tenant_id, sector_id=ticket.sector_id,
                         protocol=ticket.protocol, revision=1, message_id=db.query(Message).filter_by(
                             conversation_id=p.cid).one().id, reason="Escolha do contato"))
        url = f"/api/inbox/tickets/{ticket.protocol}/history"
        db.commit()
    assert not p.call(1)["menu_enabled"]
    result = p.call(1, url)
    assert len(result) == 1 and result[0]["kind"] == "menu" and result[0]["actor"] is None
    for i in (3, 4):
        p.call(i, url, code=404)


def test_sector_inbox_pages_authorized_rows_preserving_rank(pilot):
    p = pilot
    tenant = p.users[1].tenant_id
    with Session(p.engine) as db:
        for n in range(102):
            cid = uuid4()
            db.add(Conversation(id=cid,tenant_id=tenant,phone_number=f"551199900{n:04}",mode="human"))
            db.add(Ticket(tenant_id=tenant,conversation_id=cid,sector_id=UUID(p.a)))
        db.commit()
    first = p.call(1, BOARD+"?page=1")
    last = p.call(1, BOARD+"?page=2&sector="+p.a)
    assert first["more"] and not last["more"]
    rows = first["tickets"] + last["tickets"]
    assert [r["position"] for r in rows] == list(range(1,103))
    assert len({r["protocol"] for r in rows}) == 102
    assert not p.call(3,BOARD+"?page=1&sector="+p.a)["tickets"]
    assert not p.call(4,BOARD+"?page=1&sector="+p.a)["tickets"]
    p.call(1,BOARD+"?page=0",code=422)
