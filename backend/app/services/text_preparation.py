"""Fenced preparation for a single-account V2 text conversation."""
import hashlib
import json
import os
from uuid import uuid4

from sqlalchemy import event, select, text

from app.models import Contact, Conversation, Flow, FlowVersion, TenantWhatsAppProvider
from app.services import text_checkpoint as checkpoint
from app.utils.encryption import decrypt_secret
from app.utils.phone import normalize_phone


def enabled():
    return os.getenv("WAZZA_V2_ATOMIC_PREPARATION") == "1" and checkpoint.enabled()


def scope(db, owner, projected, *, lock=False, initial=None):
    entry = projected["entry"][0]
    value = entry["changes"][0]["value"]
    messages = value.get("messages") or []
    if len(messages) != 1 or messages[0].get("type") != "text" or entry["id"] != owner.waba_id:
        return None
    phone = messages[0].get("from")
    if not isinstance(phone,str) or not phone.isascii() or not phone.isdigit() or normalize_phone(phone)!=phone:
        return None
    if value["metadata"]["phone_number_id"] != owner.phone_number_id:
        return None
    tenant = owner.tenant_id
    if db.scalars(select(TenantWhatsAppProvider.id).where(TenantWhatsAppProvider.tenant_id==tenant).limit(2)).all()!=[owner.id]:
        return None
    def unique(query, exclusive=False):
        if lock:
            query=query.with_for_update(read=not exclusive)
        rows=db.scalars(query.limit(2)).all()
        return rows[0] if len(rows)==1 else None
    def rows(stmt):
        return db.scalars(stmt.limit(2).with_for_update() if lock or initial else stmt.limit(2)).all()

    conversations = rows(select(Conversation).where(Conversation.tenant_id == tenant,
                                                     Conversation.phone_number == phone))
    contacts = rows(select(Contact).where(Contact.tenant_id == tenant, Contact.phone == phone))
    if len(conversations) > 1 or len(contacts) > 1:
        return None
    conv = conversations[0] if conversations else None
    contact = contacts[0] if contacts else None
    if conv and (not contact or conv.contact_id != contact.id or conv.assigned_user_id
                 or conv.mode not in ("bot", "flow")):
        return None
    first_allowed = os.getenv("WAZZA_V2_FIRST_PROVIDER") == str(owner.id)
    if not (initial and first_allowed) and (not conv or conv.mode != "flow"):
        return None
    flow=unique(select(Flow).where(Flow.tenant_id==tenant,Flow.is_active.is_(True),Flow.deleted_at.is_(None),Flow.is_deleted.is_(False)))
    if not flow or flow.runtime != "v2" or (conv and conv.current_flow_id not in (None, flow.id)):
        return None
    version=unique(select(FlowVersion).where(FlowVersion.flow_id==flow.id,FlowVersion.id==flow.published_version_id))
    if not checkpoint.text_version(version) or checkpoint.has_active_session(db,tenant,phone):
        return None
    if first_allowed:
        from app.services.flow_runtime_selector import resolve_runtime_flow_for_conversation, bind_conversation_to_flow
        from app.models.flow_session import FlowSession
        body = messages[0].get("text")
        if not isinstance(body, dict) or not isinstance(body.get("body"), str) or not body["body"].strip():
            return None
        if db.scalar(select(FlowSession.id).where(
                FlowSession.tenant_id == tenant,
                (FlowSession.user_identifier == phone) | (FlowSession.conversation_id == str(conv.id if conv else "")),
                FlowSession.status.notin_(("completed", "converted", "abandoned", "expired"))).limit(1)):
            return None
        target = conv or Conversation(tenant_id=tenant, phone_number=phone, mode="bot", conversation_state="inicio")
        selected = resolve_runtime_flow_for_conversation(db=db, tenant_id=tenant, conversation=target,
                                                         message_text=body["body"])
        if not selected or selected.id != flow.id:
            return None
    # Only a newly inserted, authenticated receipt may establish a first binding.
    # A replay, an existing history or a changed owner can never create one.
    if initial and first_allowed:
        from app.models import Message
        if db.scalar(text("SELECT 1 FROM processed_messages WHERE tenant_id=:t AND message_id=:m"),
                     {"t":tenant, "m":messages[0]["id"]}):
            return None
        empty = not conv or not db.scalar(select(Message.id).where(Message.conversation_id == conv.id).limit(1))
        if empty:
            if conv and (checkpoint.epoch(db,conv) != 0 or conv.conversation_state not in (None,"inicio")
                         or conv.current_node_id or conv.current_step):
                return None
            if not contact:
                contact = Contact(tenant_id=tenant, phone=phone, source="whatsapp")
                db.add(contact)
                db.flush()
            if not conv:
                conv = target
                conv.contact_id = contact.id
                conv.mode = "flow"
            bind_conversation_to_flow(db, conversation=conv, flow=flow)
    if not conv or conv.mode != "flow" or conv.current_flow_id != flow.id:
        return None
    witness=db.execute(text("""
        SELECT r.id,r.data->>'sealed' FROM whatsapp_ingress.receipt r
        JOIN messages m ON m.id::text=r.data->'v2_turn'->>'message' AND m.tenant_id=r.tenant
        WHERE r.kind='message' AND r.state='done' AND r.tenant=:tenant AND r.line=:line
        AND r.data->>'provider'=:provider AND r.data->'v2_turn'->>'conversation'=:conv
        AND r.data->'v2_checkpoint'->>'contact'=:contact
        AND m.conversation_id::text=:conv AND NOT m.from_me AND m.sender_type='customer'
        ORDER BY r.id DESC LIMIT 1
    """),dict(tenant=tenant,line=owner.phone_number_id,provider=str(owner.id),conv=str(conv.id),contact=str(contact.id))).first()
    epoch = checkpoint.epoch(db,conv)
    first = None
    if witness:
        previous=json.loads(decrypt_secret(witness[1]))["entry"][0]
        v=previous["changes"][0]["value"]
        if previous["id"]!=owner.waba_id or v["metadata"]["phone_number_id"]!=owner.phone_number_id or v["messages"][0]["from"]!=phone:
            return None
    elif first_allowed:
        # A burst can arrive while its first turn is still pending. Link it only to
        # the authenticated root receipt. The predecessor check still requires done.
        root = db.execute(text("""
            SELECT id,data FROM whatsapp_ingress.receipt
            WHERE tenant=:tenant AND line=:line AND kind='message' AND state='unknown'
              AND data->>'provider'=:provider AND data->'prep'->>'first'=id::text
              AND data->'prep'->>'conversation'=:conv AND data->'prep'->>'contact'=:contact
            ORDER BY id LIMIT 1
        """),dict(tenant=tenant,line=owner.phone_number_id,provider=str(owner.id),
                  conv=str(conv.id),contact=str(contact.id))).first()
        if root:
            anchor = root.data["prep"]
            if (anchor["epoch"] != epoch or anchor["version"] != str(version.id)
                    or anchor["snapshot"] != version.v2_snapshot_hash):
                return None
            first = root.id
        elif initial and empty:
            first = initial
        else:
            return None
    else:
        return None
    # Stable across contact-row replacement and credential rotation. Treat this index as personal data.
    lane=hashlib.sha256(json.dumps(["whatsapp",str(tenant),owner.phone_number_id,phone],
                                    separators=(",",":")).encode()).hexdigest()
    return dict(lane=lane,conversation=str(conv.id),contact=str(contact.id),flow=str(flow.id),version=str(version.id),
                snapshot=version.v2_snapshot_hash,epoch=epoch, **({"witness": witness[0]} if witness else {"first": first}))


