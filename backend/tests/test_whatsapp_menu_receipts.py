import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.flow_v2.channel_adapter import WhatsAppAdapter
from app.flow_v2.models import FlowV2IdempotencyKey, FlowV2Session
from app.flow_v2.publish_service import FlowV2PublishService
from app.flow_v2.runtime_worker import FlowV2RuntimeWorker
from app.models import Contact, Conversation, Flow, Tenant
from app.services.flow_runtime_selector import FlowRuntimeSelector, resolve_runtime_flow_for_conversation
from app.services import queue
from app.workers import send_worker
from app.workers.message_worker import _pick_message
from test_published_flow_compatibility import database


@pytest.fixture
def channel(database, monkeypatch):
    phone = "5511990000001"
    account = "synthetic-account"
    with Session(database, expire_on_commit=False) as db:
        tenant = Tenant(name="Menus", slug="menus")
        db.add(tenant)
        db.flush()
        contact = Contact(tenant_id=tenant.id, phone=phone)
        flow = Flow(tenant_id=tenant.id, name="Menu", runtime="v2", is_active=True)
        db.add_all([contact, flow])
        db.flush()
        conversation = Conversation(tenant_id=tenant.id, phone_number=phone, contact_id=contact.id,
                                    mode="flow", current_flow_id=flow.id)
        db.add(conversation)
        db.commit()

        jobs, sent = [], []
        monkeypatch.setattr(queue, "enqueue_send_message", lambda data: jobs.append(data) or "job")
        monkeypatch.setattr(send_worker, "SessionLocal", lambda: Session(database))
        monkeypatch.setattr(send_worker, "get_redis_client", lambda: SimpleNamespace(get=lambda _: None))
        monkeypatch.setattr(send_worker, "_acquire_send_lock", lambda *a, **kw: True)
        monkeypatch.setattr(send_worker, "_release_send_lock", lambda *a, **kw: None)
        monkeypatch.setattr(send_worker, "_record_outbound_message", lambda **kw: None)
        monkeypatch.setattr(send_worker, "_record_observability_event_best_effort", lambda *a, **kw: None)
        monkeypatch.setattr(send_worker, "resolve_active_meta_provider_credentials", lambda *a, **kw: {
            "phone_number_id": account, "provider_id": "test-provider", "token": "synthetic"})
        def meta(**kwargs):
            sent.append(kwargs)
            return {"messages": [{"id": f"receipt-{len(sent)}"}]}
        monkeypatch.setattr(send_worker, "send_buttons_message_via_meta", meta)
        monkeypatch.setattr(send_worker, "send_interactive_list_via_meta", meta)
        selector = FlowRuntimeSelector(runtime_worker=FlowV2RuntimeWorker(channel_adapter=WhatsAppAdapter(client=lambda text: {"status": "queued"})))
        original = json.loads((Path(__file__).with_name("fixtures") / "v2_published_choice_v1.json").read_text())

        def publish(label, mode="buttons", graph=None, edges=None):
            nodes = deepcopy(original["nodes"])
            for node in nodes:
                if node["type"] == "choice":
                    node["data"]["display_mode"] = mode
                else:
                    node["data"]["content"] = node["data"]["text"] = f"{label}-{node['id']}"
            flow.nodes_json = nodes if graph is None else graph
            flow.edges_json = original["edges"] if graph is None else (edges or [])
            db.flush()
            result = FlowV2PublishService().publish_draft(db, tenant_id=tenant.id, flow_id=flow.id)
            db.commit()
            return result.active_version_id

        def dispatch(text, metadata, msg_id):
            selected = resolve_runtime_flow_for_conversation(db=db, tenant_id=tenant.id, conversation=conversation,
                         message_text=text, is_interactive_reply=bool(metadata.get("interactive_type")))
            result = selector.dispatch(db=db, flow=selected, tenant_id=tenant.id, conversation=conversation,
                        contact_id=contact.id, phone=phone, message_text=text, input_message_id=msg_id,
                        metadata={"source":"message_worker", "phone_number_id":account, **metadata})
            db.commit()
            return result

        def reply(reference, option, msg_id, kind="button", **overrides):
            callback = {"from":phone, "id":msg_id, "type":"interactive",
                        "interactive":{"type":kind+"_reply",kind+"_reply":{"id":option,"title":"Opção"}}}
            if reference:
                callback["context"] = {"id":reference}
            parsed = _pick_message({"entry":[{"changes":[{"value":{"metadata":{"phone_number_id":account},
                                                                   "messages":[callback]}}]}]})
            return dispatch(parsed["text"], {**parsed, "reply_to_message_id": parsed.get("reply_to_message_id"), **overrides}, msg_id)

        def deliver(job):
            send_worker.send_whatsapp_message(message_data=job)

        yield SimpleNamespace(db=db, tenant=tenant, contact=contact, conversation=conversation, flow=flow,
            publish=publish, dispatch=dispatch, reply=reply, deliver=deliver, jobs=jobs, sent=sent)


