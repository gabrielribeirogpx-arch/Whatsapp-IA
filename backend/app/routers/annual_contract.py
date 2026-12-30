"""Owner-managed, immutable annual items. No payment or outbound notification."""
import csv
import json
from datetime import date
from decimal import Decimal
from io import StringIO
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.database import get_db
from app.routers.contract_usage import owner, month
from app.services import annual_meter as annual, contract_meter

router = APIRouter(prefix="/inbox/contract/annual", tags=["inbox"])
Item = Literal["utility", "marketing", "service"]
Action = Literal["guide", "menu", "away", "resume", "survey", "campaign_demo"]
REF = r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,59}$"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LineItem(Strict):
    item: Item
    actions: list[Action] = Field(max_length=5)
    base: int = Field(strict=True, ge=1, le=100000000)
    reserve: int = Field(strict=True, ge=0, le=100000000)
    price: Decimal = Field(ge=0, max_digits=15, decimal_places=6)
    allowance: dict[str, Annotated[int, Field(strict=True)]] = Field(default_factory=dict, max_length=100)


class Plan(Strict):
    contract: str = Field(pattern=REF)
    start: date
    items: list[LineItem] = Field(min_length=1, max_length=3)

    @model_validator(mode="after")
    def validate_scope(self):
        actions = [act for row in self.items for act in row.actions]
        if (self.start.day != 1 or len(actions) != len(set(actions))
                or len(self.items) != len({r.item for r in self.items})
                or any(("resume" in r.actions or "campaign_demo" in r.actions) and r.item != "utility" for r in self.items)
                or any(not 0 <= count <= 100000000 for r in self.items for count in r.allowance.values())):
            raise ValueError("Plano inválido ou sobreposição de ações")
        return self


class Reference(Strict):
    start: date
    contract: str = Field(pattern=REF)
    item: Item
    reference: str = Field(pattern=REF)


class Grant(Reference):
    tier: Literal["reserve", "addendum"]
    units: int = Field(strict=True, ge=1, le=100000000)


@router.post("", status_code=201)
def configure(body: Plan, actor=Depends(owner), db: Session = Depends(get_db)):
    annual.lock_plan(db, actor.tenant_id)
    args = dict(tenant=actor.tenant_id, actor=actor.id, start=body.start, contract=body.contract)
    if body.start < contract_meter.period(db) or db.scalar(text("""
        SELECT EXISTS(SELECT FROM inbox_annual_items WHERE tenant_id=:tenant
            AND start_month<CAST(:start AS date)+interval '1 year'
            AND start_month+interval '1 year'>:start)
        OR EXISTS(SELECT FROM inbox_contract_terms WHERE tenant_id=:tenant AND category LIKE 'meta.%'
            AND period>=:start)
    """), args):
        raise HTTPException(409, "Período ocupado ou encerrado")
    for row in body.items:
        for line in row.allowance:
            if not db.scalar(text("""
                SELECT 1 FROM tenant_whatsapp_providers WHERE tenant_id=:tenant AND is_active
                AND provider_type='meta_cloud' AND phone_number_id=:line
            """), dict(**args, line=line)):
                raise HTTPException(409, "Linha indisponível")
        db.execute(text("""
            INSERT INTO inbox_annual_items(tenant_id,start_month,item,contract,actions,base_units,
                                           reserve_units,unit_price,allowance,editor)
            VALUES (:tenant,:start,:item,:contract,:actions,:base,:reserve,:price,CAST(:limits AS jsonb),:actor)
        """), dict(**args, **row.model_dump(), limits=json.dumps(row.allowance)))
    db.commit()
    return {"contract": body.contract}


def locked(db, body, actor):
    args = dict(tenant=actor.tenant_id, actor=actor.id, **body.model_dump())
    row = db.execute(text(f"""
        SELECT * FROM inbox_annual_items WHERE {annual.SCOPE} AND contract=:contract FOR UPDATE
    """), args).one_or_none()
    if not row:
        raise HTTPException(404, "Item indisponível")
    return args, row


@router.post("/orders")
def grant(body: Grant, actor=Depends(owner), db: Session = Depends(get_db)):
    args, row = locked(db, body, actor)
    if (contract_meter.period(db) >= body.start.replace(year=body.start.year+1)
            or body.tier == "reserve" and body.units > row.reserve_units):
        raise HTTPException(409, "Verifique o período e o saldo contratual")
    db.execute(text("""
        INSERT INTO inbox_annual_orders(tenant_id,start_month,item,reference,tier,units,editor)
        VALUES (:tenant,:start,:item,:reference,:tier,:units,:actor) ON CONFLICT DO NOTHING
    """), args)
    previous = db.execute(text(f"""
        SELECT units,tier,revoked_at FROM inbox_annual_orders WHERE {annual.SCOPE} AND reference=:reference
    """), args).one()
    if previous.revoked_at or previous.units != body.units or previous.tier != body.tier:
        raise HTTPException(409, "Referência encerrada ou divergente")
    db.commit()
    return {"reference": body.reference, "tier": body.tier}


@router.post("/revoke")
def revoke(body: Reference, actor=Depends(owner), db: Session = Depends(get_db)):
    args, _ = locked(db, body, actor)
    if not db.scalar(text(f"""
        UPDATE inbox_annual_orders SET revoked_at=coalesce(revoked_at,clock_timestamp()),
            revoked_by=coalesce(revoked_by,:actor)
        WHERE {annual.SCOPE} AND reference=:reference RETURNING reference
    """), args):
        raise HTTPException(404, "Autorização indisponível")
    db.commit()
    return {"revoked": True}


@router.get("/events.csv")
def export(period: date, actor=Depends(owner), db: Session = Depends(get_db)):
    rows = db.execute(text(f"""
        SELECT t.contract,e.item,e.source,e.protocol,e.operation,e.provider,e.line,e.reference,
               e.receipt,e.delivered_at,e.billed,e.outcome,
               CASE WHEN e.outcome='paid' THEN t.unit_price ELSE 0 END AS amount
        FROM inbox_annual_events e JOIN inbox_annual_items t USING(tenant_id,start_month,item)
        WHERE tenant_id=:tenant AND {annual.MONTH}=:month ORDER BY e.delivered_at,e.operation LIMIT 100001
    """), dict(tenant=actor.tenant_id, month=month(db,period)))
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(rows.keys())
    for i, row in enumerate(rows):
        if i >= 100000:
            raise HTTPException(409, "Divida o relatório antes da conciliação")
        writer.writerow([("'" + v) if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@"))
                         else v for v in row])
    return Response(output.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition":'attachment; filename="entregas.csv"',"Cache-Control":"no-store"})
