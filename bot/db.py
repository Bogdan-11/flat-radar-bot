from __future__ import annotations

import asyncio
import ctypes
import gc
import gzip
import hashlib
import json
import logging
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

import aiosqlite

from bot.models import SearchZone

log = logging.getLogger(__name__)


def make_fingerprint(city: str, address: str, area_total: Optional[float], floor: Optional[int]) -> str:
    """Устойчивый отпечаток квартиры для склейки дублей между сайтами и чёрного списка."""
    addr_norm = re.sub(r"[^a-zа-яё0-9]+", "", (address or "").lower())
    area_bucket = round(area_total * 2) / 2 if area_total else 0.0
    raw = f"{city.lower()}|{addr_norm[:48]}|{area_bucket:.1f}|{floor or 0}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def trim_process_memory() -> None:
    gc.collect()
    try:
        libc = ctypes.CDLL("libc.so.6")
        libc.malloc_trim(0)
    except Exception:
        pass


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS listings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    city TEXT NOT NULL DEFAULT 'minsk',
    country_code TEXT NOT NULL DEFAULT 'BY',
    district TEXT NOT NULL DEFAULT '',
    address TEXT NOT NULL DEFAULT '',
    metro_name TEXT NOT NULL DEFAULT '',
    metro_dist_m INTEGER,
    metro_group TEXT NOT NULL DEFAULT '',
    rooms INTEGER,
    area_total REAL,
    area_living REAL,
    area_kitchen REAL,
    floor INTEGER,
    floors_total INTEGER,
    year_built INTEGER,
    wall_type TEXT NOT NULL DEFAULT '',
    repair_state TEXT NOT NULL DEFAULT '',
    is_secondary INTEGER NOT NULL DEFAULT 1,
    is_auction INTEGER NOT NULL DEFAULT 0,
    is_owner INTEGER NOT NULL DEFAULT 0,
    price_orig REAL NOT NULL,
    currency_orig TEXT NOT NULL DEFAULT 'BYN',
    price_base REAL NOT NULL,
    price_usd REAL NOT NULL,
    price_m2_usd REAL,
    initial_price_base REAL NOT NULL,
    lat REAL,
    lon REAL,
    description TEXT NOT NULL DEFAULT '',
    auction_deposit REAL,
    auction_deadline TEXT NOT NULL DEFAULT '',
    auction_risks TEXT NOT NULL DEFAULT '',
    liquidity_score REAL NOT NULL DEFAULT 0.0,
    discount_pct REAL NOT NULL DEFAULT 0.0,
    net_yield_pct REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'active',
    in_budget INTEGER NOT NULL DEFAULT 1,
    miss_count INTEGER NOT NULL DEFAULT 0,
    fail_streak INTEGER NOT NULL DEFAULT 0,
    needs_verify INTEGER NOT NULL DEFAULT 0,
    first_seen_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    archived_at INTEGER,
    UNIQUE(source, external_id)
);

CREATE INDEX IF NOT EXISTS idx_status_lat_lon ON listings(status, lat, lon);
CREATE INDEX IF NOT EXISTS idx_status_city_price ON listings(status, city, price_base);
CREATE INDEX IF NOT EXISTS idx_status_living ON listings(status, area_living DESC);
CREATE INDEX IF NOT EXISTS idx_status_score ON listings(status, liquidity_score DESC);
CREATE INDEX IF NOT EXISTS idx_fingerprint ON listings(fingerprint);
CREATE INDEX IF NOT EXISTS idx_source_status ON listings(source, status);

