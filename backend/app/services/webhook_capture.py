"""Temporary capture of signed Meta text deliveries during a coordinated writer stop."""
import hmac
import json
import os

from fastapi import HTTPException, Request
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from app.services.outbound_status import apply_status, conflicting_pairs, unpack
from app.core.database import SessionLocal
from app.models.tenant_whatsapp_provider import TenantWhatsAppProvider
from app.utils.encryption import decrypt_secret, encrypt_secret


_NOTICES = {"account_alerts", "account_update"}


def _notice_scope(payload):
    """Classify administrative notifications without deriving any conversation."""
    found = False
    accounts, phones = set(), set()
    for entry in payload["entry"]:
        accounts.add(entry["id"])
        for change in entry["changes"]:
            if change["field"] not in _NOTICES:
                continue
            found = True
            value = change["value"]
            if (set(change) != {"field", "value"} or not isinstance(value, dict)
                    or {"messages", "statuses"} & set(value)):
                raise ValueError
            if change["field"] == "account_alerts":
                if not isinstance(value.get("alert_info"), dict) or not value["alert_info"].get("alert_type"):
                    raise ValueError
                if not value.get("entity_type") or not value.get("entity_id"):
                    raise ValueError
                if value["entity_type"] == "PHONE_NUMBER":
                    phones.add(value["entity_id"])
            elif not isinstance(value.get("event"), str) or not value["event"]:
                raise ValueError
    if not found:
        return None
    if len(accounts) != 1:
        raise HTTPException(403, "Conta ambígua")
    waba = accounts.pop()
    if not isinstance(waba, str) or not 0 < len(waba) <= 120:
        raise ValueError
    return waba, phones


def _verify_notice(db, scope, raw, signature):
    waba, phones = scope
    rows = db.scalars(select(TenantWhatsAppProvider).where(
        TenantWhatsAppProvider.waba_id == waba,
        TenantWhatsAppProvider.provider_type == "meta_cloud",
        TenantWhatsAppProvider.is_active.is_(True),
    ).with_for_update(read=True)).all()
    if len({r.tenant_id for r in rows}) != 1 or not phones.issubset({r.phone_number_id for r in rows}):
        raise HTTPException(403, "Conta não confirmada")
    for row in rows:
        secret = decrypt_secret(row.app_secret_encrypted)
        if not secret:
            raise HTTPException(503, "Origem indisponível")
        expected = "sha256=" + hmac.digest(secret.encode(), raw, "sha256").hex()
        if not hmac.compare_digest(expected, signature):
            raise HTTPException(403, "Assinatura não confirmada")



def _items(payload):
    if set(payload) != {"object", "entry"} or payload["object"] != "whatsapp_business_account" or not payload["entry"]:
        raise ValueError
    result = []
    for entry in payload["entry"]:
        if set(entry) - {"id", "changes", "time"} or not entry["changes"]:
            raise ValueError
        for change in entry["changes"]:
            value = change["value"]
            if change["field"] in _NOTICES:
                continue
            if (change["field"] != "messages" or set(change) != {"field", "value"}
                    or set(value) - {"messaging_product", "contacts", "metadata", "messages", "statuses"}):
                raise ValueError
            line = value["metadata"]["phone_number_id"]
            if not isinstance(line, str) or not 0 < len(line) <= 120:
                raise ValueError
            if not (value.get("messages") or value.get("statuses")):
                raise ValueError
            for group in ("messages", "statuses"):
                for event in value.get(group, []):
                    optional_id = group == "statuses" and os.getenv("WAZZA_STATUS_RECEIPTS") == "1"
                    mid = event.get("id", "") if optional_id else event["id"]
                    if not isinstance(mid, str) or len(mid) > 512 or (not mid and not optional_id) or len(result) >= 100:
                        raise ValueError
                    kind = "message"
                    contact = event.get("from")
                    if group == "statuses":
                        status = event["status"]
                        if not isinstance(status, str) or not 0 < len(status) <= 55:
                            raise ValueError
                        kind = "status/" + status
                        contact = event.get("recipient_id")
                    details = {k:v for k,v in value.items() if k not in ("messages", "statuses", "contacts")}
                    details[group] = [event]
                    if "contacts" in value:
                        details["contacts"] = [c for c in value["contacts"] if c["wa_id"] == contact]
                    single = {**change, "value": details}
                    projected = {**payload, "entry": [{**entry, "changes": [single]}]}
                    result.append((line, kind, mid, json.dumps(projected, sort_keys=True, separators=(",", ":"))))
    return result


