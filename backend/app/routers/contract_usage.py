"""Owner-configured pilot limits and content-free reconciliation."""
import csv
from datetime import date
from decimal import Decimal
from io import StringIO

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.database import get_db
from app.routers import sector_inbox
from app.services import contract_meter as meter

router = APIRouter(prefix="/inbox/contract", tags=["inbox"])


def owner(actor=Depends(sector_inbox.operator)):
    if actor.role != "owner" or not meter.enabled(actor.tenant_id):
        raise HTTPException(403, "Gestão de consumo indisponível")
    return actor


class Limit(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    period: date
    category: str
    contract: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,59}$")
    units: int = Field(strict=True, ge=1, le=100000000)


class Rate(Limit):
    price: Decimal = Field(ge=0, max_digits=15, decimal_places=6)
    unit: str = Field(pattern=r"^[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ0-9 _-]{0,47}$")


class Order(Limit):
    reference: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,59}$")


def params(db, actor, body):
    if body.period.day != 1 or body.period < meter.period(db) or body.category not in meter.CATEGORIES:
        raise HTTPException(422, "Rubrica inválida ou período encerrado")
    return dict(body.model_dump(), actor=actor.id, tenant=actor.tenant_id)


@router.post("/rates", status_code=201)
def create(body: Rate, actor=Depends(owner), db: Session = Depends(get_db)):
    args = params(db,actor,body)
    if body.category.startswith("meta."):
        from app.services.annual_meter import lock_plan
        lock_plan(db, actor.tenant_id)
        if db.scalar(text("SELECT 1 FROM inbox_annual_items WHERE tenant_id=:tenant AND start_month<=:period LIMIT 1"), args):
            raise HTTPException(409, "Use o contrato anual")
    saved = db.scalar(text("""
        INSERT INTO inbox_contract_terms(tenant_id,period,category,contract,base_units,unit_price,unit,editor)
        VALUES(:tenant,:period,:category,:contract,:units,:price,:unit,:actor)
        ON CONFLICT DO NOTHING RETURNING contract
    """), args)
    if not saved:
        raise HTTPException(409, "Rubrica já configurada. Use uma OS para ampliar a cota.")
    db.commit()
    return {"contract": saved}


@router.post("/orders")
def authorize(body: Order, actor=Depends(owner), db: Session = Depends(get_db)):
    args = params(db,actor,body)
    term = db.scalar(text("""
        SELECT contract FROM inbox_contract_terms
        WHERE tenant_id=:tenant AND period=:period AND category=:category AND contract=:contract FOR UPDATE
    """), args)
    if not term:
        raise HTTPException(404, "Rubrica indisponível")
    saved = db.scalar(text("""
        INSERT INTO inbox_contract_orders(tenant_id,period,category,order_ref,authorized_by,extra)
        VALUES(:tenant,:period,:category,:reference,:actor,:units)
        ON CONFLICT DO NOTHING RETURNING extra
    """), args)
    if saved is None:
        before = db.scalar(text("""
            SELECT extra FROM inbox_contract_orders WHERE tenant_id=:tenant AND period=:period
                AND category=:category AND order_ref=:reference
        """), args)
        if before != body.units:
            raise HTTPException(409, "OS divergente")
    db.commit()
    return {"reference": body.reference, "units": body.units}


def month(db, value):
    if value and value.day != 1:
        raise HTTPException(422, "Use o primeiro dia do mês")
    return value or meter.period(db)


@router.get("")
def report(period: date | None = None, actor=Depends(owner), db: Session = Depends(get_db)):
    from app.services.annual_meter import overview
    period = month(db,period)
    return dict(meter.summary(db, actor.tenant_id, period), annual=overview(db, actor.tenant_id, period))


@router.get("/events.csv")
def export(period: date | None = None, actor=Depends(owner), db: Session = Depends(get_db)):
    rows = db.execute(text(f"""
        WITH events AS ({meter.EVENTS})
        SELECT t.contract,t.period,e.category,t.unit,e.operation,e.protocol,e.provider,e.line,
               e.reserved_at,e.outcome,t.unit_price,CASE WHEN e.outcome='confirmed' THEN t.unit_price END estimate,
               CASE WHEN e.category='ai.guidance' THEN 0 END AS repasse_ia
        FROM events e JOIN inbox_contract_terms t ON t.tenant_id=:tenant AND t.period=:month AND e.category=t.category
        ORDER BY e.reserved_at,e.operation LIMIT 10001
    """), dict(tenant=actor.tenant_id, month=month(db,period)))
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(rows.keys())
    for i,row in enumerate(rows):
        if i>=10000:
            raise HTTPException(409, "Exportação acima de dez mil registros")
        writer.writerow([("'" + v) if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")) else v
                         for v in row])
    return Response(output.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition":'attachment; filename="consumo.csv"',"Cache-Control":"no-store"})
