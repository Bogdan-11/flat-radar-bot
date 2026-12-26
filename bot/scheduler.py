from __future__ import annotations

import asyncio
import datetime as dt
import html
import logging
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

from aiogram import Bot
from aiogram.types import FSInputFile

from bot.config import AppConfig
from bot.db import Database, make_fingerprint
from bot.fx import FXService
from bot.geo import distance_to_center_m, matches_geo_filter
from bot.scorer import compute_liquidity_score, evaluate_edge_floor_filter, get_reference_median_usd_m2
from providers.base import BaseProvider

log = logging.getLogger(__name__)


def is_quiet_hours(quiet_spec: str) -> bool:
    try:
        start_s, end_s = quiet_spec.strip().split("-")
        sh, sm = map(int, start_s.split(":"))
        eh, em = map(int, end_s.split(":"))
        now = dt.datetime.now().time()
        t_start, t_end = dt.time(sh, sm), dt.time(eh, em)
        return (t_start <= now <= t_end) if t_start <= t_end else (now >= t_start or now <= t_end)
    except Exception:
        return False


def format_listing_alert(
    kind: str, lid: int, row: dict[str, Any], currency: str,
    delta_base: float = 0.0, delta_pct: float = 0.0, dup_count: int = 1, notes: Optional[list[str]] = None,
) -> str:
    if kind == "new":
        header = "🔨 <b>НОВЫЙ АУКЦИОН</b>" if row.get("is_auction") else "🆕 <b>НОВАЯ КВАРТИРА</b>"
    elif kind == "price_drop":
        header = f"📉 <b>СНИЖЕНИЕ ЦЕНЫ: {delta_base:,.0f} {currency} ({delta_pct:+.1f}%)</b>".replace(",", " ")
    else:
        header = f"📈 <b>ИЗМЕНЕНИЕ ЦЕНЫ: {delta_base:+,.0f} {currency} ({delta_pct:+.1f}%)</b>".replace(",", " ")

    tag_budget = "💬 <i>Буфер под торг</i>" if row.get("in_budget") == 2 else "🎯 <i>В бюджете</i>"
    price_line = f"💰 <b>{float(row['price_base']):,.0f} {currency}</b> (~${float(row['price_usd']):,.0f}) | {tag_budget}".replace(",", " ")

    area_parts = []
    if row.get("rooms"):
        area_parts.append(f"{row['rooms']}-комн.")
    if row.get("area_total"):
        a = f"{row['area_total']:.1f}" + (f" / жил. {row['area_living']:.1f}" if row.get("area_living") else "")
        area_parts.append(f"{a} м²")
    if row.get("floor"):
        fl = f"{row['floor']}/{row['floors_total']}" if row.get("floors_total") else str(row["floor"])
        area_parts.append(f"эт. {fl}")

    loc_parts = [x for x in [row.get("district"), f"м. {row['metro_name']}" if row.get("metro_name") else "", row.get("address")] if x]
    if row.get("metro_dist_m") and row.get("metro_name"):
        loc_parts[1 if row.get("district") else 0] += f" ({row['metro_dist_m']} м)"

    lines = [
        header, price_line,
        f"⭐ Скоринг ликвидности: <b>{float(row.get('liquidity_score') or 0):.1f}/100</b>"
        + (f" | Аренда: <b>~{float(row.get('net_yield_pct') or 0):.1f}%</b>" if row.get("net_yield_pct") else ""),
    ]
    if area_parts:
        lines.append("📐 " + " | ".join(area_parts))
    if loc_parts:
        lines.append("📍 " + html.escape(" • ".join(loc_parts[:3])))
    if notes:
        lines.append(" ".join(html.escape(n) for n in notes[:3]))
    if dup_count > 1:
        lines.append(f"🔁 Найдена на <b>{dup_count}</b> площадках — проверьте лучшую цену")
    lines.append(
        f"🌐 Источник: <b>{html.escape(str(row['source']))}</b> (ID #{lid}) — "
        f"<a href=\"{html.escape(str(row['url']))}\">Открыть объявление</a>"
    )
    return "\n".join(lines)