@pytest.mark.parametrize("kind", ["button", "list"])
@pytest.mark.parametrize("option", ["left", "right"])
def test_reply_uses_confirmed_menu_and_exact_revision(channel, kind, option):
    c = channel
    for label in ("old", "new"):
        version = c.publish(label, "list" if kind == "list" else "buttons")
        out = c.dispatch("Abrir", {}, label).worker_result.runtime_output
        session = c.db.get(FlowV2Session, out.session_id)
        assert session.flow_version_id == version
        c.deliver(c.jobs[-1])
    assert len(c.sent) == 2
    for index, label in enumerate(("old", "new"), 1):
        result = c.reply(f"receipt-{index}", option, f"reply-{index}", kind).worker_result
        assert str(result.runtime_output.session_id) == c.jobs[index-1]["session_id"]
        assert [action.text for action in result.actions] == [f"{label}-{option}"]
        assert c.reply(f"receipt-{index}", option, f"reply-{index}", kind).automation_skipped


@pytest.mark.parametrize("reference", [None, "unknown"])
def test_unbound_choice_only_presents_a_fresh_current_menu(channel, reference):
    c = channel
    c.publish("old")
    c.dispatch("Abrir", {}, "old")
    c.deliver(c.jobs[-1])
    c.publish("new")
    assert c.reply(reference, "left", "retry").automation_skipped
    assert len(c.jobs) == 2 and c.jobs[-1]["interactive_type"] == "button"
    assert not c.reply(reference, "left", "retry").processed_by_v2
    assert len(c.jobs) == 2
    c.deliver(c.jobs[-1])
    assert [a.text for a in c.reply("receipt-2", "right", "fresh").worker_result.actions] == ["new-right"]


def test_unknown_reply_never_executes_an_action_at_entry(channel):
    c = channel
    c.publish("new", graph=[{"id":"operation","type":"action","data":{
        "isStart":True,"is_terminal":True,"action_type":"add_tag","tag":"never"}}])
    assert c.reply("unrecoverable", "left", "stale").automation_skipped
    assert c.jobs == []
    assert c.db.scalars(select(FlowV2Session)).all() == []


def test_wrong_account_and_human_handoff_cannot_consume_menu(channel):
    c = channel
    c.publish("old")
    c.dispatch("Abrir", {}, "old")
    c.deliver(c.jobs[0])
    assert c.reply("receipt-1", "left", "wrong", phone_number_id="different").automation_skipped
    assert len(c.jobs) == 1
    c.conversation.mode = "human"
    c.db.commit()
    assert c.reply("receipt-1", "right", "human").automation_skipped
    assert len(c.jobs) == 1


