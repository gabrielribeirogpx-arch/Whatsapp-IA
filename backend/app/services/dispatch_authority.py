"""Bind an RQ send to the conversation owner at enqueue and at the transport boundary."""
from contextlib import contextmanager
import os

from sqlalchemy import text
from app.db.session import SessionLocal
from app.services.outbound_attempt import ReconciliationRequired


class Superseded(ReconciliationRequired):
    pass


def receipts_enabled():
    return os.getenv("WAZZA_SEND_RECEIPTS") == "1"


def enabled():
    return os.getenv("WAZZA_DISPATCH_AUTHORITY") == "1"


def bind(db, operation, payload, *, actor=None, message=None):
    tenant = payload["tenant_id"]
    scope = dict(tenant=tenant, conv=payload.get("conversation_id"), phone=payload["phone"])
    conversation = db.execute(text("""
        SELECT dispatch_epoch, mode, assigned_user_id, inbox_provider FROM conversations
        WHERE tenant_id=:tenant AND id=:conv AND phone_number=:phone
    """), scope).one_or_none()
    if conversation is None:
        raise ReconciliationRequired("dispatch_conversation_unverified")
    from app.services import inbox_lines
    if conversation.inbox_provider is not None and not inbox_lines.selected(tenant):
        raise ReconciliationRequired("dispatch_line_disarmed")
    if inbox_lines.selected(tenant):
        owner = inbox_lines.binding(db, tenant, scope["conv"], scope["phone"])
        if not owner or actor is None:
            raise ReconciliationRequired("dispatch_line_unverified")
        providers = [owner]
    else:
        providers = db.execute(text("""
            SELECT id, phone_number_id, is_active FROM tenant_whatsapp_providers WHERE tenant_id=:tenant LIMIT 2
        """), scope).all()
    if len(providers) != 1 or not providers[0].is_active or not providers[0].phone_number_id:
        raise ReconciliationRequired("dispatch_account_ambiguous")
    if (payload.get("provider_id") and str(providers[0].id) != str(payload["provider_id"])):
        raise ReconciliationRequired("dispatch_account_ambiguous")
    if actor is not None and (conversation.mode != "human" or conversation.assigned_user_id != actor):
        raise ReconciliationRequired("inbox_authority_changed")
    if actor is None and (conversation.mode == "human" or conversation.assigned_user_id is not None):
        raise ReconciliationRequired("dispatch_human_active")
    permission = None
    if actor is not None and os.getenv("WAZZA_SECTOR_INBOX") == "1":
        from app.services.sector_policy import service_permission
        permission = service_permission(db, tenant, payload["phone"], providers[0].id, scope["conv"])
        if permission is None:
            raise ReconciliationRequired("service_permission_missing_or_expired")
    db.execute(text("""
        INSERT INTO whatsapp_dispatch_origin
            (operation_id,tenant_id,conversation_id,provider_id,line,epoch,actor_id,inbox_message,service_permission)
        VALUES (:op,:tenant,:conv,:provider,:line,:epoch,:actor,:msg,:permission)
    """), {**scope, "op":operation, "provider":providers[0].id, "line":providers[0].phone_number_id,
           "epoch":conversation.dispatch_epoch, "actor":actor, "msg":message, "permission":permission})


