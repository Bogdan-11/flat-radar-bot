from __future__ import annotations

import asyncio
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage

from bot.config import BASE_DIR, load_config
from bot.db import Database, SQLiteFSMStorage
from bot.fx import FXService
from bot.handlers import register_handlers
from bot.http_client import HttpClient
from bot.scheduler import MonitorService
from providers.base import load_providers


def setup_logging() -> None:
    log_dir = BASE_DIR / "data"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "bot.log"

    handlers: list[logging.Handler] = [
        RotatingFileHandler(log_file, maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8"),
    ]
    if sys.stdout is not None:
        handlers.append(logging.StreamHandler(sys.stdout))

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )


async def run_bot() -> None:
    setup_logging()
    log = logging.getLogger("flatradar")

    cfg = load_config(require_token=True)
    db = Database(cfg.db_path)
    await db.connect()

    http = HttpClient(mode=cfg.http_client_mode, proxy_url=cfg.proxy_url, max_concurrency=2)
    fx = FXService(http, cache_ttl_hours=int(cfg.raw.get("fx", {}).get("cache_ttl_hours", 12)))
    await fx.refresh(force=True)

    providers = load_providers(cfg.enabled_providers, http, cfg.presets)
    log.info(
        "Запущен FlatRadar | HTTP=%s | Провайдеров=%d (%s) | Курс=%s",
        http.active_tls_engine, len(providers), ", ".join(providers.keys()), fx.last_source,
    )

    bot = Bot(token=cfg.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    storage = SQLiteFSMStorage(db) if SQLiteFSMStorage else MemoryStorage()
    dp = Dispatcher(storage=storage)

    monitor = MonitorService(cfg, db, fx, providers, bot)
    dp.include_router(register_handlers(cfg, db, fx, monitor))

    bg_task = asyncio.create_task(monitor.background_loop())

    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        log.info("Корректная остановка FlatRadar...")
        monitor.stop()
        bg_task.cancel()
        try:
            await bg_task
        except asyncio.CancelledError:
            pass
        await bot.session.close()
        await http.close()
        await db.close()
        log.info("Бот остановлен, SQLite WAL закрыт чисто.")


def main() -> None:
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        asyncio.run(run_bot())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