def test_uncertain_acceptance_suppresses_resend(channel, monkeypatch):
    c = channel
    c.publish("old")
    c.dispatch("Abrir", {}, "old")
    calls = []
    def timeout(**kwargs):
        calls.append(True)
        raise TimeoutError("simulated lost response")
    monkeypatch.setattr(send_worker, "send_buttons_message_via_meta", timeout)
    with pytest.raises(TimeoutError):
        c.deliver(c.jobs[0])
    with pytest.raises(RuntimeError, match="unknown outcome"):
        c.deliver(c.jobs[0])
    assert calls == [True]
    assert not c.db.scalars(select(FlowV2IdempotencyKey).where(
        FlowV2IdempotencyKey.event_kind == "wa_menu_receipt")).all()



@pytest.mark.parametrize("case", ["completed", "expired", "contact", "conversation", "tenant", "missing-menu"])
def test_ineligible_receipt_leaves_original_session_untouched(channel, case):
    from datetime import datetime, timedelta, timezone
    c = channel
    c.publish("old")
    old = c.dispatch("Abrir", {}, "first").worker_result.runtime_output.session_id
    c.deliver(c.jobs[0])
    c.publish("current", graph=[{"id":"end","type":"message","data":{
        "isStart":True,"is_terminal":True,"text":"should never run"}}])
    session = c.db.get(FlowV2Session, old)
    if case == "completed":
        session.status = "completed"
    elif case == "expired":
        receipt = c.db.scalar(select(FlowV2IdempotencyKey).where(FlowV2IdempotencyKey.event_kind == "wa_menu_receipt"))
        receipt.processed_at = datetime.now(timezone.utc) - timedelta(days=1)
    elif case == "tenant":
        # An independently provisioned tenant uses the same external account reference.
        other = Tenant(name="Outro", slug="outro")
        c.db.add(other)
        c.db.flush()
        from app.flow_v2.whatsapp_menu import resolve_reply
        conv = Conversation(tenant_id=other.id, phone_number=c.conversation.phone_number)
        candidate, _ = resolve_reply(c.db, flow=c.flow, conversation=conv, metadata={
            "phone_number_id":"synthetic-account","reply_to_message_id":"receipt-1","interactive_type":"button_reply"},
            option="left", message_id="other-tenant-reply")
        assert candidate is None
        return
    elif case == "contact":
        other = Contact(tenant_id=c.tenant.id, phone="5511990000002")
        c.db.add(other)
        c.db.flush()
        session.contact_id = other.id
    elif case == "conversation":
        other = Conversation(tenant_id=c.tenant.id, phone_number=c.conversation.phone_number, contact_id=c.contact.id)
        c.db.add(other)
        c.db.flush()
        session.conversation_id = other.id
    c.db.commit()
    before = session.last_event_index
    reference = None if case == "missing-menu" else "receipt-1"
    assert c.reply(reference, "left", "reply").automation_skipped
    assert len(c.jobs) == 1
    c.db.refresh(session)
    assert session.last_event_index == before


def test_confirmed_send_retries_and_duplicate_callbacks_are_idempotent(channel):
    c = channel
    c.publish("old")
    c.dispatch("Abrir", {}, "first")
    c.deliver(c.jobs[0])
    c.deliver(c.jobs[0])
    assert len(c.sent) == 1
    assert c.reply("receipt-1", "left", "first-selection").processed_by_v2
    assert c.reply("receipt-1", "right", "different-selection").automation_skipped
    assert len(c.jobs) == 1


def test_new_conversation_starts_on_current_publication(channel):
    c = channel
    c.publish("old")
    version = c.publish("current")
    result = c.dispatch("Iniciar", {}, "new-user").worker_result.runtime_output
    assert c.db.get(FlowV2Session, result.session_id).flow_version_id == version
    c.deliver(c.jobs[0])
    assert [a.text for a in c.reply("receipt-1", "right", "reply").worker_result.actions] == ["current-right"]


