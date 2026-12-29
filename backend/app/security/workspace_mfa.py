"""MFA for interactive sessions. All transitions run under the account row lock."""
import base64
import os
import re
import secrets
import time
from datetime import datetime

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.twofactor import InvalidToken as InvalidOTP
from cryptography.hazmat.primitives.twofactor.totp import TOTP
from fastapi import HTTPException
from sqlalchemy import select, text, update

from app.models import TenantUser, UserSession
from app.services.audit_service import write_audit_log
from app.services.session_service import hash_session_token


def cipher():
    try:
        return Fernet(os.environ["MFA_ENCRYPTION_KEY"].encode())
    except (ValueError, KeyError):
        raise HTTPException(503, "Configuração MFA indisponível") from None


def unseal(user, value):
    prefix = f"{user.tenant_id}/{user.id}/".encode()
    try:
        raw = cipher().decrypt(value.encode())
    except InvalidToken:
        raise HTTPException(503, "Configuração MFA indisponível") from None
    if not raw.startswith(prefix) or len(raw) != len(prefix) + 20:
        raise HTTPException(503, "Configuração MFA divergente")
    return raw[len(prefix):]


def verify_step(key, code, now, last):
    if not re.fullmatch("[0-9]{6}", code):
        return None
    totp = TOTP(key, 6, hashes.SHA1(), 30)
    for step in (now // 30, now // 30 - 1):
        if last is not None and step <= last:
            continue
        try:
            totp.verify(code.encode(), step * 30)
            return step
        except InvalidOTP:
            continue
    return None


def audit(db, user, action):
    write_audit_log(db, action=action, tenant_id=user.tenant_id, user_id=user.id,
                    entity_type="tenant_user", entity_id=user.id)


def revoke(db, user):
    db.execute(update(UserSession).where(
        UserSession.tenant_id == user.tenant_id, UserSession.user_id == user.id,
        UserSession.revoked_at.is_(None)).values(revoked_at=datetime.utcnow()))


def lock_factor(db, user):
    params = dict(uid=user.id, tenant=user.tenant_id)
    db.execute(text("""
        INSERT INTO workspace_factors(user_id,tenant_id) VALUES (:uid,:tenant)
        ON CONFLICT DO NOTHING
    """), params)
    row = db.execute(text("""
        SELECT * FROM workspace_factors WHERE user_id=:uid AND tenant_id=:tenant FOR UPDATE
    """), params).first()
    if not row or bool(row.active_secret) != user.mfa_enrolled:
        raise HTTPException(503, "Verifique a configuração MFA")
    if row.bucket > int(time.time()) and row.failures >= 5:
        raise HTTPException(429, "Limite de tentativas. Aguarde até 15 minutos.")
    return row


def reject(db, user):
    now = int(time.time())
    db.execute(text("""
        UPDATE workspace_factors SET failures=CASE WHEN bucket>:now THEN failures+1 ELSE 1 END,
        bucket=CASE WHEN bucket>:now THEN bucket ELSE :deadline END WHERE user_id=:uid
    """), dict(uid=user.id, now=now, deadline=now+900))
    audit(db, user, "MFA_REJECTED")
    db.commit()
    raise HTTPException(403, "Confira a senha e o código de autenticação ou recuperação")


def authenticate(db, user, code, row, *, login=False):
    code = (code or "").strip()
    if not code:
        raise HTTPException(403, "Informe o código de autenticação ou recuperação")
    if re.fullmatch("[a-f0-9]{32}", code):
        removed = db.scalar(text("""
            DELETE FROM workspace_recovery WHERE user_id=:uid AND fingerprint=:value RETURNING user_id
        """), dict(uid=user.id, value=hash_session_token(code)))
        if not removed:
            reject(db, user)
        if login:
            revoke(db, user)
        audit(db, user, "MFA_RECOVERY_USED")
    else:
        step = verify_step(unseal(user, row.active_secret), code, int(time.time()), row.last_step)
        if step is None:
            reject(db, user)
        db.execute(text("UPDATE workspace_factors SET last_step=:step WHERE user_id=:uid"),
                   dict(step=step, uid=user.id))
    db.execute(text("UPDATE workspace_factors SET failures=0 WHERE user_id=:uid"), dict(uid=user.id))


def start(db, user, token_hash):
    key = secrets.token_bytes(20)
    protected = cipher().encrypt(f"{user.tenant_id}/{user.id}/".encode() + key).decode()
    db.execute(text("""
        UPDATE workspace_factors SET pending=:value,pending_until=:deadline,pending_session=:session
        WHERE user_id=:uid
    """), dict(value=protected, deadline=int(time.time())+600, session=token_hash, uid=user.id))
    audit(db, user, "MFA_STARTED")
    return base64.b32encode(key).decode()


def confirm(db, user, row, token_hash, code):
    now = int(time.time())
    if not row.pending or row.pending_session != token_hash or now >= row.pending_until:
        raise HTTPException(409, "Reinicie a inscrição nesta sessão")
    step = verify_step(unseal(user, row.pending), code, now, None)
    if step is None:
        reject(db, user)
    db.execute(text("""
        UPDATE workspace_factors SET active_secret=pending, last_step=:step,
            pending=NULL,pending_session=NULL,pending_until=NULL,failures=0 WHERE user_id=:uid
    """), dict(step=step, uid=user.id))
    user.mfa_enrolled = True
    revoke(db, user)
    codes = [secrets.token_hex(16) for _ in range(8)]
    db.execute(text("DELETE FROM workspace_recovery WHERE user_id=:uid"), {"uid": user.id})
    db.execute(text("INSERT INTO workspace_recovery(user_id,fingerprint) VALUES (:uid,:value)"),
               [dict(uid=user.id, value=hash_session_token(code)) for code in codes])
    audit(db, user, "MFA_ENROLLED")
    return codes


def verified(session, user):
    return bool(session and session.tenant_id == user.tenant_id and session.user_id == user.id
                and session.revoked_at is None and session.mfa_verified_at and user.mfa_enrolled)


def check_policy(db, request, tenant):
    if not getattr(tenant, "mfa_required", False):
        return
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        raise HTTPException(401, "Sessão necessária")
    row = db.execute(select(UserSession, TenantUser).join(TenantUser, UserSession.user_id == TenantUser.id)
                     .where(UserSession.session_token_hash == hash_session_token(header[7:].strip()),
                            UserSession.tenant_id == tenant.id, TenantUser.tenant_id == tenant.id,
                            TenantUser.status == "active", UserSession.revoked_at.is_(None))).first()
    if not row:
        raise HTTPException(401, "Sessão inválida")
    session, user = row
    if not user.mfa_enrolled and request.url.path in ("/api/mfa", "/api/mfa/start", "/api/mfa/confirm"):
        return
    if not verified(session, user):
        raise HTTPException(403, "Ative o segundo fator para continuar")
