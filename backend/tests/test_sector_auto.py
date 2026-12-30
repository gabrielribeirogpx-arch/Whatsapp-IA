import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.services import sector_auto as auto

FLAG = "WAZZA_SECTOR_AUTOMATION"


def test_explicit_rule_per_line_and_action(monkeypatch):
    tenant, provider, sector, actor = (uuid4() for _ in range(4))
    scope = dict(account="one", line="primary", provider=provider)
    rule = dict(**scope, sector=sector, tenant=tenant, actor=actor, guide=True, away="false")
    monkeypatch.delenv(FLAG, raising=False)
    assert not auto.delegate(tenant, sector, scope, "guide")
    monkeypatch.setenv(FLAG, json.dumps([rule], default=str))
    assert auto.delegate(tenant, sector, scope, "guide") == actor
    for kind in ("survey", "away", "resume"):
        assert not auto.delegate(tenant, sector, scope, kind)
    for field in scope:
        assert not auto.delegate(tenant, sector, {**scope, field: uuid4()}, "guide")
    assert not auto.delegate(uuid4(), sector, scope, "guide")
    assert not auto.delegate(tenant, uuid4(), scope, "guide")
    for invalid in ("[", "true", json.dumps([rule, rule], default=str)):
        monkeypatch.setenv(FLAG, invalid)
        assert not auto.delegate(tenant, sector, scope, "guide")


@pytest.mark.parametrize("event,prior,receipt,allowed", [
    (900, 899, 1, True), (399, 300, 1, False), (1001, 880, 1, False),
    (899, 899, 1, False), (897, 899, 1, False), (900, 700, 2, False),
    (None, None, 1, False),
])
def test_latest_fresh_turn_only(monkeypatch, event, prior, receipt, allowed):
    monkeypatch.setattr(auto.policy, "utc_seconds", lambda: 1000)
    db = SimpleNamespace(execute=lambda *_: SimpleNamespace(first=lambda: SimpleNamespace(
        receipt=receipt, event_time=event)), scalar=lambda *_: prior)
    assert auto.current(db, {}, 1) is allowed


def test_published_replacement_cannot_substitute_reserved_quote(monkeypatch):
    t = SimpleNamespace(tenant_id=uuid4(), protocol=uuid4(), revision=1, sector_id=uuid4())
    actor = uuid4()
    row = SimpleNamespace(actor=actor, revision=1, sector_id=t.sector_id, receipt=3,
                          decision="quoted", question="Como solicitar?", topic="como solicitar", version=1)
    db = SimpleNamespace(execute=lambda *_: SimpleNamespace(first=lambda: row))
    monkeypatch.setattr(auto, "current", lambda *_: True)
    guide = SimpleNamespace(topic=row.topic, version=1, excerpt="No balcão.", title="Manual")
    monkeypatch.setattr(auto, "choose", lambda *_: ("quoted", guide, 0))
    args = db, t, SimpleNamespace(id=uuid4()), actor, {}
    assert auto.quotation(*args) == "No balcão.\nFonte: Manual · trecho 1 · versão 1"
    guide.version = 2
    with pytest.raises(HTTPException):
        auto.quotation(*args)


def test_publish_for_agent_only_by_default():
    from app.routers.institutional import Review
    from pydantic import ValidationError
    args = dict(question="Existe atendimento?", action="publish", version=2)
    assert not Review(**args).for_contact
    with pytest.raises(ValidationError):
        Review(**args, for_contact="yes")