@contextmanager
def permit(context, payload):
    with SessionLocal.begin() as db:
        db.execute(text("SET LOCAL statement_timeout = '3s'"))
        params = dict(op=context["send_operation_id"], tenant=context["tenant_id"])
        conv = db.scalar(text("""
            SELECT conversation_id FROM whatsapp_dispatch_origin WHERE operation_id=:op AND tenant_id=:tenant
        """), params)
        if not conv and not enabled():
            yield
            return
        if not conv:
            raise ReconciliationRequired("dispatch_origin_unverified")
        if not db.scalar(text("SELECT pg_try_advisory_xact_lock(wazza_dispatch_lock(:conv))"), {"conv":conv}):
            raise RuntimeError("dispatch_busy_before_transport")
        row = db.execute(text("""
            SELECT c.inbox_provider, o.epoch, o.sector_notice, o.service_permission, o.superseded_at, c.dispatch_epoch, c.mode, c.assigned_user_id, o.actor_id,
                   p.phone_number_id, p.id AS provider, o.line, c.phone_number,
                   m.text AS body, m.from_me, m.sender_type
            FROM whatsapp_dispatch_origin o
            JOIN conversations c ON c.id=o.conversation_id AND c.tenant_id=o.tenant_id
            JOIN tenant_whatsapp_providers p ON p.id=o.provider_id AND p.tenant_id=o.tenant_id AND p.is_active
            LEFT JOIN messages m ON m.id=o.inbox_message AND m.tenant_id=o.tenant_id AND m.conversation_id=c.id
            WHERE o.operation_id=:op AND o.tenant_id=:tenant
        """), params).one_or_none()
        if (not row or row.line != context["phone_number_id"] or row.phone_number_id != row.line
                or str(row.provider) != str(context["provider_id"]) or payload["to"] != row.phone_number):
            raise ReconciliationRequired("dispatch_scope_unverified")
        from app.services import inbox_lines
        if row.inbox_provider is not None and not inbox_lines.selected(params["tenant"]):
            raise ReconciliationRequired("dispatch_line_disarmed")
        if inbox_lines.selected(params["tenant"]):
            owner = inbox_lines.binding(db, params["tenant"], conv, row.phone_number)
            if (not owner or owner.id != row.provider or owner.waba_id != context.get("waba_id")
                    or not (row.actor_id or row.sector_notice)):
                raise ReconciliationRequired("dispatch_line_changed")
        if row.superseded_at or row.epoch != row.dispatch_epoch:
            db.execute(text("""UPDATE whatsapp_dispatch_origin
                               SET superseded_at=coalesce(superseded_at,clock_timestamp())
                               WHERE operation_id=:op AND tenant_id=:tenant"""), params)
            db.commit()
            raise Superseded("dispatch_epoch_superseded")
        if row.sector_notice:
            from app.services.sector_notices import guard
            if not context.get("sector_notice"):
                raise ReconciliationRequired("notice_context_unverified")
            guard(db, params["op"], payload)
        elif row.actor_id:
            if (row.mode != "human" or row.actor_id != row.assigned_user_id or not row.from_me
                    or row.sender_type != "human_agent" or payload.get("type") != "text"
                    or row.body != payload.get("text", {}).get("body")):
                raise ReconciliationRequired("inbox_origin_unverified")
            if row.service_permission is not None and os.getenv("WAZZA_SECTOR_INBOX") != "1":
                raise ReconciliationRequired("sector_policy_unavailable")
            if os.getenv("WAZZA_SECTOR_INBOX") == "1":
                # Hold the membership and active role through transport, under
                # the existing dispatch lock that serializes owner changes.
                allowed = db.scalar(text("""
                    SELECT 1 FROM inbox_tickets t
                    JOIN inbox_memberships m ON m.tenant_id=t.tenant_id AND m.sector_id=t.sector_id
                    JOIN tenant_users u ON u.id=m.user_id AND u.tenant_id=m.tenant_id
                    WHERE t.tenant_id=:tenant AND t.conversation_id=:conv AND t.closed_at IS NULL
                      AND m.user_id=:actor AND u.status='active' AND u.role IN ('owner','admin','member')
                    FOR SHARE OF m,u
                """), {**params, "conv":conv, "actor":row.actor_id})
                if not allowed:
                    raise ReconciliationRequired("inbox_membership_unverified")
                from app.services.sector_policy import service_permission
                grant = service_permission(db, params["tenant"], row.phone_number, row.provider, conv)
                if grant is None or grant != row.service_permission:
                    db.execute(text("""UPDATE whatsapp_dispatch_origin SET superseded_at=clock_timestamp()
                        WHERE operation_id=:op AND tenant_id=:tenant"""), params)
                    db.commit()
                    raise Superseded("service_permission_changed")
        elif row.mode == "human" or row.assigned_user_id is not None:
            raise ReconciliationRequired("dispatch_human_active")
        # Inspect committed attempts while holding the same conversation lock as claim().
        # A new text can retry this pre-transport check without replaying the older write.
        if row.sector_notice or payload.get("type") == "text":
            from app.services import inbox_wait
            key = {**params, "conv":conv}
            prior = db.scalar(text("""
                SELECT prior.operation_id FROM whatsapp_dispatch_origin prior
                JOIN whatsapp_outbound_attempt attempt
                  ON attempt.tenant_id=prior.tenant_id AND attempt.operation_id=prior.operation_id
                WHERE prior.tenant_id=:tenant AND prior.conversation_id=:conv
                  AND prior.operation_id<>:op AND attempt.state='unknown'
                ORDER BY prior.operation_id LIMIT 1
            """), key)
            if prior:
                if row.actor_id and inbox_wait.enabled():
                    inbox_wait.remember(db,key,row.line,prior)
                raise RuntimeError("dispatch_waiting_for_unconfirmed_send")
            if row.actor_id and inbox_wait.enabled():
                wait_id = db.scalar(text("""
                    SELECT id FROM whatsapp_ingress.receipt WHERE kind='inbox-text-wait'
                    AND tenant=:tenant AND line=:line AND external_id=CAST(:op AS text) AND state='held'
                """), {**key, "line":row.line})
                if wait_id and not db.scalar(text("SELECT 1 "+inbox_wait.JOINS+" AND w.id=:id"), {"id":wait_id}):
                    raise RuntimeError("dispatch_waiting_for_positive_status")
        yield
