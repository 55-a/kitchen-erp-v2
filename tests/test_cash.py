"""Деньги закупщика (получил / продукты / прочее / на руках), удаление ошибок и «повар просит купить»."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from api.main import app
from api.models import CashMove, Purchase, Stock, User
from api.routers import lunch
from tests.conftest import COOK_ID, OWNER_ID, PURCHASER_ID, auth_headers

pytestmark = pytest.mark.asyncio(loop_scope="session")

TODAY = dt.datetime.now(lunch.TASHKENT).date()   # «сегодня» по Ташкенту — как считает сервер


@pytest_asyncio.fixture(loop_scope="session")
async def api(db):
    async with db() as s:
        s.add_all([
            User(telegram_id=OWNER_ID, role="owner", language="ru"),
            User(telegram_id=COOK_ID, role="cook", language="ru"),
            User(telegram_id=PURCHASER_ID, role="purchaser", language="ru"),
            Stock(name="Мясо (говядина)", unit="kg", quantity=Decimal("0"), price_per_unit=Decimal("100000")),
            Stock(name="Лук", unit="kg", quantity=Decimal("0"), price_per_unit=Decimal("5000")),
            # Ноябрь из Excel: остаток на начало и прочий расход
            CashMove(kind="in", amount=Decimal("870000"), note="Остаток", date=dt.date(2026, 11, 1)),
            CashMove(kind="in", amount=Decimal("5000000"), note="Fayzxon", date=dt.date(2026, 11, 6)),
            CashMove(kind="expense", amount=Decimal("30000"), category="carry", note="Arava", date=dt.date(2026, 11, 6)),
        ])
        await s.flush()
        meat = (await s.execute(select(Stock).where(Stock.name == "Мясо (говядина)"))).scalar_one()
        s.add(Purchase(product_id=meat.id, product_name=meat.name, quantity=Decimal("20"), unit="kg",
                       total_price=Decimal("2000000"), date=dt.date(2026, 11, 6)))
        await s.commit()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def test_balance_like_excel(api):
    h = auth_headers(PURCHASER_ID)
    r = await api.get("/api/cash", params={"month": "2026-11"}, headers=h)
    assert r.status_code == 200, r.text
    d = r.json()
    assert (d["start_balance"], d["received"], d["purchases"], d["expenses"]) == (0, 5870000, 2000000, 30000)
    assert d["end_balance"] == d["balance"] == 3840000
    assert sorted(i["type"] for i in d["items"]) == ["expense", "in", "in", "purchase"]
    assert d["items"][-1]["date"] == "2026-11-01"                 # новые сверху
    assert not any(i["can_delete"] for i in d["items"])          # чужие старые записи закупщик не удаляет

    r = await api.post("/api/cash", json={"kind": "in", "amount": 1000000, "note": "Shaxnoza opa"}, headers=h)
    assert r.status_code == 201 and r.json()["balance"] == 4840000
    dec = (await api.get("/api/cash", params={"month": "2099-01"}, headers=h)).json()
    assert dec["start_balance"] == 4840000 and dec["items"] == []

    # «Другое» без пояснения не принимаем, категорию «такси» — да
    r = await api.post("/api/cash", json={"kind": "expense", "amount": 20000, "category": "other"}, headers=h)
    assert r.status_code == 400 and r.json()["detail"]["code"] == "note_required"
    r = await api.post("/api/cash", json={"kind": "expense", "amount": 20000, "category": "taxi"}, headers=h)
    assert r.status_code == 201 and r.json()["balance"] == 4820000


async def test_purchase_and_undo(api, db):
    h = auth_headers(PURCHASER_ID)
    async with db() as s:
        onion = (await s.execute(select(Stock).where(Stock.name == "Лук"))).scalar_one()
    r = await api.post("/api/purchase", json={"product_id": onion.id, "quantity": 40, "total_price": 225000}, headers=h)
    assert r.status_code == 201, r.text
    assert r.json()["date"] == TODAY.isoformat()
    d = (await api.get("/api/cash", headers=h)).json()
    mine = [i for i in d["items"] if i["can_delete"]]
    assert [(i["title"], i["amount"]) for i in mine] == [("Лук", 225000)]

    r = await api.delete(f"/api/purchase/{mine[0]['id']}", headers=h)
    assert r.status_code == 200
    async with db() as s:
        assert (await s.execute(select(Stock.quantity).where(Stock.name == "Лук"))).scalar_one() == 0

    # Старше недели и будущие даты закупщику нельзя
    r = await api.post("/api/purchase", json={"product_id": onion.id, "quantity": 1, "total_price": 5000,
                                              "date": "2026-11-01"}, headers=h)
    assert r.status_code == 400 and r.json()["detail"]["code"] == "date_too_old"
    r = await api.post("/api/cash", json={"kind": "in", "amount": 5, "date": (TODAY + dt.timedelta(days=5)).isoformat()}, headers=h)
    assert r.status_code == 400 and r.json()["detail"]["code"] == "date_in_future"


async def test_cook_request_closes_after_purchase(api, db):
    r = await api.post("/api/cook/shortage", json={"items": ["лук", "Соль"]}, headers=auth_headers(COOK_ID))
    assert r.status_code == 200
    await api.post("/api/cook/shortage", json={"items": ["Лук"]}, headers=auth_headers(COOK_ID))   # без повторов
    h = auth_headers(PURCHASER_ID)
    reqs = (await api.get("/api/requests", headers=h)).json()
    assert [x["name"] for x in reqs] == ["лук", "Соль"] and reqs[0]["product_id"] and reqs[1]["product_id"] is None

    async with db() as s:
        onion = (await s.execute(select(Stock.id).where(Stock.name == "Лук"))).scalar_one()
    await api.post("/api/purchase", json={"product_id": onion, "quantity": 10, "total_price": 50000}, headers=h)
    reqs = (await api.get("/api/requests", headers=h)).json()
    assert [x["name"] for x in reqs] == ["Соль"]
    assert (await api.post(f"/api/requests/{reqs[0]['id']}/done", headers=h)).status_code == 200
    assert (await api.get("/api/requests", headers=h)).json() == []


async def test_roles(api):
    assert (await api.get("/api/cash", headers=auth_headers(COOK_ID))).status_code == 403
    assert (await api.get("/api/cash", headers=auth_headers(OWNER_ID))).status_code == 200
