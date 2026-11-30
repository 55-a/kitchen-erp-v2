"""
Деньги закупщика и «повар просит купить» — то, что закупщик раньше вёл в Excel.

    GET    /api/cash?month=2026-11        — на руках, итоги месяца (было / получил / продукты / прочее / осталось)
                                            и все записи месяца по датам
    POST   /api/cash                      — «💵 Получил деньги» (kind=in) или «🧾 Не продукт» (kind=expense)
    DELETE /api/cash/{id}                 — удалить свою ошибочную запись (сегодняшнюю; владелец — любую)
    DELETE /api/purchase/{id}             — удалить ошибочную закупку: остаток склада уменьшается обратно
    GET    /api/requests                  — что просит купить повар (открытые)
    POST   /api/requests/{id}/done        — убрать из списка вручную (купил сам продукт закрывает просьбу сам)
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth import AuthUser, require_roles
from api.database import get_session
from api.models import CashMove, Purchase, ShoppingRequest, Stock
from api.routers.lunch import TASHKENT, local_now, local_today
from api.services import ServiceError, money, qty
from api.units import UnitMismatch, convert

router = APIRouter(prefix="/api", tags=["cash"])

EXPENSE_CATEGORIES = ("carry", "parking", "cleaning", "tools", "taxi", "other")


# ---------------------------------------------------------------- помощники

def _month_bounds(month: str | None) -> tuple[dt.date, dt.date]:
    today = local_today()
    if month:
        try:
            y, m = (int(x) for x in month.split("-"))
            start = dt.date(y, m, 1)
        except (ValueError, TypeError):
            raise ServiceError(400, "bad_month", "Неверный месяц")
    else:
        start = today.replace(day=1)
    end = (start.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
    return start, end


async def _sum_purchases(session: AsyncSession, before: dt.date | None = None, start: dt.date | None = None) -> Decimal:
    q = select(func.coalesce(func.sum(Purchase.total_price), 0))
    if start is not None:
        q = q.where(Purchase.date >= start)
    if before is not None:
        q = q.where(Purchase.date < before)
    return Decimal((await session.execute(q)).scalar() or 0)


async def _sum_cash(session: AsyncSession, kind: str, before: dt.date | None = None, start: dt.date | None = None) -> Decimal:
    q = select(func.coalesce(func.sum(CashMove.amount), 0)).where(CashMove.kind == kind)
    if start is not None:
        q = q.where(CashMove.date >= start)
    if before is not None:
        q = q.where(CashMove.date < before)
    return Decimal((await session.execute(q)).scalar() or 0)


async def balance_on(session: AsyncSession, before: dt.date | None = None) -> Decimal:
    """На руках у закупщика: всё полученное − продукты − прочие расходы (до даты before, не включая)."""
    return (await _sum_cash(session, "in", before) - await _sum_purchases(session, before)
            - await _sum_cash(session, "expense", before))


def _created_today(created_at: dt.datetime | None) -> bool:
    if created_at is None:
        return False
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=dt.timezone.utc)
    return created_at.astimezone(TASHKENT).date() == local_today()


def can_delete(user: AuthUser, created_by: int | None, created_at: dt.datetime | None) -> bool:
    """Защита от ошибок: свою запись можно удалить в тот же день; владелец может удалить любую."""
    if user.is_owner_account:
        return True
    return created_by == user.telegram_id and _created_today(created_at)


def _check_date(user: AuthUser, day: dt.date) -> None:
    today = local_today()
    if day > today:
        raise ServiceError(400, "date_in_future", "Дата ещё не наступила")
    if not user.is_owner_account and day < today - dt.timedelta(days=7):
        raise ServiceError(400, "date_too_old", "Старше недели — попросите владельца")


async def close_requests(session: AsyncSession, product: Stock) -> int:
    """Купили продукт — просьбы повара про него закрываются сами."""
    rows = (await session.execute(select(ShoppingRequest).where(
        ShoppingRequest.done_at.is_(None),
        (ShoppingRequest.product_id == product.id) | (func.lower(ShoppingRequest.name) == product.name.lower()),
    ))).scalars().all()
    for r in rows:
        r.done_at = local_now()
    return len(rows)


# ---------------------------------------------------------------- деньги

class CashIn(BaseModel):
    kind: str = Field(pattern="^(in|expense)$")
    amount: Decimal = Field(gt=0, le=Decimal("10000000000"))
    category: str | None = Field(None, max_length=30)
    note: str | None = Field(None, max_length=255)
    date: dt.date | None = None


@router.get("/cash")
async def get_cash(
    month: str | None = Query(None, pattern=r"^\d{4}-\d{2}$"),
    user: AuthUser = Depends(require_roles("purchaser")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    start, end = _month_bounds(month)
    start_balance = await balance_on(session, start)
    received = await _sum_cash(session, "in", end, start)
    purchases = await _sum_purchases(session, end, start)
    expenses = await _sum_cash(session, "expense", end, start)

    items = []
    for p in (await session.execute(select(Purchase).where(Purchase.date >= start, Purchase.date < end))).scalars():
        items.append({"type": "purchase", "id": p.id, "date": p.date.isoformat(), "title": p.product_name,
                      "quantity": qty(p.quantity), "unit": p.unit, "amount": money(p.total_price),
                      "can_delete": can_delete(user, p.created_by, p.created_at), "_t": p.created_at})
    for c in (await session.execute(select(CashMove).where(CashMove.date >= start, CashMove.date < end))).scalars():
        items.append({"type": c.kind, "id": c.id, "date": c.date.isoformat(), "title": c.note or "",
                      "category": c.category, "amount": money(c.amount),
                      "can_delete": can_delete(user, c.created_by, c.created_at), "_t": c.created_at})
    epoch = dt.datetime.min.replace(tzinfo=dt.timezone.utc)
    items.sort(key=lambda i: (i["date"], i["_t"] or epoch, i["id"]), reverse=True)
    for i in items:
        i.pop("_t")

    return {
        "month": start.strftime("%Y-%m"),
        "balance": money(await balance_on(session)),
        "start_balance": money(start_balance),
        "received": money(received),
        "purchases": money(purchases),
        "expenses": money(expenses),
        "end_balance": money(start_balance + received - purchases - expenses),
        "today": local_today().isoformat(),
        "items": items,
    }


@router.post("/cash", status_code=201)
async def post_cash(
    body: CashIn,
    user: AuthUser = Depends(require_roles("purchaser")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    day = body.date or local_today()
    _check_date(user, day)
    note = " ".join((body.note or "").split())[:255] or None
    category = None
    if body.kind == "expense":
        category = body.category if body.category in EXPENSE_CATEGORIES else "other"
        if category == "other" and not note:
            raise ServiceError(400, "note_required", "Напишите, на что потратили")
    row = CashMove(kind=body.kind, amount=body.amount, category=category, note=note, date=day,
                   created_by=user.telegram_id)
    session.add(row)
    await session.commit()
    return {"id": row.id, "balance": money(await balance_on(session))}


@router.delete("/cash/{move_id}")
async def delete_cash(
    move_id: int,
    user: AuthUser = Depends(require_roles("purchaser")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await session.get(CashMove, move_id)
    if row is None:
        raise ServiceError(404, "not_found", "Запись не найдена")
    if not can_delete(user, row.created_by, row.created_at):
        raise ServiceError(403, "delete_not_allowed", "Удалить можно только свою сегодняшнюю запись")
    await session.delete(row)
    await session.commit()
    return {"deleted": move_id, "balance": money(await balance_on(session))}


@router.delete("/purchase/{purchase_id}")
async def delete_purchase(
    purchase_id: int,
    user: AuthUser = Depends(require_roles("purchaser")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Ошибочная закупка: удаляем и возвращаем остаток склада как было (цену не трогаем)."""
    row = await session.get(Purchase, purchase_id)
    if row is None:
        raise ServiceError(404, "not_found", "Запись не найдена")
    if not can_delete(user, row.created_by, row.created_at):
        raise ServiceError(403, "delete_not_allowed", "Удалить можно только свою сегодняшнюю запись")
    product = await session.get(Stock, row.product_id) if row.product_id else None
    if product is not None:
        try:
            product.quantity = Decimal(product.quantity or 0) - convert(Decimal(row.quantity), row.unit, product.unit)
        except UnitMismatch:
            pass
    await session.delete(row)
    await session.commit()
    return {"deleted": purchase_id, "balance": money(await balance_on(session))}


# ---------------------------------------------------------------- повар просит

@router.get("/requests")
async def list_requests(
    user: AuthUser = Depends(require_roles("purchaser")),
    session: AsyncSession = Depends(get_session),
) -> list[dict]:
    rows = (await session.execute(select(ShoppingRequest).where(ShoppingRequest.done_at.is_(None))
                                  .order_by(ShoppingRequest.created_at, ShoppingRequest.id))).scalars().all()
    return [{"id": r.id, "name": r.name, "product_id": r.product_id,
             "created_at": r.created_at.isoformat() if r.created_at else None} for r in rows]


@router.post("/requests/{request_id}/done")
async def done_request(
    request_id: int,
    user: AuthUser = Depends(require_roles("purchaser")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await session.get(ShoppingRequest, request_id)
    if row is None:
        raise ServiceError(404, "not_found", "Запись не найдена")
    row.done_at = row.done_at or local_now()
    await session.commit()
    return {"id": request_id, "done": True}
