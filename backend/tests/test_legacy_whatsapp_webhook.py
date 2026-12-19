from __future__ import annotations

import asyncio
import hmac
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("DATABASE_URL", "sqlite:///./test.db")

from types import SimpleNamespace
from unittest.mock import MagicMock

from starlette.requests import Request

from app.api import whatsapp
from app.services import webhook_capture


def _signed_request(monkeypatch):
    monkeypatch.setenv("WAZZA_WEBHOOK_CAPTURE_MODE", "off")
    value = {
        "metadata": {"phone_number_id": "line"},
        "messages": [{"id": "wamid.button", "type": "interactive",
                      "interactive": {"type": "button_reply", "button_reply": {"id": "option"}}}],
    }
    raw = json.dumps({"object": "whatsapp_business_account", "entry": [
        {"id": "account", "changes": [{"field": "messages", "value": value}]}
    ]}).encode()
    secret = os.urandom(32).hex()
    owner = SimpleNamespace(waba_id="account", app_secret_encrypted=secret)
    sessions = MagicMock()
    sessions.begin.return_value.__enter__.return_value.scalars.return_value.one_or_none.return_value = owner
    monkeypatch.setattr(webhook_capture, "SessionLocal", sessions)

    async def receive():
        return {"type": "http.request", "body": raw}

    signature = b"sha256=" + hmac.digest(secret.encode(), raw, "sha256").hex().encode()
    return Request({"type": "http", "headers": [(b"x-hub-signature-256", signature)]}, receive)


def test_legacy_provider_webhook_forwards_interactive_payload_to_canonical_ingress(monkeypatch):
    request = _signed_request(monkeypatch)
    received = []

    async def _enqueue(candidate):
        payload = await candidate.json()
        event = payload["entry"][0]["changes"][0]["value"]["messages"][0]
        assert event["interactive"]["button_reply"]["id"] == "option"
        received.append(candidate)
        return True, "wamid.button"

    monkeypatch.setattr(whatsapp, "enqueue_webhook_payload", _enqueue)

    response = asyncio.run(whatsapp.receive_message(request))

    assert received == [request]
    assert response == {"status": "queued"}


def test_legacy_provider_webhook_acknowledges_payload_rejected_by_ingress(monkeypatch):
    async def _enqueue(_request):
        return False, None

    monkeypatch.setattr(whatsapp, "enqueue_webhook_payload", _enqueue)

    response = asyncio.run(whatsapp.receive_message(_signed_request(monkeypatch)))

    assert response == {"status": "accepted"}
