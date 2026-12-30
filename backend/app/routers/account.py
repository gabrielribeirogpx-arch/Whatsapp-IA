from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from sqlalchemy import select, func
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import AuditLog, Tenant, TenantUser, UserSession
from app.schemas.account import (
    AccountMeOut,
    AccountProfileOut,
    AccountProfileUpdateIn,
    AccountPreferencesOut,
    AccountPreferencesUpdateIn,
    AccountSecurityOut,
    AccountPasswordUpdateIn,
    WorkspaceUserInviteIn,
    WorkspaceUserOut,
    WorkspaceUserUpdateIn,
    AuditLogOut,
)
from app.services.tenant_service import get_current_tenant
from app.services.audit_service import serialize_audit_log, write_audit_log
from app.services.session_service import hash_session_token, serialize_user_session
from app.security.workspace_rbac import (
    ROLE_RANK,
    AdministrativeAuditAction,
    WorkspacePermission,
    WorkspaceRole,
    WorkspaceUserStatus,
    authorize_invitation,
    authorize_user_change,
    canonical_role,
    require_permission,
    require_same_tenant,
)
from app.routers.auth import _hash_password, _verify_password, validate_password_policy

router = APIRouter(tags=["account"])


def _decode_token(token: str) -> dict:
    secret = os.getenv("AUTH_SECRET", "wazza-dev-secret")
    try:
        body, sig_text = token.split(".", 1)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="Token inválido") from exc
    expected = hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest()
    expected_text = base64.urlsafe_b64encode(expected).decode().rstrip("=")
    if not hmac.compare_digest(expected_text, sig_text):
        raise HTTPException(status_code=401, detail="Token inválido")
    padded_body = body + "=" * (-len(body) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(padded_body.encode()).decode())
    except (ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=401, detail="Token inválido") from exc
    return payload


def _current_token_hash(authorization: str) -> str | None:
    if not authorization.lower().startswith("bearer "):
        return None
    return hash_session_token(authorization.split(" ", 1)[1].strip())


def get_current_user(
    request: Request,
    authorization: str = Header(default=""),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
) -> TenantUser:
    if not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Token obrigatório")
    raw_token = authorization.split(" ", 1)[1].strip()
    payload = _decode_token(raw_token)
    if str(payload.get("tenant_id")) != str(tenant.id):
        # Preserve the externally safe authentication failure while recording
        # the high-value cross-workspace attempt against the actor's workspace.
        actor = db.execute(
            select(TenantUser).where(
                TenantUser.tenant_id == payload.get("tenant_id"),
                TenantUser.email == str(payload.get("email") or "").strip().lower(),
            )
        ).scalars().first()
        if actor is not None:
            try:
                write_audit_log(
                    db,
                    action="cross_tenant_access_denied",
                    tenant_id=actor.tenant_id,
                    user_id=actor.id,
                    entity_type="tenant",
                    metadata={"attempted_action": request.method, "reason_code": "token_tenant_mismatch"},
                    request=request,
                    commit=True,
                )
            except Exception:
                db.rollback()
                # Refusal must not become an availability dependency on audit.
                print("[SECURITY AUDIT FAILED] reason_code=token_tenant_mismatch")
        raise HTTPException(status_code=401, detail="Token não pertence ao tenant atual")
    email = str(payload.get("email") or "").strip().lower()
    user = db.execute(select(TenantUser).where(TenantUser.tenant_id == tenant.id, TenantUser.email == email)).scalars().first()
    if not user:
        raise HTTPException(status_code=401, detail="Usuário não encontrado")
    if user.status != WorkspaceUserStatus.ACTIVE.value:
        raise HTTPException(status_code=401, detail="Conta inativa")
    token_hash = hash_session_token(raw_token)
    session = db.execute(select(UserSession).where(UserSession.session_token_hash == token_hash)).scalars().first()
    from app.security.workspace_mfa import verified
    if getattr(user, "mfa_enrolled", False) and not verified(session, user):
        raise HTTPException(401, "Confirme o segundo fator")
    if session and session.revoked_at is not None:
        raise HTTPException(status_code=401, detail="Sessão encerrada")
    if session:
        session.last_seen_at = datetime.utcnow()
        db.add(session)
        db.commit()
    return user


