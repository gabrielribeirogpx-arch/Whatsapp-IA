from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.integrations.meta.meta_cloud_client import MetaApiError, MetaCloudClient
from app.models.tenant_whatsapp_provider import TenantWhatsAppProvider
from app.models.whatsapp_message_template import WhatsAppMessageTemplate
from app.utils.encryption import decrypt_secret
from app.services.message_origin_trace import log_message_origin_trace

logger = logging.getLogger(__name__)
VAR_PATTERN = re.compile(r"\{\{\s*(\d+)\s*\}\}")


def _provider_resolution_row(provider: TenantWhatsAppProvider) -> dict[str, Any]:
    return {
        "provider_id": str(provider.id),
        "tenant_id": str(provider.tenant_id),
        "is_active": provider.is_active,
        "status": provider.status,
        "connection_status": getattr(provider, "connection_status", provider.status),
        "updated_at": provider.updated_at.isoformat() if provider.updated_at else None,
    }


def _log_related_meta_provider_resolution(
    db: Session,
    *,
    provider: TenantWhatsAppProvider,
    tenant_id: str,
    conversation_id: str | None,
) -> None:
    phone_number_id = str(provider.phone_number_id or "").strip()
    waba_id = str(provider.waba_id or "").strip()
    business_id = str(provider.business_id or "").strip()
    clauses = []
    if phone_number_id:
        clauses.append(TenantWhatsAppProvider.phone_number_id == phone_number_id)
    if waba_id:
        clauses.append(TenantWhatsAppProvider.waba_id == waba_id)
    if business_id:
        clauses.append(TenantWhatsAppProvider.business_id == business_id)

    related_providers: list[TenantWhatsAppProvider] = []
    if clauses:
        related_providers = (
            db.execute(
                select(TenantWhatsAppProvider)
                .where(TenantWhatsAppProvider.provider_type == "meta_cloud", or_(*clauses))
                .order_by(TenantWhatsAppProvider.updated_at.desc())
            )
            .scalars()
            .all()
        )

    logger.info(
        "[PROVIDER RESOLUTION] tenant_id=%s conversation_id=%s selected_provider_id=%s same_phone_number_id=%s same_waba_id=%s same_business_id=%s",
        tenant_id,
        conversation_id or "n/a",
        provider.id,
        [_provider_resolution_row(item) for item in related_providers if phone_number_id and item.phone_number_id == phone_number_id],
        [_provider_resolution_row(item) for item in related_providers if waba_id and item.waba_id == waba_id],
        [_provider_resolution_row(item) for item in related_providers if business_id and item.business_id == business_id],
    )


