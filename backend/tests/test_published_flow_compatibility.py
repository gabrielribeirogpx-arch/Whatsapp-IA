"""Contracts across historical publications, callback delivery and the editor HTTP API."""

import json
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from app.flow_v2.contracts import FlowV2SessionStatus, RuntimeInput
from app.flow_v2.executor import FlowV2Executor
from app.flow_v2.node_executors import NodeExecutorRegistry
from app.flow_v2.node_registry import EXECUTABLE_NATIVE_NODE_TYPES, PUBLISHABLE_NODE_TYPES
from app.flow_v2.publish_service import FlowV2PublishService
from app.flow_v2.runtime_worker import FlowV2RuntimeWorker
from app.models import Conversation, Flow, FlowSession, FlowVersion, Tenant
from app.models.user import TenantUser
from app.routers import flows
from app.services.flow_runtime_selector import FlowRuntimeSelector, resolve_runtime_flow_for_conversation


@pytest.fixture
def database(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    # Render only this in-memory engine's DDL using SQLite column types.
    compiler = engine.dialect.type_compiler
    monkeypatch.setattr(compiler, "visit_JSONB", lambda *a, **kw: "JSON", raising=False)
    monkeypatch.setattr(compiler, "visit_UUID", lambda *a, **kw: "CHAR(32)", raising=False)
    tables = (
        "tenants", "tenant_users", "tenant_ai_settings", "audit_logs",
        "conversations", "contacts", "leads", "execution_traces",
        "flows", "flow_versions", "flow_nodes", "flow_edges", "flow_events",
        "flow_ai_executions", "flow_analytics_events", "flow_sessions",
        "flow_v2_sessions", "flow_v2_events", "flow_v2_idempotency_keys",
    )
    try:
        Base.metadata.create_all(engine, tables=[Base.metadata.tables[name] for name in tables])
        yield engine
    finally:
        engine.dispose()


def message_graph(node_id, text):
    return {
        "nodes": [{"id": node_id, "type": "message", "position": {"x": 0, "y": 0},
                   "data": {"content": text, "text": text, "isStart": True, "is_terminal": True}}],
        "edges": [],
    }


@pytest.mark.parametrize("handle,expected", [("left", "Primeira"), ("right", "Segunda")])
def test_callback_bound_to_historical_revision_resumes_after_republication(database, handle, expected):
    path = Path(__file__).with_name("fixtures") / "v2_published_choice_v1.json"
    original = json.loads(path.read_text(encoding="utf-8"))
    tenant_id, flow_id, old_id = uuid4(), uuid4(), uuid4()
    graph = message_graph("new-node", "Nova edição")
    with Session(database) as db:
        db.add(Tenant(id=tenant_id, name="Contrato", slug="contrato"))
        db.flush()
        flow = Flow(id=flow_id, tenant_id=tenant_id, name="Menu", runtime="v2",
                    nodes_json=graph["nodes"], edges_json=graph["edges"])
        db.add(flow)
        db.flush()
        old = FlowVersion(id=old_id, tenant_id=tenant_id, flow_id=flow_id, version=1,
                          snapshot=original, nodes=original["nodes"], edges=original["edges"],
                          v2_snapshot_hash=original["hash"], is_active=True, is_published=True)
        db.add(old)
        db.flush()
        flow.published_version_id = old_id
        db.commit()
        selector = FlowRuntimeSelector(runtime_worker=FlowV2RuntimeWorker())
        dispatch = selector.dispatch(db=db, flow=flow, tenant_id=tenant_id, phone="fixture-contact",
                                     message_text="Olá", input_message_id="first")
        assert dispatch.processed_by_v2
        first = dispatch.worker_result.runtime_output
        assert first.status == FlowV2SessionStatus.WAITING
        assert first.current_node_id == "menu"
        session_id = first.session_id
        db.commit()
        newer = FlowV2PublishService().publish_draft(db, tenant_id=tenant_id, flow_id=flow_id)
        assert newer.version.version == 2
        assert newer.active_version_id != old_id
        db.commit()

    # A new ORM session and executor process a callback explicitly bound to the prior revision.
    with Session(database) as db:
        event = RuntimeInput(tenant_id, old_id, "fixture-contact", input_message_id="reply",
                             metadata={"selected_row_id": handle})
        result = FlowV2Executor().handle_input(db, event)
        assert result.session_id == session_id
        assert result.status == FlowV2SessionStatus.COMPLETED
        assert [action.text for action in result.actions] == [expected]
        db.commit()
        persisted = db.get(FlowVersion, old_id)
        assert persisted.snapshot == original
        assert persisted.v2_snapshot_hash == original["hash"]


def test_editor_save_publish_simulate_uses_published_revision(database):
    tenant_id, flow_id = uuid4(), uuid4()
    actor = TenantUser(id=uuid4(), tenant_id=tenant_id, role="owner", full_name="Editor",
                       email="editor@example.invalid", password_hash="unused")
    with Session(database, expire_on_commit=False) as db:
        db.add(Tenant(id=tenant_id, name="Editor", slug="editor"))
        db.flush()
        db.add(actor)
        db.add(Flow(id=flow_id, tenant_id=tenant_id, name="Editorial", runtime="v2"))
        db.commit()

    app = FastAPI()
    app.include_router(flows.crud_router, prefix="/api/flows")

    def get_session():
        with Session(database) as db:
            yield db

    app.dependency_overrides[flows.get_db] = get_session
    app.dependency_overrides[flows.get_current_user] = lambda: actor
    url = f"/api/flows/{flow_id}"
    node_id = str(uuid4())
    with TestClient(app, headers={"X-Tenant-ID": str(tenant_id)}) as client:
        first_graph = message_graph(node_id, "Texto publicado")
        saved = client.put(url, json=first_graph)
        assert saved.status_code == 200, saved.text
        published = client.post(f"{url}/publish", json={})
        assert published.status_code == 200, published.text
        version = published.json()["version_id"]
        saved = client.put(url, json=message_graph(node_id, "Rascunho posterior"))
        assert saved.status_code == 200, saved.text
        assert saved.json()["current_version_id"] != version
        snapshot = client.get(f"{url}/published-snapshot")
        assert snapshot.status_code == 200, snapshot.text
        assert snapshot.json()["version_id"] == version
        assert snapshot.json()["nodes"][0]["data"]["content"] == "Texto publicado"
        simulation = client.post(f"{url}/simulate", json={"session_id": "editor-preview"})
        assert simulation.status_code == 200, simulation.text
        assert simulation.json()["reply"] == "Texto publicado"
        next_publication = client.post(f"{url}/publish", json={})
        assert next_publication.status_code == 200, next_publication.text
        assert next_publication.json()["version_id"] != version
        assert next_publication.json()["snapshot_hash"] != published.json()["snapshot_hash"]
        # A stale preview cannot execute the newly published graph at the old cursor.
        stale = client.post(f"{url}/simulate", json={"session_id": "editor-preview"})
        assert stale.status_code == 409
        assert stale.json()["detail"]["code"] == "SIMULATION_RESTART_REQUIRED"
        new_preview = client.post(f"{url}/simulate", json={"session_id": "next-preview"})
        assert new_preview.status_code == 200, new_preview.text
        assert new_preview.json()["reply"] == "Rascunho posterior"
    with Session(database) as db:
        preview = db.scalars(select(FlowSession).where(
            FlowSession.flow_id == flow_id, FlowSession.user_identifier == "simulator:editor-preview",
        )).one()
        assert preview.flow_version_id == UUID(version)


@pytest.mark.parametrize("alias,canonical", [
    ("cta_link", "cta_url"), ("aisystem", "ai_system"), ("ai_agent_system", "ai_system"),
    ("intelligent_calendar", "ai_system"), ("choice_dynamic", "choice"),
])
def test_persisted_executor_alias_selects_its_family(alias, canonical):
    registry = NodeExecutorRegistry(event_store=None, transition_resolver=None)
    assert type(registry.get(alias)) is type(registry.get(canonical))


def test_start_marker_and_native_executors_have_distinct_roles():
    registry = NodeExecutorRegistry(event_store=None, transition_resolver=None)
    assert "start" in PUBLISHABLE_NODE_TYPES
    assert "start" not in EXECUTABLE_NATIVE_NODE_TYPES
    with pytest.raises(RuntimeError, match="Unsupported Runtime V2 node type"):
        registry.get("start")
    published_types = {
        "message", "data_collection", "choice", "choice_dynamic", "condition", "delay",
        "action", "mcp_tool", "media", "cta_url", "ai_rag", "ai_response",
        "ai_classification", "ai_extraction", "ai_summary", "ai_agent", "ai_supervisor", "ai_system",
    }
    assert published_types <= EXECUTABLE_NATIVE_NODE_TYPES
    for node_type in published_types:
        assert callable(registry.get(node_type).execute)


def test_published_extraction_exposes_fields_to_following_message(database, monkeypatch):
    tenant_id, flow_id = uuid4(), uuid4()
    inputs = []

    def model_reply(db, tenant, messages, options):
        inputs.append((tenant, messages[-1]["content"]))
        return '{"data":{"color":"azul"},"missing_fields":[],"confidence":1}'

    monkeypatch.setattr("app.services.ai_structured_service.generate_answer_for_tenant", model_reply)
    graph = message_graph("answer", "Cor: {{ai.extraction.data.color}}")
    graph["nodes"][0]["data"]["isStart"] = False
    graph["nodes"].insert(0, {"id": "extract", "type": "ai_extraction", "data": {
        "isStart": True, "fields": [{"name": "color", "type": "string"}],
    }})
    graph["edges"] = [{"id": "next", "source": "extract", "target": "answer"}]
    with Session(database) as db:
        db.add(Tenant(id=tenant_id, name="Extração", slug="extracao"))
        db.flush()
        db.add(Flow(id=flow_id, tenant_id=tenant_id, name="Extração", runtime="v2",
                    nodes_json=graph["nodes"], edges_json=graph["edges"]))
        db.flush()
        publication = FlowV2PublishService().publish_draft(db, tenant_id=tenant_id, flow_id=flow_id)
        event = RuntimeInput(tenant_id, publication.active_version_id, "fixture-contact",
                             message_text="Escolho azul", input_message_id="extract-color")
        output = FlowV2Executor().handle_input(db, event)
        assert inputs == [(tenant_id, "Escolho azul")]
        assert output.status == FlowV2SessionStatus.COMPLETED
        assert [action.text for action in output.actions] == ["Cor: azul"]


def test_bound_legacy_flow_and_human_takeover_keep_their_precedence(database):
    tenant_id = uuid4()
    with Session(database) as db:
        db.add(Tenant(id=tenant_id, name="Atendimento", slug="atendimento"))
        db.flush()
        flow = Flow(tenant_id=tenant_id, name="Anterior", runtime="v1", is_active=True)
        draft = Flow(tenant_id=tenant_id, name="Novo", runtime="v2", is_active=False, priority=100)
        db.add_all([flow, draft])
        db.flush()
        conversation = Conversation(tenant_id=tenant_id, phone_number="fixture-contact",
                                    mode="flow", current_flow_id=flow.id)
        db.add(conversation)
        db.commit()

        route = dict(db=db, tenant_id=tenant_id, conversation=conversation, message_text="Continuar")
        selected = resolve_runtime_flow_for_conversation(**route)
        assert selected is flow
        selector = FlowRuntimeSelector(runtime_worker=FlowV2RuntimeWorker())
        dispatch = selector.dispatch(**route, flow=selected, phone=conversation.phone_number)
        assert dispatch.should_run_v1
        assert dispatch.worker_result is None

        conversation.mode = "human"
        db.commit()
        assert resolve_runtime_flow_for_conversation(**route) is None
        handoff = selector.dispatch(**route, flow=flow, phone=conversation.phone_number)
        assert handoff.automation_skipped
        assert not handoff.should_run_v1
        assert handoff.worker_result is None