class MonitorService:
    def __init__(self, cfg: AppConfig, db: Database, fx: FXService, providers: dict[str, BaseProvider], bot: Bot):
        self.cfg, self.db, self.fx, self.providers, self.bot = cfg, db, fx, providers, bot
        self._scan_lock = asyncio.Lock()
        self._last_verify_ts = 0.0
        self._last_backup_ts = time.time()
        self._stop_event = asyncio.Event()

    def stop(self) -> None:
        self._stop_event.set()

    async def _send_admin(self, text_html: str, listing_id: Optional[int] = None) -> None:
        if not self.cfg.admin_chat_id:
            return
        from bot.handlers import build_card_actions_kb
        kb = build_card_actions_kb(listing_id) if listing_id else None
        try:
            await self.bot.send_message(self.cfg.admin_chat_id, text_html, disable_web_page_preview=True, reply_markup=kb)
            await asyncio.sleep(1.05)
        except Exception as e:
            log.warning("Ошибка отправки сообщения в Telegram: %s", e)

    async def run_scan(self, silent: bool = False) -> dict[str, int]:
        async with self._scan_lock:
            await self.fx.refresh()
            settings = await self.db.load_settings(self.cfg.default_runtime_settings())
            zones = await self.db.list_zones()
            stats = {"checked": 0, "matched": 0, "new": 0, "drops": 0, "ups": 0, "errors": 0}

            currency, city, country = str(settings["currency"]).upper(), str(settings["city"]).lower(), str(settings["country_code"]).upper()
            target_max = float(settings["target_max"])
            buffer_max = max(target_max, float(settings["watch_buffer_max"]))
            quiet = is_quiet_hours(self.cfg.quiet_hours)

            db_stats = await self.db.get_stats()
            if sum(db_stats.get("by_status", {}).values()) == 0:
                silent = True

            query = {
                "city": city, "country_code": country, "market_type": settings["market_type"],
                "include_auctions": settings["include_auctions"], "max_price_base": buffer_max,
                "max_price_byn": self.fx.convert(buffer_max, currency, "BYN"),
                "max_price_usd": self.fx.convert(buffer_max, currency, "USD"),
                "max_pages": self.cfg.max_pages_per_source,
            }

            for slug, provider in self.providers.items():
                if provider.country_code.upper() != country:
                    continue
                seen_ids: set[str] = set()
                try:
                    async for raw in provider.search(query):
                        stats["checked"] += 1
                        seen_ids.add(raw.external_id)

                        price_base = self.fx.convert(raw.price_orig, raw.currency_orig, currency)
                        price_usd = self.fx.convert(raw.price_orig, raw.currency_orig, "USD")
                        if price_base <= 0 or price_base > buffer_max or price_base < float(settings.get("min", 0)):
                            continue
                        if settings["market_type"] == "secondary" and not raw.is_secondary and not raw.is_auction:
                            continue
                        if not settings["include_auctions"] and raw.is_auction:
                            continue

                        # Если у площадки нет координат на списке (например Domovita), сначала допарсим карточку
                        if raw.lat is None and raw.lon is None and not raw.is_auction:
                            raw = await provider.enrich_details(raw)

                        geo_ok, metro_st, metro_dist, metro_grp, metro_bonus = matches_geo_filter(
                            raw.lat, raw.lon, raw.metro_name, str(settings["geo_preset"]),
                            int(settings["metro_radius_m"]), self.cfg.presets, zones, city,
                            address_raw=f"{raw.address} {raw.title}",
                        )
                        if not geo_ok and not raw.is_auction:
                            continue

                        raw = await provider.enrich_details(raw)

                        med_usd = await self.db.get_local_median_price_m2(
                            city, raw.district, raw.rooms, middle_floors_only=True
                        )
                        ref_med_usd = get_reference_median_usd_m2(med_usd, city, raw.district, self.cfg.presets)

                        if not raw.is_auction:
                            if raw.rooms is not None and (raw.rooms < int(settings["min_rooms"]) or raw.rooms > int(settings["max_rooms"])):
                                continue
                            if raw.area_total is not None and raw.area_total < float(settings["min_area_total"]):
                                continue
                            if raw.area_living is not None and raw.area_living < float(settings["min_area_living"]):
                                continue
                            flr_ok, _, _ = evaluate_edge_floor_filter(
                                floor=raw.floor,
                                floors_total=raw.floors_total,
                                price_usd=price_usd,
                                area_total=raw.area_total,
                                ref_median_usd_m2=ref_med_usd,
                                settings=settings,
                            )
                            if not flr_ok:
                                continue
                        center_dist = distance_to_center_m(raw.lat, raw.lon, self.cfg.presets) if city == "minsk" else None
                        sb = compute_liquidity_score(
                            price_base=price_base, price_usd=price_usd, area_total=raw.area_total,
                            area_living=raw.area_living, rooms=raw.rooms, floor=raw.floor,
                            floors_total=raw.floors_total, year_built=raw.year_built, wall_type=raw.wall_type,
                            repair_state=raw.repair_state, metro_dist_m=metro_dist, metro_bonus=metro_bonus,
                            is_owner=raw.is_owner, is_auction=raw.is_auction, auction_risks=raw.auction_risks,
                            city=city, district=raw.district, currency=currency,
                            local_median_usd_m2=med_usd, presets=self.cfg.presets, settings=settings,
                            center_dist_m=center_dist, metro_name=metro_st or raw.metro_name,
                        )

                        price_m2_usd = round(price_usd / raw.area_total, 1) if raw.area_total and raw.area_total > 5 else None
                        fp = make_fingerprint(city, raw.address or raw.title, raw.area_total, raw.floor)
                        in_budget = 1 if price_base <= target_max else 2

                        rec = {
                            "source": raw.source, "external_id": raw.external_id, "fingerprint": fp,
                            "url": raw.url, "title": raw.title, "city": city, "country_code": country,
                            "district": raw.district, "address": raw.address,
                            "metro_name": metro_st or raw.metro_name, "metro_dist_m": metro_dist,
                            "metro_group": metro_grp, "rooms": raw.rooms, "area_total": raw.area_total,
                            "area_living": raw.area_living, "area_kitchen": raw.area_kitchen,
                            "floor": raw.floor, "floors_total": raw.floors_total, "year_built": raw.year_built,
                            "wall_type": raw.wall_type, "repair_state": raw.repair_state,
                            "is_secondary": raw.is_secondary, "is_auction": raw.is_auction, "is_owner": raw.is_owner,
                            "price_orig": raw.price_orig, "currency_orig": raw.currency_orig,
                            "price_base": price_base, "price_usd": price_usd, "price_m2_usd": price_m2_usd,
                            "lat": raw.lat, "lon": raw.lon, "description": raw.description,
                            "auction_deposit": raw.auction_deposit, "auction_deadline": raw.auction_deadline,
                            "auction_risks": raw.auction_risks, "liquidity_score": sb.total,
                            "discount_pct": sb.discount_pct, "net_yield_pct": sb.net_yield_pct, "in_budget": in_budget,
                        }

                        event, lid, delta_base, delta_pct = await self.db.upsert_listing(
                            rec, min_price_change_pct=float(settings["min_price_change_pct"])
                        )
                        if event == "hidden":
                            continue
                        stats["matched"] += 1

                        if event in ("new", "price_drop", "price_up"):
                            if event == "new":
                                stats["new"] += 1
                            elif event == "price_drop":
                                stats["drops"] += 1
                            else:
                                stats["ups"] += 1

                            if not silent and (event != "price_up" or in_budget == 1):
                                dups = await self.db.get_duplicates(fp)
                                msg = format_listing_alert(event, lid, rec, currency, delta_base, delta_pct, len(dups), sb.notes)
                                is_sniper = sb.total >= self.cfg.sniper_min_score or (
                                    event == "price_drop" and abs(delta_pct) >= self.cfg.sniper_min_discount_pct
                                )
                                if quiet and not is_sniper:
                                    await self.db.queue_alert(lid, event, msg)
                                else:
                                    await self._send_admin(msg, listing_id=lid)

                    await self.db.update_provider_health(slug, ok=True, count=len(seen_ids))
                    if seen_ids:
                        await self.db.increment_misses_for_source(slug, seen_ids)
                except Exception as e:
                    stats["errors"] += 1
                    errs = await self.db.update_provider_health(slug, ok=False, error=str(e))
                    log.error("Ошибка провайдера %s (%d подряд): %s", slug, errs, e)
                    if errs == 3:
                        await self._send_admin(
                            f"⚠️ Провайдер <b>{html.escape(slug)}</b> дал сбой 3 раза подряд: "
                            f"<code>{html.escape(str(e)[:200])}</code>.\nАвтоудаление его объявлений приостановлено."
                        )

            if silent and stats["new"] > 0:
                await self._send_admin(
                    f"✅ <b>Первичная тихая индексация завершена!</b>\n"
                    f"Проверено объявлений: <b>{stats['checked']}</b>\n"
                    f"Добавлено по вашим критериям: <b>{stats['new']}</b>\n"
                    f"Откройте /menu для просмотра по сайтам, районам, Топ-10 и аукционам."
                )

            await self.db.shrink_memory()
            return stats

    async def run_verification_pass(self) -> dict[str, int]:
        candidates = await self.db.get_verify_candidates(limit=self.cfg.verify_batch_size)
        res_stats = {"checked": 0, "archived": 0, "purged": 0}
        for row in candidates:
            prov = self.providers.get(row["source"])
            if not prov:
                continue
            res_stats["checked"] += 1
            vr = await prov.check_alive(row["url"], row["external_id"])
            if vr.state == "ACTIVE":
                await self.db.mark_verified_active(int(row["id"]))
            elif vr.state == "ARCHIVED":
                in_crm = await self.db.mark_verified_archived(int(row["id"]))
                res_stats["archived"] += 1
                if in_crm:
                    await self._send_admin(
                        f"🗑 <b>Снято с продажи (из вашего Избранного/CRM):</b>\n"
                        f"#{row['id']} — {html.escape(str(row['title']))}\nПричина: <code>{html.escape(vr.reason)}</code>"
                    )
            else:
                if await self.db.record_verify_transient_error(int(row["id"])):
                    res_stats["archived"] += 1

        res_stats["purged"] = await self.db.purge_old_archived(days=self.cfg.archive_delete_after_days)
        await self.db.shrink_memory()
        return res_stats

    async def flush_morning_digest(self) -> None:
        if is_quiet_hours(self.cfg.quiet_hours):
            return
        pending = await self.db.pop_pending_alerts()
        if not pending:
            return
        chunk = f"🌅 <b>Утренний дайджест за ночь ({len(pending)} событий):</b>\n\n"
        for item in pending:
            entry = item["text_html"] + "\n\n"
            if len(chunk) + len(entry) > 3800:
                await self._send_admin(chunk)
                chunk = ""
            chunk += entry
        if chunk.strip():
            await self._send_admin(chunk)

    async def send_backup_to_admin(self) -> None:
        if not self.cfg.admin_chat_id:
            return
        with tempfile.TemporaryDirectory() as td:
            gz = await self.db.create_gzip_backup(Path(td))
            size_kb = gz.stat().st_size / 1024.0
            await self.bot.send_document(
                self.cfg.admin_chat_id,
                FSInputFile(gz, filename=gz.name),
                caption=f"💾 Автобэкап SQLite ({size_kb:.1f} КБ). Для восстановления отправьте этот файл с подписью /restore.",
            )

    async def background_loop(self) -> None:
        log.info("Фоновый цикл мониторинга запущен (интервал %d мин).", self.cfg.poll_interval_minutes)
        while not self._stop_event.is_set():
            try:
                settings = await self.db.load_settings(self.cfg.default_runtime_settings())
                if not settings.get("paused", False):
                    await self.run_scan(silent=False)
                await self.flush_morning_digest()
                now = time.time()
                if now - self._last_verify_ts >= self.cfg.verify_interval_hours * 3600:
                    await self.run_verification_pass()
                    self._last_verify_ts = now
                if now - self._last_backup_ts >= self.cfg.backup_interval_days * 86400:
                    await self.send_backup_to_admin()
                    self._last_backup_ts = now
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.exception("Ошибка в фоновом цикле: %s", e)

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.cfg.poll_interval_minutes * 60)
            except asyncio.TimeoutError:
                pass
