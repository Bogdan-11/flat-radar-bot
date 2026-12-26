from __future__ import annotations

import asyncio
import sys

from bot.config import load_config
from bot.http_client import HttpClient
from providers.base import load_providers


async def _run(spec: str, limit: int = 5) -> None:
    cfg = load_config(require_token=False)
    http = HttpClient(mode=cfg.http_client_mode, proxy_url=cfg.proxy_url)
    provs = load_providers([spec], http, cfg.presets)
    if not provs:
        print(f"[FAIL] Не удалось загрузить провайдер: {spec}")
        await http.close()
        return

    prov = next(iter(provs.values()))
    print(f"Тестирую {prov.display_name} ({prov.slug})...")
    query = {"city": cfg.city, "market_type": "secondary", "include_auctions": True, "max_pages": 1}
    cnt = 0
    async for item in prov.search(query):
        cnt += 1
        print(
            f"  #{cnt}: {item.price_orig:,.0f} {item.currency_orig} | "
            f"{item.rooms or '?'}к | общ.{item.area_total or '?'} / жил.{item.area_living or '?'} м² | "
            f"эт.{item.floor or '?'}/{item.floors_total or '?'} | {item.url}"
        )
        if cnt >= limit:
            break
    print(f"Итого получено тестовых записей: {cnt}")
    await http.close()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Использование: python -m bot.test_provider by.kufar")
        sys.exit(1)
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(_run(sys.argv[1]))
