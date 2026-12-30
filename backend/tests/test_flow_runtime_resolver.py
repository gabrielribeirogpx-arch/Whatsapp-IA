from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.models.flow import Flow
from app.services import flow_engine_service as service


class _DBStub:
    pass


def _build_flow(*, published: uuid.UUID | None, current: uuid.UUID | None) -> Flow:
    return Flow(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        name="runtime",
        published_version_id=published,
        current_version_id=current,
    )


def _version(nodes=None, edges=None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        nodes=nodes if nodes is not None else [{"id": "start", "type": "message", "data": {"isStart": True, "isFinal": True, "text": "Olá"}}],
        edges=edges if edges is not None else [],
    )


def test_runtime_prefers_published_version(monkeypatch):
    published_id = uuid.uuid4()
    current_id = uuid.uuid4()
    flow = _build_flow(published=published_id, current=current_id)
    published = _version()
    published.id = published_id

    monkeypatch.setattr(service, "resolve_flow", lambda **_: flow)
    monkeypatch.setattr(
        service,
        "_get_flow_version_by_id",
        lambda **kwargs: published if kwargs["version_id"] == published_id else None,
    )
    monkeypatch.setattr(service, "_get_latest_valid_flow_version", lambda **_: None)

    payload = service.resolve_runtime_flow_graph(db=_DBStub(), tenant_id=flow.tenant_id, flow_id=str(flow.id))
    assert payload["source"] == "published_version"
    assert payload["version_id"] == str(published.id)
    service.invalidate_flow_runtime_cache(flow.id)


def test_runtime_never_falls_back_to_a_draft_on_missing_publication(monkeypatch):
    flow = _build_flow(published=uuid.uuid4(), current=uuid.uuid4())
    monkeypatch.setattr(service, "resolve_flow", lambda **_: flow)
    monkeypatch.setattr(service, "_get_flow_version_by_id", lambda **_: None)
    monkeypatch.setattr(service, "_get_latest_valid_flow_version",
                        lambda **_: pytest.fail("a valid draft is not a published version"))
    with pytest.raises(HTTPException) as error:
        service.resolve_runtime_flow_graph(db=_DBStub(), tenant_id=flow.tenant_id, flow_id=str(flow.id))
    assert error.value.status_code == 409


def test_cached_publication_does_not_share_mutable_data(monkeypatch):
    published = _version()
    flow = _build_flow(published=published.id, current=uuid.uuid4())
    monkeypatch.setattr(service, "resolve_flow", lambda **_: flow)
    monkeypatch.setattr(service, "_get_flow_version_by_id", lambda **_: published)
    for _ in range(3):
        graph = service.resolve_runtime_flow_graph(db=_DBStub(), tenant_id=flow.tenant_id, flow_id=str(flow.id))
        assert graph["version_id"] == str(published.id)
        assert graph["nodes"][0]["data"]["text"] == "Olá"
        assert graph["edges"] == []
        graph["nodes"][0]["data"]["text"] = "simulação"
        graph["edges"].append({})
    assert published.nodes[0]["data"]["text"] == "Olá"
    assert published.edges == []
    service.invalidate_flow_runtime_cache(flow.id)


def test_runtime_accepts_structurally_valid_published_version_when_validation_has_no_errors(monkeypatch):
    published_id = uuid.uuid4()
    flow = _build_flow(published=published_id, current=uuid.uuid4())
    published = _version(nodes=[{"id": "start", "type": "message", "data": {"isStart": True, "text": "Fala!"}}], edges=[])

    published.id = published_id
    monkeypatch.setattr(service, "resolve_flow", lambda **_: flow)
    monkeypatch.setattr(service, "_get_flow_version_by_id", lambda **_: published)
    monkeypatch.setattr(service, "_get_latest_valid_flow_version", lambda **_: None)

    payload = service.resolve_runtime_flow_graph(db=_DBStub(), tenant_id=flow.tenant_id, flow_id=str(flow.id))
    assert payload["source"] == "published_version"
    assert payload["version_id"] == str(published.id)
    service.invalidate_flow_runtime_cache(flow.id)


def test_runtime_raises_for_published_version_without_start_node(monkeypatch):
    published_id = uuid.uuid4()
    flow = _build_flow(published=published_id, current=uuid.uuid4())
    published = _version(nodes=[{"id": "n1", "type": "message", "data": {"text": "sem start"}}], edges=[])

    published.id = published_id
    monkeypatch.setattr(service, "resolve_flow", lambda **_: flow)
    monkeypatch.setattr(service, "_get_flow_version_by_id", lambda **_: published)
    monkeypatch.setattr(service, "_get_latest_valid_flow_version", lambda **_: None)

    try:
        service.resolve_runtime_flow_graph(db=_DBStub(), tenant_id=flow.tenant_id, flow_id=str(flow.id))
        assert False, "Expected HTTPException"
    except Exception as exc:
        assert getattr(exc, "status_code", None) == 409
    service.invalidate_flow_runtime_cache(flow.id)


def test_runtime_version_lookup_scopes_flow_and_tenant():
    from sqlalchemy import create_engine
    from app.models.flow import FlowVersion

    flow = _build_flow(published=uuid.uuid4(), current=None)
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE flow_versions (id TEXT PRIMARY KEY, flow_id TEXT, tenant_id TEXT)")

        class Lookup:
            def execute(self, statement):
                # Execute the actual predicates, projecting only the identifier.
                return conn.execute(statement.with_only_columns(FlowVersion.id))

        for owner, scope, allowed in [
            (flow.id, flow.tenant_id, True), (flow.id, None, True),
            (flow.id, uuid.uuid4(), False), (uuid.uuid4(), flow.tenant_id, False),
        ]:
            version_id = uuid.uuid4()
            conn.exec_driver_sql("INSERT INTO flow_versions VALUES (?, ?, ?)",
                                 (version_id.hex, owner.hex, scope.hex if scope else None))
            found = service._get_flow_version_by_id(Lookup(), flow, version_id)
            assert found == (version_id if allowed else None)
