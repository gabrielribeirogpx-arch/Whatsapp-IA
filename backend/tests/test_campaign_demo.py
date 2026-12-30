from datetime import datetime,timezone,date,timedelta
from types import SimpleNamespace
from uuid import uuid4
import pytest
from fastapi import HTTPException
from app.services import campaign_demo as f


def test_campaign_demo_mapping_and_duplicates():
    columns = dict(holder="pessoa",document="pdf",bill="guia")
    b,h,d = uuid4(),uuid4(),uuid4()
    row = f"{b};{d};{h}\n"
    header = "guia;pdf;pessoa\n"
    assert f.parse((header+row).encode(), columns)==[(b,h,d)]
    for value in (header+row+row,header+row+";;",header.replace("pdf","extra")+row):
        with pytest.raises(HTTPException):
            f.parse(value.encode(), columns)


def test_campaign_demo_calendar():
    p=SimpleNamespace(zone="America/Sao_Paulo",holidays={date(2026,12,14)})
    start=datetime(2026,12,7,11,tzinfo=timezone.utc)
    assert f.dates(p,start,2,7,8,20)==[start,start+timedelta(days=8)]
    for moment in [start-timedelta(seconds=1),start+timedelta(hours=12),start+timedelta(days=5)]:
        with pytest.raises(HTTPException):
            f.dates(p,moment,1,7,8,20)
    with pytest.raises(HTTPException):
        f.dates(p,start,2,6,8,20)


def test_campaign_demo_optout_permanent_scope():
    from app.services import sector_policy
    for body in ("SAIR", " stop "):
        event = dict(type="text", text=dict(body=body))
        assert sector_policy.evidence(event, 0)==dict(event_time=None,purpose="all",granted=False)


def test_campaign_demo_transport_refuses_other_document():
    import hashlib
    packet = {"header":hashlib.sha256(b"first").hexdigest()}
    with pytest.raises(HTTPException) as exc:
        f.simulate(None,uuid4(),packet,b"second")
    assert exc.value.detail == "pdf"


def test_campaign_demo_requires_both_opt_ins(monkeypatch):
    from app.services import inbox_lines
    monkeypatch.setattr(inbox_lines, "ready", lambda: True)
    for a,b in (("synthetic",""),("","synthetic"),("","")):
        monkeypatch.setenv("WAZZA_F_DEMO",a)
        monkeypatch.setenv("WAZZA_SIA_MODE",b)
        assert not f.enabled()
