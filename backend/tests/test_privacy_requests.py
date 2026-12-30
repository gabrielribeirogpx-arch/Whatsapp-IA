import io
import json
from types import SimpleNamespace
from uuid import uuid4
from zipfile import ZipFile

from app.routers.privacy_requests import package


def test_privacy_metadata_has_no_untrusted_message_body_or_link():
    row = SimpleNamespace(id=uuid4(), created_at="instant", sender_type="customer", from_me=False,
                          interactive=False, text="DO_NOT_INCLUDE", url="DO_NOT_INCLUDE")
    current = SimpleNamespace(conversation=uuid4(), provider=uuid4(), line="line-a", account="test-account")
    data = package(dict(tenant=uuid4(), protocol=uuid4()), current, [row], "cutoff")
    with ZipFile(io.BytesIO(data)) as z:
        assert sorted(z.namelist()) == ["history.json", "manifest.json"]
        assert all(b"DO_NOT_INCLUDE" not in z.read(n) for n in z.namelist())
        assert json.loads(z.read("manifest.json"))["attachments"]["state"] == "not_indexed"
        assert json.loads(z.read("history.json"))[0]["id"] == str(row.id)