CREATE TABLE IF NOT EXISTS price_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id INTEGER NOT NULL,
    price_base REAL NOT NULL,
    price_usd REAL NOT NULL,
    delta_base REAL NOT NULL DEFAULT 0.0,
    delta_pct REAL NOT NULL DEFAULT 0.0,
    recorded_at INTEGER NOT NULL,
    FOREIGN KEY(listing_id) REFERENCES listings(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_ph_listing ON price_history(listing_id, recorded_at DESC);

CREATE TABLE IF NOT EXISTS search_zones (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    zone_type TEXT NOT NULL,
    min_lat REAL NOT NULL,
    max_lat REAL NOT NULL,
    min_lon REAL NOT NULL,
    max_lon REAL NOT NULL,
    payload_json TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS crm_notes (
    listing_id INTEGER PRIMARY KEY,
    stage TEXT NOT NULL DEFAULT 'shortlist',
    note TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL,
    FOREIGN KEY(listing_id) REFERENCES listings(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS hidden_fingerprints (
    fingerprint TEXT PRIMARY KEY,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id INTEGER,
    kind TEXT NOT NULL,
    text_html TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS provider_health (
    source TEXT PRIMARY KEY,
    last_ok_at INTEGER,
    last_err_at INTEGER,
    consecutive_errors INTEGER NOT NULL DEFAULT 0,
    last_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS fsm_storage (
    storage_key TEXT PRIMARY KEY,
    state TEXT,
    data_json TEXT NOT NULL DEFAULT '{}'
);
"""


class Database:
    """SQLite WAL с Low-RAM PRAGMA и защитой транзакций asyncio.Lock."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.conn: Optional[aiosqlite.Connection] = None
        self.write_lock = asyncio.Lock()

    async def connect(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = await aiosqlite.connect(str(self.db_path), timeout=15.0)
        self.conn.row_factory = aiosqlite.Row
        await self._apply_low_ram_pragmas()
        async with self.write_lock:
            await self.conn.executescript(SCHEMA_SQL)
            await self.conn.commit()

    async def _apply_low_ram_pragmas(self) -> None:
        assert self.conn is not None
        for p in (
            "PRAGMA journal_mode=WAL;",
            "PRAGMA synchronous=NORMAL;",
            "PRAGMA busy_timeout=5000;",
            "PRAGMA foreign_keys=ON;",
            "PRAGMA cache_size=-2000;",
            "PRAGMA mmap_size=0;",
            "PRAGMA temp_store=FILE;",
            "PRAGMA journal_size_limit=8388608;",
            "PRAGMA wal_autocheckpoint=500;",
        ):
            await self.conn.execute(p)

    async def shrink_memory(self) -> None:
        if self.conn:
            try:
                await self.conn.execute("PRAGMA shrink_memory;")
            except Exception:
                pass
        trim_process_memory()

    async def close(self) -> None:
        if self.conn is not None:
            try:
                await self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                await self.conn.commit()
            except Exception:
                pass
            await self.conn.close()
            self.conn = None

    async def load_settings(self, defaults: dict[str, Any]) -> dict[str, Any]:
        assert self.conn is not None
        merged = dict(defaults)
        async with self.conn.execute("SELECT key, value_json FROM settings") as cur:
            async for row in cur:
                try:
                    merged[row["key"]] = json.loads(row["value_json"])
                except Exception:
                    pass
        return merged

    async def set_setting(self, key: str, value: Any) -> None:
        assert self.conn is not None
        async with self.write_lock:
            await self.conn.execute(
                "INSERT INTO settings(key, value_json) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
                (key, json.dumps(value, ensure_ascii=False)),
            )
            await self.conn.commit()

    async def list_zones(self) -> list[SearchZone]:
        assert self.conn is not None
        zones: list[SearchZone] = []
        async with self.conn.execute(
            "SELECT id, name, zone_type, min_lat, max_lat, min_lon, max_lon, payload_json, enabled "
            "FROM search_zones ORDER BY id ASC"
        ) as cur:
            async for r in cur:
                zones.append(
                    SearchZone(
                        r["id"], r["name"], r["zone_type"], r["min_lat"], r["max_lat"],
                        r["min_lon"], r["max_lon"], r["payload_json"], bool(r["enabled"]),
                    )
                )
        return zones

    async def replace_zones(self, zones: list[SearchZone], append: bool = False) -> int:
        assert self.conn is not None
        now = int(time.time())
        async with self.write_lock:
            if not append:
                await self.conn.execute("DELETE FROM search_zones")
            for z in zones:
                await self.conn.execute(
                    "INSERT INTO search_zones(name, zone_type, min_lat, max_lat, min_lon, max_lon, payload_json, enabled, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (z.name, z.zone_type, z.min_lat, z.max_lat, z.min_lon, z.max_lon, z.payload_json, int(z.enabled), now),
                )
            await self.conn.commit()
        return len(zones)

    async def is_fingerprint_hidden(self, fp: str) -> bool:
        assert self.conn is not None
        async with self.conn.execute("SELECT 1 FROM hidden_fingerprints WHERE fingerprint=?", (fp,)) as cur:
            return (await cur.fetchone()) is not None

    async def hide_listing(self, listing_id: int) -> bool:
        assert self.conn is not None
        async with self.write_lock:
            async with self.conn.execute("SELECT fingerprint FROM listings WHERE id=?", (listing_id,)) as cur:
                row = await cur.fetchone()
            if not row:
                return False
            fp = row["fingerprint"]
            await self.conn.execute(
                "INSERT OR IGNORE INTO hidden_fingerprints(fingerprint, created_at) VALUES (?, ?)",
                (fp, int(time.time())),
            )
            await self.conn.execute("UPDATE listings SET status='hidden' WHERE fingerprint=?", (fp,))
            await self.conn.execute("DELETE FROM crm_notes WHERE listing_id=?", (listing_id,))
            await self.conn.commit()
            return True

    async def get_local_median_price_m2(
        self,
        city: str,
        district: str = "",
        rooms: Optional[int] = None,
        middle_floors_only: bool = False,
    ) -> Optional[float]:
        assert self.conn is not None
        where = ["status='active'", "city=?", "price_m2_usd IS NOT NULL", "price_m2_usd > 200"]
        params: list[Any] = [city.lower()]
        if middle_floors_only:
            where.append("floor IS NOT NULL AND floor > 1 AND (floors_total IS NULL OR floors_total <= 1 OR floor < floors_total)")
        if district:
            where.append("district=?")
            params.append(district)
        if rooms:
            where.append("rooms=?")
            params.append(rooms)

        sql = f"""
            WITH ordered AS (
                SELECT price_m2_usd,
                       ROW_NUMBER() OVER (ORDER BY price_m2_usd) AS rn,
                       COUNT(*) OVER () AS cnt
                FROM listings
                WHERE {' AND '.join(where)}
            )
            SELECT AVG(price_m2_usd) AS med, MAX(cnt) AS cnt
            FROM ordered
            WHERE rn IN ((cnt + 1) / 2, (cnt + 2) / 2);
        """
        async with self.conn.execute(sql, params) as cur:
            row = await cur.fetchone()
            if row and row["med"] is not None and (row["cnt"] or 0) >= 5:
                return float(row["med"])
        if rooms:
            return await self.get_local_median_price_m2(city, district=district, rooms=None, middle_floors_only=middle_floors_only)
        if district:
            return await self.get_local_median_price_m2(city, district="", rooms=None, middle_floors_only=middle_floors_only)
        if middle_floors_only:
            return await self.get_local_median_price_m2(city, district="", rooms=None, middle_floors_only=False)
        return None

    async def upsert_listing(self, data: dict[str, Any], min_price_change_pct: float = 1.5) -> tuple[str, int, float, float]:
        assert self.conn is not None
        fp = data["fingerprint"]
        if await self.is_fingerprint_hidden(fp):
            return "hidden", 0, 0.0, 0.0

        now = int(time.time())
        async with self.write_lock:
            async with self.conn.execute(
                "SELECT id, price_base, price_usd, status FROM listings WHERE source=? AND external_id=?",
                (data["source"], data["external_id"]),
            ) as cur:
                existing = await cur.fetchone()

            if existing is None:
                cols = [
                    "source", "external_id", "fingerprint", "url", "title", "city", "country_code",
                    "district", "address", "metro_name", "metro_dist_m", "metro_group",
                    "rooms", "area_total", "area_living", "area_kitchen", "floor", "floors_total",
                    "year_built", "wall_type", "repair_state", "is_secondary", "is_auction", "is_owner",
                    "price_orig", "currency_orig", "price_base", "price_usd", "price_m2_usd",
                    "initial_price_base", "lat", "lon", "description",
                    "auction_deposit", "auction_deadline", "auction_risks",
                    "liquidity_score", "discount_pct", "net_yield_pct",
                    "status", "in_budget", "miss_count", "fail_streak", "needs_verify",
                    "first_seen_at", "last_seen_at",
                ]
                vals = [
                    data["source"], data["external_id"], fp, data["url"], data["title"],
                    data["city"], data["country_code"], data["district"], data["address"],
                    data["metro_name"], data["metro_dist_m"], data["metro_group"],
                    data["rooms"], data["area_total"], data["area_living"], data["area_kitchen"],
                    data["floor"], data["floors_total"], data["year_built"], data["wall_type"],
                    data["repair_state"], int(data["is_secondary"]), int(data["is_auction"]), int(data["is_owner"]),
                    data["price_orig"], data["currency_orig"], data["price_base"], data["price_usd"],
                    data["price_m2_usd"], data["price_base"], data["lat"], data["lon"], data["description"],
                    data["auction_deposit"], data["auction_deadline"], data["auction_risks"],
                    data["liquidity_score"], data["discount_pct"], data["net_yield_pct"],
                    "active", int(data["in_budget"]), 0, 0, 0, now, now,
                ]
                placeholders = ",".join("?" for _ in cols)
                cur_ins = await self.conn.execute(
                    f"INSERT INTO listings({','.join(cols)}) VALUES ({placeholders})", vals
                )
                lid = int(cur_ins.lastrowid)
                await self.conn.execute(
                    "INSERT INTO price_history(listing_id, price_base, price_usd, delta_base, delta_pct, recorded_at) "
                    "VALUES (?, ?, ?, 0, 0, ?)",
                    (lid, data["price_base"], data["price_usd"], now),
                )
                await self.conn.commit()
                return "new", lid, 0.0, 0.0

            lid = int(existing["id"])
            old_base = float(existing["price_base"])
            new_base = float(data["price_base"])
            delta_base = round(new_base - old_base, 2)
            delta_pct = round((delta_base / old_base) * 100.0, 2) if old_base > 0 else 0.0

            event = "unchanged"
            if abs(delta_pct) >= min_price_change_pct and abs(delta_base) >= 500:
                event = "price_drop" if delta_base < 0 else "price_up"
                await self.conn.execute(
                    "INSERT INTO price_history(listing_id, price_base, price_usd, delta_base, delta_pct, recorded_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (lid, new_base, data["price_usd"], delta_base, delta_pct, now),
                )

            await self.conn.execute(
                """
                UPDATE listings SET
                    url=?, title=?, district=CASE WHEN ?!='' THEN ? ELSE district END,
                    address=CASE WHEN ?!='' THEN ? ELSE address END,
                    metro_name=CASE WHEN ?!='' THEN ? ELSE metro_name END,
                    metro_dist_m=COALESCE(?, metro_dist_m),
                    area_total=COALESCE(?, area_total),
                    area_living=COALESCE(?, area_living),
                    area_kitchen=COALESCE(?, area_kitchen),
                    floor=COALESCE(?, floor),
                    floors_total=COALESCE(?, floors_total),
                    price_orig=?, currency_orig=?, price_base=?, price_usd=?, price_m2_usd=?,
                    liquidity_score=?, discount_pct=?, net_yield_pct=?,
                    in_budget=?, status=CASE WHEN status='hidden' THEN 'hidden' ELSE 'active' END,
                    miss_count=0, fail_streak=0, needs_verify=0, archived_at=NULL, last_seen_at=?
                WHERE id=?
                """,
                (
                    data["url"], data["title"], data["district"], data["district"],
                    data["address"], data["address"], data["metro_name"], data["metro_name"],
                    data["metro_dist_m"], data["area_total"], data["area_living"], data["area_kitchen"],
                    data["floor"], data["floors_total"],
                    data["price_orig"], data["currency_orig"], new_base, data["price_usd"], data["price_m2_usd"],
                    data["liquidity_score"], data["discount_pct"], data["net_yield_pct"],
                    int(data["in_budget"]), now, lid,
                ),
            )
            await self.conn.commit()
            return event, lid, delta_base, delta_pct

    async def increment_misses_for_source(self, source: str, seen_external_ids: set[str]) -> int:
        assert self.conn is not None
        if not seen_external_ids:
            return 0
        async with self.write_lock:
            async with self.conn.execute(
                "SELECT id, external_id, miss_count FROM listings WHERE source=? AND status='active'",
                (source,),
            ) as cur:
                rows = await cur.fetchall()
            marked = 0
            for r in rows:
                if r["external_id"] not in seen_external_ids:
                    new_miss = int(r["miss_count"]) + 1
                    needs = 1 if new_miss >= 2 else 0
                    await self.conn.execute(
                        "UPDATE listings SET miss_count=?, needs_verify=? WHERE id=?",
                        (new_miss, needs, r["id"]),
                    )
                    if needs:
                        marked += 1
            await self.conn.commit()
            return marked

    async def get_verify_candidates(self, limit: int = 25) -> list[dict[str, Any]]:
        assert self.conn is not None
        sql = """
            SELECT l.*, (c.listing_id IS NOT NULL) AS in_crm
            FROM listings l
            LEFT JOIN crm_notes c ON c.listing_id = l.id
            WHERE l.status = 'active'
            ORDER BY l.needs_verify DESC, in_crm DESC, l.last_seen_at ASC
            LIMIT ?
        """
        async with self.conn.execute(sql, (limit,)) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def mark_verified_active(self, listing_id: int) -> None:
        assert self.conn is not None
        async with self.write_lock:
            await self.conn.execute(
                "UPDATE listings SET fail_streak=0, needs_verify=0, last_seen_at=? WHERE id=?",
                (int(time.time()), listing_id),
            )
            await self.conn.commit()

    async def mark_verified_archived(self, listing_id: int) -> bool:
        assert self.conn is not None
        async with self.write_lock:
            async with self.conn.execute("SELECT 1 FROM crm_notes WHERE listing_id=?", (listing_id,)) as cur:
                in_crm = (await cur.fetchone()) is not None
            await self.conn.execute(
                "UPDATE listings SET status='archived', needs_verify=0, archived_at=? WHERE id=?",
                (int(time.time()), listing_id),
            )
            await self.conn.commit()
            return in_crm

    async def record_verify_transient_error(self, listing_id: int) -> bool:
        assert self.conn is not None
        async with self.write_lock:
            async with self.conn.execute("SELECT fail_streak FROM listings WHERE id=?", (listing_id,)) as cur:
                row = await cur.fetchone()
            if not row:
                return False
            streak = int(row["fail_streak"]) + 1
            if streak >= 3:
                await self.conn.execute(
                    "UPDATE listings SET status='archived', fail_streak=?, needs_verify=0, archived_at=? WHERE id=?",
                    (streak, int(time.time()), listing_id),
                )
                await self.conn.commit()
                return True
            await self.conn.execute("UPDATE listings SET fail_streak=? WHERE id=?", (streak, listing_id))
            await self.conn.commit()
            return False

    async def purge_old_archived(self, days: int = 14) -> int:
        assert self.conn is not None
        cutoff = int(time.time()) - days * 86400
        async with self.write_lock:
            cur = await self.conn.execute(
                """
                DELETE FROM listings
                WHERE status='archived'
                  AND archived_at IS NOT NULL
                  AND archived_at < ?
                  AND id NOT IN (SELECT listing_id FROM crm_notes)
                """,
                (cutoff,),
            )
            await self.conn.commit()
            return cur.rowcount or 0

    async def get_listing(self, listing_id: int) -> Optional[dict[str, Any]]:
        assert self.conn is not None
        sql = """
            SELECT l.*, c.stage AS crm_stage, c.note AS crm_note,
                   (SELECT COUNT(*) FROM listings l2 WHERE l2.fingerprint=l.fingerprint AND l2.status='active') AS dup_count
            FROM listings l
            LEFT JOIN crm_notes c ON c.listing_id = l.id
            WHERE l.id=?
        """
        async with self.conn.execute(sql, (listing_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_duplicates(self, fingerprint: str) -> list[dict[str, Any]]:
        assert self.conn is not None
        async with self.conn.execute(
            "SELECT id, source, price_base, price_usd, url FROM listings WHERE fingerprint=? AND status='active' ORDER BY price_base ASC",
            (fingerprint,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def count_by_source(self, city: str) -> list[tuple[str, int]]:
        assert self.conn is not None
        async with self.conn.execute(
            "SELECT source, COUNT(*) AS cnt FROM listings WHERE status='active' AND city=? GROUP BY source ORDER BY cnt DESC",
            (city.lower(),),
        ) as cur:
            return [(str(r["source"]), int(r["cnt"])) for r in await cur.fetchall()]

    async def count_by_district(self, city: str) -> list[tuple[str, int]]:
        assert self.conn is not None
        async with self.conn.execute(
            "SELECT CASE WHEN district='' THEN 'Не указан' ELSE district END AS d, COUNT(*) AS cnt "
            "FROM listings WHERE status='active' AND city=? GROUP BY d ORDER BY cnt DESC",
            (city.lower(),),
        ) as cur:
            return [(str(r["d"]), int(r["cnt"])) for r in await cur.fetchall()]

    async def query_listings(
        self,
        city: Optional[str] = None,
        source: Optional[str] = None,
        district: Optional[str] = None,
        auctions_only: bool = False,
        max_price_base: Optional[float] = None,
        require_living_area: bool = False,
        crm_only: bool = False,
        sort_by: str = "score_desc",
        limit: int = 5,
        offset: int = 0,
        bbox: Optional[tuple[float, float, float, float]] = None,
    ) -> tuple[list[dict[str, Any]], int]:
        assert self.conn is not None
        where = ["l.status = 'active'"]
        params: list[Any] = []
        if city:
            where.append("l.city = ?")
            params.append(city.lower())
        if source:
            where.append("l.source = ?")
            params.append(source)
        if district:
            if district == "Не указан":
                where.append("l.district = ''")
            else:
                where.append("l.district = ?")
                params.append(district)
        if auctions_only:
            where.append("l.is_auction = 1")
        if max_price_base is not None:
            where.append("l.price_base <= ?")
            params.append(max_price_base)
        if require_living_area:
            where.append("l.area_living IS NOT NULL AND l.area_living > 0")
        if crm_only:
            where.append("c.listing_id IS NOT NULL")
        if bbox:
            min_lat, max_lat, min_lon, max_lon = bbox
            where.append("l.lat BETWEEN ? AND ? AND l.lon BETWEEN ? AND ?")
            params.extend([min_lat, max_lat, min_lon, max_lon])

        order_map = {
            "score_desc": "l.liquidity_score DESC, l.price_base ASC",
            "area_living_desc": "COALESCE(l.area_living, 0) DESC, l.liquidity_score DESC",
            "price_asc": "l.price_base ASC, l.liquidity_score DESC",
            "price_m2_asc": "COALESCE(l.price_m2_usd, 999999) ASC, l.liquidity_score DESC",
            "newest": "l.first_seen_at DESC",
        }
        order_sql = order_map.get(sort_by, order_map["score_desc"])
        where_sql = " AND ".join(where)

        async with self.conn.execute(
            f"SELECT COUNT(*) AS cnt FROM listings l LEFT JOIN crm_notes c ON c.listing_id = l.id WHERE {where_sql}",
            params,
        ) as cur:
            total = int((await cur.fetchone())["cnt"])

        sql = f"""
            SELECT l.*, c.stage AS crm_stage, c.note AS crm_note
            FROM listings l
            LEFT JOIN crm_notes c ON c.listing_id = l.id
            WHERE {where_sql}
            ORDER BY {order_sql}
            LIMIT ? OFFSET ?
        """
        async with self.conn.execute(sql, [*params, limit, offset]) as cur:
            rows = [dict(r) for r in await cur.fetchall()]
        return rows, total

    async def get_biggest_drops(self, city: str, limit: int = 10) -> list[dict[str, Any]]:
        assert self.conn is not None
        sql = """
            SELECT l.*, (l.price_base - l.initial_price_base) AS total_delta,
                   ROUND(((l.price_base - l.initial_price_base) / l.initial_price_base) * 100.0, 2) AS total_delta_pct
            FROM listings l
            WHERE l.status='active' AND l.city=? AND l.price_base < l.initial_price_base
            ORDER BY total_delta ASC
            LIMIT ?
        """
        async with self.conn.execute(sql, (city.lower(), limit)) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def iter_active_for_export(self, city: Optional[str] = None, max_price_base: Optional[float] = None):
        assert self.conn is not None
        where = ["l.status = 'active'"]
        params: list[Any] = []
        if city:
            where.append("l.city = ?")
            params.append(city.lower())
        if max_price_base is not None:
            where.append("l.price_base <= ?")
            params.append(max_price_base)

        sql = f"""
            SELECT l.*, c.stage AS crm_stage, c.note AS crm_note
            FROM listings l
            LEFT JOIN crm_notes c ON c.listing_id = l.id
            WHERE {' AND '.join(where)}
            ORDER BY l.liquidity_score DESC, l.price_base ASC
        """
        async with self.conn.execute(sql, params) as cur:
            while True:
                batch = await cur.fetchmany(200)
                if not batch:
                    break
                for row in batch:
                    yield dict(row)

    async def set_crm_stage(self, listing_id: int, stage: str) -> None:
        assert self.conn is not None
        now = int(time.time())
        async with self.write_lock:
            await self.conn.execute(
                "INSERT INTO crm_notes(listing_id, stage, note, updated_at) VALUES (?, ?, '', ?) "
                "ON CONFLICT(listing_id) DO UPDATE SET stage=excluded.stage, updated_at=excluded.updated_at",
                (listing_id, stage, now),
            )
            await self.conn.commit()

    async def set_crm_note(self, listing_id: int, note: str) -> None:
        assert self.conn is not None
        now = int(time.time())
        async with self.write_lock:
            await self.conn.execute(
                "INSERT INTO crm_notes(listing_id, stage, note, updated_at) VALUES (?, 'shortlist', ?, ?) "
                "ON CONFLICT(listing_id) DO UPDATE SET note=excluded.note, updated_at=excluded.updated_at",
                (listing_id, note[:500], now),
            )
            await self.conn.commit()

    async def cleanup(self, scope: str, city: str) -> int:
        assert self.conn is not None
        async with self.write_lock:
            if scope == "archived":
                cur = await self.conn.execute(
                    "DELETE FROM listings WHERE status='archived' AND id NOT IN (SELECT listing_id FROM crm_notes)"
                )
            elif scope == "old30":
                cutoff = int(time.time()) - 30 * 86400
                cur = await self.conn.execute(
                    "DELETE FROM listings WHERE last_seen_at < ? AND id NOT IN (SELECT listing_id FROM crm_notes)",
                    (cutoff,),
                )
            elif scope == "city":
                cur = await self.conn.execute(
                    "DELETE FROM listings WHERE city=? AND id NOT IN (SELECT listing_id FROM crm_notes)",
                    (city.lower(),),
                )
            elif scope == "all":
                cur = await self.conn.execute(
                    "DELETE FROM listings WHERE id NOT IN (SELECT listing_id FROM crm_notes)"
                )
            else:
                return 0
            deleted = cur.rowcount or 0
            await self.conn.commit()
        return deleted

    async def update_provider_health(self, source: str, ok: bool, count: int = 0, error: str = "") -> int:
        assert self.conn is not None
        now = int(time.time())
        async with self.write_lock:
            if ok:
                await self.conn.execute(
                    "INSERT INTO provider_health(source, last_ok_at, consecutive_errors, last_count, last_error) "
                    "VALUES (?, ?, 0, ?, '') "
                    "ON CONFLICT(source) DO UPDATE SET last_ok_at=excluded.last_ok_at, consecutive_errors=0, "
                    "last_count=excluded.last_count, last_error=''",
                    (source, now, count),
                )
                await self.conn.commit()
                return 0
            async with self.conn.execute(
                "SELECT consecutive_errors FROM provider_health WHERE source=?", (source,)
            ) as cur:
                row = await cur.fetchone()
            errs = (int(row["consecutive_errors"]) if row else 0) + 1
            await self.conn.execute(
                "INSERT INTO provider_health(source, last_err_at, consecutive_errors, last_error) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(source) DO UPDATE SET last_err_at=excluded.last_err_at, "
                "consecutive_errors=excluded.consecutive_errors, last_error=excluded.last_error",
                (source, now, errs, error[:300]),
            )
            await self.conn.commit()
            return errs

    async def get_stats(self) -> dict[str, Any]:
        assert self.conn is not None
        out: dict[str, Any] = {}
        async with self.conn.execute("SELECT status, COUNT(*) AS cnt FROM listings GROUP BY status") as cur:
            out["by_status"] = {r["status"]: int(r["cnt"]) for r in await cur.fetchall()}
        async with self.conn.execute("SELECT COUNT(*) AS cnt FROM crm_notes") as cur:
            out["crm_count"] = int((await cur.fetchone())["cnt"])
        async with self.conn.execute("SELECT COUNT(*) AS cnt FROM search_zones WHERE enabled=1") as cur:
            out["zones_count"] = int((await cur.fetchone())["cnt"])
        async with self.conn.execute("SELECT * FROM provider_health ORDER BY source") as cur:
            out["providers"] = [dict(r) for r in await cur.fetchall()]
        out["db_size_kb"] = round(self.db_path.stat().st_size / 1024.0, 1) if self.db_path.exists() else 0.0
        return out

    async def queue_alert(self, listing_id: Optional[int], kind: str, text_html: str) -> None:
        assert self.conn is not None
        async with self.write_lock:
            await self.conn.execute(
                "INSERT INTO pending_alerts(listing_id, kind, text_html, created_at) VALUES (?, ?, ?, ?)",
                (listing_id, kind, text_html, int(time.time())),
            )
            await self.conn.commit()

    async def pop_pending_alerts(self) -> list[dict[str, Any]]:
        assert self.conn is not None
        async with self.write_lock:
            async with self.conn.execute("SELECT * FROM pending_alerts ORDER BY id ASC") as cur:
                rows = [dict(r) for r in await cur.fetchall()]
            if rows:
                await self.conn.execute("DELETE FROM pending_alerts")
                await self.conn.commit()
        return rows

    async def create_gzip_backup(self, out_dir: Path) -> Path:
        assert self.conn is not None
        ts = time.strftime("%Y%m%d_%H%M%S")
        raw_snap = out_dir / f"flatradar_{ts}.db"
        gz_path = out_dir / f"flatradar_{ts}.db.gz"
        async with self.write_lock:
            await self.conn.execute(f"VACUUM INTO '{raw_snap.as_posix()}'")
        with open(raw_snap, "rb") as f_in, gzip.open(gz_path, "wb", compresslevel=6) as f_out:
            shutil.copyfileobj(f_in, f_out)
        raw_snap.unlink(missing_ok=True)
        return gz_path

    async def restore_from_gzip(self, gz_path: Path) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_db = Path(td) / "restored.db"
            with gzip.open(gz_path, "rb") as f_in, open(tmp_db, "wb") as f_out:
                shutil.copyfileobj(f_in, f_out)
            with open(tmp_db, "rb") as chk:
                if chk.read(16) != b"SQLite format 3\x00":
                    raise ValueError("Файл не является корректным бэкапом SQLite.")
            await self.close()
            for suffix in ("", "-wal", "-shm"):
                Path(f"{self.db_path}{suffix}").unlink(missing_ok=True)
            shutil.copy2(tmp_db, self.db_path)
            await self.connect()


try:
    from aiogram.fsm.state import State
    from aiogram.fsm.storage.base import BaseStorage, StateType, StorageKey

    class SQLiteFSMStorage(BaseStorage):
        def __init__(self, db: Database):
            self.db = db

        @staticmethod
        def _make_key(key: StorageKey) -> str:
            return f"{key.bot_id}:{key.chat_id}:{key.user_id}:{key.destiny}"

        async def set_state(self, key: StorageKey, state: StateType = None) -> None:
            assert self.db.conn is not None
            st_val = state.state if isinstance(state, State) else state
            k = self._make_key(key)
            async with self.db.write_lock:
                await self.db.conn.execute(
                    "INSERT INTO fsm_storage(storage_key, state, data_json) VALUES (?, ?, '{}') "
                    "ON CONFLICT(storage_key) DO UPDATE SET state=excluded.state",
                    (k, st_val),
                )
                await self.db.conn.commit()

        async def get_state(self, key: StorageKey) -> Optional[str]:
            assert self.db.conn is not None
            async with self.db.conn.execute(
                "SELECT state FROM fsm_storage WHERE storage_key=?", (self._make_key(key),)
            ) as cur:
                row = await cur.fetchone()
                return row["state"] if row else None

        async def set_data(self, key: StorageKey, data: dict[str, Any]) -> None:
            assert self.db.conn is not None
            payload = json.dumps(data, ensure_ascii=False)
            async with self.db.write_lock:
                await self.db.conn.execute(
                    "INSERT INTO fsm_storage(storage_key, state, data_json) VALUES (?, NULL, ?) "
                    "ON CONFLICT(storage_key) DO UPDATE SET data_json=excluded.data_json",
                    (self._make_key(key), payload),
                )
                await self.db.conn.commit()

        async def get_data(self, key: StorageKey) -> dict[str, Any]:
            assert self.db.conn is not None
            async with self.db.conn.execute(
                "SELECT data_json FROM fsm_storage WHERE storage_key=?", (self._make_key(key),)
            ) as cur:
                row = await cur.fetchone()
                return json.loads(row["data_json"]) if row and row["data_json"] else {}

        async def close(self) -> None:
            return None
except ImportError:
    SQLiteFSMStorage = None  # type: ignore