def resolve_active_meta_provider_credentials(
    db: Session,
    *,
    tenant_id: str,
    conversation_id: str | None = None,
    provider_id: str | None = None,
) -> dict[str, str] | None:
    providers = (
        db.execute(
            select(TenantWhatsAppProvider)
            .where(
                TenantWhatsAppProvider.tenant_id == tenant_id,
                TenantWhatsAppProvider.provider_type == "meta_cloud",
            )
            .order_by(TenantWhatsAppProvider.is_active.desc(), TenantWhatsAppProvider.updated_at.desc())
        )
        .scalars()
        .all()
    )
    active_providers = [provider for provider in providers if provider.is_active]
    logger.info(
        "[PROVIDER RESOLUTION] tenant_id=%s conversation_id=%s provider_count=%s active_count=%s providers=%s",
        tenant_id,
        conversation_id or "n/a",
        len(providers),
        len(active_providers),
        [
            {
                "provider_id": str(provider.id),
                "provider_name": provider.display_name,
                "is_active": provider.is_active,
                "status": provider.status,
                "phone_number_id": provider.phone_number_id,
                "waba_id": provider.waba_id,
                "business_id": provider.business_id,
                "updated_at": provider.updated_at.isoformat() if provider.updated_at else None,
            }
            for provider in providers
        ],
    )

    requested_provider_id = str(provider_id or "").strip()
    provider = (
        next(
            (
                item
                for item in active_providers
                if str(item.id) == requested_provider_id
            ),
            None,
        )
        if requested_provider_id
        else (active_providers[0] if active_providers else None)
    )
    if requested_provider_id and not provider:
        logger.warning(
            "[PROVIDER RESOLUTION] tenant_id=%s conversation_id=%s provider_id=%s reason=requested_provider_not_active_for_tenant",
            tenant_id,
            conversation_id or "n/a",
            requested_provider_id,
        )
    if providers and not provider and not requested_provider_id:
        logger.warning(
            "[PROVIDER RESOLUTION] tenant_id=%s conversation_id=%s provider_id=%s reason=no_active_meta_provider",
            tenant_id,
            conversation_id or "n/a",
            None,
        )
    logger.info(
        "[PROVIDER RESOLUTION] tenant_id=%s conversation_id=%s provider_id=%s phone_number_id=%s waba_id=%s business_id=%s",
        tenant_id,
        conversation_id or "n/a",
        str(provider.id) if provider else None,
        provider.phone_number_id if provider else None,
        provider.waba_id if provider else None,
        provider.business_id if provider else None,
    )
    if not provider:
        return None

    token = decrypt_secret(provider.access_token_encrypted or "")
    if (getattr(provider, "connection_type", None) or "cloud_api") == "cloud_api_coexistence":
        logger.info("META_SEND_COEX_CONTEXT tenant_id=%s provider_id=%s phone_number_id=%s connection_type=%s coexistence_enabled=%s source=%s", tenant_id, provider.id, provider.phone_number_id, getattr(provider, "connection_type", None) or "cloud_api", bool(getattr(provider, "coexistence_enabled", False)), "resolve_active_meta_provider_credentials")
    _log_related_meta_provider_resolution(db, provider=provider, tenant_id=tenant_id, conversation_id=conversation_id)
    logger.info(
        "[META TOKEN SOURCE] provider_id=%s token_length=%s source=%s",
        provider.id,
        len(token or ""),
        "provider",
    )
    if not token or not provider.phone_number_id:
        return None

    return {
        "provider_id": str(provider.id),
        "tenant_id": str(provider.tenant_id),
        "provider_name": str(provider.display_name or provider.provider_type),
        "token": token,
        "token_length": str(len(token)),
        "phone_number_id": str(provider.phone_number_id),
        "waba_id": str(provider.waba_id or ""),
        "business_id": str(provider.business_id or ""),
        "connection_type": str(getattr(provider, "connection_type", None) or "cloud_api"),
        "coexistence_enabled": str(bool(getattr(provider, "coexistence_enabled", False))),
        "status": str(getattr(provider, "connection_status", provider.status)),
        "connection_status": str(getattr(provider, "connection_status", provider.status)),
        "is_active": str(provider.is_active),
        "updated_at": provider.updated_at.isoformat() if provider.updated_at else "",
    }


def mark_provider_auth_error(db: Session, *, provider_id: str, error_message: str) -> None:
    provider = db.execute(select(TenantWhatsAppProvider).where(TenantWhatsAppProvider.id == provider_id)).scalars().first()
    if not provider:
        return
    now = datetime.utcnow()
    provider.status = "token_expired"
    provider.connection_status = "token_expired"
    provider.last_validation_at = now
    provider.last_connection_check_at = now
    provider.last_validation_error = error_message
    provider.metadata_json = {**(provider.metadata_json or {}), "last_error": error_message}
    db.add(provider)
    db.commit()


def send_text_message_via_meta(*, token: str, phone_number_id: str, to: str, text: str, context: dict[str, Any]) -> dict[str, Any]:
    log_message_origin_trace(
        executor=context.get("flow_executor") or context.get("flow_send_source") or "send_text_message_via_meta",
        flow_id=context.get("flow_id"),
        node_id=context.get("node_id"),
        node_type=context.get("node_type"),
        message=text,
        context=context,
    )
    payload = {
        "messaging_product": "whatsapp",
        "to": re.sub(r"\D", "", to or ""),
        "type": "text",
        "text": {"body": text},
    }
    return asyncio.run(MetaCloudClient(token).post(f"/{phone_number_id}/messages", payload=payload, context=context))


