from __future__ import annotations

import asyncio
import platform
import sqlite3
import sys

from bot.config import load_config
from bot.fx import FXService
from bot.html_parser import active_html_engine
from bot.http_client import HttpClient
from providers.base import load_providers


async def run_doctor() -> int:
    print("=== FlatRadar Self-Diagnostics (bot.doctor) ===")
    print(f"Python:   {sys.version.split()[0]} ({platform.machine()} / {platform.system()})")
    print(f"SQLite:   {sqlite3.sqlite_version}")
    opts = {r[0] for r in sqlite3.connect(":memory:").execute("PRAGMA compile_options")}
    print(f"R-Tree:   {'OK' if 'ENABLE_RTREE' in opts else 'NO (используется B-Tree)'}")
    print(f"HTML:     {active_html_engine()}")

    cfg = load_config(require_token=False)
    http = HttpClient(mode=cfg.http_client_mode, proxy_url=cfg.proxy_url)
    print(f"HTTP TLS: {http.active_tls_engine}")

    ok_all = True
    if not cfg.bot_token or "REPLACE_WITH" in cfg.bot_token:
        print("[WARN] BOT_TOKEN не заполнен в .env (откройте .env и впишите токен от @BotFather)")
        ok_all = False
    else:
        try:
            me = await http.get_json(f"https://api.telegram.org/bot{cfg.bot_token}/getMe", use_tls=False, min_delay=0)
            if me.get("ok"):
                print(f"[OK]   Telegram Bot API: @{me['result']['username']}")
            else:
                print(f"[FAIL] Telegram Bot API: {me}")
                ok_all = False
        except Exception as e:
            print(f"[FAIL] Telegram Bot API недоступен: {e}")
            ok_all = False

    if not cfg.allowed_user_ids:
        print("[WARN] ALLOWED_USER_IDS пуст — укажите свой Telegram ID в .env!")
    else:
        print(f"[OK]   ALLOWED_USER_IDS: {cfg.allowed_user_ids}")

    fx = FXService(http)
    await fx.refresh(force=True)
    print(f"[OK]   Курсы валют ({fx.last_source}): 1 USD = {fx.get_rate('USD', 'BYN')} BYN")

    provs = load_providers(cfg.enabled_providers, http, cfg.presets)
    print(f"[OK]   Загружено провайдеров ({len(provs)}): {', '.join(provs.keys())}")

    if cfg.map_webapp_url:
        print(f"[OK]   Карта Mini App: {cfg.map_webapp_url}")
    else:
        print("[INFO] map_webapp_url не задан — бот работает без кнопки карты, пока не включите GitHub Pages.")

    await http.close()
    print("=== Диагностика завершена ===")
    return 0 if ok_all else 1


def main() -> None:
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    sys.exit(asyncio.run(run_doctor()))


if __name__ == "__main__":
    main()
