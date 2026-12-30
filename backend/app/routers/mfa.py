"""Opt-in MFA for the workspace. Never return an existing key or recovery code."""
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Tenant, TenantUser, UserSession
from app.routers.account import get_current_user
from app.routers.auth import _create_token, _verify_password
from app.security import workspace_mfa as factors
from app.security.turnstile import enforce_rate_limit
from app.services.session_service import create_user_session, hash_session_token


def private(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/mfa", dependencies=[Depends(private)])


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: SecretStr = Field(min_length=8, max_length=128)
    factor: SecretStr = Field(default=SecretStr(""), max_length=40)


class Policy(Credentials):
    required: bool


def authorize(db, actor, request, data):
    enforce_rate_limit(key=f"mfa:{actor.id}", limit=12, window_seconds=900)
    tenant = db.scalar(select(Tenant).where(Tenant.id == actor.tenant_id)
                       .execution_options(populate_existing=True).with_for_update())
    user = db.scalar(select(TenantUser).where(TenantUser.id == actor.id, TenantUser.tenant_id == tenant.id,
                                              TenantUser.status == "active")
                     .execution_options(populate_existing=True).with_for_update())
    token_hash = hash_session_token(request.headers["authorization"][7:].strip())
    session = db.scalar(select(UserSession).where(UserSession.session_token_hash == token_hash,
                                                  UserSession.revoked_at.is_(None)).with_for_update())
    if (not user or not session or session.user_id != user.id or session.tenant_id != tenant.id
            or (user.mfa_enrolled and not factors.verified(session, user))):
        raise HTTPException(401, "Faça login novamente")
    row = factors.lock_factor(db, user)
    if not _verify_password(data.password.get_secret_value(), user.password_hash):
        factors.reject(db, user)
    return user, row, token_hash, tenant


@router.get("")
def status(actor=Depends(get_current_user), db: Session = Depends(get_db)):
    return {"enrolled": actor.mfa_enrolled, "required": db.get(Tenant, actor.tenant_id).mfa_required,
            "manage": actor.role == "owner"}


@router.post("/start")
def enroll(data: Credentials, request: Request, actor=Depends(get_current_user), db: Session = Depends(get_db)):
    user, row, token_hash, _ = authorize(db, actor, request, data)
    if user.mfa_enrolled:
        factors.authenticate(db, user, data.factor.get_secret_value(), row)
    secret = factors.start(db, user, token_hash)
    db.commit()
    return {"secret": secret}


@router.post("/confirm")
def confirm(data: Credentials, request: Request, actor=Depends(get_current_user), db: Session = Depends(get_db)):
    user, row, token_hash, tenant = authorize(db, actor, request, data)
    codes = factors.confirm(db, user, row, token_hash, data.factor.get_secret_value())
    token = _create_token(str(tenant.id), user.email, session_id=str(user.id))
    create_user_session(db, tenant_id=tenant.id, user_id=user.id, token=token, request=request).mfa_verified_at = datetime.utcnow()
    db.commit()
    return {"recovery": codes, "token": token}


@router.post("/policy")
def policy(data: Policy, request: Request, actor=Depends(get_current_user), db: Session = Depends(get_db)):
    user, row, _, tenant = authorize(db, actor, request, data)
    if user.role != "owner" or not user.mfa_enrolled:
        raise HTTPException(403, "Somente o titular com segundo fator")
    if data.required and db.scalar(select(TenantUser.id).where(
            TenantUser.tenant_id == tenant.id, TenantUser.status == "active",
            TenantUser.mfa_enrolled.is_(False)).limit(1)):
        raise HTTPException(409, "Todos os usuários ativos devem confirmar a inscrição primeiro")
    factors.authenticate(db, user, data.factor.get_secret_value(), row)
    tenant.mfa_required = data.required
    factors.audit(db, user, "MFA_REQUIRED" if data.required else "MFA_OPTIONAL")
    db.commit()
    return {"required": data.required}


@router.post("/disable")
def disable(data: Credentials, request: Request, actor=Depends(get_current_user), db: Session = Depends(get_db)):
    user, row, _, tenant = authorize(db, actor, request, data)
    if tenant.mfa_required or not user.mfa_enrolled:
        raise HTTPException(409, "Desativação indisponível")
    factors.authenticate(db, user, data.factor.get_secret_value(), row)
    factors.revoke(db, user)
    db.execute(text("DELETE FROM workspace_factors WHERE user_id=:uid"), {"uid": user.id})
    user.mfa_enrolled = False
    factors.audit(db, user, "MFA_DISABLED")
    db.commit()
    return {"enrolled": False}
