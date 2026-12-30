"""Single REPEATABLE READ snapshot. Only bounded, sealed parts leave the worker."""
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import text

from app.services.tenant_export import DATASETS, Limit, approved, cipher, digest, encode

PAGE = 1024 * 1024
MAX_PARTS = 4096
MAX_TOTAL = 512 * PAGE
MAX_INDEX = 4 * PAGE
MAX_ATTACHMENTS = 5000
MAX_ROWS = 500000
MAX_ISSUES = 4096


def proof(challenge, raw):
    return digest(str(challenge).encode("ascii") + b"\n" + raw)


def inventory(rows):
    return digest(encode([[str(r.object_id), r.sha256, r.size] for r in rows]))


def pages(data):
    for offset in range(0, len(data), PAGE):
        yield data[offset:offset + PAGE]


class Archive:
    def __init__(self, db, args):
        self.db, self.args, self.box = db, args, cipher()
        self.parts, self.objects, self.issues = [], [], []
        self.used = 0

    def put(self, data, **meta):
        if not data or len(data) > PAGE or len(self.parts) >= MAX_PARTS or self.used + len(data) > MAX_TOTAL:
            raise Limit
        number = len(self.parts) + 1
        challenge = uuid4()
        fingerprint = digest(data)
        self.db.execute(text("""
            INSERT INTO inbox_export_parts(tenant_id,operation,ordinal,bytes,digest,challenge,proof,sealed)
            VALUES(:tenant,:op,:number,:size,:digest,:challenge,:proof,:sealed)
        """), dict(**self.args, number=number, size=len(data), digest=fingerprint,
                   challenge=challenge, proof=proof(challenge, data), sealed=self.box.encrypt(data)))
        self.parts.append(dict(number=number, size=len(data), sha256=fingerprint, **meta))
        self.used += len(data)
        return number

    def problem(self, **detail):
        if len(self.issues) >= MAX_ISSUES:
            raise Limit
        self.issues.append(detail)

    def chunks(self, row):
        args = dict(**self.args, msg=row.message_id, obj=row.object_id)
        if not row.segmented_bytes:
            data = self.db.scalar(text("""SELECT content FROM inbox_export_objects
                WHERE tenant_id=:tenant AND message_id=:msg AND object_id=:obj"""), args)
            if data:
                yield from pages(bytes(data))
            return
        with self.db.execute(text("""SELECT ordinal,content FROM inbox_export_segments
                WHERE tenant_id=:tenant AND message_id=:msg AND object_id=:obj ORDER BY ordinal
            """).execution_options(stream_results=True, max_row_buffer=1), args) as cursor:
            for expected, chunk in enumerate(cursor, 1):
                if chunk.ordinal != expected:
                    return
                yield bytes(chunk.content)

    def attachments(self, message, expected, approved_index):
        rows = self.db.execute(text("""
            SELECT message_id,object_id,sha256,segmented_bytes,
                   coalesce(segmented_bytes,octet_length(content)) AS size
            FROM inbox_export_objects WHERE tenant_id=:tenant AND message_id=:msg ORDER BY object_id LIMIT 51
        """), dict(**self.args, msg=message)).all()
        if len(rows) > 50 or len(self.objects) + len(rows) > MAX_ATTACHMENTS:
            raise Limit
        verified = expected == len(rows) and (not rows or approved_index == inventory(rows))
        if not verified:
            self.problem(dataset="messages", id=message, issue="inventory_not_matched",
                         expected=expected, observed=len(rows))
        for row in rows:
            info = dict(message=message, object=row.object_id, parts=[], state="unreviewed")
            self.objects.append(info)
            if not verified:
                continue
            # Validate the entire object before exposing any segment, in this same snapshot.
            h, size = sha256(), 0
            for piece in self.chunks(row):
                h.update(piece)
                size += len(piece)
            if not size or size != row.size or h.hexdigest() != row.sha256:
                info["state"] = "missing" if not size else "mismatch"
                self.problem(dataset="objects", id=row.object_id, message=message, issue=info["state"])
                continue
            info.update(size=size, sha256=row.sha256, state="included")
            for index, piece in enumerate(self.chunks(row), 1):
                info["parts"].append(self.put(piece, dataset="objects", message=message,
                                              object=row.object_id, segment=index))

    def table(self, name, title, query):
        count = self.db.scalar(text(f"SELECT count(*) FROM ({query}) d"), self.args)
        fields = list(self.db.execute(text(f"SELECT * FROM ({query}) d LIMIT 0"), self.args).keys())
        if count > MAX_ROWS:
            raise Limit
        result = dict(description=title, fields=fields, source=count, exported=0, excluded=0, parts=[])
        buf = bytearray()
        ids = []
        def flush():
            if ids:
                result["parts"].append(self.put(bytes(buf), dataset=name, rows=len(ids), first=ids[0], last=ids[-1]))
                buf.clear()
                ids.clear()
        sql = text(f"""
            SELECT d.id,CASE WHEN octet_length(to_jsonb(d)::text)<=:page THEN to_jsonb(d) END AS payload,
                   r.approved_sha256,r.objects,r.object_manifest_sha256,
                   {"EXISTS(SELECT 1 FROM inbox_export_objects o WHERE o.tenant_id=:tenant AND o.message_id=d.id)" if name=="messages" else "false"} AS has_files
            FROM ({query}) d LEFT JOIN LATERAL (
                SELECT approved_sha256,objects,object_manifest_sha256 FROM inbox_export_review
                WHERE tenant_id=:tenant AND dataset=:dataset AND row_id=d.id::text LIMIT 1
            ) r ON true
            ORDER BY d.id
        """).execution_options(stream_results=True, max_row_buffer=8)
        with self.db.execute(sql, dict(**self.args, dataset=name, page=PAGE)) as rows:
            for row in rows.mappings():
                key = str(row["id"])
                if row.payload is None or not approved(row.payload, row):
                    self.problem(dataset=name, id=key, issue="row_limit" if row.payload is None else "review_required")
                    result["excluded"] += 1
                    continue
                raw = encode(row.payload) + b"\n"
                if len(buf) + len(raw) > PAGE or len(ids) >= 2000:
                    flush()
                buf.extend(raw)
                ids.append(key)
                result["exported"] += 1
                if name == "messages" and (row.has_files or row.objects != 0):
                    self.attachments(key, row.objects, row.object_manifest_sha256)
        flush()
        if result["exported"] + result["excluded"] != count:
            raise ValueError("export_count_mismatch")
        return result


def build(db, args):
    archive = Archive(db, args)
    snapshot = db.scalar(text("SELECT transaction_timestamp()"))
    tables = {name:archive.table(name, *spec) for name, spec in DATASETS.items()}
    source = db.scalar(text("SELECT count(*) FROM inbox_export_objects WHERE tenant_id=:tenant"), args)
    included = sum(i["state"] == "included" for i in archive.objects)
    if source != len(archive.objects):
        archive.problem(dataset="objects", issue="unmatched_parent", count=source-len(archive.objects))
    index = dict(format="wazza-jsonl-2", tenant=args["tenant"], operation=args["op"],
                 scope="reviewed_synthetic_inbox", snapshot=snapshot, tables=tables, parts=archive.parts,
                 attachments=archive.objects, object_counts=dict(source=source, included=included, excluded=source-included),
                 complete_in_scope=not archive.issues, issues=archive.issues, size=archive.used,
                 excludes=["unreviewed fields", "credentials", "unindexed media", "external systems"])
    data = encode(index)
    if len(data) > MAX_INDEX:
        raise Limit
    return data, len(archive.issues)
