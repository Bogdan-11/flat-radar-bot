from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from bot.config import BASE_DIR, load_config
from bot.db import Database
from bot.geo import distance_to_center_m, find_nearest_metro
from bot.scorer import compute_liquidity_score


async def run_migrate_rescore() -> None:
    cfg = load_config(require_token=False)
    db = Database(cfg.db_path)
    await db.connect()
    assert db.conn is not None

    # 1. Создаём резервную копию базы перед миграцией
    backup_dir = BASE_DIR / "data"
    gz = await db.create_gzip_backup(backup_dir)
    print(f"[OK] Резервная копия сохранена: {gz.name}")

    # 2. Обновляем устаревшие настройки в таблице settings
    s = await db.load_settings(cfg.default_runtime_settings())
    if abs(float(s.get("rental_tax_value", 56.0)) - 53.0) < 0.01:
        await db.set_setting("rental_tax_value", 56.0)
        s["rental_tax_value"] = 56.0
        print("[OK] Обновлён налог на аренду в БД: 53.0 -> 56.0 BYN/комн. (ставка с 01.02.2027)")

    await db.set_setting("allow_edge_floor_with_discount", bool(s.get("allow_edge_floor_with_discount", True)))
    await db.set_setting("edge_floor_min_discount_pct", float(s.get("edge_floor_min_discount_pct", 10.0)))
    print(
        f"[OK] Критерий 1/посл. этажей активен: allow={s.get('allow_edge_floor_with_discount', True)}, "
        f"мин. скидка за м² = {float(s.get('edge_floor_min_discount_pct', 10.0)):.1f}%"
    )

    # 3. Сбрасываем старые счётчики ошибок провайдеров (после фикса primp)
    async with db.write_lock:
        await db.conn.execute("UPDATE provider_health SET consecutive_errors=0, last_error=''")
        await db.conn.commit()
    print("[OK] Счётчики ошибок площадок сброшены.")

    # 4. Пересчитываем скоринг всех активных объявлений в БД по новым формулам (Вокзал/Центр, В. Хоружей, Каменная Горка, 56 BYN)
    async with db.conn.execute("SELECT * FROM listings WHERE status='active'") as cur:
        rows = [dict(r) for r in await cur.fetchall()]

    updated = 0
    async with db.write_lock:
        for row in rows:
            city = str(row.get("city") or "minsk").lower()
            lat, lon = row.get("lat"), row.get("lon")
            metro_name = str(row.get("metro_name") or "")
            metro_dist = row.get("metro_dist_m")
            metro_bonus = 0.0
            if city == "minsk" and lat is not None and lon is not None:
                st, dist, grp, bonus = find_nearest_metro(lat, lon, cfg.presets)
                if st:
                    metro_name, metro_dist, metro_bonus = st, dist, bonus
            center_dist = distance_to_center_m(lat, lon, cfg.presets) if city == "minsk" else None
            med_usd = await db.get_local_median_price_m2(city, str(row.get("district") or ""), row.get("rooms"), middle_floors_only=True)
            sb = compute_liquidity_score(
                price_base=float(row["price_base"]),
                price_usd=float(row["price_usd"]),
                area_total=row.get("area_total"),
                area_living=row.get("area_living"),
                rooms=row.get("rooms"),
                floor=row.get("floor"),
                floors_total=row.get("floors_total"),
                year_built=row.get("year_built"),
                wall_type=str(row.get("wall_type") or ""),
                repair_state=str(row.get("repair_state") or ""),
                metro_dist_m=metro_dist,
                metro_bonus=metro_bonus,
                is_owner=bool(row.get("is_owner")),
                is_auction=bool(row.get("is_auction")),
                auction_risks=str(row.get("auction_risks") or ""),
                city=city,
                district=str(row.get("district") or ""),
                currency=str(s.get("currency", "BYN")),
                local_median_usd_m2=med_usd,
                presets=cfg.presets,
                settings=s,
                center_dist_m=center_dist,
                metro_name=metro_name,
            )
            await db.conn.execute(
                "UPDATE listings SET metro_name=?, metro_dist_m=?, liquidity_score=?, discount_pct=?, net_yield_pct=? WHERE id=?",
                (metro_name, metro_dist, sb.total, sb.discount_pct, sb.net_yield_pct, row["id"]),
            )
            updated += 1
        await db.conn.commit()

    await db.close()
    print(f"[OK] Пересчитано активных объявлений в БД: {updated}")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(run_migrate_rescore())