def _profile(user: TenantUser, tenant: Tenant) -> AccountProfileOut:
    return AccountProfileOut(
        id=user.id,
        name=user.full_name,
        email=user.email,
        avatar_url=user.avatar_url,
        company=user.company or tenant.name,
        job_title=user.job_title,
        role=user.role,
    )


def _preferences(user: TenantUser, tenant: Tenant) -> AccountPreferencesOut:
    return AccountPreferencesOut(
        language=user.preferred_language or tenant.language or "pt-BR",
        timezone=user.timezone or "America/Sao_Paulo",
        email_notifications=user.email_notifications_enabled,
        whatsapp_notifications=user.whatsapp_notifications_enabled,
    )


def _workspace_user(user: TenantUser) -> WorkspaceUserOut:
    return WorkspaceUserOut(
        id=user.id,
        name=user.full_name,
        email=user.email,
        role=user.role,
        status=user.status,
        last_access_at=user.last_login_at,
    )


def _security(db: Session, user: TenantUser, authorization: str = "") -> AccountSecurityOut:
    now = datetime.utcnow()
    current_hash = _current_token_hash(authorization)
    sessions = db.execute(
        select(UserSession)
        .where(UserSession.tenant_id == user.tenant_id, UserSession.user_id == user.id)
        .order_by(UserSession.revoked_at.asc().nullsfirst(), UserSession.last_seen_at.desc())
    ).scalars().all()
    active_sessions = [session for session in sessions if session.revoked_at is None]
    last_success = db.execute(
        select(AuditLog)
        .where(AuditLog.tenant_id == user.tenant_id, AuditLog.user_id == user.id, AuditLog.action == "LOGIN_SUCCESS")
        .order_by(AuditLog.created_at.desc())
        .limit(1)
    ).scalars().first()
    since = now - timedelta(days=30)
    blocked_attempts = db.execute(
        select(func.count(AuditLog.id))
        .where(AuditLog.tenant_id == user.tenant_id, AuditLog.action == "LOGIN_FAILED", AuditLog.created_at >= since)
    ).scalar() or 0
    history = [
        {"event": "Conta criada", "description": "Administrador inicial do workspace", "created_at": user.created_at.isoformat() if user.created_at else None},
        {"event": "Último login", "description": "Acesso validado por senha e Turnstile", "created_at": user.last_login_at.isoformat() if user.last_login_at else None},
        {"event": "Senha atualizada", "description": "Credenciais protegidas com política forte", "created_at": user.password_changed_at.isoformat() if user.password_changed_at else None},
    ]
    return AccountSecurityOut(
        last_login_at=user.last_login_at,
        last_login_ip=last_success.ip_address if last_success else None,
        active_sessions_count=len(active_sessions),
        blocked_login_attempts=int(blocked_attempts),
        turnstile_status="Ativo",
        protection_status="Protegido",
        active_sessions=[serialize_user_session(item, current_token_hash=current_hash) for item in active_sessions],
        history=history,
        mfa_status="Não configurado",
    )

@router.get("/account/me", response_model=AccountMeOut)
def get_account_me(authorization: str = Header(default=""), db: Session = Depends(get_db), tenant: Tenant = Depends(get_current_tenant), user: TenantUser = Depends(get_current_user)):
    return AccountMeOut(profile=_profile(user, tenant), preferences=_preferences(user, tenant), security=_security(db, user, authorization))


@router.put("/account/profile", response_model=AccountProfileOut)
def update_profile(payload: AccountProfileUpdateIn, db: Session = Depends(get_db), tenant: Tenant = Depends(get_current_tenant), user: TenantUser = Depends(get_current_user)):
    user.full_name = payload.name.strip()
    user.email = payload.email.strip().lower()
    user.avatar_url = payload.avatar_url.strip() if payload.avatar_url else None
    user.company = payload.company.strip() if payload.company else tenant.name
    user.job_title = payload.job_title.strip() if payload.job_title else None
    db.add(user)
    db.commit()
    db.refresh(user)
    return _profile(user, tenant)


