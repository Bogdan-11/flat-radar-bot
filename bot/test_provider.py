from __future__ import annotations

import asyncio
import sys

from bot.config import load_config
from bot.fx import FXService
from bot.http_client import HttpClient
from providers.base import load_providers


async def _test_one(spec: str, cfg, http: HttpClient, fx: FXService, limit: int = 3) -> None:
    provs = load_providers([spec], http, cfg.presets)
    if not provs:
        print(f"[FAIL] Не удалось загрузить модуль: {spec}")
        return
    prov = next(iter(provs.values()))
    s = cfg.default_runtime_settings()
    buf = float(s["watch_buffer_max"])
    cur = str(s["currency"])
    query = {
        "city": cfg.city,
        "market_type": s["market_type"],
        "include_auctions": True,
        "max_price_base": buf,
        "max_price_byn": fx.convert(buf, cur, "BYN"),
        "max_price_usd": fx.convert(buf, cur, "USD"),
        "max_pages": 1,
    }
    cnt = 0
    try:
        async for item in prov.search(query):
            cnt += 1
            if cnt <= limit:
                print(
                    f"    #{cnt}: {item.price_orig:,.0f} {item.currency_orig} | "
                    f"{item.rooms or '?'}к | {item.area_total or '?'}/{item.area_living or '?'} м² | "
                    f"эт.{item.floor or '?'}/{item.floors_total or '?'} | {item.url}"
                )
            if cnt >= 20:
                break
        tag = "[OK]  " if cnt > 0 else "[WARN]"
        print(f"{tag} {prov.display_name} ({prov.slug}) [движок: {http.active_tls_engine}] -> найдено {cnt} (показано до {limit})")
    except Exception as e:
        print(f"[FAIL] {prov.display_name} ({prov.slug}) [движок: {http.active_tls_engine}] -> {e}")


async def _run(target: str) -> None:
    cfg = load_config(require_token=False)
    http = HttpClient(mode=cfg.http_client_mode, proxy_url=cfg.proxy_url)
    fx = FXService(http)
    await fx.refresh(force=True)
    specs = cfg.enabled_providers if target == "all" else [target]
    for sp in specs:
        await _test_one(sp, cfg, http, fx, limit=3 if target == "all" else 5)
    await http.close()


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) >= 2 else "all"
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(_run(arg))
