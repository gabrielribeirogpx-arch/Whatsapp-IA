"""Synthetic tenant archive. No arbitrary file paths, URLs, bucket or provider credentials."""
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
import os
from zipfile import ZIP_DEFLATED, ZipFile

from cryptography.fernet import Fernet
from sqlalchemy import text

from app.database import SessionLocal

MAX_ROWS = 25000
MAX_BYTES = 16 * 1024 * 1024
MAX_OBJECTS = 500

# Fixed projections. A reviewer must also approve each exact content projection.
DATASETS = {
    "contacts": ("Contatos", "SELECT id,phone,name,stage FROM contacts WHERE tenant_id=:tenant"),
    "permissions": ("Consentimentos e recusas", """SELECT receipt AS id,provider_id,line,account,phone,
        event_time,recorded_at,purpose,granted FROM inbox_signals WHERE tenant_id=:tenant"""),
    "conversations": ("Conversas e origem", """SELECT id,phone_number,name,inbox_provider,inbox_line,inbox_account
        FROM conversations WHERE tenant_id=:tenant"""),
    "messages": ("Histórico em UTC", """SELECT m.id,m.conversation_id,m.created_at,m.sender_type,
        m.from_me,m.text,m.interactive_title,c.inbox_line FROM messages m
        LEFT JOIN conversations c ON c.id=m.conversation_id AND c.tenant_id=m.tenant_id
        WHERE m.tenant_id=:tenant"""),
    "tickets": ("Protocolos e filas", """SELECT protocol AS id,conversation_id,sector_id,revision,queued_at,closed_at
        FROM inbox_tickets WHERE tenant_id=:tenant"""),
    "movements": ("Transições do operador", """SELECT operation_id AS id,protocol,revision,kind,sector_id,
        actor_id,created_at,reason FROM inbox_movements WHERE tenant_id=:tenant"""),
    "choices": ("Opções do contato", """SELECT receipt AS id,protocol,revision,message_id,sector_id,created_at
        FROM inbox_menu_events WHERE tenant_id=:tenant"""),
    "sectors": ("Setores", "SELECT id,name FROM inbox_sectors WHERE tenant_id=:tenant"),
    "campaigns": ("Campanhas", """SELECT id,provider_id,template_id,name,status,scheduled_at,started_at,
        completed_at,total_recipients,total_sent,total_delivered,total_read,total_failed
        FROM whatsapp_campaigns WHERE tenant_id=:tenant"""),
    "recipients": ("Resultados por destinatário", """SELECT r.id,r.campaign_id,r.phone,r.status,r.sent_at,
        r.delivered_at,r.read_at,r.failed_at,r.provider_message_id FROM whatsapp_campaign_recipients r
        JOIN whatsapp_campaigns c ON c.id=r.campaign_id WHERE c.tenant_id=:tenant"""),
    "templates": ("Modelos", """SELECT id,name,provider_id,category,language,status,body_text
        FROM whatsapp_message_templates WHERE tenant_id=:tenant"""),
    "flows": ("Fluxos", "SELECT id,name,is_active,published_version_id FROM flows WHERE tenant_id=:tenant"),
    "versions": ("Versões de fluxo", """SELECT v.id,v.flow_id,v.version,v.snapshot,v.nodes,v.edges
        FROM flow_versions v JOIN flows f ON f.id=v.flow_id WHERE f.tenant_id=:tenant
        AND (v.tenant_id IS NULL OR v.tenant_id=f.tenant_id)"""),
}


class Limit(Exception):
    pass


def enabled(tenant):
    return str(tenant) in os.getenv("WAZZA_EXPORT_SYNTHETIC", "").split(",")


def grant(db, args):
    if not enabled(args["tenant"]):
        return None
    return db.scalar(text("""
        SELECT g.revision FROM inbox_export_grants g JOIN tenant_users u ON u.id=g.actor AND u.tenant_id=g.tenant_id
        WHERE g.tenant_id=:tenant AND g.actor=:actor AND NOT g.revoked AND u.role='owner' AND u.status='active'
        FOR SHARE OF g,u
    """), args)


def log(db, args, event):
    db.execute(text("INSERT INTO inbox_export_log(tenant_id,operation,actor,event) VALUES(:tenant,:op,:actor,:event)"),
               dict(**args, event=event))


