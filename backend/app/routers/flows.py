from __future__ import annotations

import uuid
import logging
import copy
import traceback
import asyncio
import hashlib
import json
import re
from contextlib import nullcontext
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from app.schemas.flow import FlowUpdate
from sqlalchemy import String, cast, func, inspect, or_, select, text
from sqlalchemy.orm import Session
from sqlalchemy.orm import load_only

from app.database import get_db
from app.core.redis_client import get_redis_client
from app.models import Conversation, Flow, FlowEdge, FlowEvent, FlowExecution, FlowNode, FlowSession, FlowStep, FlowVersion, Tenant, TenantUser
from app.models.flow_session import set_current_node_id
from app.services.flow_analytics_service import PERIODS, get_flow_analytics, get_flow_list_metrics, resolve_analytics_period
from app.services.audit_service import write_audit_log
from app.routers.account import get_current_user
from app.security.workspace_rbac import WorkspacePermission, require_same_tenant
from app.services.administrative_audit import require_administrative_permission
from app.services.flow_engine_service import (
    get_flow_for_builder,
    get_flow_graph,
    invalidate_flow_runtime_cache,
    apply_flow_version_snapshot_metadata,
    resolve_runtime_flow_graph,
    resolve_flow,
    save_flow_graph,
    validate_flow as validate_flow_definition,
    validate_flow_graph,
)
from app.services.flow_runtime_service import execute_node_chain_until_reply
from app.services.flow_session_service import FlowSessionService
from app.services.flow_service import FlowService, create_flow, delete_flow, duplicate_flow, get_flow, get_flows, update_flow
from app.services.flow_activation_service import activate_flow_exclusively, deactivate_tenant_flows_exclusively
from app.services.flow_validation import validate_builder_graph
from app.services.flow_export_service import FlowExportError, build_flow_export, safe_export_filename
from app.services.runtime_flow_diagnostics import assert_flow_matches_whatsapp_tenant
from app.services.delay_queue_service import clear_delays_for_runtime_reset
from app.flow_v2.delay_contract import normalize_delay_nodes
from app.flow_v2.publisher import FlowV2PublishError, FlowV2Publisher, _expand_ai_systems_for_runtime

router = APIRouter()
crud_router = APIRouter(tags=["flows-crud"])
logger = logging.getLogger(__name__)
logger.info("[FLOW API] carregada")


def _flow_permission_dependency(permission: WorkspacePermission):
    """Build the shared authenticated, tenant-bound RBAC boundary for Flow routes."""
    def dependency(
        request: Request,
        db: Session = Depends(get_db),
        current_user: TenantUser = Depends(get_current_user),
    ) -> TenantUser:
        path_tenant_id = request.path_params.get("tenant_id")
        if path_tenant_id is not None:
            require_same_tenant(current_user, path_tenant_id)
        require_administrative_permission(
            db,
            current_user,
            permission,
            request=request,
            action=request.url.path,
            resource_type="flow",
            resource_id=request.path_params.get("flow_id"),
        )
        return current_user

    return dependency


require_flow_view = _flow_permission_dependency(WorkspacePermission.VIEW_FLOWS)
require_flow_manage = _flow_permission_dependency(WorkspacePermission.MANAGE_FLOWS)
require_flow_publish = _flow_permission_dependency(WorkspacePermission.PUBLISH_FLOWS)
require_flow_activate = _flow_permission_dependency(WorkspacePermission.ACTIVATE_FLOWS)

AUDIT_TEXT_MARKERS = [
    "Boa 👋 Me fala melhor",
    "Fala! 👋 Você já usa WhatsApp",
    "Ainda não consegui identificar",
]





def _publish_edge_ids_preview(edges: list[dict[str, Any]] | None, limit: int = 10) -> list[str | None]:
    return [
        str(edge.get("id")) if isinstance(edge, dict) and edge.get("id") is not None else None
        for edge in (edges if isinstance(edges, list) else [])[:limit]
    ]


def _publish_internal_edge_ids_preview(edges: list[dict[str, Any]] | None, limit: int = 10) -> list[str]:
    previews: list[str] = []
    for edge in edges if isinstance(edges, list) else []:
        if not isinstance(edge, dict):
            continue
        edge_id = str(edge.get("id") or "")
        source = str(edge.get("source") or "")
        target = str(edge.get("target") or "")
        if "__" in edge_id or "__" in source or "__" in target:
            previews.append(edge_id or f"{source}->{target}")
        if len(previews) >= limit:
            break
    return previews


def _publish_edge_endpoint_preview(edges: list[dict[str, Any]] | None, limit: int = 10) -> list[dict[str, Any]]:
    previews: list[dict[str, Any]] = []
    for edge in edges if isinstance(edges, list) else []:
        if not isinstance(edge, dict):
            continue
        previews.append({
            "id": str(edge.get("id")) if edge.get("id") is not None else None,
            "source": str(edge.get("source")) if edge.get("source") is not None else None,
            "target": str(edge.get("target")) if edge.get("target") is not None else None,
        })
        if len(previews) >= limit:
            break
    return previews


def _log_publish_internal_edge_found(*, flow_id: Any, reason: str, stage: str, edges: list[dict[str, Any]] | None) -> None:
    internal_edges = []
    for index, edge in enumerate(edges if isinstance(edges, list) else []):
        if not isinstance(edge, dict):
            continue
        edge_id = str(edge.get("id") or "")
        source = str(edge.get("source") or "")
        target = str(edge.get("target") or "")
        if "__" not in edge_id and "__" not in source and "__" not in target:
            continue
        internal_edges.append({"index": index, "id": edge_id, "source": source, "target": target})
        if len(internal_edges) >= 10:
            break
    if not internal_edges:
        return
    logger.error(
        "AI_SYSTEM_INTERNAL_EDGE_FOUND flow_id=%s reason=%s stage=%s internal_edges=%s stacktrace=%s",
        flow_id,
        reason,
        stage,
        internal_edges,
        "".join(traceback.format_stack(limit=12)),
    )

