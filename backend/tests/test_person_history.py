import json
from uuid import uuid4

from app.services.person_history import previews


def test_line_preview_requires_visible_destination_and_matching_scope(monkeypatch):
    tenant = uuid4()
    monkeypatch.setenv("WAZZA_LINE_PREVIEW_FIXTURES", json.dumps({
        str(tenant): {"A": {"A": "ok", "B": "low", "C": "ok", "D": "unverified"}}}))
    assert previews(tenant, "A", {"A", "B", "D"}) == [dict(option="2", line="B", warning=True)]
    assert not previews(uuid4(), "A", {"B"})
    assert not previews(tenant, "B", {"A"})
    monkeypatch.setenv("WAZZA_LINE_PREVIEW_FIXTURES", "invalid")
    assert not previews(tenant, "A", {"B"})
