from uuid import uuid4
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.services.bulk_campaign import digest, page_check, seal_manifest


def test_bulk_campaign_preserves_chunk_limit_and_digest():
    rows = ["ref;subject;pdf"] + [";".join(str(uuid4()) for _ in range(3)) for _ in range(501)]
    mapping = dict(bill="ref",holder="subject",document="pdf")
    raw = "\n".join(rows[:-1]).encode()
    assert len(page_check(raw,mapping,digest(raw))) == 500
    with pytest.raises(HTTPException):
        page_check(raw, mapping, "0"*64)
    large = "\n".join(rows).encode()
    with pytest.raises(HTTPException):
        page_check(large,mapping,digest(large))


def test_bulk_campaign_complete_scope():
    row = SimpleNamespace(tenant_id=uuid4(), operation=uuid4(), actor=uuid4(), contract=uuid4(),
                          template=uuid4(), mapping={}, pages=2)
    parts = [dict(page=1,digest="one"),dict(page=2,digest="two")]
    with pytest.raises(HTTPException):
        seal_manifest(row, parts[:1])
    first = seal_manifest(row, parts)
    row.actor = uuid4()
    assert first != seal_manifest(row, parts)


def test_bulk_campaign_explicit_confirmation_requires_both_digests_and_is_opt_in(monkeypatch):
    from app.routers.campaign_demo import ConfirmPage
    from app.services import campaign_demo
    from pydantic import ValidationError
    monkeypatch.delenv("WAZZA_F_DEMO", raising=False)
    assert not campaign_demo.enabled()
    valid = dict(first="2027-05-04T14:00:00Z", csv="test", manifest="a"*64, fingerprint="b"*64)
    assert ConfirmPage(**valid).manifest == valid["manifest"]
    for change in [dict(manifest=""),dict(fingerprint=""),dict(line="other"),dict(csv="x"*131073)]:
        with pytest.raises(ValidationError):
            ConfirmPage(**{**valid, **change})
