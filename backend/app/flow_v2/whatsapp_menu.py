"""Durable WhatsApp Choice receipts. The provider's reply context names the menu."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.flow_v2.contracts import FlowV2EventType, FlowV2SessionStatus, RuntimeInput
from app.flow_v2.event_store import FlowV2EventStore
from app.flow_v2.models import FlowV2Event, FlowV2IdempotencyKey, FlowV2Session
from app.flow_v2.node_executors import ChoiceNodeExecutor
from app.flow_v2.session_lock import FlowV2SessionLock
from app.flow_v2.session_manager import FlowV2SessionManager
from app.flow_v2.snapshot import FlowV2SnapshotRepository
from app.models import Conversation, Flow, FlowVersion
from app.services.flow_session_service import SESSION_TTL_MINUTES


def _key(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def _record(db, tenant_id, kind, key):
    return db.scalar(select(FlowV2IdempotencyKey).where(
        FlowV2IdempotencyKey.tenant_id == tenant_id, FlowV2IdempotencyKey.event_kind == kind,
        FlowV2IdempotencyKey.idempotency_key == key,
    ))


def _add(db, tenant_id, kind, key, session_id, payload):
    db.add(FlowV2IdempotencyKey(tenant_id=tenant_id, event_kind=kind, idempotency_key=key,
                                session_id=session_id, payload=payload))
    db.flush()


def _fresh(timestamp):
    if timestamp is None:
        return False
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp >= datetime.now(timezone.utc) - timedelta(minutes=SESSION_TTL_MINUTES)


def locked_conversation(db, tenant_id, conversation_id, contact_id, phone):
    if not all((tenant_id, conversation_id, contact_id, phone)):
        return None
    row = db.scalar(select(Conversation).where(
        Conversation.tenant_id == tenant_id, Conversation.id == conversation_id,
        Conversation.contact_id == contact_id, Conversation.phone_number == phone,
    ).with_for_update().execution_options(populate_existing=True))
    if row and row.mode in {"bot", "flow"} and row.conversation_state not in {"closed", "expired", "cancelled"}:
        return row
    return None


def _lock_execution(db, tenant_id, session_id):
    # PostgreSQL holds this runtime lock until transaction end, including worker dispatch.
    if db.get_bind().dialect.name == "postgresql":
        with FlowV2SessionLock().acquire(db, tenant_id=tenant_id, session_id=session_id):
            pass


def _waiting(db, tenant_id, session_id, conversation, flow_id):
    _lock_execution(db, tenant_id, session_id)
    session = db.scalar(select(FlowV2Session).join(FlowVersion, FlowVersion.id == FlowV2Session.flow_version_id).where(
        FlowV2Session.tenant_id == tenant_id, FlowV2Session.id == session_id,
        FlowV2Session.contact_id == conversation.contact_id, FlowV2Session.conversation_id == conversation.id,
        FlowV2Session.external_user_id == conversation.phone_number, FlowV2Session.status == "waiting",
        FlowVersion.tenant_id == tenant_id, FlowVersion.flow_id == flow_id, FlowVersion.is_published.is_(True),
    ).with_for_update(of=FlowV2Session).execution_options(populate_existing=True))
    if session:
        deadline = ((session.context or {}).get("data_collection") or {}).get("timeout_at")
        if deadline:
            try:
                expiry = datetime.fromisoformat(deadline)
                if expiry.tzinfo is None:
                    expiry = expiry.replace(tzinfo=timezone.utc)
                if expiry <= datetime.now(timezone.utc):
                    return None
            except (TypeError, ValueError):
                return None
    return session


def _shown(db, session):
    return db.scalar(select(FlowV2Event).where(
        FlowV2Event.tenant_id == session.tenant_id, FlowV2Event.session_id == session.id,
        FlowV2Event.event_type == FlowV2EventType.CHOICE_SHOWN,
    ).order_by(FlowV2Event.event_index.desc()).limit(1))


def _uuid(value):
    try:
        return UUID(str(value))
    except ValueError:
        return None


def send_menu(send, *, db_factory, message, **kwargs):
    """Reserve before the network call. A retry of an uncertain send stays suppressed."""
    if message.get("flow_send_source") != "flow_v2:choice":
        return send(**kwargs)
    account = kwargs["phone_number_id"]
    metadata = message.get("metadata") or {}
    checkpoint = metadata.get("menu_event_index")
    tenant, conv, contact, sid, version, flow = (
        _uuid(message.get(key)) for key in ("tenant_id", "conversation_id", "contact_id", "session_id", "flow_version_id", "flow_id")
    )
    if not all((tenant, conv, contact, sid, version, flow, account)) or type(checkpoint) is not int or checkpoint < 1:
        return None
    if metadata.get("phone_number_id") and metadata["phone_number_id"] != account:
        return None
    kind = "list" if "sections" in kwargs else "button"
    if kind == "button":
        kwargs["buttons"] = [button.get("reply", button) for button in kwargs["buttons"]]
    rows = ([row for section in kwargs["sections"] for row in section.get("rows", [])]
            if kind == "list" else kwargs["buttons"][:3])
    options = [row["id"] for row in rows if row.get("id") and row.get("title")]
    if not options or len(options) != len(set(options)) or (kind == "button" and any(len(v) > 256 for v in options)):
        return None
    attempt = _key(str(sid), checkpoint)
    with db_factory() as db:
        conversation = locked_conversation(db, tenant, conv, contact, kwargs["to"])
        if not conversation or conversation.current_flow_id != flow:
            if not db.get(FlowV2Session, sid) or not db.get(Conversation, conv):
                raise RuntimeError("Menu session or conversation is not visible yet")
            return None
        session = _waiting(db, tenant, sid, conversation, flow)
        if not session:
            # The producer can enqueue while its wait checkpoint is still uncommitted.
            pointer = db.get(FlowV2Session, sid)
            if pointer is None or pointer.last_event_index < checkpoint:
                raise RuntimeError("Menu wait checkpoint is not visible yet")
            return None
        shown = _shown(db, session)
        if session.last_event_index < checkpoint:
            raise RuntimeError("Menu wait checkpoint is not visible yet")
        if (session.flow_version_id != version or not shown or shown.event_index != checkpoint
                or shown.node_id != session.current_node_id or shown.payload.get("phone_number_id") not in (None, account)
                or not set(options) <= set(shown.payload.get("option_ids", ())) or not _fresh(shown.created_at)):
            return None
        prior = _record(db, tenant, "wa_menu_send", attempt)
        if prior:
            if prior.payload.get("state") == "unconfirmed":
                raise RuntimeError("Previous menu send has an unknown outcome; reconciliation required")
            return None
        _add(db, tenant, "wa_menu_send", attempt, sid, {"state": "unconfirmed"})
        db.commit()
        # The committed attempt survives a crash. Recheck ownership after releasing the first lock.
        conversation = locked_conversation(db, tenant, conv, contact, kwargs["to"])
        session = _waiting(db, tenant, sid, conversation, flow) if conversation and conversation.current_flow_id == flow else None
        shown = _shown(db, session) if session else None
        if not shown or shown.event_index != checkpoint or shown.node_id != session.current_node_id or not _fresh(shown.created_at):
            return None
        current = db.scalar(select(Flow.published_version_id).where(
            Flow.id == flow, Flow.tenant_id == tenant, Flow.runtime == "v2", Flow.is_active.is_(True),
            Flow.deleted_at.is_(None), Flow.is_deleted.is_(False)).with_for_update(read=True))
        if not current or (metadata.get("menu_refresh") and current != version):
            return None
        response = send(**kwargs)
        messages = response.get("messages") if isinstance(response, dict) else None
        accepted = messages[0] if isinstance(messages, list) and len(messages) == 1 and isinstance(messages[0], dict) else {}
        reference = accepted.get("id")
        if (not isinstance(reference, str) or not reference.strip() or response.get("error")
                or response.get("success") is False or accepted.get("message_status") in {"failed", "rejected"}):
            raise RuntimeError("Menu send did not yield a unique provider receipt")
        receipt = _key(account, reference)
        try:
            with db.begin_nested():
                _add(db, tenant, "wa_menu_receipt", receipt, sid, {
                    "version": str(version), "flow": str(flow), "checkpoint": checkpoint, "kind": kind,
                    "contact": str(contact), "conversation": str(conv), "recipient": kwargs["to"], "options": options,
                })
        except IntegrityError:
            other = _record(db, tenant, "wa_menu_receipt", receipt)
            if not other:
                raise
            other.payload = {"ambiguous": True}
            db.commit()
            raise RuntimeError("Provider returned an ambiguous menu receipt")
        _record(db, tenant, "wa_menu_send", attempt).payload = {"state": "confirmed", "receipt": receipt, "account": account}
        db.commit()
        return response


def resolve_reply(db, *, flow, conversation, metadata, option, message_id):
    """Resolve a receipt while the caller holds the scoped conversation row lock."""
    account = metadata.get("phone_number_id")
    tenant = conversation.tenant_id
    if not account or not message_id:
        return None, False
    inbound = _key(account, message_id)
    if _record(db, tenant, "wa_menu_reply", inbound):
        return None, False
    _add(db, tenant, "wa_menu_reply", inbound, None, {})
    reference = metadata.get("reply_to_message_id")
    receipt = _record(db, tenant, "wa_menu_receipt", _key(account, reference)) if reference else None
    if not receipt or receipt.payload.get("ambiguous"):
        return None, True
    data = receipt.payload
    if (data["flow"] != str(flow.id) or data["contact"] != str(conversation.contact_id)
            or data["conversation"] != str(conversation.id) or data["recipient"] != conversation.phone_number):
        return None, True
    if data.get("consumed"):
        return None, False
    session = _waiting(db, tenant, receipt.session_id, conversation, flow.id)
    if not session or str(session.flow_version_id) != data["version"]:
        return None, True
    shown = _shown(db, session)
    if (not shown or shown.node_id != session.current_node_id or shown.event_index != data["checkpoint"]
            or not _fresh(shown.created_at) or not _fresh(receipt.processed_at)
            or shown.payload.get("phone_number_id") not in (None, account) or option not in data["options"]
            or metadata.get("interactive_type") != data["kind"] + "_reply"):
        return None, True
    receipt.payload = {**data, "consumed": True}
    return session, False


def offer_current_menu(db: Session, *, flow, conversation, metadata, adapter):
    """Render only a current menu, without following a transition or consuming any input."""
    version = flow.published_version_id
    tenant = conversation.tenant_id
    snapshot = FlowV2SnapshotRepository().load(db, tenant_id=tenant, flow_version_id=version)
    menu_input = RuntimeInput(tenant, version, conversation.phone_number, conversation_id=conversation.id,
                              contact_id=conversation.contact_id, metadata={
        "tenant_id": str(tenant), "flow_id": str(flow.id), "flow_version_id": str(version),
        "phone_number_id": metadata["phone_number_id"], "provider_id": metadata.get("provider_id"),
        "menu_refresh": True,
    })
    manager = FlowV2SessionManager()
    manager._lock_active_session_identity(db, runtime_input=menu_input)
    identity = (FlowV2Session.tenant_id == tenant, FlowV2Session.flow_version_id == version,
                FlowV2Session.external_user_id == conversation.phone_number)
    sessions = db.scalars(select(FlowV2Session).where(*identity,
        FlowV2Session.status.in_(("running", "waiting"))).limit(2).with_for_update()).all()
    session = sessions[0] if sessions else None
    if session is None and db.scalar(select(FlowV2Session.id).where(*identity).limit(1)) is not None:
        return
    if session:
        if (len(sessions) != 1 or session.status != "waiting" or session.contact_id != conversation.contact_id
                or session.conversation_id != conversation.id or not _fresh(session.updated_at)):
            return
        session = _waiting(db, tenant, session.id, conversation, flow.id)
        if not session:
            return
        shown = _shown(db, session)
        if not shown or shown.node_id != session.current_node_id:
            return
        shown_account = shown.payload.get("phone_number_id")
        if not shown_account:
            attempt = _record(db, tenant, "wa_menu_send", _key(str(session.id), shown.event_index))
            shown_account = attempt.payload.get("account") if attempt else None
        if not shown_account:
            # Earlier published sessions have an inbound event but no account on CHOICE_SHOWN.
            prior = db.scalar(select(FlowV2Event).where(FlowV2Event.session_id == session.id,
                FlowV2Event.tenant_id == tenant, FlowV2Event.event_type == FlowV2EventType.INPUT_RECEIVED,
                FlowV2Event.event_index < shown.event_index).order_by(FlowV2Event.event_index.desc()).limit(1))
            shown_account = (prior.payload.get("metadata") or {}).get("phone_number_id") if prior else None
        if not _fresh(shown.created_at) or shown_account != metadata["phone_number_id"]:
            return
    node_id = session.current_node_id if session else snapshot.start_node_id
    node = snapshot.node_by_id.get(node_id) or {}
    data = node.get("data") or {}
    if session and node.get("type") == "data_collection" and data.get("data_type") == "choice":
        # Only redisplay an already initialized collection. Keep its timer and collected values.
        options = data.get("options") or []
        mode = data.get("display_mode", "buttons")
        if mode == "text":
            return
        node = {"id": node_id, "type": "choice", "data": {"options": options, "text": data.get("prompt"),
                "display_mode": "buttons" if mode == "buttons" and len(options) <= 3 else "list"}}
    elif node.get("type") not in {"choice", "choice_dynamic"}:
        return
    dynamic = (data.get("options_mode") or data.get("option_mode") or "fixed").lower() == "dynamic"
    if not session and (dynamic or not (node.get("options") or data.get("options"))):
        return
    if not session:
        session = manager.get_or_create(db, runtime_input=menu_input, snapshot=snapshot)
    store = FlowV2EventStore()
    renderer = ChoiceNodeExecutor(event_store=store, transition_resolver=None)
    result = renderer.execute(db, snapshot=snapshot, session=session, node=node, runtime_input=menu_input, display_only=True)
    if not result.actions:
        return
    if result.status != "wait":
        raise RuntimeError("Menu renderer did not wait for a fresh selection")
    store.append(db, session=session, event_type=FlowV2EventType.SESSION_WAITING, node_id=node_id)
    manager.move_to(db, session=session, node_id=node_id, status=FlowV2SessionStatus.WAITING)
    db.flush()
    if adapter:
        for action in result.actions:
            adapter.dispatch(action)