def _verified_owner(db, line, accounts, raw, signature):
    owner = db.scalars(select(TenantWhatsAppProvider).where(
        TenantWhatsAppProvider.phone_number_id == line,
        TenantWhatsAppProvider.provider_type == "meta_cloud",
        TenantWhatsAppProvider.is_active.is_(True),
    ).with_for_update(read=True)).one_or_none()
    secret = decrypt_secret(owner.app_secret_encrypted) if owner else None
    if not secret or not owner.waba_id:
        raise HTTPException(503, "Configuração da origem indisponível")
    expected = "sha256=" + hmac.digest(secret.encode(), raw, "sha256").hex()
    if not hmac.compare_digest(signature, expected) or accounts != {owner.waba_id}:
        raise HTTPException(403, "Origem não confirmada")
    return owner


def _verify_legacy_meta(raw, signature):
    # Preserve native signed notifications outside the pilot's text/status subset.
    # The legacy dispatcher routes an envelope using its first line.
    try:
        doc = json.loads(raw)
        if doc["object"] != "whatsapp_business_account" or not doc["entry"]:
            raise ValueError
        scopes = set()
        for entry in doc["entry"]:
            if not entry["changes"]:
                raise ValueError
            for change in entry["changes"]:
                line = change["value"]["metadata"]["phone_number_id"]
                if not isinstance(line, str) or not line or not isinstance(entry["id"], str):
                    raise ValueError
                scopes.add((line, entry["id"]))
        if len(scopes) != 1:
            raise ValueError
        line, account = scopes.pop()
    except (KeyError, ValueError, TypeError, UnicodeError, RecursionError):
        raise HTTPException(422, "Origem legada sem vínculo único")
    try:
        with SessionLocal.begin() as db:
            _verified_owner(db, line, {account}, raw, signature)
    except (SQLAlchemyError, ValueError):
        raise HTTPException(503, "Validação temporariamente indisponível")



def _capture(raw, signature, route):
    try:
        payload = json.loads(raw)
        notice = _notice_scope(payload)
        items = _items(payload)
        if not items and not notice:
            raise ValueError
        accounts_by_line = {}
        for line, _, _, projection in items:
            account = json.loads(projection)["entry"][0].get("id")
            if not isinstance(account, str):
                raise ValueError
            accounts_by_line.setdefault(line, set()).add(account)
    except (KeyError, TypeError, ValueError, UnicodeError, RecursionError):
        raise HTTPException(422, "Envelope fora do contrato de captura")
    try:
        repairs = set()
        with SessionLocal.begin() as db:
            db.execute(text("SET LOCAL synchronous_commit = on"))
            if notice:
                _verify_notice(db, notice, raw, signature)
            if not items:
                return  # authenticated administrative no-op
            owners = {}
            for line in sorted({item[0] for item in items}):
                owner = _verified_owner(db, line, accounts_by_line[line], raw, signature)
                # Serialize admission before allocating IDs, including overlapping envelopes.
                db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:scope,0))"),
                           {"scope": "admission/" + str(owner.tenant_id) + "/" + line})
                owners[line] = owner
            correlate = os.getenv("WAZZA_STATUS_RECEIPTS") == "1"
            conflicts = conflicting_pairs(items) if correlate else set()
            for line, kind, mid, projected in items:
                owner = owners[line]
                if correlate and kind.startswith("status/"):
                    operation = apply_status(db, owner, line, projected, conflicts)
                    if operation:
                        repairs.add((owner.tenant_id, operation))
                    # Keep the existing unmarked provider status for its original consumer.
                    _, event = unpack(projected)
                    if not mid or "biz_opaque_callback_data" in event:
                        continue
                params = dict(tenant=owner.tenant_id, line=line, kind=kind, mid=mid)
                data = dict(sealed=encrypt_secret(projected), route=route, provider=str(owner.id))
                from app.services.text_preparation import admission
                row = db.execute(text("""
                    INSERT INTO whatsapp_ingress.receipt (tenant,line,kind,external_id,data,state)
                    VALUES (:tenant,:line,:kind,:mid,CAST(:data AS jsonb),:state)
                    ON CONFLICT (tenant,line,kind,external_id) DO NOTHING RETURNING id
                """), {**params,"data":json.dumps(data),"state":"held"}).first()
                if row is not None:
                    if kind == "message":
                        from app.services import inbox_lines
                        if inbox_lines.consume(db, owner, row.id, json.loads(projected)["entry"][0]["changes"][0]["value"]):
                            continue
                    if kind == "message" and os.getenv("WAZZA_SECTOR_INBOX") == "1":
                        from app.services import sector_survey, sector_menu
                        value = json.loads(projected)["entry"][0]["changes"][0]["value"]
                        if value.get("messaging_product") == "whatsapp" and (
                            sector_survey.consume(db, owner, row.id, value) or sector_menu.consume(db, owner, row.id, value)
                        ):
                            continue
                    descriptor = admission(db, owner, kind, projected, initial=row.id)
                    if not descriptor and kind == "message":
                        from app.services.mixed_receipt import admit
                        admit(db,owner,row.id,projected)
                    if descriptor:
                        db.execute(text("""
                            UPDATE whatsapp_ingress.receipt SET state='unknown',
                                data=data||jsonb_build_object('prep',CAST(:prep AS jsonb),'v2_phase','admitted')
                            WHERE id=:id AND tenant=:tenant AND state='held'
                        """),dict(id=row.id,tenant=owner.tenant_id,prep=json.dumps(descriptor)))
                    if kind == "message" and os.getenv("WAZZA_SECTOR_INBOX") == "1":
                        from app.services import sector_policy
                        value = json.loads(projected)["entry"][0]["changes"][0]["value"]
                        if value.get("messaging_product") == "whatsapp":
                            sector_policy.record(db, owner, row.id, value)
                if row is None:
                    previous = db.execute(text("""
                        SELECT data FROM whatsapp_ingress.receipt
                        WHERE tenant=:tenant AND line=:line AND kind=:kind AND external_id=:mid
                        FOR SHARE
                    """), params).scalar_one()
                    if (not previous or previous["provider"] != str(owner.id)
                            or decrypt_secret(previous["sealed"]) != projected):
                        raise HTTPException(409, "Identificador de mensagem divergente")
        from app.services.outbound_history import repair
        for tenant, operation in repairs:
            repair(tenant, operation)
    except (SQLAlchemyError, ValueError):
        raise HTTPException(503, "Captura temporariamente indisponível")


