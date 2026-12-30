import pytest
from pydantic import ValidationError
from app.services import contract_meter as meter
from app.routers.contract_usage import Rate


@pytest.mark.parametrize("used,limit,expected", [(3,5,False),(4,5,True),(5,5,True),(79,100,False),(1,1,True)])
def test_threshold(used,limit,expected):
    assert meter.threshold(used,limit) == expected


@pytest.mark.parametrize("bad", [{"units":0},{"units":True},{"price":"-1"},{"price":"0.0000001"},
                                 {"unit":"=formula"},{"contract":"@x"},{"tenant_id":"outside"}])
def test_contract_input(bad):
    values=dict(units=1, price="0.01", unit="Consulta", contract="TEST", period="2030-01-01",
                category="ai.guidance")
    assert Rate(**values)
    with pytest.raises(ValidationError):
        Rate(**{**values,**bad})


def test_opt_in(monkeypatch):
    monkeypatch.delenv("WAZZA_CONTRACT_TENANTS", raising=False)
    assert not meter.enabled("lab")
