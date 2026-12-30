from __future__ import annotations

import asyncio
import logging
import os
from contextlib import nullcontext
from typing import Any

import httpx

from app.services import dispatch_authority, outbound_attempt

from app.services.circuit_breaker_service import CircuitBreakerOpen, check_circuit, record_failure, record_success

logger = logging.getLogger(__name__)

META_GRAPH_API_VERSION = os.getenv("META_GRAPH_API_VERSION", "v23.0").strip() or "v23.0"
META_GRAPH_BASE_URL = "https://graph.facebook.com"


class MetaApiError(RuntimeError):
    def __init__(self, message: str, status_code: int = 500, payload: dict[str, Any] | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload or {}


class MetaCloudClient:
    def __init__(self, access_token: str, timeout_seconds: float = 15.0):
        self.access_token = (access_token or "").strip()
        self.base_url = f"{META_GRAPH_BASE_URL}/{META_GRAPH_API_VERSION}"
        self.timeout = httpx.Timeout(timeout_seconds)

    async def get(self, endpoint: str, *, params: dict[str, Any] | None = None, context: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self._request("GET", endpoint, params=params, context=context)

    async def post(self, endpoint: str, *, payload: dict[str, Any], context: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self._request("POST", endpoint, json=payload, context=context)

    async def _request(self, method: str, endpoint: str, **kwargs: Any) -> dict[str, Any]:
        context = kwargs.pop("context", {}) or {}
        endpoint_path = endpoint if endpoint.startswith("/") else f"/{endpoint}"
        url = f"{self.base_url}{endpoint_path}"
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        phone_number_id = context.get("phone_number_id") or endpoint_path.strip("/").split("/", 1)[0] or "unknown"
        circuit_key = f"whatsapp:{context.get('tenant_id') or 'global'}:{phone_number_id}"
        operation = context.get("send_operation_id")
        if operation:
            if method != "POST" or endpoint_path != f"/{phone_number_id}/messages":
                raise ValueError("Protected send requires a messages endpoint")
            correlate = os.getenv("WAZZA_STATUS_RECEIPTS") == "1"
            accepted_id, tag = outbound_attempt.prepare(
                context["tenant_id"], operation, phone_number_id, kwargs["json"],
                provider_id=context.get("provider_id"), waba_id=context.get("waba_id"), enable_tag=correlate,
                history=context.get("history_origin") if correlate else None,
            )
            if accepted_id:
                return {"messages": [{"id": accepted_id}]}
            if tag:
                kwargs["json"] = {**kwargs["json"], "biz_opaque_callback_data": str(tag)}

        try:
            cb_meta = check_circuit(circuit_key)
        except CircuitBreakerOpen as exc:
            logger.warning("[META API CIRCUIT OPEN] tenant_id=%s phone_number_id=%s", context.get("tenant_id"), phone_number_id)
            raise MetaApiError("Integração WhatsApp temporariamente indisponível.", status_code=503) from exc

        for attempt in range(1, 4):
            try:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    gate = dispatch_authority.permit(context, kwargs["json"]) if operation else nullcontext()
                    with gate:
                        if operation:
                            outbound_attempt.claim(context["tenant_id"], operation)
                        request = client.request(method, url, headers=headers, **kwargs)
                        if operation:
                            response = await asyncio.wait_for(request, timeout=15)
                        else:
                            response = await request
                if response.status_code >= 400:
                    if response.status_code == 429 or response.status_code >= 500:
                        record_failure(circuit_key, reason=f"meta_status:{response.status_code}")
                    self._raise_api_error(response, endpoint_path, context)
                data = response.json()
                if operation:
                    if not 200 <= response.status_code < 300:
                        raise outbound_attempt.ReconciliationRequired("provider_status_unconfirmed")
                    outbound_attempt.confirm(context["tenant_id"], operation, data)
                record_success(circuit_key)
                return data
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if operation or context.get("single_attempt") or attempt == 3:
                    logger.error(
                        "[META API ERROR] transport tenant_id=%s provider_id=%s template_id=%s graph_endpoint=%s phone_number_id=%s status_code=%s token_hash=%s token_length=%s detail=%s",
                        context.get("tenant_id"),
                        context.get("provider_id"),
                        context.get("template_id"),
                        endpoint_path,
                        context.get("phone_number_id"),
                        0,
                        context.get("token_hash"),
                        context.get("token_length", len(self.access_token or "")),
                        str(exc),
                    )
                    record_failure(circuit_key, reason=f"meta_transport:{type(exc).__name__}")
                    raise MetaApiError("Falha de conexão com a Meta. Tente novamente.", status_code=503) from exc
                await asyncio.sleep(attempt * 0.4)

    def _raise_api_error(self, response: httpx.Response, endpoint: str, context: dict[str, Any]) -> None:
        payload = {}
        response_headers = {
            "x-fb-trace-id": response.headers.get("x-fb-trace-id"),
            "x-fb-request-id": response.headers.get("x-fb-request-id"),
            "x-business-use-case-usage": response.headers.get("x-business-use-case-usage"),
            "www-authenticate": response.headers.get("www-authenticate"),
        }
        try:
            payload = response.json()
        except Exception:
            payload = {"raw": response.text}
        if isinstance(payload, dict):
            payload.setdefault("raw", response.text)
            payload["headers"] = response_headers

        err = payload.get("error", {}) if isinstance(payload, dict) else {}
        message = err.get("message") or "Erro ao comunicar com Meta Graph API"
        friendly = _friendly_error(message, response.status_code)
        logger.error(
            "[META API ERROR] provider=meta_cloud event=META_CLOUD_API_ERROR tenant_id=%s provider_id=%s template_id=%s graph_endpoint=%s phone_number_id=%s status_code=%s token_hash=%s token_length=%s graph_check=%s meta_message=%s",
            context.get("tenant_id"),
            context.get("provider_id"),
            context.get("template_id"),
            endpoint,
            context.get("phone_number_id"),
            response.status_code,
            context.get("token_hash"),
            context.get("token_length", len(self.access_token or "")),
            context.get("graph_check"),
            message,
        )
        raise MetaApiError(friendly, status_code=response.status_code, payload=payload)


def _friendly_error(message: str, status_code: int) -> str:
    normalized = (message or "").lower()
    if "expired" in normalized or "session has expired" in normalized:
        return "Token da Meta expirado. Gere um novo token temporário."
    if "permission" in normalized or status_code == 403:
        return "Permissão negada pela Meta. Revise escopos do app e permissões."
    if "phone_number_id" in normalized:
        return "phone_number_id inválido na configuração."
    if "waba" in normalized:
        return "waba_id inválido na configuração."
    if status_code == 429:
        return "Limite de requisições da Meta atingido. Tente novamente em instantes."
    return "Falha na validação com a Meta Cloud API."