@router.put("/account/preferences", response_model=AccountPreferencesOut)
def update_preferences(payload: AccountPreferencesUpdateIn, db: Session = Depends(get_db), tenant: Tenant = Depends(get_current_tenant), user: TenantUser = Depends(get_current_user)):
    user.preferred_language = payload.language.strip()
    user.timezone = payload.timezone.strip()
    user.email_notifications_enabled = payload.email_notifications
    user.whatsapp_notifications_enabled = payload.whatsapp_notifications
    tenant.language = payload.language.strip()
    db.add_all([user, tenant])
    db.commit()
    db.refresh(user)
    db.refresh(tenant)
    return _preferences(user, tenant)


@router.get("/account/security", response_model=AccountSecurityOut)
def get_security(authorization: str = Header(default=""), db: Session = Depends(get_db), user: TenantUser = Depends(get_current_user)):
    return _security(db, user, authorization)


@router.post("/account/security/password")
def update_password(payload: AccountPasswordUpdateIn, db: Session = Depends(get_db), user: TenantUser = Depends(get_current_user)):
    if payload.new_password != payload.confirm_password:
        raise HTTPException(status_code=400, detail="As senhas não coincidem")
    validate_password_policy(payload.new_password)
    if not _verify_password(payload.current_password, user.password_hash):
        raise HTTPException(status_code=400, detail="Senha atual incorreta")
    user.password_hash = _hash_password(payload.new_password)
    user.password_changed_at = datetime.utcnow()
    db.add(user)
    write_audit_log(db, action="PASSWORD_CHANGED", tenant_id=user.tenant_id, user_id=user.id, entity_type="tenant_user", entity_id=user.id)
    db.commit()
    return {"message": "Senha alterada com sucesso."}


def _lock_and_require_another_owner(db: Session, tenant_id: UUID, target_id: UUID) -> None:
    """Serialize owner-loss operations and preserve an active owner."""
    # This tenant row is the common lock for every owner-loss operation. It avoids
    # the race where two owners concurrently deactivate/downgrade each other.
    db.execute(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update()).scalar_one()
    other_owner = db.execute(
        select(TenantUser.id).where(
            TenantUser.tenant_id == tenant_id,
            TenantUser.id != target_id,
            TenantUser.role == WorkspaceRole.OWNER.value,
            TenantUser.status == WorkspaceUserStatus.ACTIVE.value,
        ).limit(1)
    ).scalars().first()
    if other_owner is None:
        raise HTTPException(status_code=403, detail="O workspace deve manter pelo menos um owner ativo")


@router.get("/workspace/users", response_model=list[WorkspaceUserOut])
def list_workspace_users(tenant: Tenant = Depends(get_current_tenant), user: TenantUser = Depends(get_current_user), db: Session = Depends(get_db)):
    require_same_tenant(user, tenant.id)
    require_permission(user, WorkspacePermission.LIST_USERS)
    users = db.execute(select(TenantUser).where(TenantUser.tenant_id == tenant.id).order_by(TenantUser.created_at.asc())).scalars().all()
    return [_workspace_user(item) for item in users]


@router.post("/workspace/users", response_model=WorkspaceUserOut)
def invite_workspace_user(payload: WorkspaceUserInviteIn, db: Session = Depends(get_db), tenant: Tenant = Depends(get_current_tenant), user: TenantUser = Depends(get_current_user)):
    require_same_tenant(user, tenant.id)
    authorize_invitation(user, payload.role)
    email = payload.email.strip().lower()
    existing = db.execute(select(TenantUser).where(TenantUser.email == email)).scalars().first()
    if existing:
        raise HTTPException(status_code=409, detail="Email já cadastrado")
    invited = TenantUser(
        tenant_id=tenant.id,
        full_name=payload.name.strip(),
        email=email,
        password_hash=_hash_password(secrets.token_urlsafe(18)),
        role=payload.role.value,
        status="invited",
        company=tenant.name,
    )
    db.add(invited)
    db.flush()
    write_audit_log(db, action=AdministrativeAuditAction.USER_INVITED.value, tenant_id=tenant.id, user_id=user.id, entity_type="tenant_user", entity_id=invited.id, metadata={"actor_user_id": str(user.id), "target_user_id": str(invited.id), "workspace_id": str(tenant.id), "new_role": payload.role.value})
    db.commit()
    db.refresh(invited)
    return _workspace_user(invited)


