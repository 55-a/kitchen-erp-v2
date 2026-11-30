"""
Точка входа FastAPI.

Запуск: uvicorn api.main:app --host 0.0.0.0 --port 8000

- /api/*        — REST API (каждый запрос проверяется TelegramAuthMiddleware)
- /app/{role}   — HTML Mini App (owner, cook, purchaser, client)
- /static/*     — CSS/JS
- Если RUN_BOT_IN_API=true, бот запускается в этом же процессе (polling) —
  удобно для одного сервиса на Railway.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import re
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from api.auth import TelegramAuthMiddleware
from api.config import get_settings
from api.database import init_db
from api.routers import ai, batch, cash, client, kitchen, lunch, me, plan, purchase, recipes, stats, stock, team
from api.services import ServiceError

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("kitchen-erp")

BASE_DIR = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"
MINI_APPS = {"owner", "cook", "purchaser", "client"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Создаём таблицы и (опционально) запускаем бота в фоне."""
    settings = get_settings()
    await init_db()

    bot_task: asyncio.Task | None = None
    if settings.run_bot_in_api and settings.bot_token:
        from bot.main import run_polling

        bot_task = asyncio.create_task(run_polling(), name="telegram-bot")
        log.info("Telegram bot started inside API process")
    elif not settings.bot_token:
        log.warning("BOT_TOKEN is empty: initData cannot be validated, all /api requests will get 403")

    try:
        yield
    finally:
        if bot_task:
            bot_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await bot_task


app = FastAPI(title="Kuxnya NVGR ERP", version="1.0.0", lifespan=lifespan)
app.add_middleware(TelegramAuthMiddleware)

for r in (stats, stock, recipes, batch, purchase, ai, client, me, plan, kitchen, lunch, team, cash):
    app.include_router(r.router)

class FreshStaticFiles(StaticFiles):
    """CSS/JS: браузер Telegram обязан каждый раз сверяться с сервером (по ETag — это быстро),
    иначе после обновления он показывает старую сохранённую копию приложения."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/static", FreshStaticFiles(directory=STATIC_DIR), name="static")

NO_CACHE = {"Cache-Control": "no-cache, no-store, must-revalidate"}


def _asset_version() -> str:
    """Метка версии по содержимому CSS/JS: меняется при каждом обновлении файлов."""
    digest = hashlib.md5()
    for p in sorted(STATIC_DIR.rglob("*")):
        if p.is_file():
            digest.update(p.read_bytes())
    return digest.hexdigest()[:10]


ASSET_VERSION = _asset_version()


@lru_cache(maxsize=None)
def _render_page(name: str) -> str:
    """HTML страницы со ссылками вида /static/js/app.js?v=<версия> — новая версия = новый адрес файла."""
    html = (TEMPLATES_DIR / f"{name}.html").read_text(encoding="utf-8")
    return re.sub(r'(/static/[^"\'?\s]+\.(?:js|css))(["\'])', rf"\1?v={ASSET_VERSION}\2", html)


@app.exception_handler(ServiceError)
async def service_error_handler(request: Request, exc: ServiceError) -> JSONResponse:
    """Ошибки бизнес-правил (товар не найден, не хватает продуктов и т.п.)."""
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.as_detail()})


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Ошибки валидации — 400 с понятным списком полей (вместо 422 по умолчанию)."""
    errors = [
        {"field": ".".join(str(p) for p in e.get("loc", [])[1:]), "message": e.get("msg")} for e in exc.errors()
    ]
    return JSONResponse(status_code=400, content={"detail": {"code": "validation_error", "errors": errors}})


@app.get("/api/health")
async def health() -> dict:
    return {"status": "ok"}


@app.get("/")
async def root() -> RedirectResponse:
    return RedirectResponse("/app")


@app.get("/app")
async def mini_app_entry() -> HTMLResponse:
    """Экран «Войти»: кнопка меню бота открывает его, дальше — экран своей роли или выбор роли."""
    return HTMLResponse(_render_page("index"), headers=NO_CACHE)


@app.get("/app/{role}")
async def mini_app(role: str) -> HTMLResponse:
    """Отдаёт HTML Mini App. Сама страница публичная — данные защищены на уровне /api."""
    if role not in MINI_APPS:
        raise HTTPException(404, "Not found")
    return HTMLResponse(_render_page(role), headers=NO_CACHE)
