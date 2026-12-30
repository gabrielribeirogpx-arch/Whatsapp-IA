from uuid import uuid4

import pytest

from app.services.sector_survey import parse


@pytest.mark.parametrize("kind,value,score", [
    ("CSAT", "1", 1), ("csat", "5", 5), ("CSAT", "0", None), ("CSAT", "6", None),
    ("NPS", "0", 0), ("nps", "10", 10), ("NPS", "11", None), ("NPS", "-1", None),
    ("NPS", "8.5", None), ("NPS", "9 10", None),
])
def test_strict_protocol_response(kind, value, score):
    protocol = uuid4()
    body = f"{kind} {protocol} {value}"
    assert parse({"messages": [{"type": "text", "text": {"body": body}}]}) == (kind.upper(), protocol, score)


@pytest.mark.parametrize("message", ["9", "CSAT 4", "NPS qualquer 10", "Quero uma nota"])
def test_normal_text_stays_in_conversation(message):
    assert parse({"messages": [{"type": "text", "text": {"body": message}}]}) is None