def send_media_message_via_meta(*, token: str, phone_number_id: str, to: str, media_type: str, media_url: str, context: dict[str, Any], caption: str | None = None, filename: str | None = None) -> dict[str, Any]:
    normalized_type = str(media_type or "").strip().lower()
    if normalized_type not in {"image", "document", "audio", "video"}:
        raise ValueError("media_type must be image, document, audio or video")
    link = str(media_url or "").strip()
    if not link.startswith("https://"):
        raise ValueError("media_url must start with https://")
    log_message_origin_trace(executor=context.get("flow_executor") or context.get("flow_send_source") or "send_media_message_via_meta", flow_id=context.get("flow_id"), node_id=context.get("node_id"), node_type=context.get("node_type"), message=caption or "📎 Mídia enviada", context=context)
    media_payload: dict[str, Any] = {"link": link}
    if caption and normalized_type != "audio":
        media_payload["caption"] = caption
    if normalized_type == "document" and filename:
        media_payload["filename"] = filename
    payload = {"messaging_product": "whatsapp", "to": re.sub(r"\D", "", to or ""), "type": normalized_type, normalized_type: media_payload}
    payload_shape = {
        "messaging_product": payload.get("messaging_product"),
        "to_present": bool(payload.get("to")),
        "type": payload.get("type"),
        normalized_type: sorted(media_payload.keys()),
    }
    logger.info("[META MEDIA REQUEST] type=%s url=%s payload_shape=%s", normalized_type, link, json.dumps(payload_shape, default=str, ensure_ascii=False, sort_keys=True))
    logger.info("[META MEDIA REQUEST] flow_id=%s session_id=%s node_id=%s node_type=%s media_type=%s media_url=%s content_type=%s content_length=%s", context.get("flow_id"), context.get("session_id"), context.get("node_id"), context.get("node_type"), normalized_type, link, context.get("media_content_type"), context.get("media_content_length"))
    logger.info("[META MEDIA PAYLOAD] flow_id=%s session_id=%s node_id=%s node_type=%s media_type=%s payload_json=%s", context.get("flow_id"), context.get("session_id"), context.get("node_id"), context.get("node_type"), normalized_type, json.dumps(payload, default=str, ensure_ascii=False, sort_keys=True))
    response = asyncio.run(MetaCloudClient(token).post(f"/{phone_number_id}/messages", payload=payload, context=context))
    logger.info("[META MEDIA RESPONSE] http_status=%s response_json=%s", 200, json.dumps(response, default=str, ensure_ascii=False, sort_keys=True))
    return response


def send_buttons_message_via_meta(*, token: str, phone_number_id: str, to: str, body_text: str, buttons: list[dict[str, Any]], context: dict[str, Any]) -> dict[str, Any]:
    log_message_origin_trace(
        executor=context.get("flow_executor") or context.get("flow_send_source") or "send_buttons_message_via_meta",
        flow_id=context.get("flow_id"),
        node_id=context.get("node_id"),
        node_type=context.get("node_type"),
        message=body_text,
        context=context,
    )
    safe_buttons: list[dict[str, Any]] = []
    for index, btn in enumerate(buttons[:3]):
        if not isinstance(btn, dict):
            continue
        button_id = str(btn.get("id") or btn.get("handleId") or btn.get("handle_id") or btn.get("label") or f"button_{index + 1}").strip()
        title = str(btn.get("title") or btn.get("label") or "").strip()
        if not button_id or not title:
            continue
        safe_buttons.append({"type": "reply", "reply": {"id": button_id[:256], "title": title[:20]}})
    if not safe_buttons:
        return send_text_message_via_meta(token=token, phone_number_id=phone_number_id, to=to, text=body_text, context=context)

    payload = {
        "messaging_product": "whatsapp",
        "to": re.sub(r"\D", "", to or ""),
        "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": body_text},
            "action": {"buttons": safe_buttons},
        },
    }
    logger.info(
        "[META INTERACTIVE PAYLOAD] flow_id=%s session_id=%s node_id=%s node_type=%s message_type=%s options_count=%s payload_json=%s",
        context.get("flow_id"),
        context.get("session_id"),
        context.get("node_id"),
        context.get("node_type"),
        payload.get("type"),
        len(safe_buttons),
        json.dumps(payload, default=str, ensure_ascii=False, sort_keys=True),
    )
    return asyncio.run(MetaCloudClient(token).post(f"/{phone_number_id}/messages", payload=payload, context=context))



