from types import SimpleNamespace
import secrets
from uuid import uuid4

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.twofactor.totp import TOTP
from fastapi import HTTPException
import pytest

from app.security import workspace_mfa as factors


def test_step_replay_and_invalid_values():
    key = secrets.token_bytes(20)
    code = TOTP(key, 6, hashes.SHA1(), 30).generate(900).decode()
    assert factors.verify_step(key, code, 901, None) == 30
    assert factors.verify_step(key, code, 901, 30) is None
    assert factors.verify_step(key, code, 901, 31) is None
    assert factors.verify_step(key, "123", 901, None) is None


def test_no_default_key_and_account_binding(monkeypatch):
    monkeypatch.delenv("MFA_ENCRYPTION_KEY", raising=False)
    with pytest.raises(HTTPException) as exc:
        factors.cipher()
    assert exc.value.status_code == 503
    monkeypatch.setenv("MFA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    user = SimpleNamespace(id=uuid4(), tenant_id=uuid4())
    key = secrets.token_bytes(20)
    value = factors.cipher().encrypt(f"{user.tenant_id}/{user.id}/".encode() + key).decode()
    assert factors.unseal(user, value) == key
    user.tenant_id = uuid4()
    with pytest.raises(HTTPException):
        factors.unseal(user, value)


def test_verified_session_requires_current_user_and_active_factor():
    user = SimpleNamespace(id=uuid4(), tenant_id=uuid4(), mfa_enrolled=True)
    session = SimpleNamespace(tenant_id=user.tenant_id, user_id=user.id, revoked_at=None, mfa_verified_at=1)
    assert factors.verified(session, user)
    for field, value in (("tenant_id", uuid4()), ("user_id", uuid4()), ("revoked_at", 1), ("mfa_verified_at", None)):
        assert not factors.verified(SimpleNamespace(**{**vars(session), field: value}), user)
    user.mfa_enrolled = False
    assert not factors.verified(session, user)


def test_restricted_session_only_permits_enrollment():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from app.models import TenantUser, UserSession
    from app.services.session_service import hash_session_token

    engine = create_engine("sqlite://")
    TenantUser.__table__.create(engine)
    UserSession.__table__.create(engine)
    tenant = SimpleNamespace(id=uuid4(), mfa_required=True)
    token = secrets.token_urlsafe()
    request = SimpleNamespace(headers={"authorization": "Bearer " + token},
                              url=SimpleNamespace(path="/api/mfa/start"))
    with Session(engine) as db:
        user = TenantUser(id=uuid4(), tenant_id=tenant.id, email="member@example.invalid",
                          full_name="Teste", password_hash="unused", role="member")
        session = UserSession(user_id=user.id, tenant_id=tenant.id, session_token_hash=hash_session_token(token))
        db.add_all((user, session))
        db.flush()
        factors.check_policy(db, request, tenant)
        request.url.path = "/api/inbox/sectors"
        with pytest.raises(HTTPException) as denied:
            factors.check_policy(db, request, tenant)
        assert denied.value.status_code == 403
        user.mfa_enrolled = True
        with pytest.raises(HTTPException):
            factors.check_policy(db, request, tenant)
        session.mfa_verified_at = session.created_at
        factors.check_policy(db, request, tenant)
        session.revoked_at = session.created_at
        with pytest.raises(HTTPException) as revoked:
            factors.check_policy(db, request, tenant)
        assert revoked.value.status_code == 401
    engine.dispose()
