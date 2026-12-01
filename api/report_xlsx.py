"""
Отчёт владельца в Excel — красиво и понятно, без «голых» цифр.

Листы:
  📊 Итоги      — главное за период крупно + пояснение простыми словами, по компаниям,
                  расчёты с компаниями на сегодня, деньги закупщика, склад.
  📅 По дням    — каждый обеденный день: блюдо и сколько поели по компаниям, выручка, продукты, прибыль.
  🛒 Закупки    — что купили (продукты) и прочие расходы за период.

Плюс короткий текст для подписи в Telegram — главное видно, даже не открывая файл.
"""
from __future__ import annotations

import datetime as dt
import io
from collections import defaultdict
from decimal import Decimal

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.models import CashMove, ClientDelivery, Purchase

MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь"]
WD = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
EXP = {"carry": "Арава", "parking": "Стоянка", "cleaning": "Моющие", "tools": "Посуда", "taxi": "Такси", "other": "Другое"}

# Цвета
INK, MUTED = "1F2937", "6B7280"
BRAND, BRAND_SOFT = "4F46E5", "EEF2FF"
GREEN, GREEN_SOFT = "047857", "D1FAE5"
RED, RED_SOFT = "B91C1C", "FEE2E2"
AMBER_SOFT, GREY_SOFT = "FEF3C7", "F3F4F6"
MONEY = '#,##0" сум"'
THIN = Side(style="thin", color="E5E7EB")


def period_title(date_from: dt.date | None, date_to: dt.date | None) -> str:
    if not date_from and not date_to:
        return "за всё время"
    if date_from and date_to and date_from.day == 1 and date_from.year == date_to.year and date_from.month == date_to.month \
            and (date_to + dt.timedelta(days=1)).day == 1:
        return f"за {MONTHS[date_from.month - 1]} {date_from.year}"
    a = date_from.strftime("%d.%m.%Y") if date_from else "начала"
    b = date_to.strftime("%d.%m.%Y") if date_to else dt.date.today().strftime("%d.%m.%Y")
    return f"с {a} по {b}"


def fmt(v) -> str:
    return f"{int(round(float(v or 0))):,}".replace(",", " ")


def _fill(c: str) -> PatternFill:
    return PatternFill("solid", fgColor=c)


class Sheet:
    """Небольшой помощник: пишем строки сверху вниз и сразу оформляем."""

    def __init__(self, ws, widths: list[int]):
        self.ws, self.r = ws, 1
        for i, w in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(i)].width = w
        ws.sheet_view.showGridLines = False
        self.ncol = len(widths)

    def title(self, text: str, sub: str = "") -> None:
        c = self.ws.cell(self.r, 1, text)
        c.font = Font(size=18, bold=True, color="FFFFFF")
        for i in range(1, self.ncol + 1):
            self.ws.cell(self.r, i).fill = _fill(BRAND)
        self.ws.row_dimensions[self.r].height = 34
        c.alignment = Alignment(vertical="center", indent=1)
        self.r += 1
        if sub:
            c = self.ws.cell(self.r, 1, sub)
            c.font = Font(size=10, italic=True, color=MUTED)
            self.r += 1
        self.r += 1

    def section(self, text: str, hint: str = "") -> None:
        c = self.ws.cell(self.r, 1, text)
        c.font = Font(size=13, bold=True, color=BRAND)
        self.ws.row_dimensions[self.r].height = 22
        self.r += 1
        if hint:
            c = self.ws.cell(self.r, 1, hint)
            c.font = Font(size=9, italic=True, color=MUTED)
            self.r += 1

    def header(self, cols: list[str]) -> None:
        for i, h in enumerate(cols, 1):
            c = self.ws.cell(self.r, i, h)
            c.font = Font(bold=True, color=INK, size=10)
            c.fill = _fill(GREY_SOFT)
            c.alignment = Alignment(horizontal="center" if i > 1 else "left", vertical="center", wrap_text=True)
            c.border = Border(bottom=Side(style="medium", color="D1D5DB"))
        self.ws.row_dimensions[self.r].height = 30
        self.r += 1

    def row(self, values: list, money_cols: tuple = (), bold: bool = False, fill: str | None = None,
            colors: dict | None = None, pct_cols: tuple = ()) -> int:
        for i, v in enumerate(values, 1):
            c = self.ws.cell(self.r, i, v)
            c.font = Font(bold=bold, color=(colors or {}).get(i, INK), size=11 if bold else 10)
            c.border = Border(bottom=THIN)
            if i in money_cols:
                c.number_format = MONEY
            if i in pct_cols:
                c.number_format = '0.0"%"'
            if isinstance(v, (int, float, Decimal)):
                c.alignment = Alignment(horizontal="right")
            if fill:
                c.fill = _fill(fill)
        self.r += 1
        return self.r - 1

    def big(self, label: str, value, explain: str, color: str = INK, fill: str = BRAND_SOFT, money_fmt: bool = True) -> None:
        """Крупная строка «показатель — значение — что это значит»."""
        a = self.ws.cell(self.r, 1, label)
        a.font = Font(size=12, bold=True, color=INK)
        b = self.ws.cell(self.r, 2, value)
        b.font = Font(size=16, bold=True, color=color)
        b.alignment = Alignment(horizontal="right", vertical="center")
        if money_fmt:
            b.number_format = MONEY
        e = self.ws.cell(self.r, 3, explain)
        e.font = Font(size=9, color=MUTED)
        e.alignment = Alignment(wrap_text=True, vertical="center")
        self.ws.merge_cells(start_row=self.r, start_column=3, end_row=self.r, end_column=self.ncol)
        for i in range(1, self.ncol + 1):
            self.ws.cell(self.r, i).fill = _fill(fill)
            self.ws.cell(self.r, i).border = Border(bottom=Side(style="thin", color="FFFFFF"))
        a.alignment = Alignment(vertical="center", indent=1)
        self.ws.row_dimensions[self.r].height = 32
        self.r += 1

    def note(self, text: str) -> None:
        c = self.ws.cell(self.r, 1, text)
        c.font = Font(size=9, italic=True, color=MUTED)
        c.alignment = Alignment(wrap_text=True, vertical="top")
        self.ws.merge_cells(start_row=self.r, start_column=1, end_row=self.r, end_column=self.ncol)
        self.ws.row_dimensions[self.r].height = 28
        self.r += 1

    def gap(self, n: int = 1) -> None:
        self.r += n


