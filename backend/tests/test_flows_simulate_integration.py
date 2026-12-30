from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from unittest.mock import Mock
from fastapi.testclient import TestClient

from app.database import get_db
from app.routers import flows


class _DummyDb:
    def query(self, model):
        assert model is flows.FlowSession
        return SimpleNamespace(filter=lambda *_: SimpleNamespace(first=lambda: None))

    def add(self, session):
        assert session.context["simulator"] and session.flow_version_id == "published-1"

    def commit(self):
        pass


class _FakeFlow:
    id = "flow-1"
    tenant_id = "tenant-1"


def _override_get_db():
    yield _DummyDb()


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(flows.crud_router, prefix="/api/flows")
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[flows.get_current_user] = lambda: SimpleNamespace(
        id="editor", tenant_id="tenant-1", role="viewer"
    )
    return app


def _published(snapshot):
    return SimpleNamespace(id="published-1", snapshot=snapshot)


def test_post_simulate_contract_response_without_transition(monkeypatch):
    monkeypatch.setattr(flows, "_resolve_tenant_header", lambda _: "tenant-1")
    monkeypatch.setattr(flows, "_get_flow_by_identifier", lambda **kwargs: _FakeFlow())
    monkeypatch.setattr(
        flows,
        "_get_published_version_for_simulation",
        lambda **kwargs: _published({
            "nodes": [
                {
                    "id": "start",
                    "type": "message",
                    "data": {"isStart": True, "isFinal": True, "text": "Olá"},
                }
            ],
            "edges": [],
        }),
    )

    client = TestClient(_build_test_app())
    response = client.post(
        "/api/flows/flow-1/simulate",
        headers={"X-Tenant-ID": "00000000-0000-0000-0000-000000000001"},
        json={},
    )

    assert response.status_code == 200
    assert response.json() == {
        "success": True,
        "reply": "Olá",
        "ok": True,
        "session_id": "default",
        "messages": ["Olá"],
        "message": {"text": "Olá"},
        "warnings": [],
        "current_node_id": "start",
        "next_node_id": None,
        "selected_edge": None,
    }


def test_post_simulate_does_not_send_whatsapp_and_returns_only_simulation_json(monkeypatch):
    monkeypatch.setattr(flows, "_resolve_tenant_header", lambda _: "tenant-1")
    monkeypatch.setattr(flows, "_get_flow_by_identifier", lambda **kwargs: _FakeFlow())
    monkeypatch.setattr(
        flows,
        "_get_published_version_for_simulation",
        lambda **kwargs: _published({
            "nodes": [
                {
                    "id": "start",
                    "type": "message",
                    "data": {"isStart": True, "isFinal": True, "text": "Simulação"},
                }
            ],
            "edges": [],
        }),
    )

    blocked_send = Mock(side_effect=AssertionError("Função de envio WhatsApp não deve ser chamada em /simulate"))
    monkeypatch.setattr("app.services.whatsapp_service.send_whatsapp_message", blocked_send)
    monkeypatch.setattr("app.services.whatsapp_service.send_whatsapp_message_simple", blocked_send)
    monkeypatch.setattr("app.services.whatsapp_service.send_whatsapp_message_cloud", blocked_send)

    client = TestClient(_build_test_app())
    response = client.post(
        "/api/flows/flow-1/simulate",
        headers={"X-Tenant-ID": "00000000-0000-0000-0000-000000000001"},
        json={"message": "oi"},
    )

    assert response.status_code == 200
    assert blocked_send.call_count == 0
    assert response.headers["content-type"].startswith("application/json")
    assert response.json() == {
        "success": True,
        "reply": "Simulação",
        "ok": True,
        "session_id": "default",
        "messages": ["Simulação"],
        "message": {"text": "Simulação"},
        "warnings": [],
        "current_node_id": "start",
        "next_node_id": None,
        "selected_edge": None,
    }


def test_post_simulate_loads_published_graph_with_required_flow_id(monkeypatch):
    monkeypatch.setattr(flows, "_resolve_tenant_header", lambda _: "tenant-1")
    monkeypatch.setattr(flows, "_get_flow_by_identifier", lambda **kwargs: _FakeFlow())

    captured = {}

    def _fake_published(*, db, flow):
        captured["db"] = db
        captured["tenant_id"] = flow.tenant_id
        captured["flow_id"] = flow.id
        return _published({
            "nodes": [
                {
                    "id": "start",
                    "type": "message",
                    "data": {"isStart": True, "isFinal": True, "text": "Olá"},
                }
            ],
            "edges": [],
        })

    monkeypatch.setattr(flows, "_get_published_version_for_simulation", _fake_published)
    monkeypatch.setattr(flows, "get_flow_graph", Mock(side_effect=AssertionError("no draft graph")))

    client = TestClient(_build_test_app())
    response = client.post(
        "/api/flows/flow-1/simulate",
        headers={"X-Tenant-ID": "00000000-0000-0000-0000-000000000001"},
        json={"message": "oi"},
    )

    assert response.status_code == 200
    assert captured["flow_id"] == "flow-1"
    assert captured["tenant_id"] == "tenant-1"


def test_post_simulate_auto_continues_message_delay_message_until_condition(monkeypatch):
    monkeypatch.setattr(flows, "_resolve_tenant_header", lambda _: "tenant-1")
    monkeypatch.setattr(flows, "_get_flow_by_identifier", lambda **kwargs: _FakeFlow())
    monkeypatch.setattr(
        flows,
        "_get_published_version_for_simulation",
        lambda **kwargs: _published({
            "nodes": [
                {"id": "start", "type": "condition", "data": {"isStart": True, "condition": "sim"}},
                {"id": "d1", "type": "delay", "data": {"seconds": 2}},
                {"id": "m1", "type": "message", "data": {"text": "Message A"}},
                {"id": "d2", "type": "delay", "data": {"seconds": 2}},
                {"id": "m2", "type": "message", "data": {"text": "Message B"}},
                {"id": "c2", "type": "condition", "data": {"condition": "ok"}},
            ],
            "edges": [
                {"source": "start", "target": "d1", "sourceHandle": "true"},
                {"source": "start", "target": "m2", "sourceHandle": "false"},
                {"source": "c2", "target": "m1", "sourceHandle": "true"},
                {"source": "c2", "target": "m2", "sourceHandle": "false"},
                {"source": "d1", "target": "m1", "sourceHandle": "default"},
                {"source": "m1", "target": "d2", "sourceHandle": "default"},
                {"source": "d2", "target": "m2", "sourceHandle": "default"},
                {"source": "m2", "target": "c2", "sourceHandle": "default"},
            ],
        }),
    )

    client = TestClient(_build_test_app())
    response = client.post(
        "/api/flows/flow-1/simulate",
        headers={"X-Tenant-ID": "00000000-0000-0000-0000-000000000001"},
        json={"session_id": "s1", "message": "sim"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["reply"] == "Message A\n\nMessage B"
    assert payload["next_node_id"] == "c2"
