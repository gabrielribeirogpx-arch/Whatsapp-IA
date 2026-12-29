from __future__ import annotations

import asyncio
import json
import logging
import re
import traceback
import unicodedata
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.services.flow_engine_service import get_flow_for_builder
from app.services.flow_session_service import FlowSessionService
from app.services.message_origin_trace import log_message_origin_trace
from app.observability import TraceContext, TraceEventType, record_event


logger = logging.getLogger(__name__)


def _summarize_reply(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    masked = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[email]", text)
    masked = re.sub(r"\+?\d[\d\s().-]{7,}\d", "[phone]", masked)
    masked = re.sub(r"\s+", " ", masked).strip()
    return masked[:120] + ("..." if len(masked) > 120 else "")


def _stack_trace() -> str:
    return "".join(traceback.format_stack())


def _log_new_engine_node_send_trace(*, executor: str, text: Any, context: dict[str, Any], node_id: Any, node_type: str, message_type: str) -> None:
    if context.get("channel") == "simulator":
        return
    log_message_origin_trace(
        executor=executor,
        flow_id=context.get("flow_id"),
        node_id=node_id,
        node_type=node_type,
        message=text,
        context=context,
    )
    logger.warning(
        "[FLOW NODE SEND TRACE] engine=%s executor=%s source=%s flow_id=%s flow_version_id=%s session_id=%s node_id=%s node_type=%s message_type=%s text=%s stack=%s",
        "new",
        executor,
        "flow_runtime_service",
        context.get("flow_id"),
        context.get("flow_version_id"),
        context.get("session_id"),
        node_id,
        node_type,
        message_type,
        _summarize_reply(text),
        _stack_trace(),
    )


def _normalize_text(value: Any) -> str:
    lowered = str(value or "").strip().lower()
    no_accents = "".join(c for c in unicodedata.normalize("NFD", lowered) if unicodedata.category(c) != "Mn")
    no_punct = re.sub(r"[^\w\s]", " ", no_accents)
    return re.sub(r"\s+", " ", no_punct).strip()


def _node_type(node: dict[str, Any] | None) -> str:
    if not isinstance(node, dict):
        return ""
    data = node.get("data") if isinstance(node.get("data"), dict) else {}
    raw_type = str(node.get("type") or data.get("type") or data.get("kind") or "").strip().lower()
    aliases = {
        "imagenode": "image_node",
        "image": "image_node",
        "documentnode": "document_node",
        "document": "document_node",
        "buttonsnode": "buttons_node",
        "buttons": "buttons_node",
        "listnode": "list_node",
        "list": "list_node",
    }
    return aliases.get(raw_type, raw_type)


def _option_handle(value: Any, fallback: str) -> str:
    normalized = _normalize_text(value).replace(" ", "_")
    return normalized or fallback


def _list_sections(data: dict[str, Any]) -> list[dict[str, Any]]:
    sections = data.get("sections") if isinstance(data.get("sections"), list) else []
    rows = data.get("rows") if isinstance(data.get("rows"), list) else []
    if sections:
        return sections
    if rows:
        return [{"title": "Opções", "rows": rows}]
    return []



def _diagnostic_payload_summary(payload: Any, limit: int = 1200) -> str:
    try:
        encoded = json.dumps(payload, default=str, ensure_ascii=False, sort_keys=True)
    except Exception:
        encoded = str(payload)
    return encoded[:limit] + ("..." if len(encoded) > limit else "")


def _safe_payload_json(payload: Any) -> str:
    return json.dumps(payload, default=str, ensure_ascii=False, sort_keys=True)


def _choice_options(data: dict[str, Any]) -> list[dict[str, Any]]:
    raw_buttons = data.get("buttons") if isinstance(data.get("buttons"), list) else []
    options = []
    for index, button in enumerate(raw_buttons):
        if not isinstance(button, dict):
            continue
        label = str(button.get("label") or button.get("title") or "").strip()
        if not label:
            continue
        option_value = str(button.get("value") or button.get("option_value") or button.get("handleId") or button.get("id") or label).strip()
        handle = str(button.get("handleId") or option_value or button.get("id") or _option_handle(label, f"choice_{index + 1}"))
        options.append({"id": handle, "label": label, "value": option_value, "handleId": handle})
    return options

def _extract_delay_seconds(node: dict[str, Any] | None) -> int:
    data = node.get("data") if isinstance(node, dict) and isinstance(node.get("data"), dict) else {}
    raw_delay = data.get("seconds") or data.get("delay") or data.get("duration") or data.get("content") or (node.get("content") if isinstance(node, dict) else None)
    try:
        seconds = int(float(str(raw_delay).strip()))
    except Exception:
        seconds = 1
    return max(1, seconds)


async def execute_node_chain_until_reply(
    graph: dict[str, Any],
    start_node_id: str | None,
    user_input: str,
    tenant_id: str | None = None,
    wa_id: str | None = None,
    db: Session | None = None,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    def _result(
        *,
        pending: bool,
        events: list[dict[str, Any]],
        response_node_id: str | None,
        next_node_id: str | None,
    ) -> dict[str, Any]:
        return {
            "pending": pending,
            "events": events,
            "response_node_id": response_node_id,
            "next_node_id": next_node_id,
        }

    context = context or {}
    trace_context = TraceContext.from_mapping(context, tenant_id=tenant_id, flow_id=context.get("flow_id"))
    record_event(db, trace_context, TraceEventType.FLOW_SELECTED, metadata={"start_node_id": start_node_id, "nodes_count": len(graph.get("nodes", []) if isinstance(graph, dict) else [])})
    nodes = graph.get("nodes", []) if isinstance(graph, dict) else []
    edges = graph.get("edges", []) if isinstance(graph, dict) else []
    node_map = {str(n.get("id")): n for n in nodes if isinstance(n, dict) and n.get("id") is not None}

    def find_next(source_id: str, preferred_handles: list[str] | None = None) -> str | None:
        outgoing = [e for e in edges if isinstance(e, dict) and str(e.get("source")) == str(source_id)]
        if not outgoing:
            return None
        for handle in preferred_handles or []:
            for edge in outgoing:
                sh = str(edge.get("sourceHandle") or (edge.get("data") or {}).get("sourceHandle") or "").strip().lower()
                if sh == handle:
                    return str(edge.get("target"))
        return str(outgoing[0].get("target"))

    cursor = start_node_id
    normalized_input = _normalize_text(user_input)
    events: list[dict[str, Any]] = []
    response_node_id: str | None = None
    logger.info("[CORE EXECUTOR START] tenant_id=%s wa_id=%s start_node_id=%s context=%s", tenant_id, wa_id, start_node_id, context)
    simulating = context.get("channel") == "simulator"
    visited = set()
    while cursor:
        if simulating:
            if str(cursor) in visited:
                raise HTTPException(status_code=422, detail={"code": "SIMULATION_AUTO_CYCLE"})
            visited.add(str(cursor))
        node = node_map.get(str(cursor))
        if not node:
            record_event(db, trace_context, TraceEventType.NODE_FAILED, metadata={"node_id": str(cursor), "error": "node_not_found"})
            break
        ntype = _node_type(node)
        data = node.get("data") if isinstance(node.get("data"), dict) else {}
        logger.info("[CORE NODE TYPE] node_id=%s node_type=%s", cursor, ntype)
        record_event(db, trace_context, TraceEventType.NODE_EXECUTED, metadata={"node_id": str(cursor), "node_type": ntype})

        if ntype == "message":
            reply = str(data.get("text") or data.get("content") or data.get("label") or "")
            logger.info("[MESSAGE BUILT] node_id=%s", cursor)
            logger.info("[CORE REPLY BUILT] node_id=%s reply_summary=%s", cursor, "[preview]" if simulating else _summarize_reply(reply))
            if reply:
                _log_new_engine_node_send_trace(
                    executor="execute_node_chain_until_reply",
                    text=reply,
                    context=context,
                    node_id=cursor,
                    node_type=ntype,
                    message_type="text",
                )
                events.append({"type": "send_message", "text": reply, "flow_engine": "new", "flow_executor": "execute_node_chain_until_reply", "node_id": str(cursor), "node_type": ntype})
                logger.info("[FLOW EVENTS BUILT] node_id=%s count=%s", cursor, len(events))
            response_node_id = str(cursor)
            next_id = find_next(str(cursor), ["default", "", "output"])
            next_node = node_map.get(str(next_id)) if next_id else None
            next_type = _node_type(next_node)
            logger.info(
                "[NEXT NODE FOUND] current_node_id=%s next_node_id=%s next_node_type=%s source=%s",
                cursor,
                next_id,
                next_type,
                "flow_runtime_service:message",
            )
            if next_type in {"delay", "action", "message", "choice", "buttons_node", "list_node"}:
                logger.info("[MESSAGE HAS AUTO_CONTINUE] node_id=%s", cursor)
                logger.info("[AUTO_CONTINUE TO] next_node_id=%s next_type=%s", next_id, next_type)
                logger.info(
                    "[EXECUTING NEXT NODE] current_node_id=%s next_node_id=%s next_node_type=%s source=%s",
                    cursor,
                    next_id,
                    next_type,
                    "flow_runtime_service:message",
                )
                cursor = next_id
                continue
            logger.warning(
                "[NEXT NODE RETURN INTERRUPT] return=execute_node_chain_until_reply:message_result current_node_id=%s next_node_id=%s next_node_type=%s detail=%s",
                cursor,
                next_id,
                next_type,
                "next node is saved in result but is not auto-executed because its type is not in the auto-continue set",
            )
            return _result(pending=False, events=events, response_node_id=response_node_id, next_node_id=next_id)

        if ntype == "image_node":
            media_url = str(data.get("media_url") or data.get("url") or "").strip()
            caption = str(data.get("caption") or "").strip()
            if media_url:
                events.append({"type": "send_image", "media_url": media_url, "caption": caption})
            response_node_id = str(cursor)
            cursor = find_next(str(cursor), ["default", "", "output"])
            continue

        if ntype == "document_node":
            document_url = str(data.get("document_url") or data.get("url") or "").strip()
            filename = str(data.get("filename") or "").strip()
            caption = str(data.get("caption") or "").strip()
            if document_url:
                events.append({"type": "send_document", "document_url": document_url, "filename": filename, "caption": caption})
            response_node_id = str(cursor)
            cursor = find_next(str(cursor), ["default", "", "output"])
            continue

        if ntype == "buttons_node":
            buttons = data.get("buttons") if isinstance(data.get("buttons"), list) else []
            normalized_buttons = []
            matched_handle = None
            for index, button in enumerate(buttons[:3]):
                if not isinstance(button, dict):
                    continue
                label = str(button.get("label") or button.get("title") or "").strip()
                if not label:
                    continue
                handle = str(button.get("handleId") or button.get("id") or _option_handle(label, f"button_{index + 1}"))
                normalized_buttons.append({"id": handle, "label": label, "handleId": handle})
                if normalized_input and _normalize_text(label) == normalized_input or (normalized_input and _normalize_text(handle) == normalized_input):
                    matched_handle = handle
            body_text = str(data.get("body_text") or data.get("content") or "").strip()
            if normalized_input and matched_handle:
                events.append({"type": "analytics", "event_type": "BUTTON_CLICKED", "node_id": str(cursor), "option_id": matched_handle})
                cursor = find_next(str(cursor), [matched_handle])
                continue
            if body_text and normalized_buttons:
                events.append({"type": "send_buttons", "body_text": body_text, "buttons": normalized_buttons})
            response_node_id = str(cursor)
            return _result(pending=False, events=events, response_node_id=response_node_id, next_node_id=str(cursor))

        if ntype == "list_node":
            sections = _list_sections(data)
            flat_rows: list[dict[str, Any]] = []
            for section in sections:
                if isinstance(section, dict):
                    flat_rows.extend([row for row in section.get("rows", []) if isinstance(row, dict)])
            matched_handle = None
            for index, row in enumerate(flat_rows):
                label = str(row.get("title") or row.get("label") or "").strip()
                handle = str(row.get("handleId") or row.get("id") or _option_handle(label, f"row_{index + 1}"))
                if normalized_input and (_normalize_text(label) == normalized_input or _normalize_text(handle) == normalized_input):
                    matched_handle = handle
                    break
            body_text = str(data.get("body_text") or data.get("content") or "").strip()
            if normalized_input and matched_handle:
                events.append({"type": "analytics", "event_type": "LIST_SELECTED", "node_id": str(cursor), "option_id": matched_handle})
                cursor = find_next(str(cursor), [matched_handle])
                continue
            if body_text and sections:
                events.append({"type": "send_list", "body_text": body_text, "sections": sections})
            response_node_id = str(cursor)
            return _result(pending=False, events=events, response_node_id=response_node_id, next_node_id=str(cursor))

        if ntype == "choice":
            diagnostic_flow_id = context.get("flow_id") or context.get("flow_version_id") or "n/a"
            diagnostic_session_id = context.get("session_id") or wa_id or "n/a"
            logger.info(
                "[CHOICE NODE ENTER] session_id=%s node_id=%s flow_id=%s interactive_type=%s payload_summary=%s",
                diagnostic_session_id,
                cursor,
                diagnostic_flow_id,
                "list",
                _diagnostic_payload_summary({"node_type": ntype, "node_data_keys": sorted(data.keys())}),
            )
            choice_options = _choice_options(data)
            matched_option = None
            for option in choice_options:
                label = str(option.get("label") or "").strip()
                handle = str(option.get("handleId") or option.get("id") or "").strip()
                value = str(option.get("value") or "").strip()
                if normalized_input and (_normalize_text(label) == normalized_input or _normalize_text(handle) == normalized_input or _normalize_text(value) == normalized_input):
                    matched_option = option
                    break
            body_text = str(data.get("body_text") or data.get("content") or "Escolha uma opção:").strip()
            rows = [{"id": str(option.get("id") or option.get("handleId") or f"choice_{index + 1}"), "title": str(option.get("label") or "")[:24]} for index, option in enumerate(choice_options) if str(option.get("label") or "").strip()]
            sections = [{"title": "Opções", "rows": rows}] if rows else []
            logger.info(
                "[CHOICE LIST GENERATED] session_id=%s node_id=%s flow_id=%s interactive_type=%s options_count=%s payload_summary=%s",
                diagnostic_session_id,
                cursor,
                diagnostic_flow_id,
                "list",
                len(choice_options),
                _diagnostic_payload_summary({"body_text": body_text, "sections": sections, "options": choice_options}),
            )
            if normalized_input and matched_option:
                matched_handle = str(matched_option.get("handleId") or matched_option.get("id") or "")
                matched_title = str(matched_option.get("label") or "")
                option_value = matched_handle
                logger.info("[CHOICE LIST RESPONSE] node_id=%s selected_row_id=%s selected_title=%s", cursor, matched_handle, "[preview]" if simulating else matched_title)
                events.append({"type": "analytics", "event_type": "LIST_SELECTED", "node_id": str(cursor), "option_id": matched_handle})
                next_choice_node = find_next(str(cursor), [matched_handle])
                logger.info("[CHOICE OPTION RESOLVED] node_id=%s option_value=%s next_node=%s", cursor, option_value, next_choice_node)
                logger.info("[CHOICE FLOW CONTINUE] node_id=%s source_handle=%s target_node=%s", cursor, matched_handle, next_choice_node)
                cursor = next_choice_node
                continue
            if body_text and sections:
                _log_new_engine_node_send_trace(
                    executor="execute_node_chain_until_reply",
                    text=body_text,
                    context=context,
                    node_id=cursor,
                    node_type=ntype,
                    message_type="interactive_list",
                )
                events.append({"type": "send_list", "body_text": body_text, "sections": sections, "interactive_type": "list", "options": choice_options, "flow_engine": "new", "flow_executor": "execute_node_chain_until_reply", "node_id": str(cursor), "node_type": ntype})
                logger.info(
                    "[CHOICE LIST ENQUEUED] session_id=%s node_id=%s flow_id=%s interactive_type=%s options_count=%s payload_summary=%s",
                    diagnostic_session_id,
                    cursor,
                    diagnostic_flow_id,
                    "list",
                    len(choice_options),
                    "[preview]" if simulating else _diagnostic_payload_summary(events[-1]),
                )
            response_node_id = str(cursor)
            return _result(pending=False, events=events, response_node_id=response_node_id, next_node_id=str(cursor))

        if ntype == "condition":
            if events:
                logger.info("[AUTO_CONTINUE PAUSED_AT_CONDITION] node_id=%s", cursor)
                return _result(pending=False, events=events, response_node_id=response_node_id, next_node_id=str(cursor))
            raw_condition = str(data.get("condition") or data.get("keywords") or data.get("content") or "")
            keywords = [_normalize_text(p) for p in raw_condition.replace("\n", ",").split(",") if str(p).strip()]
            is_true = any(k and (k in normalized_input or normalized_input in k) for k in keywords)
            cursor = find_next(str(cursor), ["true", "sim"] if is_true else ["false", "nao", "não"])
            continue

        if ntype == "delay":
            logger.info("[DELAY NODE HIT] node_id=%s", cursor)
            seconds = _extract_delay_seconds(node)
            logger.info("[DELAY SECONDS] %s", seconds)
            next_id = find_next(str(cursor), ["default", "", "output"])
            events.append({"type": "delay", "seconds": seconds})
            logger.info("[FLOW EVENTS BUILT] node_id=%s count=%s", cursor, len(events))
            if simulating:
                cursor = next_id
                continue
            if seconds <= 5:
                await asyncio.sleep(seconds)
            else:
                return _result(
                    pending=True,
                    events=events,
                    response_node_id=str(cursor),
                    next_node_id=next_id,
                )
            cursor = next_id
            logger.info("[DELAY CONTINUE TO] next_node_id=%s", cursor)
            continue

        if ntype == "action":
            cursor = find_next(str(cursor), ["default", "", "output"])
            logger.info("[AUTO_CONTINUE TO] next_node_id=%s next_type=unknown", cursor)
            continue

        cursor = find_next(str(cursor))

    record_event(db, trace_context, TraceEventType.EXECUTION_FINISHED, metadata={"response_node_id": response_node_id, "events_count": len(events)})
    return _result(pending=False, events=events, response_node_id=response_node_id, next_node_id=None)


async def execute_until_message_or_end(
    graph: dict[str, Any],
    current_node_id: str | None,
    user_input: str,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return await execute_node_chain_until_reply(
        graph=graph,
        start_node_id=current_node_id,
        user_input=user_input,
        context=context,
    )


class FlowRuntimeService:
    def __init__(self, db: Session):
        self.db = db

    @staticmethod
    def _get_next_node(
        current_node_id: str,
        edges: list[dict[str, Any]],
        condition: str | None = None,
    ) -> str | None:
        for edge in edges:
            if str(edge.get("source") or "") != current_node_id:
                continue
            if condition:
                if str(edge.get("sourceHandle") or "") == condition:
                    return str(edge.get("target") or "") or None
                continue
            return str(edge.get("target") or "") or None
        return None

    def execute_flow(self, flow_id: str, input_text: str) -> dict[str, Any]:
        """
        Executa um fluxo simples:
        - encontra start node
        - executa nodes sequencialmente
        - suporta message e condition
        """
        flow_data = get_flow_for_builder(self.db, tenant_id=None, flow_id=flow_id)

        nodes = flow_data.get("nodes", []) if isinstance(flow_data, dict) else []
        edges = flow_data.get("edges", []) if isinstance(flow_data, dict) else []
        nodes = nodes if isinstance(nodes, list) else []
        edges = edges if isinstance(edges, list) else []

        if not nodes:
            return {"responses": [], "steps": 0}

        node_map = {str(node.get("id")): node for node in nodes if isinstance(node, dict) and node.get("id")}

        start_node = next(
            (
                n
                for n in nodes
                if isinstance(n, dict)
                and (
                    n.get("type") == "start"
                    or bool((n.get("data") if isinstance(n.get("data"), dict) else {}).get("isStart"))
                )
            ),
            None,
        )

        if start_node is None:
            start_node = nodes[0] if isinstance(nodes[0], dict) else None

        current_node = start_node
        responses: list[str] = []
        max_steps = 20
        steps = 0

        input_text_normalized = str(input_text or "")

        while current_node and steps < max_steps:
            node_id = str(current_node.get("id") or "")
            node_type = str(current_node.get("type") or "").lower()
            data = current_node.get("data", {})
            if not isinstance(data, dict):
                data = {}

            if node_type == "message":
                text = data.get("text") or data.get("message") or data.get("content") or "..."
                responses.append(str(text))

                next_id = self._get_next_node(node_id, edges)
                current_node = node_map.get(next_id)

            elif _node_type(current_node) == "image_node":
                responses.append({"type": "image", "media_url": data.get("media_url"), "caption": data.get("caption")})
                next_id = self._get_next_node(node_id, edges)
                current_node = node_map.get(next_id)

            elif _node_type(current_node) == "document_node":
                responses.append({"type": "document", "document_url": data.get("document_url"), "filename": data.get("filename"), "caption": data.get("caption")})
                next_id = self._get_next_node(node_id, edges)
                current_node = node_map.get(next_id)

            elif _node_type(current_node) == "buttons_node":
                responses.append({"type": "buttons", "body_text": data.get("body_text") or data.get("content"), "buttons": (data.get("buttons") or [])[:3]})
                next_id = self._get_next_node(node_id, edges)
                current_node = node_map.get(next_id)

            elif _node_type(current_node) == "list_node":
                responses.append({"type": "list", "body_text": data.get("body_text") or data.get("content"), "sections": _list_sections(data)})
                next_id = self._get_next_node(node_id, edges)
                current_node = node_map.get(next_id)

            elif node_type == "condition":
                keywords = data.get("keywords", [])
                if not isinstance(keywords, list):
                    keywords = []

                match = any(str(k).lower() in input_text_normalized.lower() for k in keywords)
                branch = "true" if match else "false"

                next_id = self._get_next_node(node_id, edges, branch)
                current_node = node_map.get(next_id)
            else:
                next_id = self._get_next_node(node_id, edges)
                current_node = node_map.get(next_id)

            steps += 1

        return {
            "responses": responses,
            "steps": steps,
        }

    def execute_with_session(self, flow_id: str, conversation_id: str, input_text: str) -> dict[str, Any]:
        session_service = FlowSessionService(self.db)
        try:
            session = session_service.get_or_create_session(flow_id, conversation_id)
        except Exception:
            flow_data = get_flow_for_builder(self.db, tenant_id=None, flow_id=flow_id)
            nodes = flow_data.get("nodes", []) if isinstance(flow_data, dict) else []
            edges = flow_data.get("edges", []) if isinstance(flow_data, dict) else []
            nodes = nodes if isinstance(nodes, list) else []
            edges = edges if isinstance(edges, list) else []
            start_node = next(
                (
                    n
                    for n in nodes
                    if isinstance(n, dict)
                    and (
                        n.get("type") == "start"
                        or bool((n.get("data") if isinstance(n.get("data"), dict) else {}).get("isStart"))
                    )
                ),
                nodes[0] if nodes and isinstance(nodes[0], dict) else None,
            )
            return {
                "responses": [],
                "session_node": str(start_node.get("id")) if isinstance(start_node, dict) else None,
                "status": "fallback_start",
                "steps": 0,
            }

        flow_data = get_flow_for_builder(self.db, tenant_id=None, flow_id=flow_id)

        nodes = flow_data.get("nodes", []) if isinstance(flow_data, dict) else []
        edges = flow_data.get("edges", []) if isinstance(flow_data, dict) else []
        nodes = nodes if isinstance(nodes, list) else []
        edges = edges if isinstance(edges, list) else []

        if not nodes:
            return {
                "responses": [],
                "session_node": session.current_node_id,
                "status": session.status,
                "steps": 0,
            }

        node_map = {str(node.get("id")): node for node in nodes if isinstance(node, dict) and node.get("id")}

        if session.current_node_id:
            current_node = node_map.get(str(session.current_node_id))
        else:
            current_node = next(
                (
                    n
                    for n in nodes
                    if isinstance(n, dict)
                    and (
                        n.get("type") == "start"
                        or bool((n.get("data") if isinstance(n.get("data"), dict) else {}).get("isStart"))
                    )
                ),
                nodes[0] if isinstance(nodes[0], dict) else None,
            )

        responses: list[str] = []
        status = session.status or "running"
        max_steps = 20
        steps = 0
        input_text_normalized = str(input_text or "").lower()

        while current_node and steps < max_steps:
            node_id = str(current_node.get("id") or "")
            node_type = str(current_node.get("type") or "").lower()
            data = current_node.get("data", {})
            if not isinstance(data, dict):
                data = {}

            next_id: str | None = None
            status = "running"

            if node_type == "message":
                text = data.get("text") or data.get("message") or ""
                responses.append(str(text))
                next_id = self._get_next_node(node_id, edges)
            elif node_type == "condition":
                keywords = data.get("keywords", [])
                if not isinstance(keywords, list):
                    keywords = []

                match = any(str(k).lower() in input_text_normalized for k in keywords)
                branch = "true" if match else "false"
                next_id = self._get_next_node(node_id, edges, branch)
            elif node_type == "input":
                status = "waiting_input"
                next_id = node_id
            elif node_type == "choice":
                options = _choice_options(data)
                payload = {"text": data.get("text") or data.get("message") or data.get("content") or "", "options": options}
                logger.info(
                    "[CHOICE NODE EXECUTE] flow_id=%s session_id=%s node_id=%s node_type=%s message_type=%s options_count=%s payload_json=%s",
                    flow_id,
                    getattr(session, "id", None),
                    node_id,
                    node_type,
                    "none",
                    len(options),
                    _safe_payload_json({"node_data": data}),
                )
                logger.info(
                    "[CHOICE OPTIONS] flow_id=%s session_id=%s node_id=%s node_type=%s message_type=%s options_count=%s payload_json=%s",
                    flow_id,
                    getattr(session, "id", None),
                    node_id,
                    node_type,
                    "none",
                    len(options),
                    _safe_payload_json(options),
                )
                logger.info(
                    "[CHOICE PAYLOAD GENERATED] flow_id=%s session_id=%s node_id=%s node_type=%s message_type=%s options_count=%s payload_json=%s",
                    flow_id,
                    getattr(session, "id", None),
                    node_id,
                    node_type,
                    "none",
                    len(options),
                    _safe_payload_json(payload),
                )
                logger.info(
                    "[CHOICE INTERACTIVE LIST] flow_id=%s session_id=%s node_id=%s node_type=%s message_type=%s options_count=%s payload_json=%s",
                    flow_id,
                    getattr(session, "id", None),
                    node_id,
                    node_type,
                    "none",
                    len(options),
                    _safe_payload_json({"supported_by_execute_with_session": False}),
                )
                status = "waiting_choice"
                next_id = node_id
            else:
                next_id = self._get_next_node(node_id, edges)

            session_service.update_session(session, next_id, status=status, executed_node_id=node_id, next_node_id=next_id)
            steps += 1

            if status in {"waiting_input", "waiting_choice"}:
                current_node = None
            else:
                current_node = node_map.get(next_id)

        if not current_node and status == "running":
            status = "finished"
            session_service.update_session(session, session.current_node_id, status=status, executed_node_id=getattr(session, "current_node_id", None), next_node_id=session.current_node_id)

        return {
            "responses": responses,
            "session_node": session.current_node_id,
            "status": session.status,
            "steps": steps,
        }