async def build_report(session: AsyncSession, stats: dict, date_from: dt.date | None,
                       date_to: dt.date | None) -> tuple[bytes, str, str]:
    """Возвращает (файл .xlsx, имя файла, подпись для Telegram)."""
    per = period_title(date_from, date_to)

    def in_period(q, col):
        if date_from:
            q = q.where(col >= date_from)
        if date_to:
            q = q.where(col <= date_to)
        return q

    deliveries = (await session.execute(in_period(select(ClientDelivery), ClientDelivery.date)
                                        .order_by(ClientDelivery.date, ClientDelivery.id))).scalars().all()
    purchases = (await session.execute(in_period(select(Purchase), Purchase.date)
                                       .order_by(Purchase.date, Purchase.id))).scalars().all()
    cash = (await session.execute(in_period(select(CashMove), CashMove.date)
                                  .order_by(CashMove.date, CashMove.id))).scalars().all()

    revenue, cost, profit = stats["revenue"], stats["cost"], stats["profit"]
    portions = stats["portions"]
    clients = [c for c in stats["by_client"]]
    names = [c["client"] for c in clients]
    received = sum(float(c.amount) for c in cash if c.kind == "in")
    other = sum(float(c.amount) for c in cash if c.kind == "expense")
    food = sum(float(p.total_price) for p in purchases)

    wb = Workbook()

    # ============================================================ 📊 Итоги
    ws = wb.active
    ws.title = "📊 Итоги"
    s = Sheet(ws, [30, 20, 18, 18, 18, 20])
    s.title(f"Kuxnya NVGR — отчёт {per}", f"Сформирован {dt.datetime.now():%d.%m.%Y %H:%M}. Цена порции — по карточке компании.")

    s.section("Главное за период")
    s.big("💰 Выручка", revenue, f"Сколько начислили компаниям за обеды: {portions} порций.", color=BRAND)
    s.big("🥕 Продукты на эти обеды", cost, "Себестоимость: сколько стоили продукты, которые ушли на эти обеды (по рецептам).")
    s.big("✅ Прибыль", profit, "Выручка минус продукты. Газ, свет, зарплата сюда не входят.",
          color=GREEN if profit >= 0 else RED, fill=GREEN_SOFT if profit >= 0 else RED_SOFT)
    s.big("📈 Маржа", stats["margin"], "Сколько процентов от выручки остаётся после продуктов.", money_fmt=False)
    ws.cell(s.r - 1, 2).number_format = '0.0"%"'
    s.big("🍽 Обедов (порций)", portions, "Сколько человек поело за период по всем компаниям.", money_fmt=False)
    if portions:
        s.big("💵 Прибыль с одной порции", profit / portions, "В среднем, сколько зарабатываем на одном обеде.")
    if stats.get("writeoffs") or stats.get("staff_meals"):
        s.big("🗑 Осталось и не продано", (stats.get("writeoffs") or 0) + (stats.get("staff_meals") or 0),
              "Продукты на порции, которые остались после обеда или съели на кухне.", fill=AMBER_SOFT)
    s.gap()

    s.section("По компаниям за период", "Сколько поели и сколько начислили именно за этот период.")
    s.header(["Компания", "Порций", "Начислено", "Продукты", "Прибыль", "Доля выручки"])
    for c in clients:
        share = (c["revenue"] / revenue * 100) if revenue else 0
        s.row([c["client"], c["portions"], c["revenue"], c["cost"], c["revenue"] - c["cost"], share],
              money_cols=(3, 4, 5), pct_cols=(6,))
    s.row(["Всего", portions, revenue, cost, profit, 100 if revenue else 0], money_cols=(3, 4, 5), pct_cols=(6,),
          bold=True, fill=BRAND_SOFT)
    s.gap()

    s.section("Расчёты с компаниями — на сегодня", "За всё время: сколько начислили, сколько они заплатили и кто кому должен.")
    s.header(["Компания", "Начислено всего", "Оплачено всего", "Остаток", "Что это значит", ""])
    for c in clients:
        debt = c["debt"]
        if debt > 0:
            meaning, color, fill = f"Должны нам {fmt(debt)} сум", RED, RED_SOFT
        elif debt < 0:
            meaning, color, fill = f"Переплата {fmt(-debt)} сум (аванс)", GREEN, GREEN_SOFT
        else:
            meaning, color, fill = "Расчёты закрыты", GREEN, GREEN_SOFT
        r = s.row([c["client"], c["charged_total"], c["paid_total"], debt, meaning], money_cols=(2, 3, 4),
                  colors={4: color, 5: color})
        for i in (4, 5):
            ws.cell(r, i).fill = _fill(fill)
            ws.cell(r, i).font = Font(bold=True, color=color)
    s.gap()

    s.section("Деньги закупщика за период", "Как в его тетради: получил − продукты − не продукты.")
    s.header(["", "Сумма", "", "", "", ""])
    s.row(["💵 Получил денег", received], money_cols=(2,), colors={2: GREEN})
    s.row(["🛒 Купил продуктов", food], money_cols=(2,))
    s.row(["🧾 Потратил не на продукты", other], money_cols=(2,))
    s.row(["= Разница за период", received - food - other], money_cols=(2,), bold=True, fill=BRAND_SOFT)
    s.gap()

    s.section("Склад")
    if stats["stock_value"] >= 0:
        s.row(["📦 Продуктов на складе на сумму", stats["stock_value"]], money_cols=(2,))
    else:
        s.note("📦 Склад ещё не пересчитан: остатки появятся после инвентаризации у закупщика (Склад → Инвентаризация).")
    s.gap()
    s.note("Как читать: «Начислено» — сумма за обеды по цене порции. «Остаток» больше нуля — компания должна нам, "
           "меньше нуля — у компании переплата. Прибыль считается только по продуктам.")
    ws.freeze_panes = "A4"

    # ============================================================ 📅 По дням
    wd = wb.create_sheet("📅 По дням")
    cols = ["Дата", "День"]
    for n in names:
        cols += [f"{n}\nблюдо", f"{n}\nпоели"]
    cols += ["Всего\nпоели", "Выручка", "Продукты", "Прибыль"]
    d = Sheet(wd, [12, 6] + [22, 9] * len(names) + [9, 15, 15, 15])
    d.title(f"Обеды по дням — {per}", "Каждая строка — обеденный день. «Поели» — сколько человек от компании пообедало.")
    d.header(cols)
    by_day: dict[dt.date, dict] = defaultdict(lambda: {"c": {}, "rev": 0.0, "cost": 0.0})
    for x in deliveries:
        day = by_day[x.date]
        dish, n0 = day["c"].get(x.client_name, ("", 0))
        day["c"][x.client_name] = (x.dish_name if not dish else dish, n0 + int(x.portions or 0))
        day["rev"] += float(x.amount or 0)
        day["cost"] += float(x.cost or 0)
    month = None
    tot = {"p": 0, "rev": 0.0, "cost": 0.0, "c": defaultdict(int)}
    for day_date in sorted(by_day):
        if month != (day_date.year, day_date.month):
            month = (day_date.year, day_date.month)
            r = d.row([f"{MONTHS[day_date.month - 1].capitalize()} {day_date.year}"], bold=True)
            for i in range(1, len(cols) + 1):
                wd.cell(r, i).fill = _fill(BRAND_SOFT)
        v = by_day[day_date]
        vals = [day_date.strftime("%d.%m.%Y"), WD[day_date.weekday()]]
        p_all = 0
        for n in names:
            dish, p = v["c"].get(n, ("—", 0))
            vals += [dish, p or "—"]
            p_all += p
            tot["c"][n] += p
        vals += [p_all, v["rev"], v["cost"], v["rev"] - v["cost"]]
        money_idx = tuple(range(len(vals) - 2, len(vals) + 1))
        d.row(vals, money_cols=money_idx)
        tot["p"] += p_all
        tot["rev"] += v["rev"]
        tot["cost"] += v["cost"]
    if by_day:
        vals = ["Итого", ""]
        for n in names:
            vals += ["", tot["c"][n]]
        vals += [tot["p"], tot["rev"], tot["cost"], tot["rev"] - tot["cost"]]
        d.row(vals, money_cols=tuple(range(len(vals) - 2, len(vals) + 1)), bold=True, fill=BRAND_SOFT)
    else:
        d.note("За этот период обедов нет.")
    wd.freeze_panes = wd.cell(4, 3)

    # ============================================================ 🛒 Закупки
    wp = wb.create_sheet("🛒 Закупки")
    p = Sheet(wp, [12, 30, 12, 10, 16, 16])
    p.title(f"Закупки и расходы — {per}", "Продукты (идут на склад) и всё, что не продукт: арава, стоянка, моющие…")
    p.section("Продукты")
    p.header(["Дата", "Продукт", "Сколько", "Ед.", "Заплатили", "Цена за ед."])
    units = {"kg": "кг", "g": "г", "l": "л", "ml": "мл", "pcs": "шт"}
    for x in purchases:
        q = float(x.quantity or 0)
        p.row([x.date.strftime("%d.%m.%Y"), x.product_name, q, units.get(x.unit, x.unit), float(x.total_price),
               float(x.total_price) / q if q else 0], money_cols=(5, 6))
    p.row(["Итого", f"{len(purchases)} покупок", "", "", food, ""], money_cols=(5,), bold=True, fill=BRAND_SOFT)
    p.gap()
    p.section("Не продукты")
    p.header(["Дата", "На что", "Пояснение", "", "Заплатили", ""])
    for x in (c for c in cash if c.kind == "expense"):
        p.row([x.date.strftime("%d.%m.%Y"), EXP.get(x.category or "other", "Другое"), x.note or "", "", float(x.amount)],
              money_cols=(5,))
    p.row(["Итого", "", "", "", other, ""], money_cols=(5,), bold=True, fill=BRAND_SOFT)
    wp.freeze_panes = "A4"

    buf = io.BytesIO()
    wb.save(buf)

    # Подпись в Telegram — главное без открытия файла
    lines = [f"📊 <b>Kuxnya NVGR — отчёт {per}</b>", "",
             f"💰 Выручка: <b>{fmt(revenue)}</b> сум",
             f"🥕 Продукты: {fmt(cost)} сум",
             f"✅ Прибыль: <b>{fmt(profit)}</b> сум ({stats['margin']:.0f}%)",
             f"🍽 Обедов: {portions}", "", "<b>Расчёты на сегодня:</b>"]
    for c in clients:
        if c["debt"] > 0:
            lines.append(f"🔴 {c['client']} должны {fmt(c['debt'])} сум")
        elif c["debt"] < 0:
            lines.append(f"🟢 {c['client']}: переплата {fmt(-c['debt'])} сум")
        else:
            lines.append(f"🟢 {c['client']}: расчёты закрыты")
    lines += ["", "Подробно по дням и закупкам — в файле 👇"]
    slug = per.replace("за ", "").replace(" ", "_").replace(".", "-")
    return buf.getvalue(), f"Kuxnya_otchet_{slug}.xlsx", "\n".join(lines)