def test_binding_failure_after_provider_acceptance_blocks_repeat(channel, monkeypatch):
    from app.flow_v2 import whatsapp_menu
    c = channel
    c.publish("old")
    c.dispatch("Abrir", {}, "open")
    add = whatsapp_menu._add
    def fail_receipt(db, tenant, kind, key, session_id, payload):
        if kind == "wa_menu_receipt":
            raise RuntimeError("simulated database outage")
        return add(db, tenant, kind, key, session_id, payload)
    monkeypatch.setattr(whatsapp_menu, "_add", fail_receipt)
    with pytest.raises(RuntimeError, match="database outage"):
        c.deliver(c.jobs[0])
    with pytest.raises(RuntimeError, match="unknown outcome"):
        c.deliver(c.jobs[0])
    assert len(c.sent) == 1


def test_ambiguous_provider_reference_is_unusable(channel, monkeypatch):
    c = channel
    c.publish("old")
    c.dispatch("Abrir", {}, "first")
    c.deliver(c.jobs[0])
    c.publish("new")
    c.dispatch("Abrir", {}, "second")
    monkeypatch.setattr(send_worker, "send_buttons_message_via_meta", lambda **kw: {"messages":[{"id":"receipt-1"}]})
    with pytest.raises(RuntimeError, match="ambiguous"):
        c.deliver(c.jobs[1])
    assert c.reply("receipt-1", "left", "stale").automation_skipped
    assert c.jobs[-1]["interactive_type"] == "button"


def test_meta_client_never_retries_an_uncertain_menu_post(monkeypatch):
    import asyncio
    import httpx
    from app.integrations.meta import meta_cloud_client as meta
    calls = []
    async def unavailable(client, method, url, **kwargs):
        calls.append(method)
        raise httpx.ReadTimeout("loss after request")
    monkeypatch.setattr(httpx.AsyncClient, "request", unavailable)
    monkeypatch.setattr(meta, "check_circuit", lambda *args: None)
    monkeypatch.setattr(meta, "record_failure", lambda *args, **kwargs: None)
    with pytest.raises(meta.MetaApiError):
        asyncio.run(meta.MetaCloudClient("synthetic").post("/fixture/messages", payload={},
                    context={"flow_send_source":"flow_v2:choice"}))
    assert calls == ["POST"]



@pytest.mark.parametrize("mode", ["buttons", "list"])
def test_collection_can_refresh_without_consuming_the_original_value(channel, mode):
    c = channel
    data = {"isStart": True, "prompt": "Escolha", "data_type": "choice", "variable_name": "color",
            "display_mode": mode, "options": [{"id":"blue","label":"Azul","value":"azul"}]}
    c.publish("collection", graph=[{"id":"collect","type":"data_collection","data":data},
              {"id":"end","type":"message","data":{"text":"Registrado","is_terminal":True}}],
              edges=[{"id":"success","source":"collect","sourceHandle":"success","target":"end"}])
    first = c.dispatch("Iniciar", {}, "open").worker_result.runtime_output
    c.deliver(c.jobs[0])
    kind = "button" if mode == "buttons" else "list"
    assert c.reply("missing", "blue", "old", kind).automation_skipped
    c.deliver(c.jobs[-1])
    c.db.expire_all()
    session = c.db.get(FlowV2Session, first.session_id)
    assert session.status == "waiting" and "color" not in (session.variables or {})
    result = c.reply("receipt-2", "blue", "valid", kind).worker_result
    assert result.runtime_output.session_id == first.session_id
    assert [a.text for a in result.actions] == ["Registrado"]


def test_closed_session_is_never_reopened_by_unknown_choice(channel):
    c = channel
    c.publish("current")
    result = c.dispatch("Iniciar", {}, "open").worker_result.runtime_output
    c.deliver(c.jobs[0])
    c.reply("receipt-1", "left", "valid")
    assert c.reply(None, "right", "stale").automation_skipped
    assert len(c.jobs) == 1
    assert c.db.get(FlowV2Session, result.session_id).status == "completed"


def test_legacy_runtime_still_has_precedence(channel):
    c = channel
    c.publish("current")
    c.flow.runtime = "v1"
    c.db.commit()
    assert c.reply("unknown", "left", "legacy").should_run_v1
    assert c.jobs == []
