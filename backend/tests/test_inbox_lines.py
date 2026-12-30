import pytest

from app.services import inbox_lines


@pytest.mark.parametrize("kind", ["button_reply", "list_reply"])
def test_route_uses_stable_id_only(kind):
    item = {"id":"SETOR 2.1", "title":"SETOR 2.6"}
    event = {"type":"interactive","interactive":{"type":kind,kind:item}}
    assert inbox_lines.choice(event) == "SETOR 2.1"
    del item["id"]
    assert inbox_lines.choice(event) is None


def test_explicit_scope_without_wildcards(monkeypatch):
    monkeypatch.setenv("WAZZA_INBOX_LINE_TENANTS", "first, second")
    assert inbox_lines.selected("second")
    assert not inbox_lines.selected("other")
    assert not inbox_lines.selected("sec")
    monkeypatch.delenv("WAZZA_INBOX_LINE_TENANTS")
    assert not inbox_lines.selected("first")


def test_bound_workers_require_consistent_guards(monkeypatch):
    for name in ("WAZZA_SECTOR_INBOX", "WAZZA_DISPATCH_AUTHORITY", "WAZZA_SEND_RECEIPTS", "WAZZA_STATUS_RECEIPTS"):
        monkeypatch.setenv(name, "1")
    monkeypatch.setenv("WAZZA_WEBHOOK_CAPTURE_MODE", "hold")
    assert inbox_lines.ready()
    monkeypatch.delenv("WAZZA_DISPATCH_AUTHORITY")
    assert not inbox_lines.ready()