def send_cta_url_message_via_meta(*, token: str, phone_number_id: str, to: str, body_text: str, button_text: str, url: str, context: dict[str, Any]) -> dict[str, Any]:
    display_text = str(button_text or "").strip()[:20]
    cta_url = str(url or "").strip()
    if not body_text.strip() or not display_text or not cta_url.startswith("https://"):
        raise ValueError("CTA URL interactive messages require body_text, button_text and https:// url")
    payload = {
        "messaging_product": "whatsapp",
        "to": re.sub(r"\D", "", to or ""),
        "type": "interactive",
        "interactive": {
            "type": "cta_url",
            "body": {"text": body_text},
            "action": {
                "name": "cta_url",
                "parameters": {"display_text": display_text, "url": cta_url},
            },
        },
    }
    logger.info(
        "[META INTERACTIVE PAYLOAD] flow_id=%s session_id=%s node_id=%s node_type=%s message_type=%s interactive_type=%s payload_json=%s",
        context.get("flow_id"), context.get("session_id"), context.get("node_id"), context.get("node_type"), "interactive", "cta_url",
        json.dumps(payload, default=str, ensure_ascii=False, sort_keys=True),
    )
    return asyncio.run(MetaCloudClient(token).post(f"/{phone_number_id}/messages", payload=payload, context=context))


def send_interactive_list_via_meta(*, token: str, phone_number_id: str, to: str, body_text: str, sections: list[dict[str, Any]], context: dict[str, Any], button_text: str = "Ver opções") -> dict[str, Any]:
    log_message_origin_trace(
        executor=context.get("flow_executor") or context.get("flow_send_source") or "send_interactive_list_via_meta",
        flow_id=context.get("flow_id"),
        node_id=context.get("node_id"),
        node_type=context.get("node_type"),
        message=body_text,
        context=context,
    )
    safe_sections: list[dict[str, Any]] = []
    for section_index, section in enumerate(sections or []):
        if not isinstance(section, dict):
            continue
        rows: list[dict[str, Any]] = []
        raw_rows = section.get("rows") if isinstance(section.get("rows"), list) else []
        for row_index, row in enumerate(raw_rows):
            if not isinstance(row, dict):
                continue
            title = str(row.get("title") or row.get("label") or "").strip()[:24]
            if not title:
                continue
            rows.append({
                "id": str(row.get("id") or row.get("handleId") or f"row_{section_index + 1}_{row_index + 1}"),
                "title": title,
                **({"description": str(row.get("description") or "")[:72]} if str(row.get("description") or "").strip() else {}),
            })
        if rows:
            safe_sections.append({"title": str(section.get("title") or f"Seção {section_index + 1}")[:24], "rows": rows})

    if not safe_sections:
        return send_text_message_via_meta(token=token, phone_number_id=phone_number_id, to=to, text=body_text, context=context)

    payload = {
        "messaging_product": "whatsapp",
        "to": re.sub(r"\D", "", to or ""),
        "type": "interactive",
        "interactive": {
            "type": "list",
            "body": {"text": body_text},
            "action": {"button": (button_text or "Ver opções")[:20], "sections": safe_sections},
        },
    }
    logger.info(
        "[META INTERACTIVE PAYLOAD] flow_id=%s session_id=%s node_id=%s node_type=%s message_type=%s interactive_type=%s options_count=%s payload_json=%s",
        context.get("flow_id"),
        context.get("session_id"),
        context.get("node_id"),
        context.get("node_type"),
        payload.get("type"),
        "list",
        sum(len(section.get("rows") or []) for section in safe_sections),
        json.dumps(payload, default=str, ensure_ascii=False, sort_keys=True),
    )
    return asyncio.run(MetaCloudClient(token).post(f"/{phone_number_id}/messages", payload=payload, context=context))