def admission(db,owner,kind,projected,*,initial=None):
    if kind!="message" or not enabled():
        return None
    descriptor=scope(db,owner,json.loads(projected),initial=initial)
    if descriptor:
        descriptor["message"]=str(uuid4())
    return descriptor


# A missing or historical binding is a barrier for the whole line.
def same_lane(a,b):
    def field(alias,key):
        return f"{alias}.data->'prep'->>'{key}'"
    ac,bc=field(a,"contact"),field(b,"contact")
    av,bv=field(a,"conversation"),field(b,"conversation")
    al,bl=field(a,"lane"),field(b,"lane")
    return f"({al} IS NULL OR {bl} IS NULL OR {al}={bl} OR {ac} IS NULL OR {bc} IS NULL OR {av} IS NULL OR {bv} IS NULL OR {ac}={bc} OR {av}={bv})"


class Preparation:
    def __init__(self,rid):
        self.rid=rid
        self.result="preparation_busy"
        self.contact_event=None

    def hold(self,db,reason):
        db.execute(text("""UPDATE whatsapp_ingress.receipt SET data=data||jsonb_build_object(
           'v2_phase','scope_hold','v2_hold_reason',CAST(:reason AS text)) WHERE id=:id"""),
           dict(id=self.rid,reason=reason))
        db.commit()
        self.result=reason
        return False

    def begin(self,db,tenant,phone,line,mid):
        row=db.execute(text("""
            SELECT tenant,line,external_id,state,data FROM whatsapp_ingress.receipt WHERE id=:id AND kind='message'
            FOR UPDATE SKIP LOCKED
        """),dict(id=self.rid)).mappings().first()
        if not row or row['state']!='unknown' or row['data'].get('v2_phase')!='admitted':
            return False
        if (row['tenant'],row['line'],row['external_id'])!=(tenant,line,mid):
            return self.hold(db,"preparation_identity_changed")
        if db.scalar(text("""SELECT EXISTS(SELECT FROM whatsapp_ingress.receipt p JOIN whatsapp_ingress.receipt r
               ON p.tenant=r.tenant AND p.line=r.line WHERE r.id=:id AND p.id<r.id AND p.state<>'done' AND """
               +same_lane("p","r")+")"),dict(id=self.rid)):
            self.result="blocked"
            return False
        data=row['data']
        owner=db.scalar(select(TenantWhatsAppProvider).where(TenantWhatsAppProvider.tenant_id==tenant,
                TenantWhatsAppProvider.id==data["provider"],TenantWhatsAppProvider.phone_number_id==line,
                TenantWhatsAppProvider.is_active.is_(True),TenantWhatsAppProvider.provider_type=="meta_cloud").with_for_update(read=True))
        projected=json.loads(decrypt_secret(data['sealed']))
        current=scope(db,owner,projected,lock=True) if owner else None
        bound=data['prep']
        message=projected['entry'][0]['changes'][0]['value']['messages'][0]
        if (not current or (bound.get("first") and os.getenv("WAZZA_V2_FIRST_PROVIDER") != str(owner.id))
                or message['id']!=mid or message['from']!=phone
                or any(current[k]!=bound[k] for k in ('lane','conversation','contact','epoch','flow','version','snapshot'))):
            return self.hold(db,"preparation_scope_changed")
        self.bound=bound
        self.transaction=db.get_transaction()
        self.interrupted=False
        def guard_commit(session):
            if not session.in_nested_transaction():
                self.interrupted=True
                raise RuntimeError("unexpected_preparation_commit")
        self.guard_commit=guard_commit
        event.listen(db,"before_commit",guard_commit)
        db.execute(text("SET LOCAL synchronous_commit=on"))
        return True

    def dedup_conflict(self,db):
        # A legacy writer may have already handled this ID. A marker alone cannot certify its history.
        event.remove(db,"before_commit",self.guard_commit)
        return self.hold(db,"preparation_dedup_conflict")

    def finish(self,db,inbound,conversation,source):
        bound=self.bound
        db.flush()
        if (str(inbound.id)!=bound["message"] or str(inbound.conversation_id)!=bound["conversation"]
                or str(conversation.contact_id)!=bound['contact'] or str(conversation.id)!=bound['conversation']):
            raise RuntimeError("preparation_history_mismatch")
        proof={k:bound[k] for k in ('message','conversation','contact','epoch','flow','version','snapshot')}
        proof.update(source=source,selection="conversation_current_active_flow")
        changed=db.execute(text("""UPDATE whatsapp_ingress.receipt SET data=data||jsonb_build_object(
              'v2_phase','prepared','v2_checkpoint',CAST(:proof AS jsonb)) WHERE id=:rid
              AND state='unknown' AND data->>'v2_phase'='admitted' AND tenant=:tenant
              AND data->'prep'->>'message'=:message"""),dict(proof=json.dumps(proof),rid=self.rid,
              tenant=inbound.tenant_id,message=str(inbound.id)))
        if changed.rowcount!=1:
            raise RuntimeError("preparation_fence_lost")
        if db.get_transaction() is not self.transaction or self.interrupted or not self.transaction.is_active:
            raise RuntimeError("preparation_transaction_changed")
        event.remove(db,"before_commit",self.guard_commit)
        db.commit()
        self.result="prepared"
        if self.contact_event:
            from app.services.realtime_service import publish_contact_event
            publish_contact_event(tenant_id=conversation.tenant_id,contact_id=conversation.contact_id,event=self.contact_event)
