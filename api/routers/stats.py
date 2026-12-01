"""GET /api/stats — статистика для владельца."""
from __future__ import annotations

import datetime as dt
import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth import AuthUser, require_roles
from api.config import get_settings
from api.database import get_session
from api.services import compute_stats

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["stats"])


@router.get("/stats")
async def get_stats(
    date_from: dt.date | None = Query(None, description="Начало периода, YYYY-MM-DD"),
    date_to: dt.date | None = Query(None, description="Конец периода, YYYY-MM-DD"),
    user: AuthUser = Depends(require_roles("owner")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Выручка, себестоимость, прибыль, маржа (%), разбивка по месяцам и клиентам."""
    if date_from and date_to and date_from > date_to:
        raise HTTPException(400, "date_from must be before date_to")
    return await compute_stats(session, date_from, date_to)


class ExportRequest(BaseModel):
    date_from: dt.date | None = None
    date_to: dt.date | None = None


@router.post("/stats/export-send")
async def post_stats_export(
    body: ExportRequest,
    user: AuthUser = Depends(require_roles("owner")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Кнопка «Экспорт»: бот присылает красивый отчёт Excel в личный чат, главное — прямо в подписи."""
    from aiogram import Bot
    from aiogram.types import BufferedInputFile

    from api.report_xlsx import build_report

    if body.date_from and body.date_to and body.date_from > body.date_to:
        raise HTTPException(400, "date_from must be before date_to")
    stats = await compute_stats(session, body.date_from, body.date_to)
    data, filename, caption = await build_report(session, stats, body.date_from, body.date_to)

    bot = Bot(token=get_settings().bot_token)
    try:
        await bot.send_document(
            chat_id=user.telegram_id,
            document=BufferedInputFile(data, filename=filename),
            caption=caption,
            parse_mode="HTML",
        )
    except Exception as exc:
        log.exception("Failed to send stats export: %s", exc)
        raise HTTPException(502, "Could not send the document via Telegram")
    finally:
        await bot.session.close()
    return {"ok": True}