def send_typing_indicator_via_meta(*, token: str, phone_number_id: str, message_id: str, context: dict[str, Any]) -> dict[str, Any]:
    payload = {
        "messaging_product": "whatsapp",
        "status": "read",
        "message_id": str(message_id or "").strip(),
        "typing_indicator": {"type": "text"},
    }
    return asyncio.run(MetaCloudClient(token).post(f"/{phone_number_id}/messages", payload=payload, context=context))


def send_whatsapp_typing_indicator_safe(
    db: Session,
    *,
    tenant_id: Any,
    conversation_id: Any | None = None,
    recipient_id: str | None = None,
    message_id: str | None = None,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Best-effort WhatsApp typing indicator for an inbound message.

    WhatsApp requires the inbound wamid/message id because the typing indicator is
    sent as a read receipt for the message being answered. Any missing data or
    Meta failure is logged and converted into a skipped/failed result so flow
    execution can continue normally.
    """

    safe_context = dict(context or {})
    safe_context.setdefault("tenant_id", str(tenant_id or ""))
    if conversation_id:
        safe_context.setdefault("conversation_id", str(conversation_id))
    if recipient_id:
        safe_context.setdefault("recipient_id", recipient_id)

    inbound_message_id = str(message_id or "").strip()
    if not inbound_message_id:
        logger.warning(
            "[WHATSAPP TYPING SKIPPED] tenant_id=%s conversation_id=%s recipient_id=%s reason=missing_message_id",
            tenant_id,
            conversation_id or "n/a",
            recipient_id or "n/a",
        )
        return {"status": "skipped", "reason": "missing_message_id"}

    try:
        credentials = resolve_active_meta_provider_credentials(
            db, tenant_id=str(tenant_id), conversation_id=str(conversation_id) if conversation_id else None
        )
        if not credentials:
            logger.warning(
                "[WHATSAPP TYPING SKIPPED] tenant_id=%s conversation_id=%s recipient_id=%s reason=missing_provider_credentials",
                tenant_id,
                conversation_id or "n/a",
                recipient_id or "n/a",
            )
            return {"status": "skipped", "reason": "missing_provider_credentials"}

        safe_context.update(
            {
                "provider_id": credentials.get("provider_id"),
                "phone_number_id": credentials.get("phone_number_id"),
                "token_length": credentials.get("token_length"),
                "flow_send_source": safe_context.get("flow_send_source") or "flow_v2:delay_typing",
            }
        )
        response = send_typing_indicator_via_meta(
            token=credentials["token"],
            phone_number_id=credentials["phone_number_id"],
            message_id=inbound_message_id,
            context=safe_context,
        )
        logger.info(
            "[WHATSAPP TYPING SENT] tenant_id=%s provider_id=%s conversation_id=%s recipient_id=%s message_id=%s",
            tenant_id,
            credentials.get("provider_id"),
            conversation_id or "n/a",
            recipient_id or "n/a",
            inbound_message_id,
        )
        return {"status": "sent", "raw": response}
    except Exception as exc:
        logger.warning(
            "[WHATSAPP TYPING FAILED] tenant_id=%s conversation_id=%s recipient_id=%s message_id=%s error=%s",
            tenant_id,
            conversation_id or "n/a",
            recipient_id or "n/a",
            inbound_message_id,
            str(exc),
            exc_info=True,
        )
        return {"status": "failed", "reason": str(exc)}

def extract_template_variables(body_text: str) -> list[str]:
    return sorted({m.group(1) for m in VAR_PATTERN.finditer(body_text or "")}, key=lambda x: int(x))


def map_named_variables_to_meta_format(variables: dict[str, Any]) -> dict[str, str]:
    merged = dict(variables or {})
    first = str(merged.get("first_name") or "").strip()
    last = str(merged.get("last_name") or "").strip()
    if first and last and not merged.get("full_name"):
        merged["full_name"] = f"{first} {last}".strip()
    return {str(k): str(v) for k, v in merged.items() if v is not None}


def send_template_message(db: Session, *, tenant_id: str, provider_id: str, template_id: str, to: str, variables: dict[str, Any], language_code: str = "pt_BR", single_attempt: bool = False) -> dict[str, Any]:
    provider = db.execute(select(TenantWhatsAppProvider).where(TenantWhatsAppProvider.id == provider_id, TenantWhatsAppProvider.tenant_id == tenant_id)).scalars().first()
    template = db.execute(select(WhatsAppMessageTemplate).where(WhatsAppMessageTemplate.id == template_id, WhatsAppMessageTemplate.tenant_id == tenant_id)).scalars().first()
    if not provider or not template:
        raise ValueError("Provider/template inválido para tenant.")

    token = decrypt_secret(provider.access_token_encrypted or "")
    if (getattr(provider, "connection_type", None) or "cloud_api") == "cloud_api_coexistence":
        logger.info("META_SEND_COEX_CONTEXT tenant_id=%s provider_id=%s phone_number_id=%s connection_type=%s coexistence_enabled=%s source=%s", tenant_id, provider.id, provider.phone_number_id, getattr(provider, "connection_type", None) or "cloud_api", bool(getattr(provider, "coexistence_enabled", False)), "resolve_active_meta_provider_credentials")
    if not token:
        raise ValueError("Token do provider ausente/inválido")

    varmap = map_named_variables_to_meta_format(variables)
    indexed = extract_template_variables(template.body_text)
    body_params = [{"type": "text", "text": varmap.get(v) or varmap.get(f"var_{v}") or ""} for v in indexed]
    components: list[dict[str, Any]] = [{"type": "body", "parameters": body_params}] if body_params else []

    payload = {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "template",
        "template": {"name": template.name, "language": {"code": language_code or template.language or "pt_BR"}, "components": components},
    }
    context = {"tenant_id": tenant_id, "provider_id": provider_id, "template_id": template_id, "token_length": len(token or ""), "executor": "send_template_message", "single_attempt": single_attempt}
    log_message_origin_trace(
        executor="send_template_message",
        flow_id=None,
        node_id=template_id,
        node_type="whatsapp_template",
        message=template.body_text,
        context=context,
    )
    client = MetaCloudClient(token)

    for attempt in range(1, 4):
        try:
            response = asyncio.run(client.post(f"/{provider.phone_number_id}/messages", payload=payload, context=context))
            message_id = (((response.get("messages") or [{}])[0]).get("id")) if isinstance(response, dict) else None
            logger.info("[WHATSAPP TEMPLATE SEND] tenant_id=%s provider_id=%s template_id=%s to=%s provider_message_id=%s", tenant_id, provider_id, template_id, to, message_id)
            return {"provider_message_id": message_id, "raw": response, "sent_at": datetime.utcnow()}
        except MetaApiError as exc:
            if single_attempt or attempt == 3:
                logger.error("[WHATSAPP TEMPLATE SEND ERROR] tenant_id=%s provider_id=%s template_id=%s to=%s status_code=%s error=%s", tenant_id, provider_id, template_id, to, exc.status_code, str(exc))
                raise
            asyncio.run(asyncio.sleep(2 ** attempt * 0.4))

    raise RuntimeError("Falha inesperada no envio de template")