@router.patch("/workspace/users/{user_id}", response_model=WorkspaceUserOut)
def update_workspace_user(user_id: UUID, payload: WorkspaceUserUpdateIn, db: Session = Depends(get_db), tenant: Tenant = Depends(get_current_tenant), user: TenantUser = Depends(get_current_user)):
    require_same_tenant(user, tenant.id)
    require_permission(user, WorkspacePermission.MANAGE_USERS)
    target = db.execute(select(TenantUser).where(TenantUser.tenant_id == tenant.id, TenantUser.id == user_id)).scalars().first()
    if not target:
        raise HTTPException(status_code=404, detail="Usuário não encontrado")
    authorize_user_change(user, target, new_role=payload.role)
    old_role_raw = target.role
    old_role = canonical_role(old_role_raw)
    old_status = target.status
    loses_active_owner = old_role == WorkspaceRole.OWNER and old_status == "active" and (
        (payload.role is not None and payload.role != WorkspaceRole.OWNER)
        or (payload.status is not None and payload.status != WorkspaceUserStatus.ACTIVE)
    )
    if loses_active_owner:
        _lock_and_require_another_owner(db, tenant.id, target.id)
    if payload.name is not None:
        target.full_name = payload.name.strip()
    if payload.role is not None:
        target.role = payload.role.value
    if payload.status is not None:
        target.status = payload.status.value
    db.add(target)
    audit_metadata = {"actor_user_id": str(user.id), "target_user_id": str(target.id), "workspace_id": str(tenant.id), "old_role": old_role.value if old_role else str(old_role_raw), "new_role": target.role}
    if payload.role is not None and (old_role is None or payload.role != old_role):
        write_audit_log(db, action=AdministrativeAuditAction.USER_ROLE_CHANGED.value, tenant_id=tenant.id, user_id=user.id, entity_type="tenant_user", entity_id=target.id, metadata=audit_metadata)
        if old_role is not None:
            direction = AdministrativeAuditAction.USER_PROMOTED.value if ROLE_RANK[payload.role] > ROLE_RANK[old_role] else AdministrativeAuditAction.USER_DEMOTED.value
            write_audit_log(db, action=direction, tenant_id=tenant.id, user_id=user.id, entity_type="tenant_user", entity_id=target.id, metadata=audit_metadata)
    if payload.status is not None and payload.status.value != old_status:
        action = AdministrativeAuditAction.USER_ENABLED.value if payload.status == WorkspaceUserStatus.ACTIVE else AdministrativeAuditAction.USER_DISABLED.value
        write_audit_log(db, action=action, tenant_id=tenant.id, user_id=user.id, entity_type="tenant_user", entity_id=target.id, metadata={**audit_metadata, "old_status": old_status, "new_status": payload.status.value})
    db.commit()
    db.refresh(target)
    return _workspace_user(target)


@router.post("/workspace/users/{user_id}/deactivate", response_model=WorkspaceUserOut)
def deactivate_workspace_user(user_id: UUID, db: Session = Depends(get_db), tenant: Tenant = Depends(get_current_tenant), user: TenantUser = Depends(get_current_user)):
    require_same_tenant(user, tenant.id)
    require_permission(user, WorkspacePermission.MANAGE_USERS)
    target = db.execute(select(TenantUser).where(TenantUser.tenant_id == tenant.id, TenantUser.id == user_id)).scalars().first()
    if not target:
        raise HTTPException(status_code=404, detail="Usuário não encontrado")
    authorize_user_change(user, target)
    if target.id == user.id:
        raise HTTPException(status_code=403, detail="Você não pode desativar a própria conta")
    if canonical_role(target.role) == WorkspaceRole.OWNER and target.status == "active":
        _lock_and_require_another_owner(db, tenant.id, target.id)
    target.status = "inactive"
    db.add(target)
    write_audit_log(db, action=AdministrativeAuditAction.USER_DISABLED.value, tenant_id=tenant.id, user_id=user.id, entity_type="tenant_user", entity_id=target.id, metadata={"actor_user_id": str(user.id), "target_user_id": str(target.id), "workspace_id": str(tenant.id), "old_role": target.role, "new_role": target.role})
    db.commit()
    db.refresh(target)
    return _workspace_user(target)


