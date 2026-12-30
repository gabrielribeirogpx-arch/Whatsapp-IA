"""Example quantities only, not commercial terms or Meta pricing."""
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from app.routers.annual_contract import Plan
from app.services.annual_meter import classify, select_tier, ZONE
from app.services.contract_meter import NoCapacity, threshold


@pytest.mark.parametrize("item,base,alert,reserve", [
    ("utility", 73600, 58880, 14720),
    ("marketing", 84000, 67200, 16800),
    ("service", 216000, 172800, 43200),
])
def test_tr_contract_example(item, base, alert, reserve):
    Plan(contract="EXAMPLE", start="2027-01-01", items=[dict(
        item=item, actions=[], base=base, price="0", reserve=reserve)])
    assert not threshold(alert-1, base)
    assert threshold(alert, base)
    assert select_tier(base, reserve, alert, alert) == "base"
    assert select_tier(base, reserve, base, base) == "reserve"
    assert select_tier(base, reserve, base+reserve, base+reserve) == "addendum"
    for cutoff in (base, base+reserve):
        with pytest.raises(NoCapacity):
            select_tier(base, reserve, cutoff, cutoff-1)


def test_tr_contract_actions_are_unambiguous():
    spec = dict(item="service", actions=["menu"], base=5, price="0", reserve=1)
    for items in ([spec, dict(spec, item="marketing")], [dict(spec, actions=["resume"])],
                  [dict(spec, allowance={"A": True})]):
        with pytest.raises(ValidationError):
            Plan(contract="EXAMPLE", start="2027-01-01", items=items)


@pytest.mark.parametrize("billable,available,expected", [(True,False,"paid"), (False,False,"free"), (True,True,"waived")])
def test_tr_contract_turn_of_month(billable, available, expected):
    when = datetime(2027, 2, 1, 3, tzinfo=timezone.utc)
    original = when - timedelta(minutes=10)
    value = dict(timestamp=str(int(when.timestamp())), pricing=dict(category="service", billable=billable))
    delivery, _, outcome = classify(value, "service", original, when, available)
    assert original.astimezone(ZONE).month == 1
    assert delivery.astimezone(ZONE).month == 2
    assert outcome == expected
    assert not classify(value, "utility", original, when, available)
    assert not classify(value, "service", original, original, available)
    assert not classify(dict(value, pricing={}), "service", original, when, available)