async def capture_if_enabled(request: Request) -> bool:
    mode = os.getenv("WAZZA_WEBHOOK_CAPTURE_MODE", "off")
    if mode == "off" and os.getenv("WAZZA_SECTOR_INBOX") == "1":
        raise HTTPException(503, "Captura de consentimentos indisponível")
    if mode not in ("hold", "off"):
        raise HTTPException(503, "Modo de captura inválido")
    signatures = request.headers.getlist("x-hub-signature-256")
    if len(signatures) != 1 or not signatures[0].isascii() or len(signatures[0]) != 71:
        raise HTTPException(403, "Origem não confirmada")
    signature = signatures[0]
    if mode == "off":
        # Starlette caches the original bytes for the legacy handler's request.json().
        await run_in_threadpool(_verify_legacy_meta, await request.body(), signature)
        return False
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 1024 * 1024:
            raise HTTPException(413, "Envelope excede o limite de captura")
        body.extend(chunk)
    await run_in_threadpool(_capture, bytes(body), signature, request.url.path)
    return True


def release_text(receipt_id: int) -> str:
    """Internal RQ job. A repeated job never replays an uncertain execution."""
    import asyncio
    from app.routers.webhook import process_meta_payload
    from app.workers.message_worker import ConversationLockContendedError, process_incoming_message

    if os.getenv("WAZZA_WEBHOOK_RECOVERY_MODE") != "compatible":
        raise RuntimeError("Consumidor de recuperação desarmado")
    with SessionLocal.begin() as guard:
        receipt = guard.execute(text("""
            SELECT tenant,line,kind,data,state,external_id FROM whatsapp_ingress.receipt WHERE id=:id
        """), {"id": receipt_id}).mappings().one()
        from app.services import inbox_lines
        if receipt["data"].get("line_hold") or (inbox_lines.selected(receipt["tenant"]) and receipt["state"] != "done"):
            return "line_reconciliation"
        from app.services.receipt_text_turn import reconcile
        if receipt["state"] == "unknown" and receipt["data"].get("v2_turn"):
            return "done" if reconcile(guard, receipt_id) else "awaiting_operation"
        if receipt["state"] == "done" and receipt["data"].get("v2_turn"):
            return "done"
        if receipt["state"] == "done" and receipt["data"].get("completion", {}).get("kind") in ("human_inbox_v1", "v2_no_restart", "sector_survey", "sector_menu", "line_inbox"):
            return "done"
        from app.services import text_checkpoint as checkpoint
        phase = receipt["data"].get("v2_phase")
        if receipt["state"] == "unknown" and phase == "mixed_ready":
            from app.services.mixed_receipt import run
            return run(guard,receipt_id,receipt)
        if receipt["state"] == "unknown" and phase == "admitted":
            from app.services import text_preparation
            if not text_preparation.enabled():
                return "preparation_disarmed"
            prep=text_preparation.Preparation(receipt_id)
            projected=json.loads(decrypt_secret(receipt["data"]["sealed"]))
            if receipt["data"]["route"]=="/webhook/meta":
                with SessionLocal() as db:
                    asyncio.run(process_meta_payload(projected,db,turn_receipt=receipt_id,preparation=prep))
            else:
                try:
                    process_incoming_message(projected,turn_receipt=receipt_id,preparation=prep)
                except ConversationLockContendedError:
                    return "busy"
            if prep.result=="prepared":
                phase,reason=guard.execute(text("""SELECT data->>'v2_phase',data->>'v2_hold_reason'
                    FROM whatsapp_ingress.receipt WHERE id=:rid"""),dict(rid=receipt_id)).one()
                if phase == "no_restart":
                    return "done"
                if phase in ("scope_hold","contract_hold"):
                    return reason or phase
                return "done" if reconcile(guard,receipt_id) else "awaiting_operation"
            return prep.result
        if receipt["state"] == "unknown" and phase == "prepared":
            outcome = checkpoint.run_prepared(guard, receipt_id)
            if outcome == "no_restart":
                return "done"
            if outcome == "checkpoint_committed":
                return "done" if reconcile(guard, receipt_id) else "awaiting_operation"
            return outcome
        if receipt["state"] == "unknown" and phase == "scope_hold":
            return receipt["data"]["v2_hold_reason"]
        if receipt["state"] == "unknown" and phase == "contract_hold":
            return "checkpoint_contract_hold"
        if receipt["state"] == "unknown" and phase == "preparing":
            return "preparation_requires_reconciliation"
        reserved = receipt["state"] == "unknown" and phase == "reserved"
        if reserved and not checkpoint.enabled():
            return "checkpoint_disarmed"
        if receipt["state"] != "held" and not reserved:
            return "requires_reconciliation"
        data = receipt["data"]
        # Keep the canonical resolver's provider mapping stable during the handoff.
        provider = guard.scalars(select(TenantWhatsAppProvider).where(
            TenantWhatsAppProvider.phone_number_id == receipt["line"],
            TenantWhatsAppProvider.tenant_id == receipt["tenant"],
            TenantWhatsAppProvider.provider_type == "meta_cloud",
            TenantWhatsAppProvider.is_active.is_(True),
        ).with_for_update(read=True)).one_or_none()
        if provider is None or str(provider.id) != data["provider"]:
            return "owner_changed"
        other_line = guard.scalar(select(TenantWhatsAppProvider.id).where(
            TenantWhatsAppProvider.tenant_id == receipt["tenant"],
            TenantWhatsAppProvider.is_active.is_(True),
            TenantWhatsAppProvider.id != provider.id,
        ).limit(1))
        if other_line is not None:
            return "ambiguous_outbound_account"
        projected = json.loads(decrypt_secret(data["sealed"]))
        if receipt["kind"] != "message":
            return "held_unsupported"
        message = projected["entry"][0]["changes"][0]["value"]["messages"][0]
        if (message.get("type") != "text" or not message.get("from")
                or not isinstance(message.get("text"), dict) or not message["text"].get("body")):
            return "held_unsupported"
        if not guard.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:scope,0))"),
                            {"scope": str(receipt["tenant"]) + "/" + receipt["line"]}):
            return "busy"
        # An unresolved predecessor is conclusive even while a crashed worker's Redis lease is live.
        if guard.scalar(text("""
            SELECT EXISTS(SELECT 1 FROM whatsapp_ingress.receipt p
                          WHERE p.tenant=:tenant AND p.line=:line AND p.id<:rid AND p.state<>'done')
        """), {"tenant":receipt["tenant"],"line":receipt["line"],"rid":receipt_id}):
            return "blocked"
        protected = reserved or (checkpoint.enabled() and checkpoint.eligible_reservation(guard, receipt["tenant"]))
        marked = False

        def begin_execution() -> bool:
            nonlocal marked
            if protected:
                with SessionLocal.begin() as mark:
                    mark.execute(text("SET LOCAL synchronous_commit=on"))
                    token = checkpoint.reserve(mark, receipt_id, receipt["data"].get("v2_owner"))
                if not token:
                    return False
                with SessionLocal.begin() as mark:
                    mark.execute(text("SET LOCAL synchronous_commit=on"))
                    marked = checkpoint.start_preparation(mark, receipt_id, token)
                return marked
            with SessionLocal.begin() as mark:
                mark.execute(text("SET LOCAL synchronous_commit = on"))
                row = mark.execute(text("""
                    UPDATE whatsapp_ingress.receipt r SET state='unknown'
                    WHERE id=:id AND state='held' AND NOT EXISTS (
                        SELECT FROM whatsapp_ingress.receipt p WHERE p.tenant=r.tenant
                        AND p.line=r.line AND p.id<r.id AND p.state<>'done'
                    ) RETURNING id
                """), {"id": receipt_id}).first()
            marked = row is not None
            return marked

        def human_terminal(db, line, mid, inbound, event):
            from app.models.conversation_log import ConversationLog
            if (not isinstance(event, ConversationLog) or event.mode != "human"
                    or inbound.from_me or inbound.sender_type != "customer"
                    or event.tenant_id != inbound.tenant_id or event.conversation_id != inbound.conversation_id):
                return
            db.flush()
            proof = dict(kind="human_inbox_v1", message=str(inbound.id), conversation=str(inbound.conversation_id),
                         router_event=str(event.id), automation="skipped_human")
            result = db.execute(text("""
                UPDATE whatsapp_ingress.receipt
                SET state='done', data=data || jsonb_build_object('completion',CAST(:proof AS jsonb))
                WHERE id=:rid AND tenant=:tenant AND line=:line AND kind='message'
                  AND external_id=:mid AND state='unknown' AND data->>'provider'=:provider
            """), dict(rid=receipt_id, tenant=inbound.tenant_id, line=line, mid=mid,
                       provider=str(provider.id), proof=json.dumps(proof)))
            if result.rowcount != 1:
                raise RuntimeError("Completion scope mismatch")

        if data["route"] == "/webhook/meta":
            if not begin_execution():
                return "blocked"
            with SessionLocal() as db:
                asyncio.run(process_meta_payload(projected, db, human_terminal=human_terminal, turn_receipt=receipt_id if os.getenv("WAZZA_V2_TEXT_TURNS") == "1" else None))
        else:
            try:
                process_incoming_message(projected, before_persistence=begin_execution, human_terminal=human_terminal, turn_receipt=receipt_id if os.getenv("WAZZA_V2_TEXT_TURNS") == "1" else None)
            except ConversationLockContendedError:
                if marked:
                    raise
                return "busy"
        if not marked:
            return "blocked"
        state, sealed = guard.execute(text("SELECT state,data ? 'v2_turn' FROM whatsapp_ingress.receipt WHERE id=:id"), {"id":receipt_id}).one()
        if sealed:
            return "done" if reconcile(guard, receipt_id) else "awaiting_operation"
        return "done" if state == "done" else "requires_reconciliation"


def release_line(receipt_id: int) -> dict:
    """Process up to sixteen committed items on the saved line, stopping at an unresolved item."""
    from app.services.text_preparation import same_lane
    completed = []
    for _ in range(16):
        with SessionLocal() as db:
            item = db.execute(text("""
                SELECT r.id, r.state FROM whatsapp_ingress.receipt r
                JOIN whatsapp_ingress.receipt anchor
                  ON anchor.tenant=r.tenant AND anchor.line=r.line
                WHERE anchor.id=:id AND r.state<>'done'
                  AND (NOT (anchor.data ? 'mixed') OR r.kind='message') AND """+same_lane('anchor','r')+"""
            ORDER BY r.id LIMIT 1
            """), {"id":receipt_id}).first()
        if item is None:
            return {"completed":completed,"stop":"empty"}
        # Never expand an automatic drain into historical or ineligible custody.
        if item.state == "held":
            return {"completed": completed, "stop": "held", "receipt": item.id}
        item = item.id
        result = release_text(item)
        if result != "done":
            return {"completed":completed,"stop":result,"receipt":item}
        completed.append(item)
    return {"completed":completed,"stop":"limit"}