@router.delete("/workspace/users/{user_id}", status_code=204)
def remove_workspace_user(user_id: UUID, db: Session = Depends(get_db), tenant: Tenant = Depends(get_current_tenant), user: TenantUser = Depends(get_current_user)):
    require_same_tenant(user, tenant.id)
    require_permission(user, WorkspacePermission.MANAGE_USERS)
    target = db.execute(select(TenantUser).where(TenantUser.tenant_id == tenant.id, TenantUser.id == user_id)).scalars().first()
    if not target:
        raise HTTPException(status_code=404, detail="Usuário não encontrado")
    authorize_user_change(user, target)
    if canonical_role(target.role) == WorkspaceRole.OWNER and target.status == WorkspaceUserStatus.ACTIVE.value:
        _lock_and_require_another_owner(db, tenant.id, target.id)
    if target.id == user.id:
        raise HTTPException(status_code=403, detail="Você não pode remover a própria conta")
    metadata = {"actor_user_id": str(user.id), "target_user_id": str(target.id), "workspace_id": str(tenant.id), "old_role": target.role, "new_role": None}
    db.delete(target)
    write_audit_log(db, action=AdministrativeAuditAction.USER_REMOVED.value, tenant_id=tenant.id, user_id=user.id, entity_type="tenant_user", entity_id=target.id, metadata=metadata)
    db.commit()


@router.post("/account/security/sessions/{session_id}/revoke")
def revoke_session(session_id: UUID, authorization: str = Header(default=""), db: Session = Depends(get_db), user: TenantUser = Depends(get_current_user)):
    session = db.execute(select(UserSession).where(UserSession.tenant_id == user.tenant_id, UserSession.user_id == user.id, UserSession.id == session_id)).scalars().first()
    if not session or session.revoked_at is not None:
        raise HTTPException(status_code=404, detail="Sessão não encontrada")
    session.revoked_at = datetime.utcnow()
    db.add(session)
    write_audit_log(db, action="SESSION_REVOKED", tenant_id=user.tenant_id, user_id=user.id, entity_type="user_session", entity_id=session.id)
    db.commit()
    print("[SESSION REVOKED]", f"session_id={session.id}", f"user_id={user.id}")
    return {"message": "Sessão encerrada."}


@router.post("/account/security/sessions/revoke-others")
def revoke_other_sessions(authorization: str = Header(default=""), db: Session = Depends(get_db), user: TenantUser = Depends(get_current_user)):
    current_hash = _current_token_hash(authorization)
    sessions = db.execute(select(UserSession).where(UserSession.tenant_id == user.tenant_id, UserSession.user_id == user.id, UserSession.revoked_at.is_(None))).scalars().all()
    count = 0
    for session in sessions:
        if current_hash and session.session_token_hash == current_hash:
            continue
        session.revoked_at = datetime.utcnow()
        db.add(session)
        count += 1
    write_audit_log(db, action="SESSION_REVOKED", tenant_id=user.tenant_id, user_id=user.id, entity_type="user_session", metadata={"revoked_count": count, "scope": "others"})
    db.commit()
    print("[SESSION REVOKED]", f"scope=others user_id={user.id} count={count}")
    return {"message": "Outras sessões encerradas.", "revoked_count": count}


@router.get("/security/audit", response_model=list[AuditLogOut])
def list_audit_logs(
    user_id: UUID | None = Query(default=None),
    action: str | None = Query(default=None),
    start_date: datetime | None = Query(default=None),
    end_date: datetime | None = Query(default=None),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    user: TenantUser = Depends(get_current_user),
):
    require_same_tenant(user, tenant.id)
    require_permission(user, WorkspacePermission.VIEW_AUDIT_LOG)
    query = select(AuditLog).where(AuditLog.tenant_id == tenant.id).order_by(AuditLog.created_at.desc()).limit(200)
    if user_id:
        query = query.where(AuditLog.user_id == user_id)
    if action:
        query = query.where(AuditLog.action == action)
    if start_date:
        query = query.where(AuditLog.created_at >= start_date)
    if end_date:
        query = query.where(AuditLog.created_at <= end_date)
    rows = db.execute(query).scalars().all()
    return [serialize_audit_log(row) for row in rows]
