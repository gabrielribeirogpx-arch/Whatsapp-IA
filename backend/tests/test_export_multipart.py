from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.routers.tenant_export import Reconciliation
from app.services.export_multipart import inventory, pages, PAGE, proof


def test_parts_have_stable_offsets_no_truncation():
    raw = bytes(range(256)) * 12345 + b"end"
    parts = list(pages(raw))
    assert len(parts) == 4
    assert max(map(len, parts)) == PAGE and b"".join(parts) == raw


def test_exact_object_required():
    obj = SimpleNamespace(object_id=uuid4(), sha256="a"*64, size=4)
    expected = inventory([obj])
    obj.object_id = uuid4()
    assert expected != inventory([obj])


def test_receipt_binds_bytes_and_challenge():
    key = uuid4()
    assert proof(key,b"123") != proof(key,b"12")
    assert proof(key,b"123") != proof(uuid4(),b"123")
    with pytest.raises(ValidationError):
        Reconciliation(manifest="0"*64,parts=[dict(number=1,proof="invalid")])