def encode(value):
    return json.dumps(value, default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def digest(raw):
    return sha256(raw).hexdigest()


def approved(row, proof):
    return bool(proof and digest(encode(row)) == proof["approved_sha256"])


def build(db, args):
    count = used = 0
    files, dictionary, problems, messages = {}, {}, [], {}
    def add(name, raw):
        nonlocal used
        used += len(raw)
        if used > MAX_BYTES:
            raise Limit()
        files[name] = raw

    for name, (title, query) in DATASETS.items():
        # Stream rows in a repeatable snapshot. Avoid unbounded materialization of JSON/large strings.
        rows = db.execute(text(f"""
            SELECT d.id, CASE WHEN pg_column_size(d)<=262144 THEN to_jsonb(d) END AS payload,
                r.approved_sha256,r.objects
            FROM ({query}) d LEFT JOIN inbox_export_review r ON r.tenant_id=:tenant
                AND r.dataset=:dataset AND r.row_id=d.id::text
            ORDER BY d.id LIMIT :cap
        """).execution_options(stream_results=True, max_row_buffer=10),
            dict(**args, dataset=name, cap=MAX_ROWS-count+1)).mappings()
        data = BytesIO()
        with rows:
            for row in rows:
                count += 1
                if count > MAX_ROWS or row["payload"] is None:
                    raise Limit()
                key = str(row["id"])
                if not approved(row["payload"], row):
                    problems.append([name, key, "review_required"])
                    continue
                if name == "messages":
                    messages[key] = row["objects"]
                data.write(encode(row["payload"])+b"\n")
                if used+data.tell()>MAX_BYTES:
                    raise Limit()
        add(name+".jsonl", data.getvalue())
        dictionary[name] = dict(description=title, fields=list(db.execute(text(
            f"SELECT * FROM ({query}) keys LIMIT 0"), args).keys()))
    objects = []
    with db.execute(text("""
        SELECT o.object_id,o.message_id,o.sha256,o.content FROM inbox_export_objects o
        JOIN messages m ON m.tenant_id=o.tenant_id AND m.id=o.message_id
        WHERE o.tenant_id=:tenant ORDER BY o.object_id LIMIT :cap
    """).execution_options(stream_results=True, max_row_buffer=1), dict(**args, cap=MAX_OBJECTS+1)) as rows:
        for r in rows:
            key = str(r.message_id)
            if len(objects)>=MAX_OBJECTS:
                raise Limit()
            path = f"objects/{key}/{r.object_id}.bin"
            state = "included"
            if not messages.get(key) or messages[key] < 1:
                state = "unverified_index"
            else:
                messages[key] -= 1
                if r.content is None:
                    state = "missing"
                elif digest(r.content) != r.sha256:
                    state = "mismatch"
                else:
                    add(path, bytes(r.content))
            if state != "included":
                problems.append(["objects", str(r.object_id), state])
            objects.append(dict(message=key, object=r.object_id, path=path if state=="included" else None, state=state))
    for key, n in messages.items():
        if n is None or n:
            problems.append(["messages",key,"unverified_inventory" if n is None else "missing_index"])
    add("dictionary.json", encode(dictionary))
    manifest = dict(scope="reviewed_synthetic_inbox", tenant=args["tenant"], operation=args["op"],
                    snapshot=db.scalar(text("SELECT transaction_timestamp()")), complete_in_scope=not problems,
                    issues=problems, objects=objects,
                    files={k:dict(sha256=digest(v),size=len(v)) for k,v in files.items()})
    add("manifest.json", encode(manifest))
    buf = BytesIO()
    with ZipFile(buf,"w",compression=ZIP_DEFLATED) as z:
        for name, raw in files.items():
            z.writestr(name,raw)
    return buf.getvalue(), len(problems)


def cipher():
    return Fernet(os.environ["WAZZA_EXPORT_KEY"].encode())


def generate(tenant, operation):
    args = dict(tenant=tenant, op=operation)
    with SessionLocal.begin() as db:
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        db.execute(text("SET LOCAL statement_timeout='12s'"))
        job = db.execute(text("""SELECT actor,revision,multipart FROM inbox_export_jobs
            WHERE tenant_id=:tenant AND operation=:op AND state='pending' AND expires_at>clock_timestamp()
            FOR UPDATE SKIP LOCKED"""), args).one_or_none()
        if not job:
            return
        args.update(actor=job.actor)
        state = "revoked"
        raw = issues = None
        if grant(db,args)==job.revision:
            try:
                with db.begin_nested():
                    if job.multipart:
                        from app.services import export_multipart
                        raw, issues = export_multipart.build(db, args)
                    else:
                        raw, issues = build(db, args)
                state = "partial" if issues else "ready"
            except Limit:
                state = "limit"
        saved = db.scalar(text("""UPDATE inbox_export_jobs SET state=:state,issues=:issues,sealed=:sealed,digest=:digest
            WHERE tenant_id=:tenant AND operation=:op AND expires_at>clock_timestamp() RETURNING operation"""),
            dict(**args, state=state, issues=issues, sealed=cipher().encrypt(raw) if raw else None,
                 digest=digest(raw) if raw else None))
        if not saved:
            db.rollback()
            return
        log(db,args,state)


def expire():
    with SessionLocal.begin() as db:
        for row in db.execute(text("""UPDATE inbox_export_jobs SET sealed=NULL,state='expired'
            WHERE expires_at<=clock_timestamp() AND state IN ('pending','ready','partial')
            RETURNING tenant_id AS tenant,operation AS op,actor""")).mappings():
            log(db,dict(row),"expired")
