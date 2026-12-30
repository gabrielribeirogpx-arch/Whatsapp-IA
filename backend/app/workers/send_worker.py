from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import time
import traceback
import uuid
from functools import lru_cache
from typing import Any
from pathlib import Path
from urllib.parse import unquote, urlparse

import requests

from rq import get_current_job

from app.db.session import SessionLocal
from app.core.redis_client import get_redis_client
from sqlalchemy import select

from app.models import Tenant
from app.models.conversation import Conversation
from app.services.idempotency_service import register_processed_message
from app.services import outbound_history
from app.services import dispatch_authority
from app.services.outbound_attempt import ReconciliationRequired
from app.services.message_origin_trace import log_message_origin_trace
from app.services.whatsapp_message_service import (
    mark_provider_auth_error,
    resolve_active_meta_provider_credentials,
    send_buttons_message_via_meta,
    send_cta_url_message_via_meta,
    send_interactive_list_via_meta,
    send_media_message_via_meta,
    send_text_message_via_meta,
)
from app.services.whatsapp_credentials_service import WhatsAppCredentialsNotConfiguredError, get_tenant_whatsapp_credentials
from app.integrations.meta.meta_cloud_client import MetaApiError
from app.services.job_queue_service import unwrap_job_envelope
from app.observability import TraceContext, TraceEventType, record_event
from app.utils.log_sanitizer import (
    mask_phone,
    outbound_payload_context,
    provider_response_context,
    sanitize_lock_key,
)

logger = logging.getLogger(__name__)


def _build_trace_context_best_effort(message_data: dict[str, Any], **overrides: Any) -> TraceContext | None:
    try:
        return TraceContext.from_mapping(message_data, **overrides)
    except Exception as exc:
        logger.warning("[SEND_WORKER OBSERVABILITY WARNING] failed_to_build_trace_context error=%s", exc, exc_info=True)
        return None


def _record_observability_event_best_effort(
    trace: TraceContext | dict[str, Any] | None,
    event_type: TraceEventType | str,
    *,
    metadata: dict[str, Any] | None = None,
) -> None:
    try:
        record_event(None, trace, event_type, metadata=metadata)
    except Exception as exc:
        logger.warning(
            "[SEND_WORKER OBSERVABILITY WARNING] failed_to_record_event event_type=%s error=%s",
            event_type.value if isinstance(event_type, TraceEventType) else event_type,
            exc,
            exc_info=True,
        )


def _payload_summary(payload: Any, limit: int = 1200) -> str:
    try:
        encoded = json.dumps(payload, default=str, ensure_ascii=False, sort_keys=True)
    except Exception:
        encoded = str(payload)
    return encoded[:limit] + ("..." if len(encoded) > limit else "")