def _graph_checksum(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> str:
    payload = {"nodes": nodes if isinstance(nodes, list) else [], "edges": edges if isinstance(edges, list) else []}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


def _graph_node_ids(nodes: list[dict[str, Any]] | None) -> list[str]:
    return [str(node.get("id")) for node in (nodes or []) if isinstance(node, dict) and node.get("id") is not None]


def _builder_node_for_save(node: dict[str, Any]) -> dict[str, Any]:
    normalized_node = node if isinstance(node, dict) else {}
    next_node = {
        "id": str(normalized_node.get("id")),
        "type": normalized_node.get("type") or "default",
        "position": normalized_node.get("position") or {"x": 0, "y": 0},
        "data": normalized_node.get("data") or {},
    }
    if str(next_node.get("type") or "").lower() == "delay" and "seconds" in normalized_node:
        next_node["seconds"] = normalized_node.get("seconds")
    return next_node


def _log_flow_save_request(*, flow_id: str | uuid.UUID | None, tenant_id: str | uuid.UUID | None, nodes: list[Any], edges: list[Any]) -> None:
    logger.info(
        "[FLOW SAVE REQUEST] flow_id=%s tenant_id=%s nodes_count=%s edges_count=%s node_ids=%s",
        flow_id,
        tenant_id,
        len(nodes if isinstance(nodes, list) else []),
        len(edges if isinstance(edges, list) else []),
        [str(node.get("id")) for node in nodes if isinstance(node, dict) and node.get("id") is not None] if isinstance(nodes, list) else [],
    )


def _log_flow_save_result(*, flow: Flow, version: FlowVersion | None = None) -> None:
    nodes_json = flow.nodes_json if isinstance(flow.nodes_json, list) else []
    edges_json = flow.edges_json if isinstance(flow.edges_json, list) else []
    version_nodes = version.nodes if version and isinstance(version.nodes, list) else []
    version_edges = version.edges if version and isinstance(version.edges, list) else []
    logger.info(
        "[FLOW SAVE RESULT] flow_id=%s current_version_id=%s version_id=%s nodes_json_count=%s edges_json_count=%s version_nodes_count=%s version_edges_count=%s node_ids=%s",
        flow.id,
        flow.current_version_id,
        getattr(version, "id", None),
        len(nodes_json),
        len(edges_json),
        len(version_nodes),
        len(version_edges),
        _graph_node_ids(nodes_json),
    )


def _log_flow_publish_result(*, flow: Flow, version: FlowVersion, nodes: list[dict[str, Any]], edges: list[dict[str, Any]], reason: str) -> None:
    logger.info(
        "[FLOW PUBLISH] flow_id=%s tenant_id=%s reason=%s version_id=%s nodes_count=%s edges_count=%s",
        flow.id,
        flow.tenant_id,
        reason,
        version.id,
        len(nodes),
        len(edges),
    )
    logger.info(
        "[FLOW PUBLISH NODE IDS] flow_id=%s version_id=%s node_ids=%s",
        flow.id,
        version.id,
        _graph_node_ids(nodes),
    )


def _graph_edge_pairs(edges: list[dict[str, Any]] | None) -> list[dict[str, str | None]]:
    pairs: list[dict[str, str | None]] = []
    for edge in edges or []:
        if not isinstance(edge, dict):
            continue
        pairs.append(
            {
                "id": str(edge.get("id")) if edge.get("id") is not None else None,
                "source": str(edge.get("source")) if edge.get("source") is not None else None,
                "target": str(edge.get("target")) if edge.get("target") is not None else None,
                "sourceHandle": str(edge.get("sourceHandle")) if edge.get("sourceHandle") is not None else None,
            }
        )
    return pairs


def _log_publish_graph_snapshot(*, label: str, flow: Flow, nodes: list[dict[str, Any]], edges: list[dict[str, Any]], version: FlowVersion | None = None) -> None:
    logger.info(
        "[%s] flow_id=%s tenant_id=%s version_id=%s version=%s nodes_count=%s edges_count=%s checksum=%s",
        label,
        flow.id,
        getattr(flow, "tenant_id", None),
        getattr(version, "id", None),
        getattr(version, "version", None),
        len(nodes),
        len(edges),
        _graph_checksum(nodes, edges) if nodes or edges else None,
    )
    logger.info("[PUBLISHED GRAPH IDS] flow_id=%s node_ids=%s edge_pairs=%s", flow.id, _graph_node_ids(nodes), _graph_edge_pairs(edges))


def _log_publish_source_divergence(*, flow: Flow, published_version: FlowVersion | None, candidate_nodes: list[dict[str, Any]], candidate_edges: list[dict[str, Any]]) -> None:
    flow_nodes = getattr(flow, "nodes", None) if isinstance(getattr(flow, "nodes", None), list) else []
    flow_nodes_json = getattr(flow, "nodes_json", None) if isinstance(getattr(flow, "nodes_json", None), list) else []
    flow_edges = getattr(flow, "edges", None) if isinstance(getattr(flow, "edges", None), list) else []
    flow_edges_json = getattr(flow, "edges_json", None) if isinstance(getattr(flow, "edges_json", None), list) else []
    published_nodes = published_version.nodes if published_version and isinstance(published_version.nodes, list) else []
    published_edges = published_version.edges if published_version and isinstance(published_version.edges, list) else []
    flow_version_nodes = candidate_nodes if isinstance(candidate_nodes, list) else []
    flow_version_edges = candidate_edges if isinstance(candidate_edges, list) else []
    logger.info(
        "[PUBLISH GRAPH] flow_id=%s current_version_id=%s published_version_id=%s "
        "flow.nodes_count=%s flow.nodes_json_count=%s published_nodes_count=%s flow_version.nodes_count=%s "
        "flow.edges_count=%s flow.edges_json_count=%s published_edges_count=%s flow_version.edges_count=%s "
        "flow.nodes_checksum=%s flow.nodes_json_checksum=%s published_graph_checksum=%s flow_version.graph_checksum=%s "
        "flow.nodes_ids=%s flow.nodes_json_ids=%s published_nodes_ids=%s flow_version.nodes_ids=%s",
        flow.id,
        getattr(flow, "current_version_id", None),
        getattr(flow, "published_version_id", None),
        len(flow_nodes),
        len(flow_nodes_json),
        len(published_nodes),
        len(flow_version_nodes),
        len(flow_edges),
        len(flow_edges_json),
        len(published_edges),
        len(flow_version_edges),
        _graph_checksum(flow_nodes, flow_edges) if flow_nodes or flow_edges else None,
        _graph_checksum(flow_nodes_json, flow_edges_json) if flow_nodes_json or flow_edges_json else None,
        _graph_checksum(published_nodes, published_edges) if published_nodes or published_edges else None,
        _graph_checksum(flow_version_nodes, flow_version_edges) if flow_version_nodes or flow_version_edges else None,
        _graph_node_ids(flow_nodes),
        _graph_node_ids(flow_nodes_json),
        _graph_node_ids(published_nodes),
        _graph_node_ids(flow_version_nodes),
    )


def _media_node_diagnostics(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    diagnostics: list[dict[str, Any]] = []
    for node in nodes or []:
        if not isinstance(node, dict):
            continue
        data = node.get("data") if isinstance(node.get("data"), dict) else {}
        node_type = str(node.get("type") or data.get("type") or "").lower()
        media_type = str(node.get("media_type") or data.get("media_type") or "").strip().lower()
        media_url = str(node.get("media_url") or data.get("media_url") or data.get("url") or "").strip()
        if node_type != "media" and not media_type and not media_url:
            continue
        diagnostics.append({
            "node_id": str(node.get("id") or ""),
            "node_type": node_type,
            "media_type": media_type,
            "media_url": media_url,
            "filename": str(node.get("filename") or data.get("filename") or "").strip() or None,
            "media_source": node.get("media_source") or data.get("media_source"),
        })
    return diagnostics


def _log_publish_media_diagnostics(*, flow: Flow, version: FlowVersion | None, editor_nodes: list[dict[str, Any]], snapshot_nodes: list[dict[str, Any]], reason: str) -> None:
    editor_media = _media_node_diagnostics(editor_nodes)
    snapshot_media = _media_node_diagnostics(snapshot_nodes)
    editor_by_id = {item["node_id"]: item for item in editor_media}
    snapshot_by_id = {item["node_id"]: item for item in snapshot_media}
    comparison = []
    for node_id in sorted(set(editor_by_id) | set(snapshot_by_id)):
        editor_url = (editor_by_id.get(node_id) or {}).get("media_url")
        snapshot_url = (snapshot_by_id.get(node_id) or {}).get("media_url")
        comparison.append({
            "node_id": node_id,
            "editor_media_url": editor_url,
            "snapshot_media_url": snapshot_url,
            "same_media_url": editor_url == snapshot_url,
        })
    logger.info(
        "[PUBLISH MEDIA DIAGNOSTIC] flow_id=%s snapshot_id=%s reason=%s editor_media=%s snapshot_media=%s comparison=%s",
        flow.id,
        getattr(version, "id", None),
        reason,
        json.dumps(editor_media, ensure_ascii=False, sort_keys=True),
        json.dumps(snapshot_media, ensure_ascii=False, sort_keys=True),
        json.dumps(comparison, ensure_ascii=False, sort_keys=True),
    )

def _extract_start_preview(nodes: list[dict[str, Any]]) -> str:
    for node in nodes:
        if not isinstance(node, dict):
            continue
        data = node.get("data") if isinstance(node.get("data"), dict) else {}
        if not bool(data.get("isStart")):
            continue
        raw = data.get("text") or data.get("content") or data.get("label")
        if isinstance(raw, str):
            return " ".join(raw.strip().split())[:120]
    return ""


def _is_terminal_message_node(data: dict[str, Any]) -> bool:
    return bool(
        data.get("is_terminal")
        or data.get("isTerminal")
        or data.get("isFinal")
        or data.get("endFlow")
        or data.get("isEnd")
    )

def _validate_no_template_ids(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> None:
    logger.info("[PUBLISHED GRAPH VALIDATION] nodes_count=%s edges_count=%s", len(nodes), len(edges))
    for node in nodes:
        node_id = str((node or {}).get("id") or "")
        if node_id.startswith("template-"):
            logger.error("[INVALID TEMPLATE NODE ID DETECTED] node_id=%s", node_id)
            raise RuntimeError("FLOW CONTAINS TEMP NODE IDS")
    for edge in edges:
        source_id = str((edge or {}).get("source") or "")
        target_id = str((edge or {}).get("target") or "")
        if source_id.startswith("template-") or target_id.startswith("template-"):
            logger.error("[INVALID TEMPLATE NODE ID DETECTED] edge_source=%s edge_target=%s", source_id, target_id)
            raise RuntimeError("FLOW CONTAINS TEMP NODE IDS")


def _validate_publish_graph_or_raise(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> None:
    if not isinstance(nodes, list) or len(nodes) == 0:
        raise ValueError("O fluxo precisa ter ao menos 1 node.")
    if not isinstance(edges, list):
        raise ValueError("As conexões (edges) do fluxo são inválidas.")

    node_ids: set[str] = set()
    has_start_node = False
    for node in nodes:
        if not isinstance(node, dict):
            raise ValueError("Node inválido encontrado no graph.")
        node_id = str(node.get("id") or "").strip()
        if not node_id:
            raise ValueError("Node sem id válido encontrado no graph.")
        if node_id.startswith("template-"):
            raise ValueError("O fluxo contém ids temporários (template-*).")
        node_ids.add(node_id)
        data = node.get("data") if isinstance(node.get("data"), dict) else {}
        if bool(data.get("isStart")):
            has_start_node = True

    if not has_start_node:
        raise ValueError("O fluxo precisa ter um node inicial (isStart=true).")

    for edge in edges:
        if not isinstance(edge, dict):
            raise ValueError("Edge inválido encontrado no graph.")
        source = str(edge.get("source") or "").strip()
        target = str(edge.get("target") or "").strip()
        if not source or not target:
            raise ValueError("Toda conexão precisa ter source e target.")
        if source.startswith("template-") or target.startswith("template-"):
            raise ValueError("O fluxo contém ids temporários (template-*) nas conexões.")
        if source not in node_ids or target not in node_ids:
            raise ValueError("Conexão aponta para node inexistente.")

    try:
        json.dumps({"nodes": nodes, "edges": edges}, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Graph não serializável: {exc}") from exc

def _is_flow_runtime_v2(flow: Flow) -> bool:
    return str(getattr(flow, "runtime", "") or "").strip().lower() == "v2"


def _apply_flow_v2_snapshot_metadata(flow_version: FlowVersion, nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> None:
    logger.info(
        "[PUBLISH FLOW_V2 INPUT] flow_version_id=%s payload_nodes_count=%s payload_edges_count=%s "
        "payload_edge_ids_preview=%s payload_internal_edge_ids_preview=%s edge_origin=selected_builder_graph",
        getattr(flow_version, "id", None),
        len(nodes if isinstance(nodes, list) else []),
        len(edges if isinstance(edges, list) else []),
        _publish_edge_ids_preview(edges),
        _publish_internal_edge_ids_preview(edges),
    )
    try:
        published = FlowV2Publisher().publish(nodes=nodes, edges=edges)
    except FlowV2PublishError as exc:
        raise ValueError("; ".join(exc.errors)) from exc

    snapshot = published.snapshot
    snapshot_nodes = snapshot.get("nodes") if isinstance(snapshot, dict) else []
    snapshot_edges = snapshot.get("edges") if isinstance(snapshot, dict) else []
    logger.info(
        "[PUBLISH FLOW_V2 SNAPSHOT] flow_version_id=%s snapshot_nodes_count=%s snapshot_edges_count=%s "
        "snapshot_edge_ids_preview=%s snapshot_internal_edge_ids_preview=%s edge_origin=FlowV2Publisher.publish",
        getattr(flow_version, "id", None),
        len(snapshot_nodes if isinstance(snapshot_nodes, list) else []),
        len(snapshot_edges if isinstance(snapshot_edges, list) else []),
        _publish_edge_ids_preview(snapshot_edges),
        _publish_internal_edge_ids_preview(snapshot_edges),
    )
    flow_version.nodes_json = snapshot["nodes"]
    flow_version.edges_json = snapshot["edges"]
    flow_version.nodes = snapshot["nodes"]
    flow_version.edges = snapshot["edges"]
    flow_version.snapshot = snapshot
    flow_version.nodes_count = len(snapshot["nodes"])
    flow_version.edges_count = len(snapshot["edges"])
    flow_version.graph_hash = published.v2_snapshot_hash
    flow_version.graph_checksum = published.v2_snapshot_hash
    flow_version.v2_snapshot_hash = published.v2_snapshot_hash
    flow_version.v2_snapshot_schema_version = int(snapshot["snapshot_schema_version"])
    flow_version.start_node_id = str(snapshot["start_node_id"])



def _select_publish_builder_graph(
    *,
    flow_nodes: list[dict[str, Any]],
    flow_edges: list[dict[str, Any]],
    record_nodes: list[dict[str, Any]],
    record_edges: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """Choose the graph source to publish without dropping React Flow edges.

    The React Flow builder persists its canonical graph on the Flow JSON fields.
    Some deployments also materialize FlowNode rows before FlowEdge rows; using
    those partial records first can publish a V2 snapshot with nodes but no
    transitions.  Prefer a complete Flow JSON graph whenever it contains edges.
    """

    safe_flow_nodes = flow_nodes if isinstance(flow_nodes, list) else []
    safe_flow_edges = flow_edges if isinstance(flow_edges, list) else []
    safe_record_nodes = record_nodes if isinstance(record_nodes, list) else []
    safe_record_edges = record_edges if isinstance(record_edges, list) else []

    if safe_flow_nodes and safe_flow_edges:
        return safe_flow_nodes, safe_flow_edges, "flow_json"
    if safe_record_nodes:
        return safe_record_nodes, safe_record_edges, "records"
    return safe_flow_nodes, safe_flow_edges, "flow_json_empty_edges"

def _publish_fresh_snapshot(db: Session, flow: Flow, *, reason: str) -> FlowVersion | None:
    logger.info(
        "[PUBLISH FRESH SNAPSHOT ENTER] flow_id=%s reason=%s",
        getattr(flow, "id", None),
        reason,
    )
    transaction = db.begin_nested() if hasattr(db, "begin_nested") else nullcontext()
    with transaction:
        db.execute(select(Flow.id).where(Flow.id == flow.id).with_for_update())
        flow_nodes, flow_edges = _builder_graph_from_flow(flow)
        _log_publish_internal_edge_found(
            flow_id=flow.id,
            reason=reason,
            stage="after_builder_graph_from_flow",
            edges=flow_edges,
        )
        try:
            record_nodes, record_edges = _builder_graph_from_records(db, flow)
        except AttributeError:
            record_nodes, record_edges = [], []
        _log_publish_internal_edge_found(
            flow_id=flow.id,
            reason=reason,
            stage="after_builder_graph_from_records",
            edges=record_edges,
        )
        logger.info(
            "[PUBLISH SNAPSHOT DATA_ORIGIN] flow_id=%s reason=%s payload=%s db=%s serializer=%s "
            "snapshot=%s flow_data=%s flow_nodes_json=%s flow_edges_json=%s flow_nodes=%s flow_edges=%s "
            "current_version_nodes=%s current_version_edges=%s record_nodes=%s record_edges=%s",
            flow.id,
            reason,
            False,
            bool(record_nodes or record_edges),
            False,
            bool(getattr(getattr(flow, "current_version", None), "snapshot", None)),
            bool(getattr(flow, "data", None)),
            isinstance(getattr(flow, "nodes_json", None), list),
            isinstance(getattr(flow, "edges_json", None), list),
            isinstance(getattr(flow, "nodes", None), list),
            isinstance(getattr(flow, "edges", None), list),
            isinstance(getattr(getattr(flow, "current_version", None), "nodes", None), list),
            isinstance(getattr(getattr(flow, "current_version", None), "edges", None), list),
            bool(record_nodes),
            bool(record_edges),
        )
        nodes, edges, graph_source = _select_publish_builder_graph(
            flow_nodes=flow_nodes,
            flow_edges=flow_edges,
            record_nodes=record_nodes,
            record_edges=record_edges,
        )
        logger.info(
            "[PUBLISH SNAPSHOT GRAPH_OBTAINED] flow_id=%s reason=%s source=%s nodes_count=%s edges_count=%s "
            "node_ids_preview=%s edge_ids_preview=%s",
            flow.id,
            reason,
            graph_source,
            len(nodes if isinstance(nodes, list) else []),
            len(edges if isinstance(edges, list) else []),
            _graph_node_ids(nodes if isinstance(nodes, list) else [])[:10],
            _publish_edge_ids_preview(edges),
        )
        _log_publish_internal_edge_found(
            flow_id=flow.id,
            reason=reason,
            stage=f"after_select_publish_builder_graph:{graph_source}",
            edges=edges,
        )
        logger.info(
            "[V2 SNAPSHOT] publish_graph_source flow_id=%s reason=%s source=%s "
            "flow_nodes_count=%s flow_edges_count=%s record_nodes_count=%s record_edges_count=%s "
            "selected_nodes_count=%s selected_edges_count=%s selected_edge_ids_preview=%s "
            "selected_internal_edge_ids_preview=%s edge_origin=%s",
            flow.id,
            reason,
            graph_source,
            len(flow_nodes),
            len(flow_edges),
            len(record_nodes),
            len(record_edges),
            len(nodes),
            len(edges),
            _publish_edge_ids_preview(edges),
            _publish_internal_edge_ids_preview(edges),
            graph_source,
        )
    if not nodes:
        logger.warning("[FLOW PUBLISH] flow_id=%s reason=%s sem nodes no builder", flow.id, reason)
        return None

    logger.info(
        "[PUBLISH PRE_VALIDATE] flow_id=%s reason=%s nodes_count=%s edges_count=%s "
        "node_ids=%s edge_endpoints=%s edge_ids_preview=%s internal_edge_ids_preview=%s edge_origin=selected_builder_graph",
        flow.id,
        reason,
        len(nodes),
        len(edges),
        _graph_node_ids(nodes),
        _publish_edge_endpoint_preview(edges, limit=50),
        _publish_edge_ids_preview(edges),
        _publish_internal_edge_ids_preview(edges),
    )
    _log_publish_internal_edge_found(
        flow_id=flow.id,
        reason=reason,
        stage="before_validate_flow_payload_or_400",
        edges=edges,
    )
    validate_flow_payload_or_400(nodes, edges)
    _validate_no_template_ids(nodes, edges)
    logger.info(
        "[PUBLISH EDGES SNAPSHOT] flow_id=%s reason=%s edges_count=%s edges_raw_preview=%s",
        flow.id,
        reason,
        len(edges),
        edges[:5],
    )
    is_runtime_v2 = _is_flow_runtime_v2(flow)
    checksum = _graph_checksum(nodes, edges)
    start_node_id, start_text_preview = _extract_start_node_metadata(nodes)

    latest_published = (
        db.query(FlowVersion)
        .filter(FlowVersion.flow_id == flow.id, FlowVersion.tenant_id == flow.tenant_id)
        .order_by(FlowVersion.version.desc())
        .first()
    )
    _log_publish_source_divergence(
        flow=flow,
        published_version=getattr(flow, "published_version", None),
        candidate_nodes=nodes,
        candidate_edges=edges,
    )
    if latest_published is not None and not is_runtime_v2 and getattr(latest_published, "graph_checksum", None) == checksum:
        db.query(FlowVersion).filter(FlowVersion.flow_id == flow.id, FlowVersion.tenant_id == flow.tenant_id).update({FlowVersion.is_active: False, FlowVersion.is_published: False}, synchronize_session=False)
        latest_published.is_active = True
        latest_published.is_published = True
        latest_published.start_node_id = start_node_id
        latest_published.start_text_preview = start_text_preview
        latest_published.created_from_source = latest_published.created_from_source or "builder_graph"
        flow.current_version_id = latest_published.id
        flow.published_version_id = latest_published.id
        flow.version = latest_published.version
        _persist_builder_graph(flow, nodes, edges)
        db.add(flow)
        db.flush()
        _log_publish_graph_snapshot(label="PUBLISH GRAPH", flow=flow, nodes=nodes, edges=edges, version=latest_published)
        _log_publish_media_diagnostics(flow=flow, version=latest_published, editor_nodes=nodes, snapshot_nodes=latest_published.nodes if isinstance(latest_published.nodes, list) else [], reason=reason)
        _log_flow_publish_result(flow=flow, version=latest_published, nodes=nodes, edges=edges, reason=reason)
        logger.info("[PUBLISH GRAPH SOURCE] flow_id=%s reused_version_id=%s nodes_count=%s edges_count=%s checksum=%s", flow.id, latest_published.id, len(nodes), len(edges), checksum)
        return latest_published
    db.query(FlowVersion).filter(FlowVersion.flow_id == flow.id, FlowVersion.tenant_id == flow.tenant_id).update({FlowVersion.is_active: False, FlowVersion.is_published: False}, synchronize_session=False)
    last_version = db.execute(select(FlowVersion.version).where(FlowVersion.flow_id == flow.id).order_by(FlowVersion.version.desc()).limit(1)).scalar()
    next_version_number = (last_version or 0) + 1
    fresh_version = FlowVersion(
        flow_id=flow.id,
        tenant_id=flow.tenant_id,
        version=next_version_number,
        start_node_id=start_node_id,
        start_text_preview=start_text_preview,
        created_from_source="flow_v2_publish" if is_runtime_v2 else "builder_graph",
        is_active=True,
        is_published=True,
    )
    if is_runtime_v2:
        logger.info(
            "[PUBLISH SERIALIZER BEFORE] flow_id=%s reason=%s serializer=_apply_flow_v2_snapshot_metadata nodes_count=%s edges_count=%s edge_endpoints=%s",
            flow.id,
            reason,
            len(nodes),
            len(edges),
            _publish_edge_endpoint_preview(edges, limit=50),
        )
        _log_publish_internal_edge_found(flow_id=flow.id, reason=reason, stage="before_flow_v2_serializer", edges=edges)
        _apply_flow_v2_snapshot_metadata(fresh_version, nodes, edges)
        serialized_edges = fresh_version.edges if isinstance(fresh_version.edges, list) else []
        logger.info(
            "[PUBLISH SERIALIZER AFTER] flow_id=%s reason=%s serializer=_apply_flow_v2_snapshot_metadata nodes_count=%s edges_count=%s edge_endpoints=%s",
            flow.id,
            reason,
            len(fresh_version.nodes if isinstance(fresh_version.nodes, list) else []),
            len(serialized_edges),
            _publish_edge_endpoint_preview(serialized_edges, limit=50),
        )
        _log_publish_internal_edge_found(flow_id=flow.id, reason=reason, stage="after_flow_v2_serializer", edges=serialized_edges)
        checksum = fresh_version.v2_snapshot_hash or checksum
    else:
        logger.info(
            "[PUBLISH SERIALIZER BEFORE] flow_id=%s reason=%s serializer=apply_flow_version_snapshot_metadata nodes_count=%s edges_count=%s edge_endpoints=%s",
            flow.id,
            reason,
            len(nodes),
            len(edges),
            _publish_edge_endpoint_preview(edges, limit=50),
        )
        _log_publish_internal_edge_found(flow_id=flow.id, reason=reason, stage="before_legacy_serializer", edges=edges)
        apply_flow_version_snapshot_metadata(fresh_version, nodes, edges)
        serialized_edges = fresh_version.edges if isinstance(fresh_version.edges, list) else []
        logger.info(
            "[PUBLISH SERIALIZER AFTER] flow_id=%s reason=%s serializer=apply_flow_version_snapshot_metadata nodes_count=%s edges_count=%s edge_endpoints=%s",
            flow.id,
            reason,
            len(fresh_version.nodes if isinstance(fresh_version.nodes, list) else []),
            len(serialized_edges),
            _publish_edge_endpoint_preview(serialized_edges, limit=50),
        )
        _log_publish_internal_edge_found(flow_id=flow.id, reason=reason, stage="after_legacy_serializer", edges=serialized_edges)
    db.add(fresh_version)
    db.flush()
    flow.current_version_id = fresh_version.id
    flow.published_version_id = fresh_version.id
    flow.version = fresh_version.version
    _persist_builder_graph(flow, nodes, edges)
    db.query(FlowSession).filter(FlowSession.flow_id == flow.id).update(
        {
            FlowSession.status: "completed",
            FlowSession.current_node_id: None,
            FlowSession.completed_at: func.coalesce(FlowSession.completed_at, datetime.utcnow()),
        },
        synchronize_session=False,
    )
    db.add(flow)
    db.flush()
    _log_publish_graph_snapshot(label="PUBLISH GRAPH", flow=flow, nodes=nodes, edges=edges, version=fresh_version)
    _log_publish_media_diagnostics(flow=flow, version=fresh_version, editor_nodes=nodes, snapshot_nodes=fresh_version.nodes if isinstance(fresh_version.nodes, list) else [], reason=reason)
    _log_flow_publish_result(flow=flow, version=fresh_version, nodes=nodes, edges=edges, reason=reason)
    logger.info("[PUBLISH GRAPH SOURCE] flow_id=%s nodes_count=%s edges_count=%s checksum=%s start_text_preview=%s runtime=%s snapshot_hash=%s", flow.id, len(nodes), len(edges), checksum, start_text_preview, getattr(flow, "runtime", None), getattr(fresh_version, "v2_snapshot_hash", None))
    return fresh_version


def _activate_graph_validation_nodes(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    validation_nodes: list[dict[str, Any]] = []
    for node in nodes or []:
        if not isinstance(node, dict):
            continue
        data = node.get("data") if isinstance(node.get("data"), dict) else {}
        validation_nodes.append({
            "id": str(node.get("id") or ""),
            "type": node.get("type") or data.get("type"),
            "is_start": bool(data.get("isStart") or data.get("is_start")),
            "terminal": bool(data.get("terminal") or data.get("is_terminal") or data.get("isTerminal") or data.get("endFlow") or data.get("isEnd")),
        })
    return validation_nodes


def _activate_graph_validation_edges(edges: list[dict[str, Any]]) -> list[dict[str, Any]]:
    validation_edges: list[dict[str, Any]] = []
    for edge in edges or []:
        if not isinstance(edge, dict):
            continue
        validation_edges.append({
            "id": str(edge.get("id") or ""),
            "source": str(edge.get("source") or ""),
            "target": str(edge.get("target") or ""),
            "sourceHandle": edge.get("sourceHandle"),
            "targetHandle": edge.get("targetHandle"),
        })
    return validation_edges


def _log_activate_graph_validation_input(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> None:
    logger.info(
        "[ACTIVATE_GRAPH_VALIDATION_INPUT] nodes=%s edges=%s",
        json.dumps(_activate_graph_validation_nodes(nodes), ensure_ascii=False, sort_keys=True),
        json.dumps(_activate_graph_validation_edges(edges), ensure_ascii=False, sort_keys=True),
    )


def _log_activate_edge_reference_not_found(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> None:
    available_node_ids = {str(node.get("id")) for node in nodes or [] if isinstance(node, dict) and node.get("id") is not None}
    for edge in edges or []:
        if not isinstance(edge, dict):
            continue
        source = str(edge.get("source") or "")
        target = str(edge.get("target") or "")
        source_exists = source in available_node_ids
        target_exists = target in available_node_ids
        if source_exists and target_exists:
            continue
        logger.error(
            "[ACTIVATE_EDGE_REFERENCE_NOT_FOUND] edge_id=%s source=%s target=%s source_exists=%s target_exists=%s available_node_ids=%s",
            edge.get("id"),
            source,
            target,
            source_exists,
            target_exists,
            sorted(available_node_ids),
        )


def _published_runtime_graph_from_version(version: FlowVersion | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if version is None:
        return [], []
    snapshot = version.snapshot if isinstance(version.snapshot, dict) else {}
    snapshot_nodes = snapshot.get("nodes") if isinstance(snapshot.get("nodes"), list) else None
    snapshot_edges = snapshot.get("edges") if isinstance(snapshot.get("edges"), list) else None
    nodes = snapshot_nodes if snapshot_nodes is not None else version.nodes if isinstance(version.nodes, list) else []
    edges = snapshot_edges if snapshot_edges is not None else version.edges if isinstance(version.edges, list) else []
    return nodes if isinstance(nodes, list) else [], edges if isinstance(edges, list) else []


def _get_published_snapshot_for_activate(db: Session, flow: Flow) -> FlowVersion | None:
    published_version_id = getattr(flow, "published_version_id", None)
    if published_version_id:
        version = db.execute(
            select(FlowVersion).where(
                FlowVersion.id == published_version_id,
                FlowVersion.flow_id == flow.id,
                or_(FlowVersion.tenant_id == flow.tenant_id, FlowVersion.tenant_id.is_(None)),
                FlowVersion.is_published.is_(True),
            )
        ).scalars().first()
        if version is not None:
            return version
    return db.execute(
        select(FlowVersion)
        .where(
            FlowVersion.flow_id == flow.id,
            or_(FlowVersion.tenant_id == flow.tenant_id, FlowVersion.tenant_id.is_(None)),
            FlowVersion.is_published.is_(True),
        )
        .order_by(FlowVersion.version.desc(), FlowVersion.created_at.desc())
        .limit(1)
    ).scalars().first()


def _get_published_version_for_simulation(db: Session, flow: Flow) -> FlowVersion | None:
    """Resolve the simulator's immutable graph from ``flow_versions``.

    ``published_version_id`` is the canonical pointer.  The fallback handles
    older rows whose pointer was not backfilled, without accepting drafts or a
    version belonging to another flow/tenant.
    """
    return _get_published_snapshot_for_activate(db=db, flow=flow)


def _ensure_published_snapshot_on_activate(db: Session, flow: Flow) -> None:
    # Activation must consume the immutable runtime snapshot produced by /publish.
    # Keep the legacy behavior only for flows that have never been published.
    version = _get_published_snapshot_for_activate(db=db, flow=flow)
    if version is None:
        version = _publish_fresh_snapshot(db=db, flow=flow, reason="activate_missing_published_snapshot")
    if version is None:
        raise HTTPException(status_code=422, detail="Flow sem snapshot publicado para ativar")

    runtime_nodes, runtime_edges = _published_runtime_graph_from_version(version)
    editor_nodes, editor_edges = _builder_graph_from_flow(flow)
    logger.info(
        "[FLOW_ACTIVATE_STARTED] flow_id=%s published_snapshot_exists=%s published_snapshot_version=%s runtime_node_ids=%s runtime_edge_ids=%s editor_node_ids=%s editor_edge_ids=%s",
        flow.id,
        True,
        getattr(version, "version", None),
        _graph_node_ids(runtime_nodes),
        [str(edge.get("id")) for edge in runtime_edges if isinstance(edge, dict) and edge.get("id") is not None],
        _graph_node_ids(editor_nodes),
        [str(edge.get("id")) for edge in editor_edges if isinstance(edge, dict) and edge.get("id") is not None],
    )
    _log_activate_graph_validation_input(runtime_nodes, runtime_edges)
    _log_activate_edge_reference_not_found(runtime_nodes, runtime_edges)

    validate_flow_payload_or_400(runtime_nodes, runtime_edges)
    validation = validate_flow_graph(runtime_nodes, runtime_edges, mode="publish")
    edge_errors = [issue for issue in validation.get("errors", []) if isinstance(issue, dict) and issue.get("code") == "EDGE_REFERENCE_NOT_FOUND"]
    if edge_errors:
        _log_activate_edge_reference_not_found(runtime_nodes, runtime_edges)
    if validation.get("errors"):
        raise HTTPException(status_code=400, detail={"error": "VALIDATION_ERROR", "issues": validation})

    flow.published_version_id = version.id
    flow.current_version_id = version.id
    flow.version = version.version
    flow.status = "published"
    db.add(flow)
    invalidate_flow_runtime_cache(flow.id)


def _ensure_published_snapshot_callback(db: Session, flow: Flow) -> None:
    _ensure_published_snapshot_on_activate(db=db, flow=flow)

class FlowBuilderPayload(BaseModel):
    nodes: list[dict[str, Any]] = Field(default_factory=list)
    edges: list[dict[str, Any]] = Field(default_factory=list)


class FlowCreatePayload(BaseModel):
    name: str = "Novo fluxo"
    description: str | None = None
    is_active: bool = False
    trigger_type: str = "default"
    trigger_value: str | None = None
    keywords: str | None = None
    stop_words: str | None = None
    priority: int = 0
    status: str = "draft"
    nodes: list[dict[str, Any]] = Field(default_factory=list)
    edges: list[dict[str, Any]] = Field(default_factory=list)


class RestoreFlowVersionPayload(BaseModel):
    version_id: uuid.UUID


class PublishFlowPayload(BaseModel):
    version_id: uuid.UUID | None = None


class RenameFlowPayload(BaseModel):
    name: str


class FlowStatusPayload(BaseModel):
    is_active: bool


class DeleteFlowResponse(BaseModel):
    success: bool = True
    mode: str = Field(
        default="hard_delete",
        description="Modo de remoção aplicado: hard_delete (remoção física) ou soft_delete (marcado como deletado).",
    )


class ResetTenantFlowsPayload(BaseModel):
    tenant_id: uuid.UUID
    confirm: str
    keep_flow_id: uuid.UUID


class ResetFlowRuntimeStatePayload(BaseModel):
    tenant_id: uuid.UUID
    phone: str
    flow_id: uuid.UUID
    confirm: str


def _extract_start_node_metadata(nodes: list[dict[str, Any]]) -> tuple[str | None, str]:
    for node in nodes:
        if not isinstance(node, dict):
            continue
        data = node.get("data") if isinstance(node.get("data"), dict) else {}
        if not bool(data.get("isStart")):
            continue
        raw = data.get("text") or data.get("content") or data.get("label")
        preview = " ".join(str(raw or "").strip().split())[:120]
        return str(node.get("id")) if node.get("id") is not None else None, preview
    return None, ""




def _normalize_flow_edges(edges: list[Any] | None) -> list[dict[str, Any]]:
    normalized_edges: list[dict[str, Any]] = []
    for edge in edges or []:
        if hasattr(edge, "model_dump"):
            raw_edge = edge.model_dump(exclude_none=True)
        elif isinstance(edge, dict):
            raw_edge = dict(edge)
        else:
            raw_edge = {
                "id": getattr(edge, "id", None),
                "source": getattr(edge, "source", None),
                "target": getattr(edge, "target", None),
                "sourceHandle": getattr(edge, "sourceHandle", None),
                "targetHandle": getattr(edge, "targetHandle", None),
                "type": getattr(edge, "type", None),
                "label": getattr(edge, "label", None),
                "data": getattr(edge, "data", None),
            }
        data = raw_edge.get("data") if isinstance(raw_edge.get("data"), dict) else {}
        source_handle = raw_edge.get("sourceHandle") or raw_edge.get("source_handle") or data.get("sourceHandle") or data.get("source_handle")
        target_handle = raw_edge.get("targetHandle") or raw_edge.get("target_handle") or data.get("targetHandle") or data.get("target_handle")
        label = raw_edge.get("label")
        condition = data.get("condition") or label or source_handle
        normalized_data = dict(data)
        if condition is not None:
            normalized_data["condition"] = condition
        if source_handle is not None:
            normalized_data["sourceHandle"] = source_handle
        normalized_edge = {
            "id": str(raw_edge.get("id")) if raw_edge.get("id") is not None else None,
            "source": str(raw_edge.get("source")) if raw_edge.get("source") is not None else None,
            "target": str(raw_edge.get("target")) if raw_edge.get("target") is not None else None,
            "sourceHandle": str(source_handle) if source_handle is not None else None,
            "targetHandle": str(target_handle) if target_handle is not None else None,
            "type": raw_edge.get("type") or "default",
            "label": label if label is not None else condition,
            "data": normalized_data,
        }
        normalized_edges.append({key: value for key, value in normalized_edge.items() if value is not None})
    return normalized_edges


def _persist_builder_graph(flow: Flow, nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> None:
    flow.nodes_json = nodes
    flow.edges_json = edges
    flow.nodes = nodes
    flow.edges = edges

def _builder_graph_from_records(db: Session, flow: Flow) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    node_rows = db.execute(
        select(FlowNode)
        .where(FlowNode.flow_id == flow.id, FlowNode.tenant_id == flow.tenant_id)
        .order_by(FlowNode.created_at.asc(), FlowNode.id.asc())
    ).scalars().all()
    node_ids = {str(node.id) for node in node_rows}
    nodes = [
        {
            "id": str(node.id),
            "type": node.type,
            "position": {"x": node.position_x or 0, "y": node.position_y or 0},
            "data": dict(node.metadata_json or {}, **({"content": node.content} if node.content else {})),
        }
        for node in node_rows
    ]
    edge_rows = db.execute(
        select(FlowEdge)
        .where(FlowEdge.flow_id == flow.id)
        .order_by(FlowEdge.id.asc())
    ).scalars().all()
    edges = []
    for edge in edge_rows:
        source = str(edge.source)
        target = str(edge.target)
        if source not in node_ids or target not in node_ids:
            continue
        condition = edge.condition
        edges.append({
            "id": str(edge.id),
            "source": source,
            "target": target,
            "sourceHandle": condition or "default",
            "targetHandle": "default",
            "type": "default",
            "label": condition,
            "data": {"condition": condition, "sourceHandle": condition or "default"},
        })
    logger.info(
        "[PUBLISH BUILDER GRAPH FROM RECORDS] flow_id=%s record_nodes_count=%s record_edges_count=%s "
        "record_edge_ids_preview=%s record_internal_edge_ids_preview=%s edge_origin=database_records",
        getattr(flow, "id", None),
        len(nodes),
        len(edges),
        _publish_edge_ids_preview(edges),
        _publish_internal_edge_ids_preview(edges),
    )
    _log_publish_internal_edge_found(
        flow_id=getattr(flow, "id", None),
        reason="builder_graph_from_records",
        stage="_builder_graph_from_records:return",
        edges=edges,
    )
    if nodes:
        return nodes, edges
    return _builder_graph_from_flow(flow)

def _builder_graph_from_flow(flow: Flow) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    node_origin = "flow.nodes_json" if isinstance(flow.nodes_json, list) else "flow.nodes" if isinstance(flow.nodes, list) else "empty"
    edge_origin = "flow.edges_json" if isinstance(flow.edges_json, list) else "flow.edges" if isinstance(flow.edges, list) else "empty"
    nodes = flow.nodes_json if isinstance(flow.nodes_json, list) else flow.nodes if isinstance(flow.nodes, list) else []
    edges = flow.edges_json if isinstance(flow.edges_json, list) else flow.edges if isinstance(flow.edges, list) else []
    if not nodes and flow.current_version and isinstance(flow.current_version.nodes, list):
        nodes = flow.current_version.nodes
        node_origin = "flow.current_version.nodes"
    if not edges and flow.current_version and isinstance(flow.current_version.edges, list):
        edges = flow.current_version.edges
        edge_origin = "flow.current_version.edges"
    safe_nodes = nodes if isinstance(nodes, list) else []
    safe_edges = edges if isinstance(edges, list) else []
    logger.info(
        "[PUBLISH BUILDER GRAPH FROM FLOW] flow_id=%s node_origin=%s edge_origin=%s "
        "flow_nodes_json_count=%s flow_edges_json_count=%s flow_nodes_count=%s flow_edges_count=%s "
        "current_version_nodes_count=%s current_version_edges_count=%s selected_nodes_count=%s selected_edges_count=%s "
        "selected_edge_ids_preview=%s selected_internal_edge_ids_preview=%s",
        getattr(flow, "id", None),
        node_origin,
        edge_origin,
        len(flow.nodes_json if isinstance(flow.nodes_json, list) else []),
        len(flow.edges_json if isinstance(flow.edges_json, list) else []),
        len(flow.nodes if isinstance(flow.nodes, list) else []),
        len(flow.edges if isinstance(flow.edges, list) else []),
        len(flow.current_version.nodes if getattr(flow, "current_version", None) and isinstance(flow.current_version.nodes, list) else []),
        len(flow.current_version.edges if getattr(flow, "current_version", None) and isinstance(flow.current_version.edges, list) else []),
        len(safe_nodes),
        len(safe_edges),
        _publish_edge_ids_preview(safe_edges),
        _publish_internal_edge_ids_preview(safe_edges),
    )
    _log_publish_internal_edge_found(
        flow_id=getattr(flow, "id", None),
        reason="builder_graph_from_flow",
        stage=f"_builder_graph_from_flow:return:{edge_origin}",
        edges=safe_edges,
    )
    return safe_nodes, safe_edges


def _request_client_host(request: Request | None) -> str | None:
    return request.client.host if request is not None and request.client is not None else None


def _flow_audit_metadata(
    *,
    flow: Flow,
    current_user: TenantUser | None,
    request: Request | None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "flow_id": str(flow.id),
        "flow_name": flow.name,
        "user_email": getattr(current_user, "email", None),
        "user_name": getattr(current_user, "full_name", None),
        "ip": _request_client_host(request),
    }
    if extra:
        metadata.update(extra)
    return metadata


def _write_flow_audit_log(
    db: Session,
    *,
    action: str,
    tenant_id: uuid.UUID,
    flow: Flow,
    current_user: TenantUser | None,
    request: Request | None,
    metadata: dict[str, Any] | None = None,
) -> bool:
    current_user_id = getattr(current_user, "id", None)
    logger.info(
        "[FLOW AUDIT USER] current_user=%s current_user_id=%s",
        current_user,
        current_user_id,
    )
    if current_user is None or current_user_id is None:
        logger.warning("[FLOW AUDIT WARNING] No authenticated user found")
        return False

    write_audit_log(
        db,
        action=action,
        tenant_id=tenant_id,
        user_id=current_user_id,
        entity_type="flow",
        entity_id=flow.id,
        metadata=_flow_audit_metadata(
            flow=flow,
            current_user=current_user,
            request=request,
            extra=metadata,
        ),
        request=request,
    )
    return True


def _clear_runtime_related_redis_keys(flow_id: uuid.UUID, tenant_id: uuid.UUID) -> int:
    redis = get_redis_client()
    flow_str = str(flow_id)
    tenant_str = str(tenant_id)
    cursor = 0
    deleted = 0
    while True:
        cursor, keys = redis.scan(cursor=cursor, count=300)
        for key in keys or []:
            key_text = str(key)
            lowered = key_text.lower()
            if flow_str not in key_text and tenant_str not in key_text:
                continue
            if not any(token in lowered for token in ("flow", "runtime", "session", "tenant")):
                continue
            deleted += redis.delete(key_text)
        if cursor == 0:
            break
    return deleted


class CanonicalFlowVersionResponse(BaseModel):
    flow_id: str
    version_id: str | None = None
    nodes: list[dict[str, Any]] = Field(default_factory=list)
    edges: list[dict[str, Any]] = Field(default_factory=list)
    editor_graph: dict[str, Any] = Field(default_factory=dict)
    runtime_graph: dict[str, Any] = Field(default_factory=dict)
    published_snapshot_graph: dict[str, Any] = Field(default_factory=dict)
    version: int | None = None
    nodes_count: int = 0
    edges_count: int = 0
    graph_hash: str | None = None
    snapshot_hash: str | None = None


class FlowVersionResponse(CanonicalFlowVersionResponse):
    id: str
    definition: dict[str, Any]
    is_active: bool
    name: str | None = None


@router.get("/tenant-flow-audit", dependencies=[Depends(require_flow_view)])
def tenant_flow_audit(
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
):
    tenant_uuid = _resolve_tenant_header(x_tenant_id)
    flows = db.execute(select(Flow).where(Flow.tenant_id == tenant_uuid).order_by(Flow.created_at.asc(), Flow.id.asc())).scalars().all()
    sessions = db.execute(select(FlowSession).where(FlowSession.tenant_id == tenant_uuid).order_by(FlowSession.updated_at.desc()).limit(500)).scalars().all()

    payload_flows: list[dict[str, Any]] = []
    payload_sessions: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []
    for flow in flows:
        versions = db.execute(
            select(FlowVersion)
            .where(FlowVersion.flow_id == flow.id, FlowVersion.tenant_id == tenant.id)
            .order_by(FlowVersion.version.asc(), FlowVersion.created_at.asc())
        ).scalars().all()
        version_payload: list[dict[str, Any]] = []
        contains_texts = {marker: False for marker in AUDIT_TEXT_MARKERS}
        published_version = next((v for v in versions if v.id == flow.published_version_id), None)
        published_nodes = published_version.nodes if published_version and isinstance(published_version.nodes, list) else []
        published_node_ids = {str(n.get("id")) for n in published_nodes if isinstance(n, dict) and n.get("id") is not None}

        for version in versions:
            nodes = version.nodes if isinstance(version.nodes, list) else []
            edges = version.edges if isinstance(version.edges, list) else []
            _, start_text_preview = _extract_start_node_metadata(nodes)
            nodes_dump = json.dumps(nodes, ensure_ascii=False)
            for marker in AUDIT_TEXT_MARKERS:
                if marker in nodes_dump:
                    contains_texts[marker] = True
            start_node_id, _ = _extract_start_node_metadata(nodes)
            version_payload.append({
                "version": version.version,
                "id": str(version.id),
                "is_active": bool(version.is_active),
                "is_published": bool(version.is_published),
                "created_at": version.created_at.isoformat() if version.created_at else None,
                "nodes_count": len(nodes),
                "edges_count": len(edges),
                "start_node_id": start_node_id,
                "start_text_preview": start_text_preview,
            })

        if len([f for f in flows if f.is_active and not f.is_deleted and f.deleted_at is None]) > 1:
            findings.append({"flow_id": str(flow.id), "issue": "multiple_active_flows_for_tenant"})
        if not flow.published_version_id:
            findings.append({"flow_id": str(flow.id), "issue": "missing_published_version_id"})

        payload_flows.append({
            "id": str(flow.id),
            "name": flow.name,
            "is_active": bool(flow.is_active),
            "active": bool(flow.is_active),
            "status": flow.status,
            "deleted_at": flow.deleted_at.isoformat() if flow.deleted_at else None,
            "archived_at": getattr(flow, "archived_at", None).isoformat() if getattr(flow, "archived_at", None) else None,
            "created_at": flow.created_at.isoformat() if flow.created_at else None,
            "updated_at": flow.updated_at.isoformat() if flow.updated_at else None,
            "published_version_id": str(flow.published_version_id) if flow.published_version_id else None,
            "current_version_id": str(flow.current_version_id) if flow.current_version_id else None,
            "versions_count": len(versions),
            "contains_texts": contains_texts,
            "versions": version_payload,
        })

        for session in [s for s in sessions if s.flow_id == flow.id]:
            flow_version_id = session.variables.get("flow_version_id") if isinstance(session.variables, dict) else None
            payload_sessions.append({
                "flow_id": str(session.flow_id),
                "flow_version_id": flow_version_id,
                "current_node_id": session.current_node_id,
                "status": session.status,
                "user_identifier": session.user_identifier,
                "updated_at": session.updated_at.isoformat() if session.updated_at else None,
                "current_node_in_published_version": bool(session.current_node_id and session.current_node_id in published_node_ids),
            })

    return {
        "tenant_id": str(tenant_uuid),
        "flows": payload_flows,
        "sessions": payload_sessions,
        "findings": findings,
    }


def parse_flow_id(flow_id: str):
    try:
        return uuid.UUID(flow_id)
    except Exception:
        return flow_id


@router.post("/reset-tenant-flows", dependencies=[Depends(require_flow_manage)])
def reset_tenant_flows(payload: ResetTenantFlowsPayload, db: Session = Depends(get_db)):
    try:
        tenant_uuid = payload.tenant_id
        print("[FLOW RESET START]", tenant_uuid, flush=True)
        logger.warning("[FLOW RESET START] tenant_id=%s keep_flow_id=%s", tenant_uuid, payload.keep_flow_id)

        if payload.confirm != "RESET_ALL_FLOWS":
            return JSONResponse(status_code=400, content={"ok": False, "error": "INVALID_CONFIRM", "message": "confirm inválido"})

        keep_flow = db.execute(
            select(Flow).where(Flow.tenant_id == tenant_uuid, Flow.id == payload.keep_flow_id)
        ).scalars().first()
        if not keep_flow:
            return JSONResponse(status_code=404, content={"ok": False, "error": "KEEP_FLOW_NOT_FOUND", "message": "keep_flow_id não encontrado para o tenant"})
        keep_flow_id = keep_flow.id

        logger.info("[FLOW RESET STEP] collect_removable_flows")
        removable_flow_ids = [
            row[0]
            for row in db.query(Flow.id)
            .filter(Flow.tenant_id == tenant_uuid, Flow.id != keep_flow_id)
            .all()
        ]
        removable_version_ids = []
        if removable_flow_ids:
            removable_version_ids = [
                row[0]
                for row in db.query(FlowVersion.id)
                .filter(FlowVersion.tenant_id == tenant_uuid, FlowVersion.flow_id.in_(removable_flow_ids))
                .all()
            ]
        keep_version_ids = [
            row[0]
            for row in db.query(FlowVersion.id)
            .filter(FlowVersion.tenant_id == tenant_uuid, FlowVersion.flow_id == keep_flow_id)
            .all()
        ]
        print(f"[FLOW RESET STEP DONE] step=collect_removable_flows count={len(removable_flow_ids)}", flush=True)

        logger.info("[FLOW RESET STEP] delete_flow_executions")
        deleted_flow_executions = 0
        if removable_version_ids:
            deleted_flow_executions = (
                db.query(FlowExecution)
                .filter(FlowExecution.flow_version_id.in_(removable_version_ids))
                .delete(synchronize_session=False)
            )
        print(f"[FLOW RESET STEP DONE] step=delete_flow_executions count={deleted_flow_executions}", flush=True)

        deleted_keep_flow_executions = 0
        if keep_version_ids:
            deleted_keep_flow_executions = (
                db.query(FlowExecution)
                .filter(FlowExecution.flow_version_id.in_(keep_version_ids))
                .delete(synchronize_session=False)
            )
        print(f"[FLOW RESET STEP DONE] step=delete_keep_flow_executions count={deleted_keep_flow_executions}", flush=True)

        logger.info("[FLOW RESET STEP] delete_flow_sessions")
        deleted_flow_sessions = db.query(FlowSession).filter(FlowSession.tenant_id == tenant_uuid, FlowSession.flow_id.in_(removable_flow_ids)).delete(synchronize_session=False) if removable_flow_ids else 0
        print(f"[FLOW RESET STEP DONE] step=delete_flow_sessions count={deleted_flow_sessions}", flush=True)

        deleted_keep_flow_sessions = db.query(FlowSession).filter(FlowSession.tenant_id == tenant_uuid, FlowSession.flow_id == keep_flow_id).delete(synchronize_session=False)
        print(f"[FLOW RESET STEP DONE] step=delete_keep_flow_sessions count={deleted_keep_flow_sessions}", flush=True)

        deleted_flow_events = db.query(FlowEvent).filter(FlowEvent.tenant_id == tenant_uuid, FlowEvent.flow_id.in_(removable_flow_ids)).delete(synchronize_session=False) if removable_flow_ids else 0
        print(f"[FLOW RESET STEP DONE] step=delete_flow_events count={deleted_flow_events}", flush=True)

        deleted_optional_logs = 0
        inspector = inspect(db.bind)
        for optional_table in ("flow_logs", "flow_event_logs"):
            if inspector.has_table(optional_table) and removable_flow_ids:
                result = db.execute(
                    text(f"DELETE FROM {optional_table} WHERE tenant_id = :tenant_id AND flow_id = ANY(:flow_ids)"),
                    {"tenant_id": tenant_uuid, "flow_ids": removable_flow_ids},
                )
                deleted_optional_logs += int(result.rowcount or 0)
        print(f"[FLOW RESET STEP DONE] step=delete_optional_logs count={deleted_optional_logs}", flush=True)

        logger.info("[FLOW RESET STEP] delete_flow_edges")
        deleted_flow_edges = 0
        if removable_flow_ids:
            deleted_flow_edges = (
                db.query(FlowEdge)
                .filter(FlowEdge.flow_id.in_(removable_flow_ids))
                .delete(synchronize_session=False)
            )
        print(f"[FLOW RESET STEP DONE] step=delete_flow_edges count={deleted_flow_edges}", flush=True)

        logger.info("[FLOW RESET STEP] delete_flow_nodes")
        deleted_flow_nodes = 0
        if removable_flow_ids:
            deleted_flow_nodes = (
                db.query(FlowNode)
                .filter(FlowNode.flow_id.in_(removable_flow_ids))
                .delete(synchronize_session=False)
            )
        print(f"[FLOW RESET STEP DONE] step=delete_flow_nodes count={deleted_flow_nodes}", flush=True)

        logger.info("[FLOW RESET STEP] delete_flow_steps")
        deleted_flow_steps = 0
        if removable_flow_ids:
            deleted_flow_steps = (
                db.query(FlowStep)
                .filter(FlowStep.flow_id.in_(removable_flow_ids))
                .delete(synchronize_session=False)
            )
        print(f"[FLOW RESET STEP DONE] step=delete_flow_steps count={deleted_flow_steps}", flush=True)

        logger.info("[FLOW RESET STEP] delete_flow_versions")
        deleted_flow_versions = 0
        if removable_flow_ids:
            deleted_flow_versions = (
                db.query(FlowVersion)
                .filter(FlowVersion.flow_id.in_(removable_flow_ids))
                .delete(synchronize_session=False)
            )
        print(f"[FLOW RESET STEP DONE] step=delete_flow_versions count={deleted_flow_versions}", flush=True)

        logger.info("[FLOW RESET STEP] delete_flows")
        deleted_archived_flows = 0
        if removable_flow_ids:
            deleted_archived_flows = (
                db.query(Flow)
                .filter(Flow.id.in_(removable_flow_ids))
                .delete(synchronize_session=False)
            )
        print(f"[FLOW RESET STEP DONE] step=delete_flows count={deleted_archived_flows}", flush=True)

        logger.info("[FLOW RESET STEP] clear_redis")
        redis_deleted = 0
        redis = get_redis_client()
        cursor = 0
        tenant_token = str(tenant_uuid)
        while True:
            cursor, keys = redis.scan(cursor=cursor, count=300)
            for key in keys or []:
                key_text = str(key)
                lowered = key_text.lower()
                if tenant_token not in key_text:
                    continue
                if not any(token in lowered for token in ("flow_runtime", "publish_runtime", "session_runtime", "flow", "runtime", "session")):
                    continue
                redis_deleted += redis.delete(key_text)
            if cursor == 0:
                break
        print(f"[FLOW RESET STEP DONE] step=clear_redis count={redis_deleted}", flush=True)

        remaining_flows = db.query(Flow.id).filter(Flow.tenant_id == tenant_uuid).all()
        remaining_flow_ids = [str(row[0]) for row in remaining_flows]

        db.commit()
        logger.warning(
            "[FLOW RESET DONE] tenant_id=%s keep_flow_id=%s deleted_flow_executions=%s deleted_flow_sessions=%s deleted_flow_events=%s deleted_flow_nodes=%s deleted_flow_edges=%s deleted_flow_versions=%s deleted_archived_flows=%s redis_deleted=%s",
            tenant_uuid,
            keep_flow_id,
            deleted_flow_executions,
            deleted_flow_sessions,
            deleted_flow_events,
            deleted_flow_nodes,
            deleted_flow_edges,
            deleted_flow_versions,
            deleted_archived_flows,
            redis_deleted,
        )
        return {
            "success": True,
            "tenant_id": str(tenant_uuid),
            "keep_flow_id": str(keep_flow_id) if keep_flow_id else None,
            "deleted_flow_executions_count": deleted_flow_executions,
            "deleted_flow_sessions_count": deleted_flow_sessions,
            "deleted_flow_nodes_count": deleted_flow_nodes,
            "deleted_flow_edges_count": deleted_flow_edges,
            "deleted_flow_versions_count": deleted_flow_versions,
            "deleted_archived_flows_count": deleted_archived_flows,
            "deleted_flows_count": deleted_archived_flows,
            "remaining_flows_count": len(remaining_flow_ids),
            "remaining_flow_ids": remaining_flow_ids,
            "cleared_cache_keys_count": redis_deleted,
        }
    except Exception as e:
        db.rollback()
        import traceback
        error_trace = traceback.format_exc()
        print("[FLOW RESET ERROR]", error_trace, flush=True)
        return JSONResponse(
            status_code=500,
            content={
                "ok": False,
                "error": "RESET_TENANT_FLOWS_FAILED",
                "type": e.__class__.__name__,
                "message": str(e),
                "trace": error_trace[-4000:],
            },
        )


@router.post("/admin/reset-flow-runtime-state", dependencies=[Depends(require_flow_manage)])
def reset_flow_runtime_state(payload: ResetFlowRuntimeStatePayload, db: Session = Depends(get_db)):
    if payload.confirm != "RESET_FLOW_RUNTIME_STATE":
        raise HTTPException(status_code=400, detail="confirm inválido")

    flow = db.query(Flow).filter(Flow.tenant_id == payload.tenant_id, Flow.id == payload.flow_id).first()
    if not flow:
        raise HTTPException(status_code=404, detail="flow não encontrado para o tenant")

    flow_session_service = FlowSessionService(db)
    deleted_sessions, session_ids = flow_session_service.reset_runtime_state_for_user_flow(
        tenant_id=payload.tenant_id,
        user_identifier=payload.phone,
        flow_id=payload.flow_id,
    )
    cleared_delays = clear_delays_for_runtime_reset(
        tenant_id=payload.tenant_id,
        user_identifier=payload.phone,
        flow_id=payload.flow_id,
        flow_session_ids=session_ids,
    )

    conversation = db.query(Conversation).filter(
        Conversation.tenant_id == payload.tenant_id,
        Conversation.phone_number == payload.phone,
    ).first()
    cleared_conversation_state = False
    if conversation:
        conversation.current_node_id = None
        conversation.current_flow = None
        context = dict(conversation.context or {})
        for key in ("flow_current_node_id", "pending_input", "waiting_for_response", "pending_flow_state", "flow_session_id", "flow_id"):
            context.pop(key, None)
        conversation.context = context
        db.add(conversation)
        db.commit()
        cleared_conversation_state = True

    logger.warning(
        "[ADMIN FLOW RUNTIME RESET] tenant_id=%s phone=%s flow_id=%s deleted_sessions=%s cleared_delays=%s",
        payload.tenant_id,
        payload.phone,
        payload.flow_id,
        deleted_sessions,
        cleared_delays,
    )
    return {
        "success": True,
        "deleted_sessions": deleted_sessions,
        "cleared_delays": cleared_delays,
        "cleared_conversation_state": cleared_conversation_state,
    }


def _resolve_flow_query(db: Session, flow_id: str):
    flow_id_parsed = parse_flow_id(flow_id)
    logger.info("[FLOW DEBUG] flow_id recebido: %s", flow_id)
    logger.info("[FLOW DEBUG] flow_id parseado: %s", flow_id_parsed)

    if isinstance(flow_id_parsed, uuid.UUID):
        return db.query(Flow).filter(Flow.id == flow_id_parsed), flow_id_parsed

    flow_id_text = str(flow_id_parsed).strip()
    fallback_flow_uuid = uuid.uuid5(uuid.NAMESPACE_URL, f"flow:{flow_id_text}")
    return (
        db.query(Flow).filter(
            or_(
                cast(Flow.id, String) == flow_id_text,
                Flow.id == fallback_flow_uuid,
            )
        ),
        fallback_flow_uuid,
    )


def _get_flow_by_identifier(db: Session, flow_id: str, tenant_id: uuid.UUID | None = None):
    query, _ = _resolve_flow_query(db=db, flow_id=flow_id)
    if tenant_id is not None:
        query = query.filter(Flow.tenant_id == tenant_id)
    query = query.filter(Flow.deleted_at.is_(None), Flow.is_deleted.is_(False))
    return query.first()




def _flow_versions_columns(db: Session) -> set[str]:
    return {column["name"] for column in inspect(db.bind).get_columns("flow_versions")}


def _flow_version_payload(db: Session, **values: Any) -> dict[str, Any]:
    columns = _flow_versions_columns(db)
    return {key: value for key, value in values.items() if key in columns}


def _flow_version_select(db: Session):
    columns = _flow_versions_columns(db)
    attrs = [getattr(FlowVersion, name) for name in ("id", "flow_id", "version", "nodes", "edges", "graph_checksum", "is_active", "created_at", "tenant_id", "snapshot") if name in columns]
    statement = select(FlowVersion)
    if attrs:
        statement = statement.options(load_only(*attrs))
    return statement


def _validate_nodes_by_type(nodes: list[dict[str, Any]]) -> None:
    for node in nodes:
        data = node.get("data", {})
        if not isinstance(data, dict):
            data = {}

        node_type = str(
            node.get("type")
            or data.get("type")
            or data.get("nodeType")
            or ""
        ).strip().lower()

        if node_type == "message":
            text = data.get("text")
            if isinstance(text, str):
                text = text.strip()
            if not text:
                raise HTTPException(status_code=400, detail="Mensagem sem texto")
        elif node_type == "condition":
            condition = data.get("condition")
            if isinstance(condition, str):
                condition = condition.strip()
            if not condition:
                data["condition"] = "default"
                logger.info("[CONDITION FIX]: aplicado fallback")


def _ensure_start_node(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not nodes:
        return [
            {
                "id": "start",
                "type": "start",
                "data": {"isStart": True},
                "position": {"x": 0, "y": 0},
            }
        ]

    has_start = any(
        isinstance(node, dict)
        and isinstance(node.get("data"), dict)
        and bool(node.get("data", {}).get("isStart"))
        for node in nodes
    )
    if has_start:
        return nodes

    first_node = nodes[0] if isinstance(nodes[0], dict) else {}
    if not isinstance(first_node.get("data"), dict):
        first_node["data"] = {}

    first_node["data"]["isStart"] = True

    if not isinstance(first_node["data"].get("metadata"), dict):
        first_node["data"]["metadata"] = {}
    first_node["data"]["metadata"]["isStart"] = True

    logger.info("FORÇANDO START NODE: %s", first_node.get("id"))
    return nodes


def _normalize_flow_creation_graph(
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    normalized_nodes = _ensure_start_node(nodes or [])
    normalized_edges = edges or []
    if not nodes:
        normalized_edges = []
    return normalized_nodes, normalized_edges


def _block_invalid_flow_save() -> None:
    logger.error("FLOW BLOQUEADO - inválido")
    raise Exception("Flow inválido - não salvar")


def _log_flow_version_blocked(flow_id: uuid.UUID, nodes_count: int) -> None:
    logger.error("[FLOW VERSION BLOCKED] flow_id=%s nodes=%s", str(flow_id), nodes_count)


def _normalize_flow_handle(value: Any) -> str:
    return str(value or "").strip().lower()


def _builder_flow_handle_id(value: Any, fallback: str) -> str:
    normalized = re.sub(r"[^a-z0-9_]", "", re.sub(r"\s+", "_", str(value or "").strip().lower()))
    return normalized or fallback


def _available_flow_handles_by_node(nodes: list[dict[str, Any]]) -> dict[str, dict[str, list[str]]]:
    from app.flow_v2.node_handle_contract import get_node_handle_contract
    handles: dict[str, dict[str, list[str]]] = {}
    for node in nodes:
        if not isinstance(node, dict) or node.get("id") is None:
            continue
        node_id = str(node.get("id"))
        contract = get_node_handle_contract(node)
        handles[node_id] = {
            "source": contract["sourceHandles"],
            "target": contract["targetHandles"],
        }
    return handles


def _flow_handle_exists(available_handles: list[str], handle: str | None) -> bool:
    normalized = _normalize_flow_handle(handle)
    allowed = {_normalize_flow_handle(item) for item in available_handles}
    # Older editor exports omitted the sole default handle. Do not infer
    # handles for named branches or for a node with more than one port.
    return normalized in allowed or (not normalized and allowed == {"default"})


def validate_flow_payload_or_400(
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    logger.info(
        "[FLOW VALIDATION INPUT] nodes_count=%s edges_count=%s edge_ids_preview=%s internal_edge_ids_preview=%s",
        len(nodes if isinstance(nodes, list) else []),
        len(edges if isinstance(edges, list) else []),
        _publish_edge_ids_preview(edges),
        _publish_internal_edge_ids_preview(edges),
    )
    if not isinstance(nodes, list):
        raise HTTPException(status_code=400, detail="VALIDATION_ERROR: NODES_REQUIRED")
    if not isinstance(edges, list):
        edges = []

    if not nodes:
        normalized_nodes, normalized_edges = _normalize_flow_creation_graph(nodes, edges)
        logger.warning(
            "[FLOW VALIDATION] payload vazio normalizado para compatibilidade create: nodes=%s edges=%s",
            len(normalized_nodes),
            len(normalized_edges),
        )
        return normalized_nodes, normalized_edges

    from app.flow_v2.data_collection_handles import normalize_data_collection_edges
    from app.flow_v2.node_handle_contract import migrate_edge_handles
    edges = normalize_data_collection_edges(nodes, edges)
    edges = migrate_edge_handles(nodes, edges)
    for collection_node in (
        node for node in nodes
        if str(node.get("type") or "").lower() == "data_collection"
    ):
        collection_id = str(collection_node.get("id"))
        collection_edges = [edge for edge in edges if str(edge.get("source")) == collection_id]
        logger.info(
            "[DATA COLLECTION VALIDATION CONTRACT] node=Coleta de Dados node_id=%s handles_found=%s edges_found=%s",
            collection_id,
            [edge.get("sourceHandle") for edge in collection_edges],
            [{key: edge.get(key) for key in ("id", "source", "target", "sourceHandle", "targetHandle")} for edge in collection_edges],
        )
    canonical_issues = validate_builder_graph(nodes, edges)
    if canonical_issues:
        logger.warning("event=flow_validation_failed error_count=%s codes=%s node_ids=%s", len(canonical_issues), [i["code"] for i in canonical_issues], [i["node_id"] for i in canonical_issues if i["node_id"]])
        raise HTTPException(status_code=400, detail={"success": False, "error": canonical_issues[0], "errors": canonical_issues, "legacy_detail": f'VALIDATION_ERROR: {canonical_issues[0]["code"]}'})

    start_nodes = [
        node
        for node in nodes
        if isinstance(node, dict) and bool((node.get("data") or {}).get("isStart"))
    ]
    if len(start_nodes) != 1:
        raise HTTPException(status_code=400, detail="VALIDATION_ERROR: SINGLE_START_NODE_REQUIRED")

    node_ids = {str(node.get("id")) for node in nodes if isinstance(node, dict) and node.get("id")}
    if len(node_ids) != len(nodes):
        raise HTTPException(status_code=400, detail="VALIDATION_ERROR: NODE_ID_REQUIRED")

    outgoing_count: dict[str, int] = {node_id: 0 for node_id in node_ids}
    incoming_count: dict[str, int] = {node_id: 0 for node_id in node_ids}
    outgoing_by_handle: dict[str, set[str]] = {node_id: set() for node_id in node_ids}
    node_handle_map = _available_flow_handles_by_node(nodes)
    invalid_edges: list[dict[str, Any]] = []

    for index, edge in enumerate(edges or []):
        edge_data = edge.get("data") if isinstance(edge.get("data"), dict) else {}
        source = str(edge.get("source") or "")
        target = str(edge.get("target") or "")
        source_handle = str(edge.get("sourceHandle") or edge_data.get("sourceHandle") or "").strip()
        target_handle = str(edge.get("targetHandle") or edge_data.get("targetHandle") or "").strip()
        logger.info("[FLOW EDGE PUBLISH CONTRACT] %s", {
            "edge_id": edge.get("id"), "source_node_id": source,
            "source_node_type": str((next((node for node in nodes if str(node.get('id')) == source), {}) or {}).get("type") or ""),
            "sourceHandle": source_handle, "valid_source_handles": node_handle_map.get(source, {}).get("source", []),
            "target_node_id": target,
            "target_node_type": str((next((node for node in nodes if str(node.get('id')) == target), {}) or {}).get("type") or ""),
            "targetHandle": target_handle, "valid_target_handles": node_handle_map.get(target, {}).get("target", []),
        })
        invalid_reasons: list[str] = []
        if source not in node_ids:
            invalid_reasons.append("source_node_not_found")
        if target not in node_ids:
            invalid_reasons.append("target_node_not_found")
        if source in node_ids and not _flow_handle_exists(node_handle_map[source]["source"], source_handle):
            invalid_reasons.append("source_handle_not_found")
        if target in node_ids and not _flow_handle_exists(node_handle_map[target]["target"], target_handle):
            invalid_reasons.append("target_handle_not_found")
        if invalid_reasons:
            detail = {
                "code": "VALIDATION_ERROR",
                "error": "EDGE_REFERENCE_NOT_FOUND",
                "message": "Edge references a missing node or handle.",
                "edge_index": index,
                "edge_id": edge.get("id"),
                "source": source or None,
                "target": target or None,
                "sourceHandle": source_handle or None,
                "targetHandle": target_handle or None,
                "reasons": invalid_reasons,
                "node_ids": sorted(node_ids),
                "handles_by_node": node_handle_map,
            }
            invalid_edges.append(detail)
            logger.warning("[FLOW VALIDATION EDGE_REFERENCE_NOT_FOUND] %s", detail)
            continue
        outgoing_count[source] = outgoing_count.get(source, 0) + 1
        incoming_count[target] = incoming_count.get(target, 0) + 1
        if source_handle:
            outgoing_by_handle[source].add(source_handle.lower())

    if invalid_edges:
        raise HTTPException(status_code=400, detail={
            "code": "VALIDATION_ERROR", "error": "EDGE_REFERENCE_NOT_FOUND",
            "message": "Edges reference missing nodes or handles.", "errors": invalid_edges,
        })

    unconnected_nodes = [
        node_id
        for node_id in node_ids
        if outgoing_count.get(node_id, 0) == 0 and incoming_count.get(node_id, 0) == 0
    ]
    if unconnected_nodes:
        logger.warning(
            "[FLOW VALIDATION] ORPHAN_NODE_FOUND ignorado para não bloquear criação inicial: %s",
            unconnected_nodes,
        )

    
    for node in nodes:
        node_id = str(node.get("id") or "")
        node_type = str(node.get("type") or "").lower()
        data = node.get("data") or {}
        if node_type == "condition":
            conditions = node.get("conditions") or data.get("conditions")
            if not isinstance(conditions, list) or not conditions:
                raise HTTPException(status_code=400, detail="VALIDATION_ERROR: CONDITION_EMPTY")
            for rule in conditions:
                if not isinstance(rule, dict):
                    raise HTTPException(status_code=400, detail="VALIDATION_ERROR: CONDITION_RULE_INVALID")
                variable = rule.get("field") or rule.get("left") or rule.get("path")
                operator = rule.get("operator") or rule.get("op")
                has_value = "value" in rule or "right" in rule
                value = rule.get("value") if "value" in rule else rule.get("right")
                if not str(variable or "").strip():
                    raise HTTPException(status_code=400, detail="VALIDATION_ERROR: CONDITION_VARIABLE_REQUIRED")
                if not str(operator or "").strip():
                    raise HTTPException(status_code=400, detail="VALIDATION_ERROR: CONDITION_OPERATOR_REQUIRED")
                if not has_value or value in (None, ""):
                    raise HTTPException(status_code=400, detail="VALIDATION_ERROR: CONDITION_VALUE_REQUIRED")
                if operator not in {"==", "eq", "equals"}:
                    raise HTTPException(status_code=400, detail="VALIDATION_ERROR: CONDITION_OPERATOR_UNSUPPORTED")
            if outgoing_count.get(node_id, 0) < 2:
                raise HTTPException(status_code=400, detail="VALIDATION_ERROR: CONDITION_REQUIRES_TWO_OUTPUTS")
            handles = outgoing_by_handle.get(node_id, set())
            if not {"true", "false"}.issubset(handles):
                raise HTTPException(status_code=400, detail="VALIDATION_ERROR: CONDITION_REQUIRES_TRUE_FALSE")
        elif node_type == "message" and outgoing_count.get(node_id, 0) < 1:
            if _is_terminal_message_node(data):
                logger.info("[FLOW VALIDATION TERMINAL MESSAGE OK] node_id=%s", node_id)
                continue
            raise HTTPException(status_code=400, detail="VALIDATION_ERROR: MESSAGE_REQUIRES_OUTPUT")

    validation = validate_flow_graph(nodes, edges or [], mode="draft")
    if not validation["valid"]:
        logger.warning(
            "[FLOW VALIDATION] FLOW_INVALID/INVALID_GRAPH ignorado para não bloquear requisição: %s",
            validation["errors"][0] if validation["errors"] else "VALIDATION_ERROR: FLOW_INVALID",
        )
    return nodes, edges


@router.get("", dependencies=[Depends(require_flow_view)])
@router.get("/", dependencies=[Depends(require_flow_view)])
def list_flows(
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
):
    tenant = _resolve_request_tenant(db=db, tenant_id_header=x_tenant_id)
    metrics = get_flow_list_metrics(db=db, tenant_id=tenant.id)
    return [_serialize_flow(item, metrics=metrics.get(item.id)) for item in get_flows(db=db, tenant_id=tenant.id)]


@router.post("/", dependencies=[Depends(require_flow_manage)])
def create_flow_route(
    request: Request,
    payload: FlowCreatePayload | None = None,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
    current_user: TenantUser = Depends(get_current_user),
):
    tenant = _resolve_request_tenant(db=db, tenant_id_header=x_tenant_id)
    payload_data = payload.model_dump(exclude_unset=True) if payload else {}
    incoming_name = payload_data.get("name")
    normalized_name = incoming_name.strip() if isinstance(incoming_name, str) else ""
    if not normalized_name:
        normalized_name = "Novo fluxo"
    flow = create_flow(
        db=db,
        tenant_id=tenant.id,
        data={
            **{key: value for key, value in payload_data.items() if key not in {"name", "nodes", "edges"}},
            "name": normalized_name,
        },
    )
    initial_nodes = payload_data.get("nodes") if isinstance(payload_data.get("nodes"), list) else [_default_start_node()]
    initial_edges = payload_data.get("edges") if isinstance(payload_data.get("edges"), list) else []
    initial_nodes = _ensure_start_node(initial_nodes)

    save_flow_graph(
        db=db,
        tenant_id=tenant.id,
        flow_id=str(flow.id),
        nodes=initial_nodes,
        edges=initial_edges,
    )
    db.add(flow)
    _write_flow_audit_log(
        db,
        action="FLOW_CREATED",
        tenant_id=tenant.id,
        flow=flow,
        current_user=current_user,
        request=request,
    )
    db.commit()
    db.refresh(flow)
    graph = get_flow_graph(db=db, tenant_id=tenant.id, flow_id=str(flow.id))
    normalized_definition = _normalize_flow_response(graph)
    validation = validate_flow_definition({"nodes": initial_nodes, "edges": initial_edges}, mode="draft")
    logger.info(
        "[FLOW CREATED SUCCESS] flow_id=%s tenant_id=%s",
        flow.id,
        tenant.id,
    )
    return {
        **_serialize_flow(flow),
        "definition": normalized_definition,
        "validation": validation,
    }


@crud_router.put("/{flow_id}", dependencies=[Depends(require_flow_manage)])
@router.put("/{flow_id}", dependencies=[Depends(require_flow_manage)])
async def update_flow_route(
    flow_id: str,
    request: Request,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
    current_user: TenantUser = Depends(get_current_user),
):
    try:
        payload = await request.json()
        payload_data = payload if isinstance(payload, dict) else {}

        logger.info("[FLOW UPDATE REQUEST] flow_id=%s trigger_type=%s trigger_value=%s", flow_id, payload_data.get("trigger_type"), payload_data.get("trigger_value"))

        tenant = _resolve_request_tenant(db=db, tenant_id_header=x_tenant_id)
        logger.info("[BUILDER TENANT]\ntenant_id=%s", tenant.id)
        flow = _get_flow_by_identifier(db=db, flow_id=flow_id, tenant_id=tenant.id)
        if not flow:
            raise HTTPException(status_code=404, detail="Flow não encontrado")
        if payload_data.get("is_active") is True:
            try:
                assert_flow_matches_whatsapp_tenant(db=db, flow=flow)
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

        for key in {"name", "description", "is_active", "trigger_type", "trigger_value", "keywords", "stop_words", "priority", "version", "status"}:
            if key in payload_data:
                setattr(flow, key, payload_data.get(key))

        if flow.is_active:
            db.query(Flow).filter(
                Flow.tenant_id == tenant.id,
                Flow.id != flow.id,
            ).update({Flow.is_active: False}, synchronize_session=False)

        raw_nodes = payload_data.get("nodes")
        raw_edges = payload_data.get("edges")
        should_update_graph = isinstance(raw_nodes, list) and isinstance(raw_edges, list)
        if should_update_graph:
            _log_flow_save_request(flow_id=flow.id, tenant_id=tenant.id, nodes=raw_nodes, edges=raw_edges)

        if should_update_graph:
            nodes = []
            for node in raw_nodes:
                next_node = _builder_node_for_save(node if isinstance(node, dict) else {})
                if str(next_node.get("type") or "").lower() == "delay":
                    logger.info(
                        "[DELAY SAVE] node_id=%s seconds=%s data=%s",
                        next_node.get("id"),
                        next_node.get("seconds"),
                        next_node.get("data"),
                    )
                nodes.append(next_node)
            nodes = normalize_delay_nodes(_ensure_start_node(nodes))
            for node in nodes:
                if isinstance(node, dict) and str(node.get("type") or "").lower() == "delay":
                    logger.info(
                        "[DELAY NORMALIZED] node_id=%s seconds=%s data=%s",
                        node.get("id"),
                        node.get("seconds"),
                        node.get("data"),
                    )
            edges = _normalize_flow_edges(raw_edges)
            logger.info(
                "[FLOW UPDATE GRAPH PAYLOAD] flow_id=%s nodes_count=%s edges_count=%s edge_pairs=%s edges_raw=%s",
                flow.id,
                len(nodes),
                len(edges),
                [(edge.get("source"), edge.get("target")) for edge in edges],
                edges,
            )

            validation = validate_flow_definition({"nodes": nodes, "edges": edges}, mode="draft")

            last_version = db.execute(
                _flow_version_select(db)
                .where(FlowVersion.flow_id == flow.id, FlowVersion.tenant_id == tenant.id)
                .order_by(FlowVersion.version.desc(), FlowVersion.created_at.desc())
                .limit(1)
            ).scalars().first()
            next_version = (last_version.version if last_version else 0) + 1

            new_version = FlowVersion(**_flow_version_payload(
                db,
                flow_id=flow.id,
                tenant_id=tenant.id,
                version=next_version,
                is_active=False,
                is_published=False,
            ))
            apply_flow_version_snapshot_metadata(new_version, nodes, edges)

            db.add(new_version)
            db.flush()
            flow.current_version_id = new_version.id
            flow.version = new_version.version
            _persist_builder_graph(flow, nodes, edges)
            _log_flow_save_result(flow=flow, version=new_version)
            invalidate_flow_runtime_cache(flow.id)
        else:
            validation = None

        db.add(flow)
        _write_flow_audit_log(
            db,
            action="FLOW_UPDATED",
            tenant_id=tenant.id,
            flow=flow,
            current_user=current_user,
            request=request,
            metadata={"graph_updated": should_update_graph},
        )
        db.commit()
        logger.info("[FLOW STORED GRAPH] flow_id=%s nodes_count=%s edges_count=%s", str(flow.id), len(getattr(flow, "nodes", None) or []), len(getattr(flow, "edges", None) or []))
        db.refresh(flow)
        logger.info("[FLOW UPDATE SAVED] flow_id=%s trigger_type=%s trigger_value=%s", str(flow.id), flow.trigger_type, flow.trigger_value)
        if flow.is_active:
            logger.info(
                "[FLOW ACTIVATED]\nflow_id=%s\npublished_version_id=%s",
                flow.id,
                flow.published_version_id,
            )

        response = _serialize_flow(flow)
        if validation is not None:
            response["validation"] = validation
        return response
    except HTTPException:
        raise
    except Exception as e:
        import traceback

        logger.exception("[FLOW SAVE ERROR] exception while saving flow")

        db.rollback()

        return JSONResponse(
            status_code=500,
            content={
                "error": str(e),
                "trace": traceback.format_exc(),
            },
        )


@router.delete("/{flow_id}", dependencies=[Depends(require_flow_manage)])
def delete_flow_route(
    flow_id: uuid.UUID,
    request: Request,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
    current_user: TenantUser = Depends(get_current_user),
):
    tenant = _resolve_request_tenant(db=db, tenant_id_header=x_tenant_id)
    flow = get_flow(db=db, flow_id=flow_id, tenant_id=tenant.id)
    deleted = delete_flow(db=db, flow_id=flow_id, tenant_id=tenant.id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Flow not found")
    if flow:
        _write_flow_audit_log(
            db,
            action="FLOW_DELETED",
            tenant_id=tenant.id,
            flow=flow,
            current_user=current_user,
            request=request,
        )
    db.commit()
    return {"status": "deleted"}


def _resolve_tenant_header(tenant_id: str | None) -> uuid.UUID:
    if not tenant_id:
        raise HTTPException(status_code=403, detail="X-Tenant-ID header is required")
    try:
        return uuid.UUID(tenant_id)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="X-Tenant-ID header is invalid") from exc


def _resolve_request_tenant(db: Session, tenant_id_header: str | None) -> Tenant:
    tenant_uuid = _resolve_tenant_header(tenant_id_header)
    tenant = db.execute(select(Tenant).where(Tenant.id == tenant_uuid)).scalars().first()
    if not tenant:
        raise HTTPException(status_code=403, detail="Tenant not found")
    return tenant


def _serialize_flow(flow: Flow, metrics: dict[str, Any] | None = None) -> dict[str, Any]:
    published = bool(flow.published_version_id or flow.is_active or flow.status in {"active", "published"})
    draft = not published or flow.status in {"draft", "inactive"}
    flow_metrics = metrics or {}
    return {
        "id": str(flow.id),
        "tenant_id": str(flow.tenant_id),
        "name": flow.name,
        "description": flow.description,
        "is_active": flow.is_active,
        "trigger_type": flow.trigger_type,
        "trigger_value": flow.trigger_value,
        "keywords": flow.keywords,
        "stop_words": flow.stop_words,
        "priority": flow.priority,
        "version": flow.version,
        "status": flow.status,
        "current_version_id": str(flow.current_version_id) if flow.current_version_id else None,
        "created_at": flow.created_at.isoformat() if flow.created_at else None,
        "updated_at": flow.updated_at.isoformat() if flow.updated_at else None,
        "total_entries": int(flow_metrics.get("total_entries") or 0),
        "total_completions": int(flow_metrics.get("total_completions") or 0),
        "conversion_rate": float(flow_metrics.get("conversion_rate") or 0),
        "last_execution_at": flow_metrics.get("last_execution_at"),
        "published": published,
        "draft": draft,
        "is_published": published,
    }


def _rename_flow_name(
    *,
    db: Session,
    flow_id: str,
    payload: RenameFlowPayload,
    tenant_id: uuid.UUID | None,
    request: Request,
    current_user: TenantUser,
) -> dict[str, Any]:
    flow = _get_flow_by_identifier(db=db, flow_id=flow_id, tenant_id=tenant_id)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    normalized_name = payload.name.strip()
    if not normalized_name:
        raise HTTPException(status_code=400, detail="Name is required")

    flow.name = normalized_name
    db.add(flow)
    if tenant_id is not None:
        _write_flow_audit_log(
            db,
            action="FLOW_UPDATED",
            tenant_id=tenant_id,
            flow=flow,
            current_user=current_user,
            request=request,
            metadata={"renamed": True},
        )
    db.commit()
    db.refresh(flow)
    return _serialize_flow(flow)




def _serialize_flow_version_response(
    *,
    flow: Flow,
    nodes: list[dict[str, Any]] | None,
    edges: list[dict[str, Any]] | None,
    version_id: uuid.UUID | str | None,
    version: int | None = None,
    snapshot_hash: str | None = None,
) -> dict[str, Any]:
    normalized_nodes = nodes if isinstance(nodes, list) else []
    normalized_edges = edges if isinstance(edges, list) else []
    version_value = version if version is not None else flow.version
    serialized_version_id = str(version_id) if version_id else None
    published = getattr(flow, "published_version", None)
    runtime_nodes = published.nodes if published and isinstance(published.nodes, list) else []
    runtime_edges = published.edges if published and isinstance(published.edges, list) else []
    if published and isinstance(getattr(published, "snapshot", None), dict):
        snapshot_nodes = published.snapshot.get("nodes") if isinstance(published.snapshot.get("nodes"), list) else runtime_nodes
        snapshot_edges = published.snapshot.get("edges") if isinstance(published.snapshot.get("edges"), list) else runtime_edges
    else:
        snapshot_nodes = runtime_nodes
        snapshot_edges = runtime_edges
    canonical = {
        "flow_id": str(flow.id),
        "version_id": serialized_version_id,
        "nodes": normalized_nodes,
        "edges": normalized_edges,
        "editor_graph": {"nodes": normalized_nodes, "edges": normalized_edges},
        "runtime_graph": {"nodes": runtime_nodes, "edges": runtime_edges},
        "published_snapshot_graph": {"nodes": snapshot_nodes, "edges": snapshot_edges},
        "version": version_value,
        "nodes_count": len(normalized_nodes),
        "edges_count": len(normalized_edges),
        "graph_hash": snapshot_hash or _graph_checksum(normalized_nodes, normalized_edges),
        "snapshot_hash": snapshot_hash,
    }
    return {
        **canonical,
        "id": str(flow.id),
        "definition": canonical,
        "is_active": flow.is_active,
        "name": flow.name,
    }

def _serialize_flow_version(flow_version: FlowVersion, current_version_id: uuid.UUID | None) -> dict[str, Any]:
    return {
        "id": str(flow_version.id),
        "flow_id": str(flow_version.flow_id),
        "version": flow_version.version,
        "version_number": flow_version.version,
        "created_at": flow_version.created_at.isoformat() if flow_version.created_at else None,
        "is_active": flow_version.is_active,
        "is_current": bool(current_version_id and flow_version.id == current_version_id),
        "nodes_count": getattr(flow_version, "nodes_count", 0) or 0,
        "edges_count": getattr(flow_version, "edges_count", 0) or 0,
        "graph_hash": getattr(flow_version, "graph_hash", None) or getattr(flow_version, "graph_checksum", None),
    }


_EMPTY_FLOW = {"nodes": [], "edges": []}


def _normalize_flow_response(payload: dict[str, Any] | None) -> dict[str, Any]:
    if not payload:
        return dict(_EMPTY_FLOW)

    nodes = payload.get("nodes")
    edges = payload.get("edges")
    return {
        "flow_id": payload.get("flow_id"),
        "version_id": payload.get("version_id"),
        "source": payload.get("source"),
        "nodes": nodes if isinstance(nodes, list) else [],
        "edges": edges if isinstance(edges, list) else [],
    }


def _default_start_node() -> dict[str, Any]:
    node_id = str(uuid.uuid4())
    return {
        "id": node_id,
        "type": "start",
        "position": {"x": 120, "y": 80},
        "data": {
            "label": "Início",
            "isStart": True,
            "metadata": {"isStart": True},
        },
    }


def _resolve_tenant(db: Session, tenant_id: str) -> Tenant | None:
    try:
        parsed_tenant_id = uuid.UUID(tenant_id)
    except ValueError:
        return None

    return db.execute(select(Tenant).where(Tenant.id == parsed_tenant_id)).scalars().first()


@router.get("/tenant/{tenant_id}", dependencies=[Depends(require_flow_view)])
def get_tenant_flow(
    tenant_id: str,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
):
    resolved_request_tenant = _resolve_request_tenant(db=db, tenant_id_header=x_tenant_id)
    try:
        parsed_flow_id = uuid.UUID(tenant_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Flow não encontrado")

    flow = db.query(Flow).filter(
        Flow.id == parsed_flow_id,
        Flow.tenant_id == resolved_request_tenant.id,
        Flow.deleted_at.is_(None),
        Flow.is_deleted.is_(False),
    ).first()
    if not flow:
        raise HTTPException(status_code=404, detail="Flow não encontrado")

    graph = get_flow_graph(db=db, tenant_id=flow.tenant_id, flow_id=str(flow.id))
    return {
        "id": str(flow.id),
        "name": flow.name,
        "version_id": graph.get("version_id"),
        "source": graph.get("source"),
        "nodes": graph.get("nodes") or [],
        "edges": graph.get("edges") or [],
        "is_active": flow.is_active,
    }


@router.post("/tenant/{tenant_id}", dependencies=[Depends(require_flow_manage)])
def save_tenant_flow(
    tenant_id: str,
    payload: FlowBuilderPayload,
    flow_id: str | None = None,
    db: Session = Depends(get_db),
):
    tenant = _resolve_tenant(db=db, tenant_id=tenant_id)
    if not tenant:
        return dict(_EMPTY_FLOW)

    normalized_nodes = normalize_delay_nodes(payload.nodes or [])
    normalized_edges = payload.edges or []
    _log_flow_save_request(flow_id=flow_id or "default", tenant_id=tenant.id, nodes=normalized_nodes, edges=normalized_edges)
    logger.info("[FLOW SAVE] nodes: %s", len(normalized_nodes))
    validate_flow_payload_or_400(normalized_nodes, normalized_edges)

    existing_graph = get_flow_graph(db=db, tenant_id=tenant.id, flow_id=flow_id or "default")
    existing_nodes = existing_graph.get("nodes") if isinstance(existing_graph, dict) else []
    if existing_nodes and not (payload.nodes or []) and not (payload.edges or []):
        logger.error("[FLOW VERSION BLOCKED] flow_id=%s reason=empty_payload_would_overwrite_existing", flow_id or "default")
        _block_invalid_flow_save()

    save_flow_graph(
        db=db,
        tenant_id=tenant.id,
        flow_id=flow_id or "default",
        nodes=normalized_nodes,
        edges=normalized_edges,
    )
    db.commit()

    graph = get_flow_graph(db=db, tenant_id=tenant.id, flow_id=flow_id or "default")
    saved_flow = resolve_flow(db=db, tenant_id=tenant.id, flow_id=flow_id or "default")
    _log_flow_save_result(flow=saved_flow, version=saved_flow.current_version)
    return _normalize_flow_response(graph)


@crud_router.post("", response_model=FlowVersionResponse, dependencies=[Depends(require_flow_manage)])
def create_tenant_flow(
    payload: FlowCreatePayload,
    request: Request,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
    current_user: TenantUser = Depends(get_current_user),
):
    try:
        logger.info("[FLOW CREATE START]")
        tenant_uuid = _resolve_tenant_header(x_tenant_id)
        logger.info(
            "[FLOW CREATE TENANT] tenant_id=%s header_present=%s request_state_tenant_id=%s",
            tenant_uuid,
            bool(x_tenant_id),
            getattr(request.state, "tenant_id", None),
        )
        logger.info(
            "[FLOW CREATE USER] user_id=%s request_state_user_id=%s audit_user_id=%s",
            getattr(current_user, "id", None),
            getattr(request.state, "user_id", None),
            getattr(current_user, "id", None),
        )
        payload_data = payload.model_dump()
        logger.info("[FLOW CREATE PAYLOAD] name_present=%s nodes_count=%s edges_count=%s", bool(payload_data.get("name")), len(payload_data.get("nodes") or []), len(payload_data.get("edges") or []))
        if not isinstance(payload_data.get("nodes"), list) or not isinstance(payload_data.get("edges"), list):
            raise HTTPException(status_code=400, detail="Payload inválido")

        initial_nodes = payload_data.get("nodes") or []
        initial_edges = payload_data.get("edges") or []
        logger.info("[FLOW CREATE INPUT] tenant_id=%s nodes_count=%s edges_count=%s", str(tenant_uuid), len(initial_nodes), len(initial_edges))
        # TEMP DEBUG
        print(
            "CREATE FLOW:",
            {
                "name": payload_data.get("name"),
                "description": payload_data.get("description"),
                "is_active": payload_data.get("is_active"),
                "trigger_type": payload_data.get("trigger_type"),
                "priority": payload_data.get("priority"),
                "nodes_count": len(initial_nodes),
                "edges_count": len(initial_edges),
            },
        )
        flow_service = FlowService(db)
        logger.info(
            "[FLOW CREATE DB INSERT] tenant_id=%s flow_required_fields=%s version_required_fields=%s audit_enabled=%s",
            tenant_uuid,
            {
                "name": payload_data.get("name"),
                "trigger_type": payload_data.get("trigger_type"),
                "priority": payload_data.get("priority"),
                "status": payload_data.get("status"),
                "is_active": payload_data.get("is_active"),
            },
            {"nodes_count": len(initial_nodes), "edges_count": len(initial_edges), "version": 1},
            True,
        )
        flow = flow_service.create_flow(
            tenant_id=tenant_uuid,
            data={"name": payload_data.get("name")},
        )
        first_version = flow_service.create_version(flow=flow, tenant_id=tenant_uuid, nodes=initial_nodes, edges=initial_edges)
        _write_flow_audit_log(
            db,
            action="FLOW_CREATED",
            tenant_id=tenant_uuid,
            flow=flow,
            current_user=current_user,
            request=request,
        )
        logger.info(
            "[FLOW CREATE DB COMMIT] tenant_id=%s flow_id=%s version_id=%s audit_user_id=%s",
            tenant_uuid,
            flow.id,
            first_version.id if first_version else flow.current_version_id,
            current_user.id,
        )
        db.commit()
        db.refresh(flow)
        logger.info(
            "[FLOW CREATE SUCCESS] tenant_id=%s flow_id=%s version_id=%s",
            tenant_uuid,
            flow.id,
            first_version.id if first_version else flow.current_version_id,
        )
        return _serialize_flow_version_response(
            flow=flow,
            nodes=flow.current_version.nodes if flow.current_version else [],
            edges=flow.current_version.edges if flow.current_version else [],
            version_id=first_version.id if first_version else flow.current_version_id,
            version=flow.version,
        )
    except Exception as e:
        failing_frame = traceback.extract_tb(e.__traceback__)[-1] if e.__traceback__ else None
        logger.exception("[FLOW CREATE EXCEPTION]")
        if failing_frame:
            logger.error(
                "[FLOW CREATE EXCEPTION] raised_at=%s:%s in %s line=%s",
                failing_frame.filename,
                failing_frame.lineno,
                failing_frame.name,
                failing_frame.line,
            )
        print(traceback.format_exc())
        return JSONResponse(
            status_code=500,
            content={
                "error": str(e),
                "type": type(e).__name__,
            },
        )


@crud_router.get("", dependencies=[Depends(require_flow_view)])
def list_tenant_flows(
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
):
    tenant_uuid = _resolve_tenant_header(x_tenant_id)
    metrics = get_flow_list_metrics(db=db, tenant_id=tenant_uuid)
    return [_serialize_flow(item, metrics=metrics.get(item.id)) for item in get_flows(db=db, tenant_id=tenant_uuid)]


@crud_router.get("/{flow_id}", response_model=FlowVersionResponse, dependencies=[Depends(require_flow_view)])
def get_tenant_flow_by_id(
    flow_id: str,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
):
    tenant_uuid = _resolve_tenant_header(x_tenant_id)
    parsed_flow_id = parse_flow_id(flow_id)
    if not isinstance(parsed_flow_id, uuid.UUID):
        raise HTTPException(status_code=404, detail="Flow não encontrado")

    flow = db.query(Flow).filter(
        Flow.id == parsed_flow_id,
        Flow.tenant_id == tenant_uuid,
        Flow.deleted_at.is_(None),
        Flow.is_deleted.is_(False),
    ).first()
    logger.info("[FLOW GET DEBUG] tenant_id=%s flow_id=%s query_result=%s", str(tenant_uuid), flow_id, str(flow.id) if flow else None)

    if not flow:
        logger.error("[FLOW GET ERROR] tenant_id=%s flow_id=%s reason=flow_not_found", str(tenant_uuid), flow_id)
        raise HTTPException(status_code=404, detail="Flow não encontrado")

    resolved = FlowService(db).get_flow_with_version(flow)
    nodes = resolved["nodes"]
    edges = resolved["edges"]
    version = resolved["version"]
    logger.info("[FLOW LOAD] flow_id=%s version=%s nodes_count=%s", str(flow.id), version, len(nodes))

    return _serialize_flow_version_response(
        flow=flow,
        nodes=nodes,
        edges=edges,
        version_id=flow.current_version_id,
        version=version,
    )


@crud_router.get("/{flow_id}/export", dependencies=[Depends(require_flow_view)])
def export_tenant_flow(
    flow_id: str,
    request: Request,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
    current_user: TenantUser = Depends(get_current_user),
):
    """Download the current editor definition without publishing or activating it."""

    tenant_uuid = _resolve_tenant_header(x_tenant_id)
    # Authentication normally enforces this already.  Keep an explicit fail-closed
    # guard here because export is a data-exfiltration boundary.
    if str(current_user.tenant_id) != str(tenant_uuid):
        raise HTTPException(status_code=404, detail="Flow não encontrado")
    if str(getattr(current_user, "role", "")).lower() not in {"owner", "admin", "member", "viewer"}:
        raise HTTPException(status_code=403, detail="Permissão insuficiente")

    flow = _get_flow_by_identifier(db=db, flow_id=flow_id, tenant_id=tenant_uuid)
    if not flow:
        # The same response is used for absent and cross-tenant IDs to prevent IDOR.
        raise HTTPException(status_code=404, detail="Flow não encontrado")
    resolved = FlowService(db).get_flow_with_version(flow)
    try:
        payload = build_flow_export(flow, nodes=resolved["nodes"], edges=resolved["edges"])
    except FlowExportError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    _write_flow_audit_log(
        db,
        action="FLOW_EXPORTED",
        tenant_id=tenant_uuid,
        flow=flow,
        current_user=current_user,
        request=request,
        metadata={"schema_version": payload["schema_version"]},
    )
    db.commit()
    filename = safe_export_filename(flow.name)
    return JSONResponse(
        content=payload,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


@crud_router.get("/{flow_id}/analytics", dependencies=[Depends(require_flow_view)])
def get_tenant_flow_analytics(
    flow_id: str,
    period: str = "7d",
    range: str | None = None,
    version: str | None = None,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
):
    tenant_uuid = _resolve_tenant_header(x_tenant_id)
    flow = _get_flow_by_identifier(db=db, flow_id=flow_id, tenant_id=tenant_uuid)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    requested_period = range or period
    resolved_period = resolve_analytics_period(requested_period)
    if resolved_period != requested_period:
        logger.info("[FLOW ANALYTICS] invalid period=%s fallback=%s allowed=%s", requested_period, resolved_period, "|".join(PERIODS.keys()))

    selected_version_id = None
    all_versions = True
    if version == "active":
        selected_version_id = flow.published_version_id or flow.current_version_id
        all_versions = selected_version_id is None
    elif version and version != "all":
        try:
            selected_version_id = uuid.UUID(version)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid flow version")
        exists = db.query(FlowVersion.id).filter(FlowVersion.id == selected_version_id, FlowVersion.flow_id == flow.id, FlowVersion.tenant_id == tenant_uuid).first()
        if not exists:
            raise HTTPException(status_code=404, detail="Flow version not found")
        all_versions = False

    analytics = get_flow_analytics(db=db, tenant_id=tenant_uuid, flow_id=flow.id, period=resolved_period, flow_version_id=selected_version_id, all_versions=all_versions)
    logger.info("[FLOW ANALYTICS] flow_id=%s tenant_id=%s analytics=%s", flow_id, tenant_uuid, analytics)
    return analytics


@crud_router.post("/{flow_id}/save", response_model=FlowVersionResponse, dependencies=[Depends(require_flow_manage)])
async def update_tenant_flow(
    flow_id: str,
    request: Request,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
    current_user: TenantUser = Depends(get_current_user),
):
    try:
        tenant_uuid = _resolve_tenant_header(x_tenant_id)
        payload = await request.json()
        payload_data = payload if isinstance(payload, dict) else {}
        if not isinstance(payload_data.get("nodes"), list) or not isinstance(payload_data.get("edges"), list):
            raise HTTPException(status_code=400, detail="Payload inválido")
        _log_flow_save_request(flow_id=flow_id, tenant_id=tenant_uuid, nodes=payload_data.get("nodes") or [], edges=payload_data.get("edges") or [])
        logger.info("[FLOW SAVE] tenant_id=%s nodes_count=%s edges_count=%s", str(tenant_uuid), len(payload_data.get("nodes") or []), len(payload_data.get("edges") or []))
        payload_model = FlowUpdate(**payload_data)
        logger.info("[FLOW RECEIVED] flow_id=%s nodes_count=%s edges_count=%s", flow_id, len(payload_model.nodes or []), len(payload_model.edges or []))
        flow_update_fields = {
            "name",
            "description",
            "is_active",
            "trigger_type",
            "trigger_value",
            "keywords",
            "stop_words",
            "priority",
            "version",
        }

        flow = _get_flow_by_identifier(db=db, flow_id=flow_id, tenant_id=tenant_uuid)
        if not flow:
            raise HTTPException(status_code=404, detail="Flow não encontrado")

        update_data = {key: value for key, value in payload_data.items() if key in flow_update_fields}
        for key, value in update_data.items():
            setattr(flow, key, value)
        if flow.is_active:
            db.query(Flow).filter(
                Flow.tenant_id == tenant_uuid,
                Flow.id != flow.id,
            ).update({Flow.is_active: False}, synchronize_session=False)

        nodes = []
        for node in payload_model.nodes or []:
            nodes.append(
                {
                    "id": str(node.id),
                    "type": node.type or "default",
                    "position": node.position or {"x": 0, "y": 0},
                    "data": node.data or {},
                }
            )
        nodes = _ensure_start_node(nodes)
        edges = payload_model.edges or []
        edges_json = _normalize_flow_edges(edges)
        nodes_json = nodes
        logger.info("[FLOW SAVE OK] nodes=%s edges=%s", len(nodes_json), len(edges_json))
        logger.info("[FLOW VALIDATING] flow_id=%s nodes_count=%s edges_count=%s", flow_id, len(nodes), len(edges_json))
        
        persisted_nodes = flow.current_version.nodes if flow.current_version and isinstance(flow.current_version.nodes, list) else []
        if len(persisted_nodes) > 2 and len(nodes) <= 1:
            raise HTTPException(
                status_code=400,
                detail="Bloqueado: tentativa de sobrescrever fluxo válido com fluxo vazio",
            )
        try:
            validate_flow_payload_or_400(nodes_json, edges_json)
        except HTTPException:
            _log_flow_version_blocked(flow.id, len(nodes))
            incoming_nodes = payload_model.nodes or []
            incoming_edges = payload_model.edges or []
            if persisted_nodes and not incoming_nodes and not incoming_edges:
                logger.error("[FLOW VERSION BLOCKED] flow_id=%s reason=empty_payload_would_overwrite_existing", str(flow.id))
            raise

        flow_service = FlowService(db)
        nova = flow_service.create_version(flow=flow, tenant_id=tenant_uuid, nodes=nodes_json, edges=edges_json)
        _log_flow_save_result(flow=flow, version=nova)

        db.query(FlowVersion).filter(
            FlowVersion.flow_id == flow.id,
            FlowVersion.tenant_id == tenant_uuid,
            FlowVersion.id != nova.id,
        ).update(
            {"is_active": False, "is_published": False},
            synchronize_session=False,
        )

        invalidate_flow_runtime_cache(flow.id)
        _write_flow_audit_log(
            db,
            action="FLOW_UPDATED",
            tenant_id=tenant_uuid,
            flow=flow,
            current_user=current_user,
            request=request,
            metadata={"version_id": str(nova.id), "nodes_count": len(nodes_json), "edges_count": len(edges_json)},
        )
        if flow.is_active:
            logger.info("[FLOW ACTIVE]: %s", flow.id)
        db.commit()
        logger.info("[FLOW STORED GRAPH] flow_id=%s nodes_count=%s edges_count=%s", str(flow.id), len(getattr(flow, "nodes", None) or []), len(getattr(flow, "edges", None) or []))

        logger.info("[FLOW SAVE] tenant_id=%s flow_id=%s version_id=%s request_id=%s nodes_count=%s edges_count=%s", str(tenant_uuid), str(flow.id), str(nova.id), None, len(nodes_json), len(edges_json))
        db.refresh(flow)
        resolved = flow_service.get_flow_with_version(flow)
        return _serialize_flow_version_response(
            flow=flow,
            nodes=resolved["nodes"],
            edges=resolved["edges"],
            version_id=flow.current_version_id,
            version=flow.version,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("[FLOW SAVE ERROR] failed to save tenant flow")
        raise HTTPException(status_code=500, detail="Erro interno")


@crud_router.delete("/{flow_id}", response_model=DeleteFlowResponse, dependencies=[Depends(require_flow_manage)])
def delete_tenant_flow(
    flow_id: str,
    request: Request,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
    current_user: TenantUser = Depends(get_current_user),
):
    tenant_uuid = _resolve_tenant_header(x_tenant_id)
    flow = _get_flow_by_identifier(db=db, flow_id=flow_id, tenant_id=tenant_uuid)

    if not flow:
        return {"success": True, "mode": "hard_delete"}

    in_use_query = db.query(Conversation).filter(Conversation.current_flow_id == flow.id)
    if tenant_uuid is not None:
        in_use_query = in_use_query.filter(Conversation.tenant_id == tenant_uuid)
    is_in_use = db.query(in_use_query.exists()).scalar()

    if is_in_use:
        flow.is_deleted = True
        flow.deleted_at = datetime.utcnow()
        _write_flow_audit_log(
            db,
            action="FLOW_DELETED",
            tenant_id=tenant_uuid,
            flow=flow,
            current_user=current_user,
            request=request,
            metadata={"mode": "soft_delete"},
        )
        db.commit()
        return {"success": True, "mode": "soft_delete"}

    try:
        _write_flow_audit_log(
            db,
            action="FLOW_DELETED",
            tenant_id=tenant_uuid,
            flow=flow,
            current_user=current_user,
            request=request,
            metadata={"mode": "hard_delete"},
        )
        db.delete(flow)
        db.commit()
        return {"success": True, "mode": "hard_delete"}
    except Exception:
        db.rollback()
        logger.exception(
            "[FLOW DELETE FALLBACK] hard delete failed; applying soft delete",
            extra={"flow_id": str(flow.id), "tenant_id": str(tenant_uuid) if tenant_uuid else None},
        )
        flow.is_deleted = True
        flow.deleted_at = datetime.utcnow()
        _write_flow_audit_log(
            db,
            action="FLOW_DELETED",
            tenant_id=tenant_uuid,
            flow=flow,
            current_user=current_user,
            request=request,
            metadata={"mode": "soft_delete_fallback"},
        )
        db.commit()
        return {"success": True, "mode": "soft_delete"}


@crud_router.put("/{flow_id}/activate", dependencies=[Depends(require_flow_activate)])
def activate_tenant_flow(
    flow_id: str,
    request: Request,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
    current_user: TenantUser = Depends(get_current_user),
):
    tenant_uuid = _resolve_tenant_header(x_tenant_id)
    logger.info("[BUILDER TENANT]\ntenant_id=%s", tenant_uuid)
    flow = _get_flow_by_identifier(db=db, flow_id=flow_id, tenant_id=tenant_uuid)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow não encontrado")
    try:
        assert_flow_matches_whatsapp_tenant(db=db, flow=flow)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    flow = activate_flow_exclusively(
        db=db,
        tenant_id=tenant_uuid,
        flow=flow,
        ensure_published=_ensure_published_snapshot_callback,
    )
    invalidate_flow_runtime_cache(flow.id)
    _write_flow_audit_log(
        db,
        action="FLOW_PUBLISHED",
        tenant_id=tenant_uuid,
        flow=flow,
        current_user=current_user,
        request=request,
        metadata={"published_version_id": str(flow.published_version_id) if flow.published_version_id else None},
    )
    db.commit()
    db.refresh(flow)
    logger.info(
        "[FLOW ACTIVATED]\nflow_id=%s\npublished_version_id=%s",
        flow.id,
        flow.published_version_id,
    )
    return _serialize_flow(flow)


@crud_router.post("/deactivate", dependencies=[Depends(require_flow_activate)])
def deactivate_tenant_flows(
    request: Request,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
    current_user: TenantUser = Depends(get_current_user),
):
    tenant_uuid = _resolve_tenant_header(x_tenant_id)
    active_flows = deactivate_tenant_flows_exclusively(db=db, tenant_id=tenant_uuid)
    for flow in active_flows:
        flow.is_active = False
        _write_flow_audit_log(
            db,
            action="FLOW_UNPUBLISHED",
            tenant_id=tenant_uuid,
            flow=flow,
            current_user=current_user,
            request=request,
            metadata={"scope": "tenant_deactivate"},
        )
    db.commit()
    return {"success": True}


@crud_router.patch("/{flow_id}/status", dependencies=[Depends(require_flow_activate)])
def update_tenant_flow_status(
    flow_id: str,
    payload: FlowStatusPayload,
    request: Request,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
    current_user: TenantUser = Depends(get_current_user),
):
    tenant_uuid = _resolve_tenant_header(x_tenant_id)
    logger.info("[BUILDER TENANT]\ntenant_id=%s", tenant_uuid)
    flow = _get_flow_by_identifier(db=db, flow_id=flow_id, tenant_id=tenant_uuid)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow não encontrado")

    if payload.is_active:
        try:
            assert_flow_matches_whatsapp_tenant(db=db, flow=flow)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        flow = activate_flow_exclusively(
            db=db,
            tenant_id=tenant_uuid,
            flow=flow,
            ensure_published=_ensure_published_snapshot_callback,
        )
        invalidate_flow_runtime_cache(flow.id)
    else:
        flow.is_active = False
        db.add(flow)
    _write_flow_audit_log(
        db,
        action="FLOW_PUBLISHED" if payload.is_active else "FLOW_UNPUBLISHED",
        tenant_id=tenant_uuid,
        flow=flow,
        current_user=current_user,
        request=request,
        metadata={"is_active": payload.is_active},
    )
    db.commit()
    db.refresh(flow)
    if payload.is_active:
        logger.info(
            "[FLOW ACTIVATED]\nflow_id=%s\npublished_version_id=%s",
            flow.id,
            flow.published_version_id,
        )
    return _serialize_flow(flow)


@crud_router.put("/{flow_id}/rename", dependencies=[Depends(require_flow_manage)])
def rename_tenant_flow(
    flow_id: str,
    payload: RenameFlowPayload,
    request: Request,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
    current_user: TenantUser = Depends(get_current_user),
):
    tenant_uuid = _resolve_tenant_header(x_tenant_id)
    return _rename_flow_name(
        db=db,
        flow_id=flow_id,
        payload=payload,
        tenant_id=tenant_uuid,
        request=request,
        current_user=current_user,
    )


@router.put("/{flow_id}/rename", dependencies=[Depends(require_flow_manage)])
def rename_flow_route(
    flow_id: str,
    payload: RenameFlowPayload,
    request: Request,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
    current_user: TenantUser = Depends(get_current_user),
):
    tenant = _resolve_request_tenant(db=db, tenant_id_header=x_tenant_id)
    return _rename_flow_name(
        db=db,
        flow_id=flow_id,
        payload=payload,
        tenant_id=tenant.id,
        request=request,
        current_user=current_user,
    )


@crud_router.post("/{flow_id}/duplicate", dependencies=[Depends(require_flow_manage)])
def duplicate_tenant_flow(
    flow_id: str,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
):
    tenant_uuid = _resolve_tenant_header(x_tenant_id)
    source_flow = _get_flow_by_identifier(db=db, flow_id=flow_id, tenant_id=tenant_uuid)
    if not source_flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    flow = duplicate_flow(db=db, flow_id=source_flow.id, tenant_id=tenant_uuid)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    db.commit()
    db.refresh(flow)
    return _serialize_flow(flow)


@crud_router.get("/{flow_id}/versions", dependencies=[Depends(require_flow_view)])
def list_tenant_flow_versions(
    flow_id: str,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
):
    tenant_uuid = _resolve_tenant_header(x_tenant_id)
    flow = _get_flow_by_identifier(db=db, flow_id=flow_id, tenant_id=tenant_uuid)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    versions = db.execute(
        _flow_version_select(db)
        .where(FlowVersion.flow_id == flow.id, FlowVersion.tenant_id == tenant_uuid)
        .order_by(FlowVersion.created_at.desc(), FlowVersion.version.desc())
    ).scalars().all()

    return [_serialize_flow_version(item, flow.current_version_id) for item in versions]


@crud_router.get("/{flow_id}/debug-versions", dependencies=[Depends(require_flow_view)])
def debug_tenant_flow_versions(
    flow_id: str,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
):
    tenant_uuid = _resolve_tenant_header(x_tenant_id)
    flow = _get_flow_by_identifier(db=db, flow_id=flow_id, tenant_id=tenant_uuid)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    versions = (
        db.query(FlowVersion)
        .filter(FlowVersion.flow_id == flow.id, FlowVersion.tenant_id == tenant_uuid)
        .order_by(FlowVersion.version.desc(), FlowVersion.created_at.desc())
        .all()
    )
    payload_versions: list[dict[str, Any]] = []
    for version in versions:
        nodes = version.nodes if isinstance(version.nodes, list) else []
        start_node_id, start_text_preview = _extract_start_node_metadata(nodes)
        payload_versions.append(
            {
                "id": str(version.id),
                "version": version.version,
                "is_active": bool(version.is_active),
                "is_published": bool(version.is_published),
                "nodes_count": len(nodes),
                "start_node_id": start_node_id,
                "start_text_preview": start_text_preview,
                "created_at": version.created_at.isoformat() if version.created_at else None,
            }
        )

    builder_graph = get_flow_for_builder(db=db, tenant_id=tenant_uuid, flow_id=str(flow.id))
    builder_nodes = builder_graph.get("nodes") if isinstance(builder_graph.get("nodes"), list) else []

    return {
        "flow_id": str(flow.id),
        "current_version_id": str(flow.current_version_id) if flow.current_version_id else None,
        "published_version_id": str(flow.published_version_id) if flow.published_version_id else None,
        "versions": payload_versions,
        "builder_graph": builder_graph,
        "builder_source": builder_graph.get("source"),
        "start_text_preview_builder": _extract_start_preview(builder_nodes),
    }


@crud_router.post("/{flow_id}/admin-hard-reset-runtime", dependencies=[Depends(require_flow_manage)])
def admin_hard_reset_runtime(
    flow_id: str,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
):
    tenant_uuid = _resolve_tenant_header(x_tenant_id)
    flow = _get_flow_by_identifier(db=db, flow_id=flow_id, tenant_id=tenant_uuid)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    builder_graph = get_flow_for_builder(db=db, tenant_id=tenant_uuid, flow_id=str(flow.id))
    nodes = builder_graph.get("nodes") if isinstance(builder_graph, dict) else []
    edges = builder_graph.get("edges") if isinstance(builder_graph, dict) else []
    nodes = nodes if isinstance(nodes, list) else []
    edges = edges if isinstance(edges, list) else []
    if not nodes:
        raise HTTPException(status_code=400, detail="Builder graph vazio; reset cancelado sem alterações")
    validate_flow_payload_or_400(nodes, edges)

    old_versions_count = (
        db.query(FlowVersion)
        .filter(FlowVersion.flow_id == flow.id, FlowVersion.tenant_id == tenant_uuid)
        .count()
    )
    db.query(FlowVersion).filter(FlowVersion.flow_id == flow.id, FlowVersion.tenant_id == tenant_uuid).update(
        {FlowVersion.is_active: False, FlowVersion.is_published: False},
        synchronize_session=False,
    )
    flow.current_version_id = None
    flow.published_version_id = None
    db.flush()

    deleted_sessions_count = (
        db.query(FlowSession)
        .filter(FlowSession.flow_id == flow.id, FlowSession.tenant_id == tenant_uuid)
        .delete(synchronize_session=False)
    )

    cleared_cache_keys_count = _clear_runtime_related_redis_keys(flow.id, tenant_uuid)
    invalidate_flow_runtime_cache(flow.id)

    last_version = db.execute(
        select(FlowVersion.version)
        .where(FlowVersion.flow_id == flow.id, FlowVersion.tenant_id == tenant_uuid)
        .order_by(FlowVersion.version.desc())
        .limit(1)
    ).scalar()
    next_version_number = (last_version or 0) + 1
    new_version = FlowVersion(
        flow_id=flow.id,
        tenant_id=tenant_uuid,
        version=next_version_number,
        is_active=True,
        is_published=True,
    )
    apply_flow_version_snapshot_metadata(new_version, nodes, edges)
    db.add(new_version)
    db.flush()
    flow.current_version_id = new_version.id
    flow.published_version_id = new_version.id
    flow.version = new_version.version
    flow.status = "published"
    db.add(flow)
    db.commit()

    start_node_id, start_text_preview = _extract_start_node_metadata(nodes)
    published = flow.published_version
    pub_nodes = published.nodes if published and isinstance(published.nodes, list) else []
    pub_edges = published.edges if published and isinstance(published.edges, list) else []
    pub_start_node_id, pub_start_preview = _extract_start_node_metadata(pub_nodes)
    return {
        "flow_id": str(flow.id),
        "tenant_id": str(tenant_uuid),
        "new_version_id": str(new_version.id),
        "new_version_number": new_version.version,
        "nodes_count": len(nodes),
        "edges_count": len(edges),
        "start_node_id": start_node_id,
        "start_text_preview": start_text_preview,
        "deleted_or_disabled_versions_count": old_versions_count,
        "deleted_sessions_count": deleted_sessions_count,
        "cleared_cache_keys_count": cleared_cache_keys_count,
    }


@crud_router.get("/{flow_id}/admin-runtime-audit", dependencies=[Depends(require_flow_view)])
@crud_router.get("/{flow_id}/runtime-audit", dependencies=[Depends(require_flow_view)])
def admin_runtime_audit(
    flow_id: str,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
):
    tenant_uuid = _resolve_tenant_header(x_tenant_id)
    flow = _get_flow_by_identifier(db=db, flow_id=flow_id, tenant_id=tenant_uuid)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    versions = (
        db.query(FlowVersion)
        .filter(FlowVersion.flow_id == flow.id, FlowVersion.tenant_id == tenant_uuid)
        .order_by(FlowVersion.version.desc())
        .all()
    )
    old_markers = [
        "Boa 👋 Me fala melhor...",
        "Fala! 👋 Você já usa WhatsApp para vender ou atender clientes?",
    ]
    versions_payload: list[dict[str, Any]] = []
    old_text_hits: list[dict[str, Any]] = []
    for version in versions:
        nodes = version.nodes if isinstance(version.nodes, list) else []
        start_node_id, preview = _extract_start_node_metadata(nodes)
        has_old = any(marker in preview for marker in old_markers)
        if has_old:
            old_text_hits.append({"source": "flow_version", "version_id": str(version.id), "preview": preview})
        versions_payload.append(
            {
                "id": str(version.id),
                "version": version.version,
                "is_active": bool(version.is_active),
                "is_published": bool(version.is_published),
                "nodes_count": len(nodes),
                "edges_count": len(version.edges) if isinstance(version.edges, list) else 0,
                "start_node_id": start_node_id,
                "start_text_preview": preview,
            }
        )

    runtime_source = "unknown"
    try:
        runtime_graph = resolve_runtime_flow_graph(db=db, tenant_id=tenant_uuid, flow_id=str(flow.id))
        runtime_source = str(runtime_graph.get("source") or "unknown")
        runtime_preview = _extract_start_preview(runtime_graph.get("nodes") if isinstance(runtime_graph.get("nodes"), list) else [])
        if any(marker in runtime_preview for marker in old_markers):
            old_text_hits.append({"source": "runtime_graph", "preview": runtime_preview})
    except HTTPException as exc:
        runtime_graph = {"error": exc.detail}
        runtime_source = "error"

    sessions_total = db.query(FlowSession).filter(FlowSession.flow_id == flow.id, FlowSession.tenant_id == tenant_uuid).count()
    sessions_by_user_rows = (
        db.query(FlowSession.user_identifier, FlowSession.id)
        .filter(FlowSession.flow_id == flow.id, FlowSession.tenant_id == tenant_uuid)
        .all()
    )
    sessions_by_user: dict[str, int] = {}
    for user_identifier, _ in sessions_by_user_rows:
        key = str(user_identifier or "unknown")
        sessions_by_user[key] = sessions_by_user.get(key, 0) + 1

    published = flow.published_version
    pub_nodes = published.nodes if published and isinstance(published.nodes, list) else []
    pub_edges = published.edges if published and isinstance(published.edges, list) else []
    pub_start_node_id, pub_start_preview = _extract_start_node_metadata(pub_nodes)
    return {
        "flow_id": str(flow.id),
        "tenant_id": str(tenant_uuid),
        "published_version_id": str(flow.published_version_id) if flow.published_version_id else None,
        "current_version_id": str(flow.current_version_id) if flow.current_version_id else None,
        "versions": versions_payload,
        "runtime_source": runtime_source,
        "runtime_graph": runtime_graph,
        "graph_checksum": _graph_checksum(pub_nodes, pub_edges),
        "start_node_id": pub_start_node_id,
        "start_text_preview": pub_start_preview,
        "runtime_sessions_total": sessions_total,
        "runtime_sessions_by_user": sessions_by_user,
        "legacy_text_found": bool(old_text_hits),
        "legacy_text_hits": old_text_hits,
    }




@crud_router.get("/{flow_id}/publish-debug", dependencies=[Depends(require_flow_view)])
def publish_debug(flow_id: str, x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"), db: Session = Depends(get_db)):
    tenant_uuid = _resolve_tenant_header(x_tenant_id)
    flow = _get_flow_by_identifier(db=db, flow_id=flow_id, tenant_id=tenant_uuid)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    builder_nodes, builder_edges = _builder_graph_from_flow(flow)
    builder_checksum = _graph_checksum(builder_nodes, builder_edges)
    last_published = flow.published_version
    pub_nodes = last_published.nodes if last_published and isinstance(last_published.nodes, list) else []
    pub_edges = last_published.edges if last_published and isinstance(last_published.edges, list) else []
    return {
        "flow_id": str(flow.id),
        "builder_graph": {"nodes": builder_nodes, "edges": builder_edges, "checksum": builder_checksum, "start_text_preview": _extract_start_preview(builder_nodes)},
        "graph_used_in_publish": {"nodes": builder_nodes, "edges": builder_edges, "checksum": builder_checksum, "start_text_preview": _extract_start_preview(builder_nodes)},
        "last_published_graph": {"nodes": pub_nodes, "edges": pub_edges, "checksum": _graph_checksum(pub_nodes, pub_edges) if pub_nodes else None, "start_text_preview": _extract_start_preview(pub_nodes)},
        "differences": {
            "checksum_mismatch": builder_checksum != (_graph_checksum(pub_nodes, pub_edges) if pub_nodes else None),
            "start_text_preview_mismatch": _extract_start_preview(builder_nodes) != _extract_start_preview(pub_nodes),
        },
    }
@crud_router.post("/{flow_id}/versions/restore", dependencies=[Depends(require_flow_manage)])
def restore_tenant_flow_version(
    flow_id: str,
    payload: RestoreFlowVersionPayload,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
):
    tenant_uuid = _resolve_tenant_header(x_tenant_id)
    flow = _get_flow_by_identifier(db=db, flow_id=flow_id, tenant_id=tenant_uuid)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    if payload.version_id:
        flow_version = db.execute(
            _flow_version_select(db).where(FlowVersion.id == payload.version_id, FlowVersion.flow_id == flow.id, FlowVersion.tenant_id == tenant_uuid)
        ).scalars().first()
    else:
        flow_version = db.execute(
            _flow_version_select(db).where(FlowVersion.flow_id == flow.id, FlowVersion.tenant_id == tenant_uuid).order_by(FlowVersion.version.desc()).limit(1)
        ).scalars().first()
    if not flow_version:
        raise HTTPException(status_code=404, detail="Flow version not found")

    db.query(FlowVersion).filter(FlowVersion.flow_id == flow.id, FlowVersion.tenant_id == tenant_uuid).update(
        {FlowVersion.is_active: False},
        synchronize_session=False,
    )
    db.query(FlowVersion).filter(FlowVersion.id == flow_version.id, FlowVersion.tenant_id == tenant_uuid).update(
        {FlowVersion.is_active: True},
        synchronize_session=False,
    )
    flow.current_version_id = flow_version.id
    flow.version = flow_version.version
    invalidate_flow_runtime_cache(flow.id)
    db.add(flow)
    db.commit()
    db.refresh(flow)

    return _serialize_flow(flow)


@crud_router.post("/{flow_id}/restore/{version_id}", dependencies=[Depends(require_flow_manage)])
def restore_tenant_flow_version_by_path(
    flow_id: str,
    version_id: uuid.UUID,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
):
    payload = RestoreFlowVersionPayload(version_id=version_id)
    return restore_tenant_flow_version(flow_id=flow_id, payload=payload, x_tenant_id=x_tenant_id, db=db)


@router.get("/{flow_id}/versions", dependencies=[Depends(require_flow_view)])
def list_flow_versions_by_id(
    flow_id: str,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
):
    tenant = _resolve_request_tenant(db=db, tenant_id_header=x_tenant_id)
    flow = _get_flow_by_identifier(db=db, flow_id=flow_id, tenant_id=tenant.id)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    versions = db.execute(
        _flow_version_select(db)
        .where(FlowVersion.flow_id == flow.id, FlowVersion.tenant_id == tenant.id)
        .order_by(FlowVersion.created_at.desc(), FlowVersion.version.desc())
    ).scalars().all()
    return [_serialize_flow_version(item, flow.current_version_id) for item in versions]


@router.post("/{flow_id}/restore/{version_id}", dependencies=[Depends(require_flow_manage)])
def restore_flow_version_by_id(
    flow_id: str,
    version_id: uuid.UUID,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
):
    tenant = _resolve_request_tenant(db=db, tenant_id_header=x_tenant_id)
    flow = _get_flow_by_identifier(db=db, flow_id=flow_id, tenant_id=tenant.id)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    flow_version = db.execute(
        _flow_version_select(db).where(FlowVersion.id == version_id, FlowVersion.flow_id == flow.id, FlowVersion.tenant_id == tenant.id)
    ).scalars().first()
    if not flow_version:
        raise HTTPException(status_code=404, detail="Flow version not found")

    db.query(FlowVersion).filter(FlowVersion.flow_id == flow.id, FlowVersion.tenant_id == tenant.id).update(
        {FlowVersion.is_active: False},
        synchronize_session=False,
    )
    db.query(FlowVersion).filter(FlowVersion.id == flow_version.id, FlowVersion.tenant_id == tenant.id).update(
        {FlowVersion.is_active: True},
        synchronize_session=False,
    )
    flow.current_version_id = flow_version.id
    flow.version = flow_version.version
    invalidate_flow_runtime_cache(flow.id)
    db.add(flow)
    db.commit()
    db.refresh(flow)
    return _serialize_flow(flow)


@crud_router.get("/{flow_id}/published-snapshot", dependencies=[Depends(require_flow_view)])
def get_published_snapshot(
    flow_id: str,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
):
    tenant_uuid = _resolve_tenant_header(x_tenant_id)
    flow = _get_flow_by_identifier(db=db, flow_id=flow_id, tenant_id=tenant_uuid)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    version = None
    if flow.published_version_id:
        version = db.execute(
            select(FlowVersion).where(FlowVersion.id == flow.published_version_id, FlowVersion.flow_id == flow.id, FlowVersion.tenant_id == tenant_uuid)
        ).scalars().first()
    if not version:
        return {"flow_id": str(flow.id), "version_id": None, "nodes": [], "edges": [], "transitions": [], "snapshot": None, "nodes_count": 0, "edges_count": 0, "transitions_count": 0, "graph_hash": None}
    nodes = version.nodes_json if isinstance(getattr(version, "nodes_json", None), list) else version.nodes if isinstance(version.nodes, list) else []
    edges = version.edges_json if isinstance(getattr(version, "edges_json", None), list) else version.edges if isinstance(version.edges, list) else []
    snapshot = version.snapshot if isinstance(getattr(version, "snapshot", None), dict) else {}
    transitions = snapshot.get("transitions") if isinstance(snapshot.get("transitions"), list) else []
    return {
        "flow_id": str(flow.id),
        "version_id": str(version.id),
        "version": version.version,
        "nodes": nodes,
        "edges": edges,
        "transitions": transitions,
        "snapshot": snapshot or None,
        "start_node_id": snapshot.get("start_node_id") or getattr(version, "start_node_id", None),
        "nodes_count": getattr(version, "nodes_count", None) or len(nodes),
        "edges_count": getattr(version, "edges_count", None) or len(edges),
        "transitions_count": len(transitions),
        "graph_hash": getattr(version, "graph_hash", None) or getattr(version, "graph_checksum", None) or _graph_checksum(nodes, edges),
        "snapshot_hash": getattr(version, "v2_snapshot_hash", None) or snapshot.get("hash"),
    }


@crud_router.get("/{flow_id}/runtime-inspector", dependencies=[Depends(require_flow_view)])
def get_runtime_inspector(
    flow_id: str,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
):
    tenant_uuid = _resolve_tenant_header(x_tenant_id)
    flow = _get_flow_by_identifier(db=db, flow_id=flow_id, tenant_id=tenant_uuid)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    session = db.execute(
        select(FlowSession)
        .where(FlowSession.flow_id == flow.id, FlowSession.tenant_id == tenant_uuid)
        .order_by(FlowSession.updated_at.desc(), FlowSession.created_at.desc())
        .limit(1)
    ).scalars().first()
    version = None
    if session and session.flow_version_id:
        version = db.execute(select(FlowVersion).where(FlowVersion.id == session.flow_version_id, FlowVersion.tenant_id == tenant_uuid)).scalars().first()
    nodes = version.nodes_json if version and isinstance(getattr(version, "nodes_json", None), list) else version.nodes if version and isinstance(version.nodes, list) else []
    edges = version.edges_json if version and isinstance(getattr(version, "edges_json", None), list) else version.edges if version and isinstance(version.edges, list) else []
    editor_nodes = flow.nodes_json if isinstance(getattr(flow, "nodes_json", None), list) else flow.nodes if isinstance(flow.nodes, list) else []
    editor_edges = flow.edges_json if isinstance(getattr(flow, "edges_json", None), list) else flow.edges if isinstance(flow.edges, list) else []
    if version and isinstance(version.snapshot, dict):
        expanded_nodes = version.snapshot.get("nodes") if isinstance(version.snapshot.get("nodes"), list) else nodes
        expanded_edges = version.snapshot.get("edges") if isinstance(version.snapshot.get("edges"), list) else edges
    else:
        expanded_nodes, expanded_edges = _expand_ai_systems_for_runtime(copy.deepcopy(editor_nodes), copy.deepcopy(editor_edges))
    current_node_id = str(session.current_node_id) if session and session.current_node_id else None
    previous_node_id = None
    next_node_id = None
    if current_node_id:
        incoming = next((edge for edge in edges if isinstance(edge, dict) and str(edge.get("target")) == current_node_id), None)
        outgoing = next((edge for edge in edges if isinstance(edge, dict) and str(edge.get("source")) == current_node_id), None)
        previous_node_id = str(incoming.get("source")) if incoming else None
        next_node_id = str(outgoing.get("target")) if outgoing else None
    return {
        "flow_id": str(flow.id),
        "flow_version_id": str(session.flow_version_id) if session and session.flow_version_id else None,
        "session_id": str(session.id) if session else None,
        "status": session.status if session else None,
        "current_node_id": current_node_id,
        "previous_node_id": previous_node_id,
        "next_node_id": next_node_id,
        "editor_graph": {"nodes": editor_nodes, "edges": editor_edges},
        "expanded_runtime_graph": {"nodes": expanded_nodes, "edges": expanded_edges},
    }

@crud_router.post("/{flow_id}/publish", response_model=FlowVersionResponse, dependencies=[Depends(require_flow_publish)])
def publish_tenant_flow_version(
    flow_id: str,
    payload: PublishFlowPayload,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
):
    logger.info("[PUBLISH FLOW START] flow_id=%s", flow_id)
    try:
        tenant_uuid = _resolve_tenant_header(x_tenant_id)
        flow = _get_flow_by_identifier(db=db, flow_id=flow_id, tenant_id=tenant_uuid)
        if not flow:
            raise HTTPException(status_code=404, detail="Flow not found")

        db.refresh(flow)
        fresh_version = _publish_fresh_snapshot(db=db, flow=flow, reason="publish")
        if not fresh_version:
            raise ValueError("Fluxo sem conteúdo para publicar.")

        nodes = fresh_version.nodes if isinstance(fresh_version.nodes, list) else []
        edges = fresh_version.edges if isinstance(fresh_version.edges, list) else []

        _log_publish_source_divergence(
            flow=flow,
            published_version=fresh_version,
            candidate_nodes=nodes,
            candidate_edges=edges,
        )
        logger.info(
            "[PUBLISH FLOW GRAPH SNAPSHOT] flow_id=%s tenant_id=%s nodes_count=%s edges_count=%s node_ids=%s edge_pairs=%s raw_graph_keys=%s",
            flow_id,
            tenant_uuid,
            len(nodes),
            len(edges),
            [str(node.get("id")) for node in nodes if isinstance(node, dict)],
            [(str(edge.get("source")), str(edge.get("target"))) for edge in edges if isinstance(edge, dict)],
            list((getattr(flow, "graph", {}) or {}).keys()) if isinstance(getattr(flow, "graph", {}), dict) else [],
        )
        logger.info(
            "[PUBLISH FLOW VALIDATION] flow_id=%s nodes_count=%s edges_count=%s "
            "edge_ids_preview=%s internal_edge_ids_preview=%s edge_origin=fresh_version_snapshot",
            flow_id,
            len(nodes),
            len(edges),
            _publish_edge_ids_preview(edges),
            _publish_internal_edge_ids_preview(edges),
        )
        _validate_publish_graph_or_raise(nodes, edges)
        logger.info(
            "[PUBLISH FLOW PRE_VALIDATE] flow_id=%s nodes_count=%s edges_count=%s "
            "edge_ids_preview=%s internal_edge_ids_preview=%s edge_origin=fresh_version_snapshot",
            flow_id,
            len(nodes),
            len(edges),
            _publish_edge_ids_preview(edges),
            _publish_internal_edge_ids_preview(edges),
        )
        validate_flow_payload_or_400(nodes, edges)
        validation = validate_flow_graph(nodes, edges, mode="publish")
        if "TESTE FINAL 12345" in _extract_start_preview(_builder_graph_from_flow(flow)[0]) and "TESTE FINAL 12345" not in _extract_start_preview(nodes):
            raise ValueError("[PUBLISH SOURCE MISMATCH]")
        if validation["errors"]:
            first_error = validation["errors"][0] if validation["errors"] else {}
            reason = first_error.get("message") if isinstance(first_error, dict) else "Graph inválido para publicação."
            raise ValueError(reason)

        flow.status = "published"
        invalidate_flow_runtime_cache(flow.id)
        db.commit()
        db.refresh(flow)
        _log_publish_graph_snapshot(label="PUBLISH GRAPH", flow=flow, nodes=nodes, edges=edges, version=fresh_version)
        logger.info("[PUBLISH FLOW SUCCESS] flow_id=%s version_id=%s", flow_id, flow.published_version_id or fresh_version.id)
        return _serialize_flow_version_response(
            flow=flow,
            nodes=nodes,
            edges=edges,
            version_id=flow.published_version_id or fresh_version.id,
            version=flow.version,
            snapshot_hash=getattr(fresh_version, "v2_snapshot_hash", None),
        )
    except HTTPException as exc:
        logger.exception("[PUBLISH FLOW FAILED] flow_id=%s", flow_id)
        if isinstance(exc.detail, dict) and exc.detail.get("success") is False and exc.detail.get("errors"):
            # Publish exposes the canonical contract at the response root. The
            # legacy marker remains available during the client migration.
            return JSONResponse(status_code=exc.status_code, content=exc.detail)
        raise
    except ValueError as exc:
        db.rollback()
        logger.error("[PUBLISH FLOW FAILED] flow_id=%s reason=%s", flow_id, exc)
        return JSONResponse(status_code=400, content={"error": "INVALID_FLOW_GRAPH", "message": str(exc)})
    except Exception as e:
        db.rollback()
        logger.exception(
            "[PUBLISH FLOW UNEXPECTED ERROR] flow_id=%s tenant_id=%s type=%s message=%s",
            flow_id,
            x_tenant_id,
            type(e).__name__,
            str(e),
        )
        print("[PUBLISH FLOW UNEXPECTED ERROR]", type(e).__name__, str(e), flush=True)
        return JSONResponse(
            status_code=500,
            content={
                "error": "PUBLISH_FAILED",
                "message": "Erro inesperado ao publicar fluxo.",
                "debug_type": type(e).__name__,
                "debug_message": str(e),
            },
        )


@crud_router.post("/{flow_id}/republish", response_model=FlowVersionResponse, dependencies=[Depends(require_flow_publish)])
def republish_tenant_flow(
    flow_id: str,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
):
    tenant_uuid = _resolve_tenant_header(x_tenant_id)
    flow = _get_flow_by_identifier(db=db, flow_id=flow_id, tenant_id=tenant_uuid)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    fresh_version = _publish_fresh_snapshot(db=db, flow=flow, reason="republish")
    if not fresh_version:
        raise HTTPException(status_code=422, detail="Flow sem nodes para republicar")
    nodes = fresh_version.nodes if isinstance(fresh_version.nodes, list) else []
    edges = fresh_version.edges if isinstance(fresh_version.edges, list) else []
    validate_flow_payload_or_400(nodes, edges)
    validation = validate_flow_graph(nodes, edges, mode="publish")
    if "TESTE FINAL 12345" in _extract_start_preview(_builder_graph_from_flow(flow)[0]) and "TESTE FINAL 12345" not in _extract_start_preview(nodes):
        raise HTTPException(status_code=409, detail="[PUBLISH SOURCE MISMATCH]")
    if validation["errors"]:
        raise HTTPException(status_code=422, detail=validation)
    flow.status = "published"
    invalidate_flow_runtime_cache(flow.id)
    db.commit()
    db.refresh(flow)
    return _serialize_flow_version_response(flow=flow, nodes=nodes, edges=edges, version_id=fresh_version.id, version=fresh_version.version, snapshot_hash=getattr(fresh_version, "v2_snapshot_hash", None))


class FlowSimulationPayload(BaseModel):
    session_id: str | None = None
    message: str | None = None


@crud_router.post("/{flow_id}/simulate", dependencies=[Depends(require_flow_view)])
async def simulate_tenant_flow(
    flow_id: str,
    payload: FlowSimulationPayload,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: Session = Depends(get_db),
):
    try:
        import traceback

        print("[SIMULATOR START REQUEST]", flow_id)
        tenant_uuid = _resolve_tenant_header(x_tenant_id)
        logger.info("[SIMULATOR START REQUEST]")
        logger.info("[SIMULATOR TENANT] %s", str(tenant_uuid))
        print("[SIMULATOR TENANT OK]")
        logger.info("[SIMULATOR FLOW_ID] %s", flow_id)
        print("[SIMULATOR FLOW_ID]", flow_id)
        print("[SIMULATOR PAYLOAD OK]", payload.model_dump())

        flow = _get_flow_by_identifier(db=db, flow_id=flow_id, tenant_id=tenant_uuid)
        if not flow:
            raise HTTPException(status_code=404, detail="Flow não encontrado")

        published_version = _get_published_version_for_simulation(db=db, flow=flow)
        if published_version is None:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "FLOW_PUBLISHED_VERSION_NOT_FOUND",
                    "message": "Publique o fluxo antes de iniciar a simulação.",
                },
            )

        nodes, edges = _published_runtime_graph_from_version(published_version)
        graph_source = "flow_versions"
        logger.info("[GRAPH SOURCE] %s", graph_source)
        print("[SIMULATOR GRAPH LOADED]")
        print("[SIMULATOR GRAPH SOURCE]", graph_source)
        logger.info("[GRAPH NODES COUNT] %s", len(nodes))
        print("[SIMULATOR NODES COUNT]", len(nodes))
        logger.info("[GRAPH EDGES COUNT] %s", len(edges))

        validation = validate_flow_graph(nodes, edges, mode="simulate")
        if validation["errors"]:
            return JSONResponse(
                status_code=422,
                content={
                    "ok": False,
                    "code": "FLOW_VALIDATION_FAILED",
                    "message": "Não foi possível iniciar a simulação.",
                    "errors": validation["errors"],
                    "warnings": validation["warnings"],
                },
            )

        start_node = next((n for n in nodes if isinstance(n, dict) and isinstance(n.get("data"), dict) and n.get("data", {}).get("isStart")), None)
        if not start_node and nodes:
            targets = {str(e.get("target")) for e in edges if isinstance(e, dict)}
            start_node = next((n for n in nodes if str(n.get("id")) not in targets), nodes[0])

        if not start_node:
            raise HTTPException(
                status_code=422,
                detail=f"Nenhum node encontrado na fonte {graph_source}",
            )

        # Keep runtime semantics unchanged while ensuring the simulator never
        # sees unrelated draft nodes. Only valid edges reachable from start are
        # included in the execution graph.
        node_by_id = {str(node.get("id")): node for node in nodes if isinstance(node, dict)}
        adjacency: dict[str, list[str]] = {node_id: [] for node_id in node_by_id}
        for edge in edges:
            if not isinstance(edge, dict):
                continue
            source, target = str(edge.get("source") or ""), str(edge.get("target") or "")
            if source in node_by_id and target in node_by_id:
                adjacency[source].append(target)
        reachable_ids: set[str] = set()
        pending = [str(start_node.get("id"))]
        while pending:
            node_id = pending.pop()
            if node_id in reachable_ids:
                continue
            reachable_ids.add(node_id)
            pending.extend(adjacency.get(node_id, []))
        nodes = [node for node in nodes if str(node.get("id")) in reachable_ids]
        edges = [
            edge for edge in edges
            if isinstance(edge, dict)
            and str(edge.get("source")) in reachable_ids
            and str(edge.get("target")) in reachable_ids
        ]

        session_id = (payload.session_id or "").strip() or "default"
        message = (payload.message or "").strip()
        normalized_message = message.lower()

        logger.info("[SIMULATOR SESSION_ID] %s", session_id)
        logger.info("[SIMULATOR SESSION BACKEND] db")

        def find_node(nid: str | None):
            if nid is None:
                return None
            return next((n for n in nodes if str(n.get("id")) == str(nid)), None)

        def get_next_node_id(source_node_id: str, selected_handle: str | None = None) -> str | None:
            outgoing = [e for e in edges if isinstance(e, dict) and str(e.get("source")) == str(source_node_id)]
            if not outgoing:
                return None
            if selected_handle is not None:
                selected = next(
                    (
                        e
                        for e in outgoing
                        if str(e.get("sourceHandle") or (e.get("data") or {}).get("sourceHandle") or "").lower() == selected_handle.lower()
                    ),
                    None,
                )
                if selected:
                    return str(selected.get("target"))
            return str(outgoing[0].get("target"))

        simulator_user_identifier = f"simulator:{session_id}"
        sim_session = (
            db.query(FlowSession)
            .filter(
                FlowSession.tenant_id == tenant_uuid,
                FlowSession.flow_id == flow.id,
                FlowSession.user_identifier == simulator_user_identifier,
            )
            .first()
        )
        is_new_session = sim_session is None
        logger.info("[SIMULATOR SESSION NEW] %s", is_new_session)
        print("[SIMULATOR SESSION LOADED]", {"is_new": is_new_session, "session_id": session_id})

        reply = ""
        messages: list[str] = []
        current_node_id = None
        next_node_id = None

        def _extract_messages_from_runtime_result(runtime_result: dict | None) -> list[str]:
            if not isinstance(runtime_result, dict):
                return []
            events = runtime_result.get("events")
            if not isinstance(events, list):
                events = []
            logger.info("[SIMULATOR EVENTS BUILT] %s", events)
            print("[SIMULATOR EVENTS BUILT]", events)
            message_events = [
                event for event in events
                if isinstance(event, dict) and str(event.get("type") or "").strip().lower() == "send_message"
            ]
            logger.info("[SIMULATOR MESSAGE EVENTS COUNT] %s", len(message_events))
            print("[SIMULATOR MESSAGE EVENTS COUNT]", len(message_events))
            extracted = [str(event.get("text") or "").strip() for event in message_events if str(event.get("text") or "").strip()]
            if extracted:
                logger.info("[SIMULATOR REPLY TEXT] %s", "\\n\\n".join(extracted))
                print("[SIMULATOR REPLY TEXT]", "\\n\\n".join(extracted))
            return extracted

        if is_new_session:
            start_node_id = str(start_node.get("id"))
            runtime_result = await execute_node_chain_until_reply(
                graph={"nodes": nodes, "edges": edges},
                start_node_id=start_node_id,
                user_input=message,
                tenant_id=str(tenant_uuid),
                wa_id=session_id,
                db=db,
                context={"channel": "simulator"},
            )
            messages = _extract_messages_from_runtime_result(runtime_result)
            reply = "\n\n".join(messages) if messages else str(runtime_result.get("reply") or "")
            current_node_id = runtime_result.get("response_node_id") or start_node_id
            next_node_id = runtime_result.get("next_node_id")

            sim_session = FlowSession(
                tenant_id=tenant_uuid,
                flow_id=flow.id,
                flow_version_id=published_version.id,
                user_identifier=simulator_user_identifier,
                conversation_id=None,
                current_node_id=next_node_id,
                status="running" if next_node_id else "finished",
                context={"simulator": True, "session_id": session_id},
                variables={},
            )
            db.add(sim_session)
            logger.info("[SIMULATOR CURRENT NODE] %s", current_node_id)
            logger.info("[SIMULATOR NEXT NODE SAVED] %s", next_node_id)
        else:
            current_node_id = sim_session.current_node_id
            logger.info("[SIMULATOR CURRENT NODE] %s", current_node_id)

            if not current_node_id:
                reply = "Simulação finalizada. Clique em Reiniciar simulação para começar novamente."
                next_node_id = None
            else:
                runtime_result = await execute_node_chain_until_reply(
                    graph={"nodes": nodes, "edges": edges},
                    start_node_id=str(current_node_id),
                    user_input=message,
                    tenant_id=str(tenant_uuid),
                    wa_id=session_id,
                    db=db,
                    context={"channel": "simulator"},
                )
                messages = _extract_messages_from_runtime_result(runtime_result)
                reply = "\n\n".join(messages) if messages else str(runtime_result.get("reply") or "")
                current_node_id = runtime_result.get("response_node_id") or str(current_node_id)
                next_node_id = runtime_result.get("next_node_id")
                if runtime_result.get("pending"):
                    reply = "Aguardando o tempo configurado para continuar o fluxo."
                    messages = [reply]

                set_current_node_id(sim_session, next_node_id, "flow_simulator_next_node")
                sim_session.status = "running" if next_node_id else "finished"
                logger.info("[SIMULATOR NEXT NODE SAVED] %s", next_node_id)

        db.commit()
        result = {
            "ok": True,
            "success": True,
            "session_id": session_id,
            "message": {"text": reply},
            "warnings": validation["warnings"],
            "reply": reply,
            "messages": messages,
            "current_node_id": current_node_id,
            "next_node_id": next_node_id,
            "selected_edge": None,
        }
        logger.info("[SIMULATOR RESPONSE] %s", result)
        print("[SIMULATOR RESPONSE BUILT]", result)
        return JSONResponse(status_code=200, content=result)
    except HTTPException as e:
        logger.exception("[SIMULATOR ERROR] HTTPException flow_id=%s", flow_id)
        detail = e.detail if isinstance(e.detail, (str, dict, list)) else str(e.detail)
        return JSONResponse(
            status_code=e.status_code,
            content={"success": False, "error": "SIMULATOR_HTTP_ERROR", "detail": detail, "type": type(e).__name__},
        )
    except Exception as e:
        print("[SIMULATOR ERROR]", repr(e))
        print("[SIMULATOR TRACEBACK]", traceback.format_exc())
        logger.exception("[SIMULATOR ERROR] flow_id=%s", flow_id)
        return JSONResponse(
            status_code=500,
            content={"success": False, "error": "SIMULATOR_INTERNAL_ERROR", "detail": str(e), "type": type(e).__name__},
        )
