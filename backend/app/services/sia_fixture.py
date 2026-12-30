"""Local synthetic contract only. No SIA dialect, real identifier or recipient."""
import csv
import hashlib
import io
import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from uuid import UUID
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from redis.exceptions import RedisError
from sqlalchemy import text

from app.core.redis_client import get_redis_client

MAX_BYTES = 128 * 1024
MAX_ROWS = 500
FIELDS = {"bill","holder","due","cents"}


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant: UUID
    contract: UUID
    operators: set[UUID] = Field(min_length=1)
    zone: str
    holidays: set[date]
    retention: int = Field(default=5, ge=5, le=10)
    delimiter: str = ";"
    columns: dict[str,str]

    def check(self):
        if (self.delimiter not in (";",",","\t") or set(self.columns)!=FIELDS
                or len(set(self.columns.values()))!=4
                or not all(re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,39}", v) for v in self.columns.values())
                or not self.zone.startswith("America/")):
            raise ValueError
        ZoneInfo(self.zone)
        return self

    @property
    def scope(self):
        return dict(tenant=self.tenant, contract=self.contract)


def profiles():
    if os.getenv("WAZZA_SIA_MODE") != "synthetic":
        return []
    try:
        items = [Profile.model_validate(row).check() for row in json.loads(os.environ["SIA_DEMO_PROFILES"])]
        if len({(p.tenant,p.contract) for p in items}) != len(items):
            raise ValueError
        return items
    except (KeyError, ValueError, TypeError, ValidationError):
        return []


def profile(tenant, contract, operator=None):
    for p in profiles():
        if p.tenant == tenant and p.contract == contract and (operator is None or operator in p.operators):
            return p
    raise HTTPException(404, "Contrato indisponível")


def cipher():
    try:
        return Fernet(os.environ["SIA_DEMO_DATA_KEY"].encode())
    except (KeyError, ValueError, TypeError):
        raise HTTPException(503, "Custódia indisponível") from None


def parse(raw, p):
    if not raw or len(raw)>MAX_BYTES:
        raise HTTPException(413, "Arquivo vazio ou acima de 128 KiB")
    rows = {}
    number = 1
    try:
        lines = csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), delimiter=p.delimiter, strict=True)
        header = next(lines)
        if len(header)!=4 or set(header)!=set(p.columns.values()):
            raise ValueError
        for number, row in enumerate(lines, 2):
            if number>MAX_ROWS+1 or len(row)!=4 or any(len(x)>40 or not x for x in row):
                raise ValueError
            cells = dict(zip(header,row))
            fields = {key:cells[col] for key,col in p.columns.items()}
            bill,holder = UUID(fields["bill"]),UUID(fields["holder"])
            due = date.fromisoformat(fields["due"])
            if (bill in rows or bill.version!=4 or holder.version!=4 or fields["bill"]!=str(bill)
                    or fields["holder"]!=str(holder) or str(due)!=fields["due"]
                    or not re.fullmatch("[1-9][0-9]{0,11}",fields["cents"])):
                raise ValueError
            rows[bill] = dict(holder=holder, due=str(due), cents=int(fields["cents"]))
        if not rows:
            raise ValueError
        return rows
    except (ValueError, UnicodeError, StopIteration, csv.Error):
        raise HTTPException(422,f"Arquivo recusado. Confira o registro {number} e o mapeamento.") from None


def seal(p, bill, row):
    return cipher().encrypt(json.dumps(dict(**p.scope,bill=bill,**row), default=str).encode()).decode()


def detail(p, row):
    try:
        data = json.loads(cipher().decrypt(row.sealed.encode()))
        if any(data[k]!=str(v) for k,v in dict(**p.scope,bill=row.bill,holder=row.holder).items()):
            raise ValueError
        return dict(due=data["due"], cents=data["cents"])
    except (InvalidToken, KeyError, ValueError):
        raise HTTPException(503, "Registro sem integridade comprovada") from None


def allowed(p, instant, due, previous):
    local = instant.astimezone(ZoneInfo(p.zone))
    return (local.weekday()<5 and local.date() not in p.holidays and 8<=local.hour<20
            and due<local.date() and (previous is None or instant-previous>=timedelta(days=7)))


def audit(db, p, event, *, actor=None, handle=None, operation=None, total=1):
    db.execute(text("""
        INSERT INTO sia_demo_audit(tenant_id,contract,actor,handle,operation,event,total,recorded_at,keep_until)
        VALUES (:tenant,:contract,:actor,:handle,:op,:event,:total,statement_timestamp(),
                statement_timestamp()+make_interval(years=>:years))
    """), dict(**p.scope, actor=actor,handle=handle,op=operation,event=event,total=total,years=p.retention))


def proof(header, action):
    # Only the isolated test identity/settlement service issues these opaque references.
    # No API for minting evidence, and no proof or raw bill in a query parameter.
    invalid = HTTPException(401, "Comprovação indisponível")
    if not isinstance(header,str) or not re.fullmatch("Bearer [A-Za-z0-9_-]{43}",header):
        raise invalid
    source = "ledger" if action in ("settled","cancelled") else "holder"
    key = "sia-demo:"+source+":"+hashlib.sha256(header[7:].encode()).hexdigest()
    try:
        evidence = json.loads(get_redis_client().getdel(key) or "{}")
        issued = datetime.fromtimestamp(evidence["issued"],timezone.utc)
        if (evidence["action"] != action or evidence["source"] != source
                or not timedelta(0)<=datetime.now(timezone.utc)-issued<timedelta(seconds=90)):
            raise invalid
        return (profile(UUID(evidence["tenant"]),UUID(evidence["contract"])), UUID(evidence["bill"]),
                UUID(evidence["holder"]), issued)
    except (ValueError, KeyError, TypeError, OverflowError, OSError, AttributeError):
        raise invalid from None
    except RedisError:
        raise HTTPException(503, "Validação temporariamente indisponível") from None