def _media_url_headers(media_url: str) -> tuple[str, int, int]:
    try:
        response = requests.head(media_url, allow_redirects=True, timeout=8)
        if response.status_code == 405:
            response = requests.get(media_url, headers={"Range": "bytes=0-0"}, stream=True, allow_redirects=True, timeout=8)
        content_type = str(response.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        try:
            content_length = int(str(response.headers.get("content-length") or "0").strip())
        except ValueError:
            content_length = 0
        return response.status_code, content_type, content_length
    except requests.RequestException as exc:
        logger.warning("[MEDIA URL HEADERS FAILED] media_url=%s error=%s", media_url, exc)
        return 0, "", 0



def _flow_media_local_path(media_url: str) -> Path | None:
    parsed = urlparse(str(media_url or ""))
    path = unquote(parsed.path or "")
    marker = "/uploads/flow-media/"
    if marker not in path:
        return None
    relative = path.split(marker, 1)[1].lstrip("/")
    if not relative or ".." in Path(relative).parts:
        return None
    root = os.getenv("FLOW_MEDIA_UPLOAD_DIR")
    if not root:
        upload_root = os.getenv("UPLOAD_ROOT")
        root = str(Path(upload_root) / "flow-media") if upload_root else "/data/uploads/flow-media"
    return (Path(root) / relative).resolve()


def _file_diagnostics(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {"exists": None, "size": None}
    exists = os.path.exists(path)
    size = None
    if exists:
        try:
            size = os.path.getsize(path)
        except OSError:
            size = None
    return {"exists": exists, "size": size}


def _response_diagnostics(response: requests.Response) -> dict[str, Any]:
    return {
        "status_code": response.status_code,
        "content_type": response.headers.get("content-type"),
        "content_length": len(response.content or b"") if response.content is not None else None,
    }


def _media_url_probe(media_url: str) -> dict[str, Any]:
    result: dict[str, Any] = {"head": None, "range_get": None}
    try:
        head = requests.head(media_url, allow_redirects=True, timeout=8)
        result["head"] = _response_diagnostics(head)
    except requests.RequestException as exc:
        result["head"] = {"error": repr(exc)}
    try:
        partial = requests.get(media_url, headers={"Range": "bytes=0-1"}, stream=False, allow_redirects=True, timeout=8)
        result["range_get"] = _response_diagnostics(partial)
    except requests.RequestException as exc:
        result["range_get"] = {"error": repr(exc)}
    return result


def _log_video_media_diagnostics(*, stage: str, job_id: str, flow_id: Any, snapshot_id: Any, node_id: Any, media_url: str, filename: str | None, media_type: str, payload: dict[str, Any] | None = None, meta_response: Any = None, meta_error: Any = None) -> None:
    local_path = _flow_media_local_path(media_url)
    diagnostic = {
        "stage": stage,
        "job_id": job_id,
        "flow_id": str(flow_id) if flow_id is not None else None,
        "snapshot_id": str(snapshot_id) if snapshot_id is not None else None,
        "node_id": str(node_id) if node_id is not None else None,
        "has_media_url": bool(media_url),
        "has_filename": bool(filename),
        "media_type": media_type,
        "local_file": _file_diagnostics(local_path),
        "public_url_probe": _media_url_probe(media_url) if media_url else {"head": None, "range_get": None},
        "payload_context": outbound_payload_context(payload or {}),
        "provider_response": provider_response_context(meta_response),
        "meta_error_type": type(meta_error).__name__ if meta_error is not None else None,
    }
    logger.info("[VIDEO MEDIA DIAGNOSTIC] %s", json.dumps(diagnostic, default=str, ensure_ascii=False, sort_keys=True))

VIDEO_META_MAX_BYTES = int(os.getenv("FLOW_MEDIA_VIDEO_META_MAX_BYTES", str(16 * 1024 * 1024)))


def _validate_video_media_preflight(*, media_url: str, status_code: int, content_type: str, content_length: int) -> tuple[bool, str | None]:
    if status_code not in {200, 206}:
        if "/uploads/flow-media/" in media_url and status_code == 404:
            logger.error(
                'FLOW_MEDIA_FILE_MISSING Arquivo de mídia não encontrado no storage. Faça upload novamente ou configure storage persistente. media_type=video media_url=%s status_code=%s',
                media_url,
                status_code,
            )
            return False, "FLOW_MEDIA_FILE_MISSING"
        logger.error("[MEDIA SEND PREFLIGHT BLOCKED] media_type=video reason=public_url_unreachable media_url=%s status_code=%s", media_url, status_code)
        return False, "public_url_unreachable"
    if content_type not in {"video/mp4", "video/3gpp"}:
        logger.error("[MEDIA SEND PREFLIGHT BLOCKED] media_type=video reason=invalid_content_type media_url=%s content_type=%s", media_url, content_type)
        return False, "invalid_content_type"
    if content_length <= 0:
        logger.error("[MEDIA SEND PREFLIGHT BLOCKED] media_type=video reason=invalid_content_length media_url=%s content_length=%s", media_url, content_length)
        return False, "invalid_content_length"
    if content_length > VIDEO_META_MAX_BYTES:
        logger.error("[MEDIA SEND PREFLIGHT BLOCKED] media_type=video reason=size_limit media_url=%s content_length=%s limit=%s", media_url, content_length, VIDEO_META_MAX_BYTES)
        return False, "size_limit"
    return True, None


SEND_LOCK_TTL_SECONDS = int(os.getenv("SEND_LOCK_TTL_SECONDS", "120"))
SEND_LOCK_WAIT_TIMEOUT_SECONDS = float(os.getenv("SEND_LOCK_WAIT_TIMEOUT_SECONDS", "45"))
SEND_LOCK_RETRY_INTERVAL_SECONDS = float(os.getenv("SEND_LOCK_RETRY_INTERVAL_SECONDS", "0.25"))


class SendLockNotAcquiredError(RuntimeError):
    pass


def _token_hash(token: str | None) -> str:
    if not token:
        return ""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


@lru_cache(maxsize=1)
def _runtime_commit() -> str:
    for env_name in (
        "WORKER_COMMIT",
        "GIT_COMMIT",
        "RENDER_GIT_COMMIT",
        "RAILWAY_GIT_COMMIT_SHA",
        "VERCEL_GIT_COMMIT_SHA",
        "HEROKU_SLUG_COMMIT",
        "SOURCE_VERSION",
        "COMMIT_SHA",
    ):
        commit = str(os.getenv(env_name) or "").strip()
        if commit:
            return commit

    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=2,
        )
    except Exception:
        return "unknown"

    return completed.stdout.strip() or "unknown"


def _record_outbound_message(*, db, tenant_id: uuid.UUID, phone: str, text: str, message_id: str, flow_id: Any = None, flow_version_id: Any = None, flow_session_id: Any = None, node_id: Any = None, sender_type: str | None = None) -> None:
    if not register_processed_message(db=db, tenant_id=tenant_id, message_id=message_id):
        logger.info("[OUTBOUND MESSAGE RECORD SKIPPED_DUPLICATE] tenant_id=%s conversation_id=%s flow_id=%s node_id=%s", tenant_id, "n/a", flow_id, node_id)
        return

    conversation = (
        db.execute(
            select(Conversation)
            .where(Conversation.tenant_id == tenant_id, Conversation.phone_number == phone)
            .order_by(Conversation.updated_at.desc(), Conversation.created_at.desc())
            .limit(1)
        )
        .scalars()
        .first()
    )
    if not conversation:
        return

    outbound = outbound_history.add_message(db, tenant=tenant_id, conversation=conversation.id,
                                            body=text, author=sender_type)
    conversation.updated_at = outbound.created_at
    db.commit()
    _publish_outbound(outbound, phone)
    logger.info(
        "[OUTBOUND MESSAGE RECORDED] tenant_id=%s conversation_id=%s flow_id=%s node_id=%s status=sent direction=outbound flow_version_id=%s flow_session_id=%s",
        tenant_id,
        conversation.id,
        flow_id,
        node_id,
        flow_version_id,
        flow_session_id,
    )


def _publish_outbound(outbound, phone):
    tenant_id, conversation_id = outbound.tenant_id, outbound.conversation_id
    try:
        from app.schemas.chat import MessageOut
        from app.services.realtime_service import sync_publish
        message_payload = {"event": "message", "message": MessageOut.model_validate(outbound).model_dump(mode="json")}
        sync_publish(f"{tenant_id}:{conversation_id}", message_payload)
        sync_publish(f"{tenant_id}:{phone}", message_payload)
        sync_publish(f"dashboard:{tenant_id}", {"refresh": ["conversations"]})
    except Exception:
        logger.warning("[OUTBOUND REALTIME PUBLISH FAILED] tenant_id=%s conversation_id=%s", tenant_id, conversation_id, exc_info=True)


def _remaining_lock_ttl(redis_client: Any, lock_key: str) -> int | None:
    try:
        return int(redis_client.ttl(lock_key))
    except Exception:
        logger.warning("[LOCK TTL] lock_key=%s ttl_error=true", lock_key, exc_info=True)
        return None


def _lock_log_context(
    *,
    lock_key: str,
    tenant_id: str,
    phone: str,
    conversation_id: str | None,
    job_id: str,
    flow_id: Any,
    flow_version_id: Any,
    session_id: Any,
    node_id: Any,
    sequence_number: Any,
    ttl: int | None,
) -> tuple[Any, ...]:
    return (
        sanitize_lock_key(lock_key),
        tenant_id or "n/a",
        mask_phone(phone) or "n/a",
        conversation_id or "n/a",
        ttl if ttl is not None else "n/a",
        job_id or "n/a",
        flow_id or "n/a",
        flow_version_id or "n/a",
        session_id or "n/a",
        node_id or "n/a",
        sequence_number if sequence_number is not None else "n/a",
    )


def _log_lock_ttl(
    redis_client: Any,
    *,
    lock_key: str,
    tenant_id: str,
    phone: str,
    conversation_id: str | None,
    job_id: str,
    flow_id: Any,
    flow_version_id: Any,
    session_id: Any,
    node_id: Any,
    sequence_number: Any,
) -> int | None:
    ttl = _remaining_lock_ttl(redis_client, lock_key)
    logger.info(
        "[LOCK TTL] lock_key=%s tenant_id=%s phone=%s conversation_id=%s ttl_remaining=%s job_id=%s flow_id=%s flow_version_id=%s session_id=%s node_id=%s sequence_number=%s",
        *_lock_log_context(
            lock_key=lock_key,
            tenant_id=tenant_id,
            phone=phone,
            conversation_id=conversation_id,
            job_id=job_id,
            flow_id=flow_id,
            flow_version_id=flow_version_id,
            session_id=session_id,
            node_id=node_id,
            sequence_number=sequence_number,
            ttl=ttl,
        ),
    )
    return ttl


def _send_lock_value(
    *,
    lock_token: str,
    job_id: str,
    tenant_id: str,
    phone: str,
    conversation_id: str | None,
    flow_id: Any,
    flow_version_id: Any,
    session_id: Any,
    node_id: Any,
    sequence_number: Any,
) -> str:
    return json.dumps(
        {
            "token": lock_token,
            "job_id": job_id,
            "tenant_id": tenant_id,
            "phone": phone,
            "conversation_id": conversation_id,
            "flow_id": str(flow_id) if flow_id else None,
            "flow_version_id": str(flow_version_id) if flow_version_id else None,
            "session_id": str(session_id) if session_id else None,
            "node_id": str(node_id) if node_id else None,
            "sequence_number": str(sequence_number) if sequence_number is not None else None,
            "created_at": time.time(),
        },
        sort_keys=True,
    )


def _lock_value_matches_token(current_value: Any, lock_token: str) -> bool:
    if current_value == lock_token:
        return True
    try:
        decoded = json.loads(str(current_value or ""))
    except (TypeError, ValueError):
        return False
    return decoded.get("token") == lock_token


def _acquire_send_lock(
    redis_client: Any,
    *,
    lock_key: str,
    lock_token: str,
    tenant_id: str,
    phone: str,
    conversation_id: str | None,
    job_id: str,
    flow_id: Any,
    flow_version_id: Any,
    session_id: Any,
    node_id: Any,
    sequence_number: Any,
    wait_timeout_seconds: float = SEND_LOCK_WAIT_TIMEOUT_SECONDS,
    retry_interval_seconds: float = SEND_LOCK_RETRY_INTERVAL_SECONDS,
    lock_ttl_seconds: int = SEND_LOCK_TTL_SECONDS,
) -> bool:
    lock_value = _send_lock_value(
        lock_token=lock_token,
        job_id=job_id,
        tenant_id=tenant_id,
        phone=phone,
        conversation_id=conversation_id,
        flow_id=flow_id,
        flow_version_id=flow_version_id,
        session_id=session_id,
        node_id=node_id,
        sequence_number=sequence_number,
    )
    deadline = time.monotonic() + max(0.0, wait_timeout_seconds)
    attempt = 0

    while True:
        attempt += 1
        ttl_before = _remaining_lock_ttl(redis_client, lock_key)
        logger.info(
            "[LOCK ACQUIRE ATTEMPT] lock_key=%s tenant_id=%s phone=%s conversation_id=%s ttl_remaining=%s job_id=%s flow_id=%s flow_version_id=%s session_id=%s node_id=%s sequence_number=%s attempt=%s",
            *_lock_log_context(
                lock_key=lock_key,
                tenant_id=tenant_id,
                phone=phone,
                conversation_id=conversation_id,
                job_id=job_id,
                flow_id=flow_id,
                flow_version_id=flow_version_id,
                session_id=session_id,
                node_id=node_id,
                sequence_number=sequence_number,
                ttl=ttl_before,
            ),
            attempt,
        )
        if redis_client.set(lock_key, lock_value, ex=lock_ttl_seconds, nx=True):
            ttl_after = _log_lock_ttl(
                redis_client,
                lock_key=lock_key,
                tenant_id=tenant_id,
                phone=phone,
                conversation_id=conversation_id,
                job_id=job_id,
                flow_id=flow_id,
                flow_version_id=flow_version_id,
                session_id=session_id,
                node_id=node_id,
                sequence_number=sequence_number,
            )
            logger.info(
                "[LOCK ACQUIRE SUCCESS] lock_key=%s tenant_id=%s phone=%s conversation_id=%s ttl_remaining=%s job_id=%s flow_id=%s flow_version_id=%s session_id=%s node_id=%s sequence_number=%s attempt=%s",
                *_lock_log_context(
                    lock_key=lock_key,
                    tenant_id=tenant_id,
                    phone=phone,
                    conversation_id=conversation_id,
                    job_id=job_id,
                    flow_id=flow_id,
                    flow_version_id=flow_version_id,
                    session_id=session_id,
                    node_id=node_id,
                    sequence_number=sequence_number,
                    ttl=ttl_after,
                ),
                attempt,
            )
            return True

        ttl_after = _log_lock_ttl(
            redis_client,
            lock_key=lock_key,
            tenant_id=tenant_id,
            phone=phone,
            conversation_id=conversation_id,
            job_id=job_id,
            flow_id=flow_id,
            flow_version_id=flow_version_id,
            session_id=session_id,
            node_id=node_id,
            sequence_number=sequence_number,
        )
        holder = redis_client.get(lock_key)
        if time.monotonic() >= deadline:
            logger.warning(
                "[LOCK ACQUIRE FAILURE] lock_key=%s tenant_id=%s phone=%s conversation_id=%s ttl_remaining=%s job_id=%s flow_id=%s flow_version_id=%s session_id=%s node_id=%s sequence_number=%s attempt=%s holder=%s",
                *_lock_log_context(
                    lock_key=lock_key,
                    tenant_id=tenant_id,
                    phone=phone,
                    conversation_id=conversation_id,
                    job_id=job_id,
                    flow_id=flow_id,
                    flow_version_id=flow_version_id,
                    session_id=session_id,
                    node_id=node_id,
                    sequence_number=sequence_number,
                    ttl=ttl_after,
                ),
                attempt,
                bool(holder),
            )
            return False

        logger.info(
            "[LOCK ACQUIRE FAILURE] lock_key=%s tenant_id=%s phone=%s conversation_id=%s ttl_remaining=%s job_id=%s flow_id=%s flow_version_id=%s session_id=%s node_id=%s sequence_number=%s attempt=%s waiting=true holder=%s",
            *_lock_log_context(
                lock_key=lock_key,
                tenant_id=tenant_id,
                phone=phone,
                conversation_id=conversation_id,
                job_id=job_id,
                flow_id=flow_id,
                flow_version_id=flow_version_id,
                session_id=session_id,
                node_id=node_id,
                sequence_number=sequence_number,
                ttl=ttl_after,
            ),
            attempt,
            bool(holder),
        )
        time.sleep(max(0.05, retry_interval_seconds))


def _release_send_lock(
    redis_client: Any,
    lock_key: str,
    lock_token: str,
    *,
    tenant_id: str = "n/a",
    phone: str = "n/a",
    conversation_id: str | None = None,
    job_id: str = "n/a",
    flow_id: Any = None,
    flow_version_id: Any = None,
    session_id: Any = None,
    node_id: Any = None,
    sequence_number: Any = None,
) -> None:
    try:
        ttl_before = _remaining_lock_ttl(redis_client, lock_key)
        current = redis_client.get(lock_key)
        released = False
        if _lock_value_matches_token(current, lock_token):
            redis_client.delete(lock_key)
            released = True
        ttl_after = _remaining_lock_ttl(redis_client, lock_key)
        logger.info(
            "[LOCK RELEASE] lock_key=%s tenant_id=%s phone=%s conversation_id=%s ttl_remaining=%s job_id=%s flow_id=%s flow_version_id=%s session_id=%s node_id=%s sequence_number=%s released=%s ttl_before=%s",
            *_lock_log_context(
                lock_key=lock_key,
                tenant_id=tenant_id,
                phone=phone,
                conversation_id=conversation_id,
                job_id=job_id,
                flow_id=flow_id,
                flow_version_id=flow_version_id,
                session_id=session_id,
                node_id=node_id,
                sequence_number=sequence_number,
                ttl=ttl_after,
            ),
            released,
            ttl_before if ttl_before is not None else "n/a",
        )
    except Exception:
        logger.warning("[LOCK RELEASE] lock_key=%s tenant_id=%s phone=%s conversation_id=%s job_id=%s release_error=true", sanitize_lock_key(lock_key), tenant_id, mask_phone(phone), conversation_id or "n/a", job_id, exc_info=True)


def send_whatsapp_message(*, message_data: dict[str, Any]) -> dict[str, str] | None:
    commit = _runtime_commit()
    print("[SEND_WORKER FILE]", __file__)
    print("[SEND_WORKER COMMIT]", commit)
    print("[SEND_WORKER FUNCTION EXECUTED]")
    unwrapped = unwrap_job_envelope(message_data, expected_job_type="whatsapp_send")
    if unwrapped is None:
        return
    message_data = unwrapped
    tenant_id = str(message_data.get("tenant_id") or "")
    if (dispatch_authority.enabled() or os.getenv("WAZZA_HOLD_UNMARKED_SENDS") == "1") and not message_data.get("send_operation_id"):
        from app.services.dead_letter_service import record_dead_letter
        job = get_current_job()
        receipt = record_dead_letter("whatsapp_send", tenant_id, getattr(job, "origin", None),
                                     "legacy_send_outcome_unverified", metadata={"rq_job_id": getattr(job, "id", None)})
        if receipt is None:
            raise RuntimeError("unable_to_record_legacy_hold")
        return {"status": "requires_reconciliation", "receipt": receipt}
    phone = str(message_data.get("phone") or "")
    text = str(message_data.get("text") or "").strip()
    message_type_hint = str(message_data.get("message_type") or "").strip().lower()
    media_type = str(message_data.get("media_type") or "").strip().lower()
    media_url = str(message_data.get("media_url") or "").strip()
    media_caption = str(message_data.get("caption") or "").strip() or None
    if media_type == "audio":
        media_caption = None
    media_filename = str(message_data.get("filename") or "").strip() or None
    buttons = message_data.get("buttons")
    button_text = str(message_data.get("button_text") or "").strip()
    cta_url = str(message_data.get("url") or "").strip()
    interactive_type = str(message_data.get("interactive_type") or ("button" if isinstance(buttons, list) and buttons else "")).strip().lower()
    sections = message_data.get("sections") if isinstance(message_data.get("sections"), list) else []
    options = message_data.get("options") if isinstance(message_data.get("options"), list) else []
    correlation_id = str(message_data.get("correlation_id") or message_data.get("message_id") or "n/a")
    current_job = get_current_job()
    job_id = str(message_data.get("job_id") or getattr(current_job, "id", None) or "n/a")
    logger.info(
        "[SEND_WORKER ENTRY] job_id=%s message_type=%s media_type=%s worker_commit=%s queue_name=%s",
        job_id,
        message_type_hint or "n/a",
        media_type or "n/a",
        commit,
        getattr(current_job, "origin", None),
    )
    sequence_number_raw = message_data.get("sequence_number")
    flow_id = message_data.get("flow_id")
    flow_version_id = message_data.get("flow_version_id")
    session_id = message_data.get("session_id")
    node_id = message_data.get("node_id")
    node_type = message_data.get("node_type")
    flow_engine = message_data.get("flow_engine")
    flow_executor = message_data.get("flow_executor")
    flow_send_source = message_data.get("flow_send_source")
    flow_session_id = message_data.get("session_id")
    conversation_id = str(message_data.get("conversation_id") or "") or None
    trace = _build_trace_context_best_effort(message_data, tenant_id=tenant_id, conversation_id=conversation_id, flow_id=flow_id)
    _record_observability_event_best_effort(trace, TraceEventType.WORKER_STARTED, metadata={"job_id": job_id, "queue": getattr(current_job, "origin", None), "node_id": node_id})
    is_flow_message = bool(flow_id or flow_version_id or session_id or node_id or sequence_number_raw is not None)
    payload_provider_id = str(message_data.get("provider_id") or "unresolved")
    is_media_message = message_type_hint == "media" or bool(media_type or media_url)
    message_type = "media" if is_media_message else ("interactive" if interactive_type or (isinstance(buttons, list) and buttons) else "text")
    media_status_code, media_content_type, media_content_length = (0, "", 0)
    if is_media_message:
        logger.info(
            "[MEDIA SEND START] job_id=%s media_type=%s has_media_url=%s caption_len=%s phone=%s tenant_id=%s",
            job_id,
            media_type,
            bool(media_url),
            len(media_caption or ""),
            mask_phone(phone),
            tenant_id,
        )
        media_status_code, media_content_type, media_content_length = _media_url_headers(media_url) if media_url else (0, "", 0)
        logger.info(
            "[MEDIA SEND PREFLIGHT] tenant_id=%s provider_id=%s phone=%s job_id=%s flow_id=%s session_id=%s node_id=%s media_type=%s has_media_url=%s status_code=%s content_type=%s content_length=%s",
            tenant_id,
            payload_provider_id,
            mask_phone(phone),
            job_id,
            flow_id,
            session_id,
            node_id,
            media_type,
            bool(media_url),
            media_status_code,
            media_content_type,
            media_content_length,
        )
        if media_type == "video":
            _log_video_media_diagnostics(
                stage="worker_pre_meta",
                job_id=job_id,
                flow_id=flow_id,
                snapshot_id=flow_version_id,
                node_id=node_id,
                media_url=media_url,
                filename=media_filename,
                media_type=media_type,
                payload={
                    "messaging_product": "whatsapp",
                    "to": phone,
                    "type": media_type,
                    media_type: {
                        "link": media_url,
                        **({"caption": media_caption} if media_caption else {}),
                    },
                },
            )
            preflight_ok, preflight_error = _validate_video_media_preflight(
                media_url=media_url,
                status_code=media_status_code,
                content_type=media_content_type,
                content_length=media_content_length,
            )
            logger.info(
                "[VIDEO SEND PREFLIGHT RESULT] ok=%s status=%s content_type=%s content_length=%s error=%s",
                preflight_ok,
                media_status_code,
                media_content_type,
                media_content_length,
                preflight_error,
            )
            if not preflight_ok:
                raise RuntimeError(f"Video preflight blocked before Meta POST: {preflight_error}")
    logger.info(
        "[V2 SEND WORKER] tenant_id=%s provider_id=%s session_id=%s conversation_id=%s contact_id=%s flow_id=%s phone=%s metadata_keys=%s payload_json=%s",
        tenant_id or "",
        payload_provider_id,
        session_id,
        conversation_id,
        message_data.get("contact_id"),
        flow_id,
        mask_phone(phone),
        sorted(message_data.get("metadata", {}).keys()) if isinstance(message_data.get("metadata"), dict) else [],
        json.dumps(outbound_payload_context(message_data), default=str, sort_keys=True),
    )
    log_message_origin_trace(
        executor=flow_executor or flow_send_source or "send_worker.send_whatsapp_message",
        flow_id=flow_id,
        node_id=node_id,
        node_type=node_type,
        message=text,
        context=message_data,
    )
    logger.info(
        "[SEND WORKER MESSAGE TYPE] flow_id=%s session_id=%s node_id=%s node_type=%s engine=%s executor=%s source=%s message_type=%s options_count=%s payload_json=%s",
        flow_id,
        session_id,
        node_id,
        node_type,
        flow_engine,
        flow_executor,
        flow_send_source,
        message_type,
        len(options or buttons or []) if isinstance(options or buttons, list) else 0,
        json.dumps(outbound_payload_context(message_data), default=str, sort_keys=True),
    )
    if node_type == "choice":
        logger.info(
            "[V2 CHOICE SEND WORKER] %s",
            json.dumps(
                {
                    "node_id": node_id,
                    "session_id": session_id,
                    "options_count": len(options or buttons or []) if isinstance(options or buttons, list) else 0,
                    "provider_id": payload_provider_id,
                    "tenant_id": tenant_id,
                    "message_type": message_type,
                    **outbound_payload_context(message_data),
                },
                default=str,
                ensure_ascii=False,
                sort_keys=True,
            ),
        )
    if interactive_type == "list":
        logger.info(
            "[CHOICE LIST RECEIVED BY WORKER] session_id=%s node_id=%s flow_id=%s interactive_type=%s job_id=%s options_count=%s payload_summary=%s",
            session_id,
            node_id,
            flow_id,
            interactive_type,
            job_id,
            len(options or []),
            json.dumps(outbound_payload_context(message_data), sort_keys=True),
        )

    logger.info(
        "[WORKER ENTRY] job_id=%s message_len=%s flow_id=%s sequence_number=%s",
        job_id,
        len(text),
        flow_id,
        sequence_number_raw,
    )
    logger.info(
        "[WORKER VERSION CHECK] commit=%s provider_id=%s message_text=%s",
        commit,
        payload_provider_id,
        text,
    )
    logger.info(
        "[FLOW QUEUE DEQUEUE] job_id=%s flow_id=%s session_id=%s node_id=%s engine=%s executor=%s source=%s sequence_number=%s message_text=%s worker_commit=%s worker_file=%s queue_name=%s",
        job_id,
        flow_id,
        session_id,
        node_id,
        flow_engine or "unknown",
        flow_executor or "unknown",
        flow_send_source or "unknown",
        sequence_number_raw,
        text,
        commit,
        __file__,
        getattr(current_job, "origin", None),
    )
    logger.info("event=send_worker_start correlation_id=%s tenant_id=%s phone=%s job_id=%s stage=send_worker_start", correlation_id, tenant_id or "n/a", phone or "n/a", job_id)
    runtime_trace(logger, "send_worker", metadata=message_data, correlation_id=correlation_id,
                  conversation_id=conversation_id, session_id=session_id, flow_id=flow_id,
                  flow_version_id=flow_version_id, current_node_id=node_id, message_sent=False)

    from app.services import inbox_lines
    scope = f"{tenant_id}:{phone}"
    if inbox_lines.selected(tenant_id):
        if not (inbox_lines.ready() and conversation_id and message_data.get("provider_id") and message_data.get("send_operation_id")):
            raise RuntimeError("line_inbox_dispatch_unverified")
        scope = f"{tenant_id}:{payload_provider_id}:{conversation_id}"
    lock_key = f"wa:send-lock:{scope}"
    last_sent_key = f"wa:last-sent-seq:{scope}"
    lock_token = str(uuid.uuid4())
    redis_client = get_redis_client()
    lock_acquired = _acquire_send_lock(
        redis_client,
        lock_key=lock_key,
        lock_token=lock_token,
        tenant_id=tenant_id,
        phone=phone,
        conversation_id=conversation_id,
        job_id=job_id,
        flow_id=flow_id,
        flow_version_id=flow_version_id,
        session_id=session_id,
        node_id=node_id,
        sequence_number=sequence_number_raw,
    )
    if not lock_acquired:
        logger.warning("[WORKER EXIT FAILURE] job_id=%s reason=send_lock_not_acquired", job_id)
        raise SendLockNotAcquiredError(f"send lock not acquired for job_id={job_id} lock_key={lock_key}")
    logger.info("[OUTBOUND SEND LOCK ACQUIRED] tenant_id=%s phone=%s acquired=true", tenant_id, phone)

    try:
        sequence_number: int | None = None
        if sequence_number_raw is not None:
            try:
                sequence_number = int(sequence_number_raw)
            except (TypeError, ValueError):
                sequence_number = None
        last_sent_raw = redis_client.get(last_sent_key)
        last_sent_seq = int(last_sent_raw) if str(last_sent_raw or "").isdigit() else None
        logger.info("[OUTBOUND SEND SEQUENCE] tenant_id=%s phone=%s flow_id=%s flow_version_id=%s session_id=%s node_id=%s current_sequence=%s last_sent_sequence=%s", tenant_id, phone, flow_id, flow_version_id, session_id, node_id, sequence_number, last_sent_seq)
        if sequence_number is not None and last_sent_seq is not None and sequence_number < last_sent_seq:
            logger.warning("[OUTBOUND STALE MESSAGE DROPPED] tenant_id=%s phone=%s flow_id=%s session_id=%s node_id=%s sequence_number=%s last_sent_sequence=%s", tenant_id, phone, flow_id, session_id, node_id, sequence_number, last_sent_seq)
            logger.warning("[WORKER EXIT FAILURE] job_id=%s reason=stale_sequence sequence_number=%s last_sent_sequence=%s", job_id, sequence_number, last_sent_seq)
            return

        try:
            tenant_uuid = uuid.UUID(tenant_id)
        except (ValueError, TypeError):
            logger.error(
                "event=queue_send_error correlation_id=%s tenant_id=%s phone=%s job_id=%s stage=send_worker_resolve reason=invalid_tenant_id",
                correlation_id,
                tenant_id or "n/a",
                phone or "n/a",
                job_id,
            )
            logger.error("[WORKER EXIT FAILURE] job_id=%s reason=invalid_tenant_id", job_id)
            return

        with SessionLocal() as db:
            tenant = db.execute(select(Tenant).where(Tenant.id == tenant_uuid)).scalars().first()
            if not tenant:
                logger.warning(
                    "event=queue_send_skip correlation_id=%s tenant_id=%s phone=%s job_id=%s stage=send_worker_resolve reason=tenant_not_found",
                    correlation_id,
                    tenant_id,
                    phone,
                    job_id,
                )
                logger.warning("[WORKER EXIT FAILURE] job_id=%s reason=tenant_not_found", job_id)
                return
            if not conversation_id:
                conversation = (
                    db.execute(
                        select(Conversation.id)
                        .where(Conversation.tenant_id == tenant_uuid, Conversation.phone_number == phone)
                        .order_by(Conversation.updated_at.desc(), Conversation.created_at.desc())
                        .limit(1)
                    )
                    .scalars()
                    .first()
                )
                conversation_id = str(conversation) if conversation else None

        provider_id: str | None = None
        requested_provider_id = str(message_data.get("provider_id") or "").strip() or None
        with SessionLocal() as db:
            active_provider = resolve_active_meta_provider_credentials(
                db,
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                provider_id=requested_provider_id,
            )

        if requested_provider_id and not active_provider:
            logger.error(
                "event=queue_send_error correlation_id=%s tenant_id=%s phone=%s job_id=%s stage=send_worker_resolve reason=requested_provider_not_active provider_id=%s",
                correlation_id,
                tenant_id,
                phone,
                job_id,
                requested_provider_id,
            )
            logger.error(
                "[WORKER EXIT FAILURE] job_id=%s reason=requested_provider_not_active provider_id=%s",
                job_id,
                requested_provider_id,
            )
            return

        if active_provider:
            resolved_phone_number_id = active_provider["phone_number_id"]
            resolved_token = active_provider["token"]
            provider_id = active_provider["provider_id"]
            logger.info(
                "[SEND WORKER PROVIDER] provider_id=%s tenant_id=%s provider_name=%s phone_number_id=%s waba_id=%s business_id=%s status=%s is_active=%s token_exists=%s token_length=%s updated_at=%s send_endpoint=/%s/messages",
                provider_id,
                tenant_id,
                active_provider.get("provider_name"),
                resolved_phone_number_id,
                active_provider.get("waba_id"),
                active_provider.get("business_id"),
                active_provider.get("status"),
                active_provider.get("is_active"),
                bool(resolved_token),
                len(resolved_token or ""),
                active_provider.get("updated_at"),
                resolved_phone_number_id,
            )
        else:
            try:
                credentials = get_tenant_whatsapp_credentials(tenant_id)
                resolved_phone_number_id = credentials["phone_number_id"]
                resolved_token = credentials["token"]
                logger.warning(
                    "[SEND WORKER PROVIDER] provider_id=%s tenant_id=%s provider_name=%s phone_number_id=%s waba_id=%s business_id=%s status=%s is_active=%s token_exists=%s token_length=%s source=legacy_credentials",
                    None,
                    tenant_id,
                    "legacy_credentials",
                    resolved_phone_number_id,
                    None,
                    None,
                    "legacy",
                    False,
                    bool(resolved_token),
                    len(resolved_token or ""),
                )
            except WhatsAppCredentialsNotConfiguredError:
                logger.error(
                    "event=queue_send_error correlation_id=%s tenant_id=%s phone=%s job_id=%s stage=send_worker_resolve reason=missing_whatsapp_credentials error=[WHATSAPP NOT CONFIGURED] tenant_id=%s",
                    correlation_id,
                    tenant_id,
                    phone,
                    job_id,
                    tenant_id,
                )
                logger.error("[WORKER EXIT FAILURE] job_id=%s reason=missing_whatsapp_credentials", job_id)
                return

        token_hash = _token_hash(resolved_token)
        waba_id = active_provider.get("waba_id") if active_provider else None
        business_id = active_provider.get("business_id") if active_provider else None
        business_account_id = waba_id or business_id
        provider_source = "active_provider" if active_provider else "legacy_credentials"
        meta_endpoint = f"/{resolved_phone_number_id}/messages"
        context = {
            "send_operation_id": message_data.get("send_operation_id"),
            "tenant_id": tenant_id,
            "provider_id": provider_id,
            "token_length": len(resolved_token or ""),
            "token_hash": token_hash,
            "phone_number_id": resolved_phone_number_id,
            "business_account_id": business_account_id,
            "waba_id": waba_id,
            "business_id": business_id,
            "source": provider_source,
            "flow_id": flow_id,
            "flow_version_id": flow_version_id,
            "session_id": session_id,
            "node_id": node_id,
            "node_type": node_type,
            "sequence_number": sequence_number,
            "flow_executor": flow_executor,
            "flow_send_source": flow_send_source,
        }
        sender_type = message_data.get("sender_type") or (
            "ai" if str(message_data.get("node_type") or "").lower().startswith("ai_")
            else "automation" if any((flow_id, flow_version_id, flow_session_id, node_id)) else None
        )
        if message_type == "text" and os.getenv("WAZZA_HISTORY_REPAIR") == "1":
            context["history_origin"] = {"conversation": message_data.get("conversation_id"), "author": sender_type}
        if is_flow_message:
            logger.info(
                "[FLOW MESSAGE PROVIDER] tenant_id=%s flow_id=%s flow_version_id=%s session_id=%s node_id=%s sequence_number=%s provider_id=%s phone_number_id=%s business_account_id=%s waba_id=%s business_id=%s token_hash=%s provider_source=%s provider_updated_at=%s message_text=%s",
                tenant_id,
                flow_id,
                flow_version_id,
                session_id,
                node_id,
                sequence_number,
                provider_id,
                resolved_phone_number_id,
                business_account_id,
                waba_id,
                business_id,
                token_hash,
                provider_source,
                active_provider.get("updated_at") if active_provider else None,
                text,
            )
            logger.info(
                "[FLOW MESSAGE META REQUEST] endpoint=%s phone_number_id=%s provider_id=%s tenant_id=%s flow_id=%s session_id=%s node_id=%s sequence_number=%s",
                meta_endpoint,
                resolved_phone_number_id,
                provider_id,
                tenant_id,
                flow_id,
                session_id,
                node_id,
                sequence_number,
            )
        logger.info(
            "[WORKER BEFORE META] provider_id=%s phone_number_id=%s message=%s",
            provider_id,
            resolved_phone_number_id,
            text,
        )
        logger.info(
            "[META PRE REQUEST] provider_id=%s phone_number_id=%s token_hash=%s token_length=%s message=%s",
            provider_id,
            resolved_phone_number_id,
            token_hash,
            len(resolved_token or ""),
            text,
        )

        log_message_origin_trace(
            executor=flow_executor or flow_send_source or "send_worker.before_meta",
            flow_id=flow_id,
            node_id=node_id,
            node_type=node_type,
            message=text,
            context=context,
        )
        meta_response: dict[str, Any] | None = None
        try:
            if is_media_message:
                logger.info(
                    "[MEDIA SEND META CALL] job_id=%s media_type=%s has_media_url=%s caption_len=%s phone=%s tenant_id=%s",
                    job_id,
                    media_type,
                    bool(media_url),
                    len(media_caption or ""),
                    mask_phone(phone),
                    tenant_id,
                )
                meta_response = send_media_message_via_meta(to=phone, media_type=media_type, media_url=media_url, caption=media_caption, filename=media_filename, token=resolved_token, phone_number_id=resolved_phone_number_id, context={**context, "message_type": "media", "media_type": media_type, "media_url": media_url, "media_content_type": media_content_type, "media_content_length": media_content_length, "media_status_code": media_status_code})
                if media_type == "video":
                    _log_video_media_diagnostics(
                        stage="worker_after_meta",
                        job_id=job_id,
                        flow_id=flow_id,
                        snapshot_id=flow_version_id,
                        node_id=node_id,
                        media_url=media_url,
                        filename=media_filename,
                        media_type=media_type,
                        meta_response=meta_response,
                    )
            elif interactive_type == "cta_url":
                meta_response = send_cta_url_message_via_meta(
                    to=phone,
                    body_text=text,
                    button_text=button_text,
                    url=cta_url,
                    token=resolved_token,
                    phone_number_id=resolved_phone_number_id,
                    context=context,
                )
            elif interactive_type == "list":
                logger.info(
                    "[META INTERACTIVE PAYLOAD] flow_id=%s session_id=%s node_id=%s node_type=%s message_type=%s interactive_type=%s options_count=%s payload_json=%s",
                    flow_id,
                    session_id,
                    node_id,
                    node_type,
                    "interactive",
                    "list",
                    len(options or []),
                    json.dumps(outbound_payload_context(message_data), sort_keys=True),
                )
                meta_response = send_interactive_list_via_meta(
                    to=phone,
                    body_text=text,
                    sections=sections,
                    token=resolved_token,
                    phone_number_id=resolved_phone_number_id,
                    context=context,
                )
                logger.info(
                    "[CHOICE LIST SENT] session_id=%s node_id=%s flow_id=%s interactive_type=%s options_count=%s status=%s success=%s",
                    session_id,
                    node_id,
                    flow_id,
                    interactive_type,
                    len(options or []),
                    provider_response_context(meta_response).get("status"),
                    provider_response_context(meta_response).get("success"),
                )
            elif buttons:
                logger.info(
                    "[V2 CHOICE DELIVERY]\ninteractive_type=%s\nbutton_count=%s",
                    interactive_type or "button",
                    len(buttons or []) if isinstance(buttons, list) else 0,
                )
                logger.info(
                    "[META INTERACTIVE PAYLOAD] flow_id=%s session_id=%s node_id=%s node_type=%s message_type=%s options_count=%s payload_json=%s",
                    flow_id,
                    session_id,
                    node_id,
                    node_type,
                    "interactive",
                    len(buttons or []) if isinstance(buttons, list) else 0,
                    json.dumps(outbound_payload_context(message_data), sort_keys=True),
                )
                meta_response = send_buttons_message_via_meta(
                    to=phone,
                    body_text=text,
                    buttons=buttons,
                    token=resolved_token,
                    phone_number_id=resolved_phone_number_id,
                    context=context,
                )
            else:
                meta_response = send_text_message_via_meta(
                    to=phone,
                    text=text,
                    token=resolved_token,
                    phone_number_id=resolved_phone_number_id,
                    context=context,
                )
            logger.info(
                "[WORKER AFTER META] provider_id=%s phone_number_id=%s status=%s message_id_hash=%s success=%s",
                provider_id,
                resolved_phone_number_id,
                provider_response_context(meta_response).get("status"),
                provider_response_context(meta_response).get("message_id_hash"),
                provider_response_context(meta_response).get("success"),
            )
            if is_media_message and isinstance(meta_response, dict) and str(meta_response.get("status") or "").lower() == "failed":
                logger.error(
                    "[MEDIA SEND META FAILED RESPONSE] tenant_id=%s provider_id=%s phone=%s job_id=%s flow_id=%s session_id=%s node_id=%s media_type=%s status=%s success=%s",
                    tenant_id,
                    provider_id,
                    mask_phone(phone),
                    job_id,
                    flow_id,
                    session_id,
                    node_id,
                    media_type,
                    provider_response_context(meta_response).get("status"),
                    provider_response_context(meta_response).get("success"),
                )
                raise RuntimeError("Meta returned failed status for media send")
        except dispatch_authority.Superseded:
            return {"status": "superseded"}
        except ReconciliationRequired as exc:
            logger.warning("event=outbound_reconciliation_required job_id=%s reason=%s", job_id, exc)
            return {"status": "requires_reconciliation", "reason": str(exc)}
        except MetaApiError as exc:
            if is_media_message:
                logger.error("[META MEDIA EXCEPTION] exception=%s traceback=%s", exc, traceback.format_exc())
                if media_type == "video":
                    _log_video_media_diagnostics(
                        stage="worker_meta_api_error",
                        job_id=job_id,
                        flow_id=flow_id,
                        snapshot_id=flow_version_id,
                        node_id=node_id,
                        media_url=media_url,
                        filename=media_filename,
                        media_type=media_type,
                        meta_error={"status_code": exc.status_code, "payload": exc.payload, "message": str(exc)},
                    )
                logger.error(
                    "[MEDIA SEND META ERROR] tenant_id=%s provider_id=%s phone=%s job_id=%s flow_id=%s session_id=%s node_id=%s media_type=%s has_media_url=%s status_code=%s",
                    tenant_id,
                    provider_id,
                    mask_phone(phone),
                    job_id,
                    flow_id,
                    session_id,
                    node_id,
                    media_type,
                    bool(media_url),
                    exc.status_code,
                )
            if interactive_type == "list":
                logger.error(
                    "[CHOICE LIST SEND ERROR] session_id=%s node_id=%s flow_id=%s interactive_type=%s status_code=%s error_type=%s",
                    session_id,
                    node_id,
                    flow_id,
                    interactive_type,
                    exc.status_code,
                    type(exc).__name__,
                )
            if exc.status_code == 401 and provider_id:
                logger.error("[WHATSAPP SEND AUTH ERROR] tenant_id=%s provider_id=%s phone=%s", tenant_id, provider_id, mask_phone(phone))
                with SessionLocal() as db:
                    mark_provider_auth_error(db, provider_id=provider_id, error_message=str(exc))
            logger.error("[WORKER EXIT FAILURE] job_id=%s reason=meta_api_error status_code=%s error=%s", job_id, exc.status_code, exc)
            raise
        except Exception as exc:
            if is_media_message:
                logger.error("[META MEDIA EXCEPTION] exception=%s traceback=%s", exc, traceback.format_exc())
            raise

        logger.info(
            "event=queue_send_success correlation_id=%s tenant_id=%s phone=%s job_id=%s stage=send_final text_len=%s has_buttons=%s",
            correlation_id,
            tenant_id,
            phone,
            job_id,
            len(text),
            bool(buttons),
        )
        runtime_trace(logger, "send_worker.complete", metadata=message_data, correlation_id=correlation_id,
                      conversation_id=conversation_id, session_id=session_id, flow_id=flow_id,
                      flow_version_id=flow_version_id, current_node_id=node_id,
                      node_executed=True, message_sent=True)
        if sequence_number is not None:
            redis_client.set(last_sent_key, sequence_number)

        dedupe_message_id = str(message_data.get("send_operation_id") or message_data.get("message_id") or message_data.get("job_id") or getattr(current_job, "id", None) or correlation_id)
        outbound_text = text
        if interactive_type == "cta_url":
            outbound_text = f"{text}\n[{button_text} ↗]"
        if is_media_message:
            outbound_text = f"📎 Mídia enviada: {media_url}"
            if media_caption:
                outbound_text = f"{media_caption}\n{outbound_text}"
        with SessionLocal() as db:
            managed, recorded = False, None
            if message_data.get("send_operation_id"):
                managed, recorded = outbound_history.project(db, tenant_uuid, dedupe_message_id, require_delivery=False)
            if managed:
                db.commit()
                if recorded is not None:
                    _publish_outbound(recorded, phone)
            else:
                _record_outbound_message(db=db, tenant_id=tenant_uuid, phone=phone,
                                         text=outbound_text, message_id=f"outbound:{dedupe_message_id}",
                                         flow_id=flow_id, flow_version_id=flow_version_id,
                                         flow_session_id=flow_session_id, node_id=node_id, sender_type=sender_type)
        _record_observability_event_best_effort(trace, TraceEventType.MESSAGE_SENT, metadata={"job_id": job_id, "message_type": message_type, "node_id": node_id, "provider_id": provider_id})
        logger.info("[WORKER EXIT SUCCESS] job_id=%s", job_id)
    except Exception as exc:
        _record_observability_event_best_effort(trace, TraceEventType.MESSAGE_FAILED, metadata={"job_id": job_id, "error": type(exc).__name__})
        logger.exception("[WORKER EXIT FAILURE] job_id=%s reason=unhandled_exception", job_id)
        raise
    finally:
        _release_send_lock(
            redis_client,
            lock_key,
            lock_token,
            tenant_id=tenant_id,
            phone=phone,
            conversation_id=conversation_id,
            job_id=job_id,
            flow_id=flow_id,
            flow_version_id=flow_version_id,
            session_id=session_id,
            node_id=node_id,
            sequence_number=sequence_number_raw,
        )
        logger.info("[OUTBOUND SEND LOCK RELEASED] tenant_id=%s phone=%s", tenant_id, phone)
from app.observability.runtime_choice_trace import runtime_trace


def send_sector_notice(operation: str):
    from app.services.sector_notices import deliver
    deliver(operation)
