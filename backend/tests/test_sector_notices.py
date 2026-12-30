from copy import deepcopy

import pytest

from app.services import sector_notices as notices


@pytest.mark.parametrize("field,value", [
    ("id","2"), ("language","es"), ("category","MARKETING"), ("name","other"),
    ("status","REJECTED"), ("status",None), ("components",[]),
])
def test_notice_needs_current_positive_catalog(field, value):
    expected = {"id":"1","body":"Retomar?"}
    item = dict(id="1", language="pt_BR", status="APPROVED", name="retomada_atendimento",
                category="UTILITY", components=[{"type":"BODY","text":"Retomar?"}])
    assert notices.approved({"data":[item]}, expected)
    wrong = deepcopy(item)
    wrong[field] = value
    assert not notices.approved({"data":[wrong]}, expected)
    assert not notices.approved({"data":[item,item]}, expected)
    assert not notices.approved({"data":[item],"paging":{"next":"more"}}, expected)


def test_sector_delivery_is_opt_in(monkeypatch):
    for flag in ("WAZZA_DISPATCH_AUTHORITY", "WAZZA_SECTOR_INBOX", "WAZZA_SEND_RECEIPTS", "WAZZA_STATUS_RECEIPTS"):
        monkeypatch.setenv(flag, "1")
    monkeypatch.setenv("WAZZA_WEBHOOK_CAPTURE_MODE", "hold")
    monkeypatch.delenv("WAZZA_SECTOR_NOTICES", raising=False)
    assert not notices.enabled()
    monkeypatch.setenv("WAZZA_SECTOR_NOTICES", "1")
    assert notices.enabled()
    monkeypatch.setenv("WAZZA_STATUS_RECEIPTS", "0")
    assert not notices.enabled()


def test_uncertainty_survives_reservation_expiry():
    from types import SimpleNamespace
    row = SimpleNamespace(state="unknown", fresh=False, superseded_at=True)
    assert notices.terminal(row) == "reconciling"
    row.state = "accepted"
    row.delivery_state = None
    assert notices.terminal(row) == "accepted"
    row.delivery_state = "delivered"
    assert notices.terminal(row) == "delivered"


@pytest.mark.parametrize("field", ["account", "tenant", "line", "phone", "provider", "permission", "sector", "conv", "digest"])
def test_changed_binding_prevents_dispatch(monkeypatch, field):
    from types import SimpleNamespace
    from fastapi import HTTPException
    row = SimpleNamespace(automatic=False, state=None, fresh=True, superseded_at=None, tenant_id="a", protocol="b",
                          actor_id="c", kind="away", revision=1, provider_id="p", line="l", account="w",
                          destination="d", permission=17, conversation_id="x", sector_id="s", content_hash="h")
    scope = dict(tenant="a", provider="p", line="l", account="w", phone="d")
    cfg = dict(scope=scope, permission=17, conv="x", sector="s", digest="h")
    monkeypatch.setattr(notices, "plan", lambda *args: cfg)
    assert notices.validate(None, row) == cfg
    (scope if field in scope else cfg)[field] = "other"
    with pytest.raises(HTTPException):
        notices.validate(None, row)
