from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.services import sia_fixture as sia


@pytest.fixture
def profile():
    return sia.Profile(tenant=uuid4(), contract=uuid4(), operators={uuid4()},
                       zone="America/Sao_Paulo", holidays={"2026-12-25"},
                       columns=dict(bill="ref", holder="subject", due="deadline", cents="amount")).check()


@pytest.mark.parametrize("day,hour,ok", [(24,10,False), (24,11,True), (24,22,True),
                                         (24,23,False), (25,11,False), (26,11,False), (27,11,False)])
def test_sia_fixture_window(profile, day, hour, ok):
    instant = datetime(2026, 12, day, hour, tzinfo=timezone.utc)
    assert sia.allowed(profile, instant, date(2026, 12, 23), None) is ok
    assert not sia.allowed(profile, instant, instant.date(), None)


def test_sia_fixture_interval(profile):
    instant = datetime(2026, 12, 24, 11, tzinfo=timezone.utc)
    due = date(2026, 12, 1)
    last = instant - timedelta(days=7)
    assert sia.allowed(profile, instant, due, last)
    assert not sia.allowed(profile, instant, due, last + timedelta(seconds=1))
    profile.zone = "America/Rio_Branco"
    assert not sia.allowed(profile, instant, due, None)


def test_sia_fixture_contract(profile, monkeypatch):
    monkeypatch.delenv("WAZZA_SIA_MODE", raising=False)
    assert sia.profiles() == []
    profile.delimiter = ","
    header = b"amount,ref,deadline,subject\n"
    bill = uuid4()
    row = f"400,{bill},2026-06-30,{uuid4()}\n".encode()
    assert sia.parse(header + row, profile)[bill]["cents"] == 400
    for payload in (header, header + row * 2, header + row.replace(b"400,", b"0,"),
                    header + row.replace(b"06-30", b"02-30"), b"X" * (sia.MAX_BYTES+1),
                    header + row + b"\xff", header.replace(b"ref", b"other") + row,
                    header + b"".join(f"1,{uuid4()},2026-06-30,{uuid4()}\n".encode() for i in range(501))):
        with pytest.raises(HTTPException):
            sia.parse(payload, profile)


def test_sia_fixture_unshared_scope_and_sealed_details(profile, monkeypatch):
    from types import SimpleNamespace
    actor = next(iter(profile.operators))
    monkeypatch.setenv("WAZZA_SIA_MODE", "synthetic")
    monkeypatch.setenv("SIA_DEMO_PROFILES", "[" + profile.model_dump_json() + "]")
    monkeypatch.setenv("SIA_DEMO_DATA_KEY", sia.Fernet.generate_key().decode())
    assert sia.profile(profile.tenant, profile.contract, actor).scope == profile.scope
    for args in ((uuid4(), profile.contract, actor), (profile.tenant, uuid4(), actor),
                 (profile.tenant, profile.contract, uuid4())):
        with pytest.raises(HTTPException):
            sia.profile(*args)
    bill = uuid4()
    holder = uuid4()
    values = {"due": "2026-10-10", "cents": 45900}
    sealed = sia.seal(profile, bill, dict(holder=holder, **values))
    row = SimpleNamespace(bill=bill, holder=holder, sealed=sealed)
    assert sia.detail(profile, row) == values
    for field in ("holder", "bill"):
        with pytest.raises(HTTPException):
            sia.detail(profile, SimpleNamespace(**{**vars(row), field: uuid4()}))
    with pytest.raises(HTTPException):
        sia.detail(profile.model_copy(update={"contract": uuid4()}), row)


def test_sia_fixture_proof_is_one_use_and_purpose_bound(profile, monkeypatch):
    import hashlib
    import json
    import secrets

    class Store(dict):
        def getdel(self, key):
            return self.pop(key, None)

    store = Store()
    monkeypatch.setattr(sia, "get_redis_client", lambda: store)
    monkeypatch.setattr(sia, "profiles", lambda: [profile])
    bill, holder = uuid4(), uuid4()
    def issue(age=0):
        token = secrets.token_urlsafe(32)
        key = "sia-demo:holder:" + hashlib.sha256(token.encode()).hexdigest()
        store[key] = json.dumps(dict(**profile.scope, action="view", source="holder", bill=bill, holder=holder,
                                     issued=datetime.now(timezone.utc).timestamp() - age), default=str)
        return "Bearer " + token
    header = issue()
    assert sia.proof(header, "view")[:3] == (profile, bill, holder)
    for token, action in ((header, "view"), (issue(), "grant"), (issue(), "settled"),
                          (issue(100), "view"), (issue(-30), "view")):
        with pytest.raises(HTTPException) as failure:
            sia.proof(token, action)
        assert failure.value.status_code == 401
