"""Exercise the HTTP boundary with a synthetic provider and no external transport."""
import asyncio
import hmac
import json
import os
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from app.api import whatsapp, whatsapp_webhook
from app.database import get_db
from app.integrations.meta import meta_cloud_client as meta
from app.routers import webhook
from app.services import mixed_receipt, outbound_status, text_checkpoint, webhook_capture
from app.utils.encryption import encrypt_secret

ROUTES = ("/webhook", "/webhook/meta", "/api/webhook", "/api/webhook/whatsapp")


@pytest.fixture
def ingress(monkeypatch):
    monkeypatch.setenv("WAZZA_WEBHOOK_CAPTURE_MODE", "hold")
    monkeypatch.setenv("WHATSAPP_SECRET_ENCRYPTION_KEY", os.urandom(32).hex())
    secret = os.urandom(32).hex()
    owner = SimpleNamespace(id="provider", tenant_id="tenant", waba_id="account",
                            phone_number_id="line", app_secret_encrypted=encrypt_secret(secret))
    sessions = MagicMock()
    db = sessions.begin.return_value.__enter__.return_value
    db.scalars.return_value.all.return_value = [owner]
    db.scalars.return_value.one_or_none.return_value = owner
    monkeypatch.setattr(webhook_capture, "SessionLocal", sessions)
    app = FastAPI()
    app.include_router(webhook.router)
    app.include_router(whatsapp.router, prefix="/api")
    app.include_router(whatsapp_webhook.router, prefix="/api")
    app.dependency_overrides[get_db] = lambda: db

    def post(path, changes, account="account", signature=True):
        raw = json.dumps({"object": "whatsapp_business_account",
                          "entry": [{"id": account, "changes": changes}]}).encode()
        headers = {}
        if signature:
            digest = hmac.digest(secret.encode(), raw, "sha256").hex()
            headers["X-Hub-Signature-256"] = "sha256=" + digest
        return client.post(path, content=raw, headers=headers)

    with TestClient(app) as client:
        yield post, sessions, db


NOTICE = {"field": "account_update", "value": {"event": "ACCOUNT_REVIEW"}}


@pytest.mark.parametrize("path", ROUTES)
def test_authorized_notice_without_number_never_dispatches(ingress, path):
    post, sessions, db = ingress
    assert post(path, [NOTICE], signature=False).status_code == 403
    sessions.begin.assert_not_called()
    assert post(path, [NOTICE]).status_code == 200
    db.scalars.assert_called_once()
    assert db.execute.call_count == 1
    assert "synchronous_commit" in str(db.execute.call_args.args[0])


def test_mixed_batch_is_not_acknowledged_if_commit_fails(ingress, monkeypatch):
    post, sessions, db = ingress
    monkeypatch.delenv("WAZZA_STATUS_RECEIPTS", raising=False)
    monkeypatch.delenv("WAZZA_V2_FIRST_PROVIDER", raising=False)
    db.execute.return_value.first.return_value = SimpleNamespace(id=1)
    sessions.begin.return_value.__exit__.side_effect = SQLAlchemyError("commit failed")
    change = {"field": "messages", "value": {
        "metadata": {"phone_number_id": "line"},
        "messages": [{"id": "a", "from": "11"}, {"id": "b", "from": "12"}],
        "statuses": [{"id": "ref", "status": "sent"}],
    }}
    assert post("/webhook", [NOTICE, change]).status_code == 503
    writes = [c.args[1] for c in db.execute.call_args_list
              if "INSERT INTO whatsapp_ingress.receipt" in str(c.args[0])]
    assert [(p["kind"], p["mid"]) for p in writes] == [
        ("message", "a"), ("message", "b"), ("status/sent", "ref")
    ]
    assert all(json.loads(p["data"])["sealed"].startswith("enc:v1:") for p in writes)


def test_signed_callback_for_a_different_account_is_not_admitted(ingress):
    post, _, db = ingress
    change = {"field": "messages", "value": {
        "metadata": {"phone_number_id": "line"}, "messages": [{"id": "a"}]
    }}
    assert post("/webhook", [change], account="another").status_code == 403
    assert not any("INSERT" in str(c) for c in db.execute.call_args_list)


def test_menu_binds_to_published_revision_without_text_replay(monkeypatch):
    owner = SimpleNamespace(id="p", tenant_id="tenant")
    flow = SimpleNamespace(id="flow", runtime="v2", published_version_id="version")
    version = SimpleNamespace(id="version", flow_id="flow", v2_snapshot_hash="published",
                              snapshot={"nodes": [{"type": "message"}, {"type": "choice"}]})
    db = MagicMock()
    db.get.return_value = version
    db.scalars.return_value.all.side_effect = [[flow], [owner.id], [flow], [owner.id, "another"]]
    monkeypatch.setenv("WAZZA_V2_FIRST_PROVIDER", owner.id)
    monkeypatch.setenv("WAZZA_WEBHOOK_RECOVERY_MODE", "compatible")
    monkeypatch.setenv("WAZZA_STATUS_RECEIPTS", "1")
    monkeypatch.setattr(text_checkpoint, "enabled", lambda: True)
    assert mixed_receipt.binding(db, owner) == {
        "flow": "flow", "version": "version", "snapshot": "published"
    }
    with pytest.raises(ValueError, match="mixed_account_ambiguous"):
        mixed_receipt.binding(db, owner)


def test_ambiguous_status_does_not_confirm_two_messages():
    value = {"metadata": {"phone_number_id": "line"}, "statuses": [
        {"id": ref, "status": "sent", "biz_opaque_callback_data": "same"} for ref in ("a", "b")
    ]}
    items = webhook_capture._items({"object": "whatsapp_business_account", "entry": [
        {"id": "account", "changes": [{"field": "messages", "value": value}]}
    ]})
    assert outbound_status.conflicting_pairs(items) == {
        ("line", "account", "same", "a"), ("line", "account", "same", "b")
    }


def test_managed_send_never_repeats_post_after_read_timeout(monkeypatch):
    monkeypatch.setattr(meta, "check_circuit", lambda key: {})
    monkeypatch.setattr(meta, "record_failure", MagicMock())
    monkeypatch.setattr(meta.dispatch_authority, "permit", lambda *_: nullcontext())
    monkeypatch.setattr(meta.outbound_attempt, "prepare", lambda *a, **kw: (None, "attempt"))
    claim = MagicMock()
    monkeypatch.setattr(meta.outbound_attempt, "claim", claim)
    request = AsyncMock(side_effect=httpx.ReadTimeout("response lost"))
    monkeypatch.setattr(httpx.AsyncClient, "request", request)
    client = meta.MetaCloudClient("")
    ctx = {"tenant_id": "tenant", "phone_number_id": "line", "send_operation_id": "intent"}
    with pytest.raises(meta.MetaApiError) as error:
        asyncio.run(client.post("/line/messages", payload={"type": "text"}, context=ctx))
    assert error.value.status_code == 503
    claim.assert_called_once_with("tenant", "intent")
    request.assert_awaited_once()
    assert request.await_args.kwargs["json"]["biz_opaque_callback_data"] == "attempt"
