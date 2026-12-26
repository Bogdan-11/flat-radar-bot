from __future__ import annotations

import html
import logging
import tempfile
from pathlib import Path
from typing import Any, Optional

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup,
    KeyboardButton, Message, ReplyKeyboardMarkup, WebAppInfo,
)

from bot.config import AppConfig
from bot.db import Database
from bot.exporter import export_csv, export_html_map, export_html_table, export_xlsx
from bot.fx import FXService
from bot.geo import parse_webapp_zones
from bot.scheduler import MonitorService
from bot.scorer import format_deal_calculator

log = logging.getLogger(__name__)


class InputStates(StatesGroup):
    waiting_budget = State()
    waiting_city_country = State()
    waiting_crm_note = State()


def build_reply_kb(cfg: AppConfig, center: Optional[tuple[float, float]] = None) -> ReplyKeyboardMarkup:
    rows: list[list[KeyboardButton]] = []
    if cfg.map_webapp_url:
        lat, lon = center or cfg.default_center
        url = f"{cfg.map_webapp_url}#lat={lat}&lon={lon}&z={cfg.default_zoom}"
        rows.append([KeyboardButton(text="🗺 Выбрать зону на карте", web_app=WebAppInfo(url=url))])
    rows.append([KeyboardButton(text="📋 Главное меню"), KeyboardButton(text="🔄 Сканировать")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def build_main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🌐 По сайтам", callback_data="m:sites"), InlineKeyboardButton(text="🏆 Топ-10 (жил. м²)", callback_data="m:top10")],
        [InlineKeyboardButton(text="🔨 Аукционы", callback_data="m:auc:0"), InlineKeyboardButton(text="📍 По районам/зонам", callback_data="m:dists")],
        [InlineKeyboardButton(text="⚙️ Критерии / Город", callback_data="m:set"), InlineKeyboardButton(text="📊 Экспорт таблицы", callback_data="m:exp")],
        [InlineKeyboardButton(text="⭐ Избранное (CRM)", callback_data="m:crm:0"), InlineKeyboardButton(text="📉 Снижения цен", callback_data="m:drops")],
        [InlineKeyboardButton(text="🧹 Очистка базы", callback_data="m:clr"), InlineKeyboardButton(text="📈 Статус", callback_data="m:stat")],
    ])


def build_card_actions_kb(listing_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="⭐ Избранное", callback_data=f"crm:s:{listing_id}"),
            InlineKeyboardButton(text="📞 Звонок", callback_data=f"crm:c:{listing_id}"),
            InlineKeyboardButton(text="👀 Осмотр", callback_data=f"crm:v:{listing_id}"),
        ],
        [
            InlineKeyboardButton(text="📝 Заметка", callback_data=f"crm:n:{listing_id}"),
            InlineKeyboardButton(text="🧮 Расчёт", callback_data=f"calc:{listing_id}"),
            InlineKeyboardButton(text="🙈 Скрыть", callback_data=f"crm:h:{listing_id}"),
        ],
    ])


def _floor_mode_label(s: dict[str, Any]) -> str:
    if not s.get("exclude_first_floor") and not s.get("exclude_last_floor"):
        return "разрешены без ограничений"
    if s.get("allow_edge_floor_with_discount", True):
        pct = float(s.get("edge_floor_min_discount_pct", 10.0))
        return f"только со скидкой от −{pct:.0f}%/м²"
    return "строго исключены"


def _is_allowed(user_id: int, cfg: AppConfig) -> bool:
    return not cfg.allowed_user_ids or user_id in cfg.allowed_user_ids


async def _safe_edit(cb: CallbackQuery, text: str, kb: Optional[InlineKeyboardMarkup] = None) -> None:
    try:
        if cb.message:
            await cb.message.edit_text(text, reply_markup=kb, disable_web_page_preview=True)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e).lower():
            log.debug("edit_text warning: %s", e)


def _format_list_page(rows: list[dict[str, Any]], title: str, currency: str, page: int, total: int, per_page: int = 5) -> str:
    if not rows:
        return f"<b>{html.escape(title)}</b>\n\nПока нет подходящих предложений. Нажмите «🔄 Сканировать» или расширьте критерии."
    pages = max(1, (total + per_page - 1) // per_page)
    lines = [f"<b>{html.escape(title)}</b> (стр. {page + 1}/{pages}, всего: {total})\n"]
    for idx, r in enumerate(rows, start=page * per_page + 1):
        fl = f"{r['floor']}/{r['floors_total']}" if r.get("floor") and r.get("floors_total") else str(r.get("floor") or "—")
        area = f"{r['area_total']:.1f}" if r.get("area_total") else "—"
        if r.get("area_living"):
            area += f" (жил. {r['area_living']:.1f})"
        loc = " • ".join(x for x in [r.get("district"), f"м. {r['metro_name']}" if r.get("metro_name") else ""] if x)
        icon = "🔨" if r.get("is_auction") else ("⭐" if r.get("crm_stage") else "🏠")
        crm_tag = f" [{r['crm_stage']}]" if r.get("crm_stage") else ""
        entry = (
            f"{idx}. {icon} <b>{float(r['price_base']):,.0f} {currency}</b> (~${float(r['price_usd']):,.0f}) | "
            f"Скоринг <b>{float(r.get('liquidity_score') or 0):.0f}</b>{crm_tag}\n"
            f"   📐 {r.get('rooms') or '?'}к | {area} м² | эт. {fl} | {html.escape(str(r['source']))}\n"
            f"   📍 {html.escape(loc or r.get('address') or 'Адрес уточняется')[:75]}\n"
            f"   🔗 <a href=\"{html.escape(str(r['url']))}\">Открыть</a> | Карточка: /item_{r['id']}"
        ).replace(",", " ")
        lines.append(entry)
    return "\n".join(lines)


def _nav_kb(prefix: str, page: int, total: int, per_page: int = 5, back_cb: str = "m:home") -> InlineKeyboardMarkup:
    btns: list[InlineKeyboardButton] = []
    if page > 0:
        btns.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"{prefix}:{page - 1}"))
    if (page + 1) * per_page < total:
        btns.append(InlineKeyboardButton(text="Вперёд ➡️", callback_data=f"{prefix}:{page + 1}"))
    rows = ([btns] if btns else []) + [[InlineKeyboardButton(text="🏠 В главное меню", callback_data=back_cb)]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def register_handlers(cfg: AppConfig, db: Database, fx: FXService, monitor: MonitorService) -> Router:
    r = Router()

    @r.message(CommandStart())
    async def cmd_start(msg: Message) -> None:
        if not msg.from_user or not _is_allowed(msg.from_user.id, cfg):
            await msg.answer("⛔ Доступ ограничен (ваш ID не указан в ALLOWED_USER_IDS).")
            return
        s = await db.load_settings(cfg.default_runtime_settings())
        center = cfg.default_center
        city_info = cfg.presets.get("by_cities_bbox", {}).get(s["city"])
        if city_info:
            center = (float(city_info["lat"]), float(city_info["lon"]))
        await msg.answer(
            (
                f"👋 <b>FlatRadar запущен!</b>\n"
                f"Профиль: <b>{html.escape(s['country_code'])} / {html.escape(s['city'])}</b>\n"
                f"Бюджет: цель до <b>{s['target_min']:,.0f}</b>, край <b>{s['target_max']:,.0f} {s['currency']}</b> "
                f"(буфер до {s['watch_buffer_max']:,.0f})"
            ).replace(",", " "),
            reply_markup=build_reply_kb(cfg, center),
        )
        await msg.answer("📋 <b>Панель управления:</b>", reply_markup=build_main_menu_kb())

    @r.message(Command("menu"))
    @r.message(F.text == "📋 Главное меню")
    async def cmd_menu(msg: Message) -> None:
        if not msg.from_user or not _is_allowed(msg.from_user.id, cfg):
            return
        await msg.answer("📋 <b>Панель управления FlatRadar:</b>", reply_markup=build_main_menu_kb())

    @r.message(F.web_app_data)
    async def on_webapp_data(msg: Message) -> None:
        if not msg.from_user or not _is_allowed(msg.from_user.id, cfg) or not msg.web_app_data:
            return
        try:
            zones = parse_webapp_zones(msg.web_app_data.data)
            cnt = await db.replace_zones(zones, append=False)
            await db.set_setting("geo_preset", "map_zones")
            names = "\n".join(f"• {html.escape(z.name)}" for z in zones)
            await msg.answer(
                f"🗺 <b>Сохранено зон с карты: {cnt}</b>\n{names}\n\n"
                f"Режим географии переключён на <b>«Зоны с карты»</b>.\n"
                f"Запустите /scan, чтобы обновить выдачу по новой области.",
                reply_markup=build_main_menu_kb(),
            )
        except Exception as e:
            await msg.answer(f"❌ Не удалось прочитать зону с карты: <code>{html.escape(str(e))}</code>")

    @r.message(Command("scan"))
    @r.message(F.text == "🔄 Сканировать")
    async def cmd_scan(msg: Message) -> None:
        if not msg.from_user or not _is_allowed(msg.from_user.id, cfg):
            return
        wait = await msg.answer("🔄 Запускаю внеочередной обход всех площадок и аукционов...")
        st = await monitor.run_scan(silent=False)
        await wait.edit_text(
            f"✅ <b>Сканирование завершено:</b>\n"
            f"• Проверено объявлений: <b>{st['checked']}</b>\n"
            f"• Прошло фильтры: <b>{st['matched']}</b>\n"
            f"• Новых: <b>{st['new']}</b> | Снижений: <b>{st['drops']}</b> | Ошибок: <b>{st['errors']}</b>",
            reply_markup=build_main_menu_kb(),
        )

    @r.message(Command("verify"))
    async def cmd_verify(msg: Message) -> None:
        if not msg.from_user or not _is_allowed(msg.from_user.id, cfg):
            return
        wait = await msg.answer("🔎 Проверяю актуальность объявлений...")
        res = await monitor.run_verification_pass()
        await wait.edit_text(
            f"✅ Проверка завершена: проверено <b>{res['checked']}</b>, "
            f"переведено в архив <b>{res['archived']}</b>, удалено старых <b>{res['purged']}</b>."
        )

    @r.message(Command("backup"))
    async def cmd_backup(msg: Message) -> None:
        if not msg.from_user or not _is_allowed(msg.from_user.id, cfg):
            return
        await monitor.send_backup_to_admin()

    @r.message(F.document & F.caption.startswith("/restore"))
    async def cmd_restore(msg: Message, bot: Bot) -> None:
        if not msg.from_user or not _is_allowed(msg.from_user.id, cfg) or not msg.document:
            return
        try:
            with tempfile.TemporaryDirectory() as td:
                dest = Path(td) / "backup.db.gz"
                await bot.download(msg.document, destination=dest)
                await db.restore_from_gzip(dest)
            await msg.answer("✅ База данных успешно восстановлена из бэкапа!")
        except Exception as e:
            await msg.answer(f"❌ Ошибка восстановления: <code>{html.escape(str(e))}</code>")

    @r.message(Command("pause"))
    async def cmd_pause(msg: Message) -> None:
        if not msg.from_user or not _is_allowed(msg.from_user.id, cfg):
            return
        await db.set_setting("paused", True)
        await msg.answer("⏸ Фоновый мониторинг поставлен на паузу. Для запуска: /resume")

    @r.message(Command("resume"))
    async def cmd_resume(msg: Message) -> None:
        if not msg.from_user or not _is_allowed(msg.from_user.id, cfg):
            return
        await db.set_setting("paused", False)
        await msg.answer("▶️ Фоновый мониторинг возобновлён.")

    @r.message(Command("about"))
    async def cmd_about(msg: Message) -> None:
        if not msg.from_user or not _is_allowed(msg.from_user.id, cfg):
            return
        await msg.answer(
            "ℹ️ <b>FlatRadar Open-Source v1.0</b>\n"
            "• Карты: OpenStreetMap / OpenFreeMap (без API-ключей)\n"
            "• Курсы валют: НБРБ, Frankfurter API v2, Rates By Exchange Rate API\n"
            "• Хранилище: SQLite WAL (Low-RAM)"
        )

    @r.message(F.text.regexp(r"^/item_(\d+)$"))
    async def cmd_item_detail(msg: Message) -> None:
        if not msg.from_user or not _is_allowed(msg.from_user.id, cfg) or not msg.text:
            return
        lid = int(msg.text.split("_")[1])
        row = await db.get_listing(lid)
        if not row:
            await msg.answer("Объявление не найдено.")
            return
        s = await db.load_settings(cfg.default_runtime_settings())
        dups = await db.get_duplicates(row["fingerprint"])
        dup_txt = ""
        if len(dups) > 1:
            links = ", ".join(
                f"<a href=\"{html.escape(d['url'])}\">{html.escape(d['source'])} ({float(d['price_base']):,.0f})</a>".replace(",", " ")
                for d in dups
            )
            dup_txt = f"\n🔁 <b>Дубликаты на других сайтах:</b> {links}"
        fl = f"{row['floor']}/{row['floors_total']}" if row.get("floor") and row.get("floors_total") else str(row.get("floor") or "—")
        note_txt = f"\n📝 <b>Заметка:</b> {html.escape(row['crm_note'])}" if row.get("crm_note") else ""
        risk_txt = f"\n⚠️ <b>Риски/Аукцион:</b> {html.escape(row['auction_risks'])}" if row.get("auction_risks") else ""
        text = (
            f"🏠 <b>Объект #{lid}</b> ({html.escape(str(row['source']))})\n"
            f"💰 <b>{float(row['price_base']):,.0f} {s['currency']}</b> (~${float(row['price_usd']):,.0f})\n"
            f"⭐ Скоринг: <b>{float(row.get('liquidity_score') or 0):.1f}/100</b> | "
            f"Дисконт: <b>{float(row.get('discount_pct') or 0):+.1f}%</b> | "
            f"Аренда: <b>~{float(row.get('net_yield_pct') or 0):.1f}%</b>\n"
            f"📐 {row.get('rooms') or '?'}к | общ. {row.get('area_total') or '—'} / жил. {row.get('area_living') or '—'} м² | эт. {fl}\n"
            f"📍 {html.escape(str(row.get('district') or ''))} {html.escape(str(row.get('metro_name') or ''))} — "
            f"{html.escape(str(row.get('address') or row.get('title') or ''))}\n"
            f"📝 {html.escape(str(row.get('description') or '')[:350])}"
            f"{risk_txt}{note_txt}{dup_txt}\n"
            f"🔗 <a href=\"{html.escape(str(row['url']))}\">Открыть оригинал</a>"
        ).replace(",", " ")
        await msg.answer(text, reply_markup=build_card_actions_kb(lid), disable_web_page_preview=True)

    @r.callback_query(F.data == "m:home")
    async def cb_home(cb: CallbackQuery) -> None:
        await _safe_edit(cb, "📋 <b>Панель управления FlatRadar:</b>", build_main_menu_kb())
        await cb.answer()

    @r.callback_query(F.data == "m:sites")
    async def cb_sites(cb: CallbackQuery) -> None:
        s = await db.load_settings(cfg.default_runtime_settings())
        counts = await db.count_by_source(s["city"])
        rows = [[InlineKeyboardButton(text=f"🌐 {src} ({cnt})", callback_data=f"site:{src}:0")] for src, cnt in counts]
        rows.append([InlineKeyboardButton(text="🏠 В главное меню", callback_data="m:home")])
        txt = f"🌐 <b>Выберите площадку ({html.escape(s['city'])}):</b>" if counts else "🌐 Активных объявлений пока нет. Запустите /scan."
        await _safe_edit(cb, txt, InlineKeyboardMarkup(inline_keyboard=rows))
        await cb.answer()

    @r.callback_query(F.data.startswith("site:"))
    async def cb_site_page(cb: CallbackQuery) -> None:
        _, src, page_s = cb.data.split(":", 2)
        page = int(page_s)
        s = await db.load_settings(cfg.default_runtime_settings())
        items, total = await db.query_listings(city=s["city"], source=src, sort_by=s["sort_by"], limit=5, offset=page * 5)
        await _safe_edit(cb, _format_list_page(items, f"🌐 Площадка: {src}", s["currency"], page, total), _nav_kb(f"site:{src}", page, total, back_cb="m:sites"))
        await cb.answer()

    @r.callback_query(F.data == "m:top10")
    async def cb_top10(cb: CallbackQuery) -> None:
        s = await db.load_settings(cfg.default_runtime_settings())
        items, _ = await db.query_listings(city=s["city"], max_price_base=float(s["target_max"]), require_living_area=True, sort_by="area_living_desc", limit=10, offset=0)
        if not items:
            items, _ = await db.query_listings(city=s["city"], max_price_base=float(s["target_max"]), sort_by="score_desc", limit=10, offset=0)
        title = f"🏆 Топ-10 макс. жилой площади (до {float(s['target_max']):,.0f} {s['currency']})".replace(",", " ")
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🏠 В главное меню", callback_data="m:home")]])
        await _safe_edit(cb, _format_list_page(items, title, s["currency"], 0, len(items), per_page=10), kb)
        await cb.answer()

    @r.callback_query(F.data.startswith("m:auc:"))
    async def cb_auctions(cb: CallbackQuery) -> None:
        page = int(cb.data.split(":")[2])
        s = await db.load_settings(cfg.default_runtime_settings())
        items, total = await db.query_listings(city=s["city"], auctions_only=True, sort_by="price_asc", limit=5, offset=page * 5)
        await _safe_edit(cb, _format_list_page(items, "🔨 Активные аукционные предложения", s["currency"], page, total), _nav_kb("m:auc", page, total))
        await cb.answer()

    @r.callback_query(F.data == "m:dists")
    async def cb_districts(cb: CallbackQuery) -> None:
        s = await db.load_settings(cfg.default_runtime_settings())
        dists = await db.count_by_district(s["city"])
        zones = await db.list_zones()
        rows = [[InlineKeyboardButton(text=f"📍 {dname} ({cnt})", callback_data=f"dst:{idx}:0")] for idx, (dname, cnt) in enumerate(dists[:15])]
        for z in zones:
            rows.append([InlineKeyboardButton(text=f"🗺 {'✅' if z.enabled else '⬜'} {z.name}", callback_data=f"zn:{z.id}:0")])
        rows.append([InlineKeyboardButton(text="🏠 В главное меню", callback_data="m:home")])
        await _safe_edit(cb, "📍 <b>Выберите район или сохранённую зону карты:</b>", InlineKeyboardMarkup(inline_keyboard=rows))
        await cb.answer()

    @r.callback_query(F.data.startswith("dst:"))
    async def cb_district_page(cb: CallbackQuery) -> None:
        _, idx_s, page_s = cb.data.split(":")
        idx, page = int(idx_s), int(page_s)
        s = await db.load_settings(cfg.default_runtime_settings())
        dists = await db.count_by_district(s["city"])
        if idx >= len(dists):
            await cb.answer("Район не найден", show_alert=True)
            return
        dname = dists[idx][0]
        items, total = await db.query_listings(city=s["city"], district=dname, sort_by=s["sort_by"], limit=5, offset=page * 5)
        await _safe_edit(cb, _format_list_page(items, f"📍 Район: {dname}", s["currency"], page, total), _nav_kb(f"dst:{idx}", page, total, back_cb="m:dists"))
        await cb.answer()

    @r.callback_query(F.data.startswith("zn:"))
    async def cb_zone_page(cb: CallbackQuery) -> None:
        _, zid_s, page_s = cb.data.split(":")
        zid, page = int(zid_s), int(page_s)
        z = {zn.id: zn for zn in await db.list_zones()}.get(zid)
        if not z:
            await cb.answer("Зона не найдена", show_alert=True)
            return
        s = await db.load_settings(cfg.default_runtime_settings())
        items, total = await db.query_listings(bbox=(z.min_lat, z.max_lat, z.min_lon, z.max_lon), sort_by=s["sort_by"], limit=5, offset=page * 5)
        await _safe_edit(cb, _format_list_page(items, f"🗺 Зона: {z.name}", s["currency"], page, total), _nav_kb(f"zn:{zid}", page, total, back_cb="m:dists"))
        await cb.answer()

    @r.callback_query(F.data == "m:set")
    async def cb_settings(cb: CallbackQuery) -> None:
        s = await db.load_settings(cfg.default_runtime_settings())
        txt = (
            "⚙️ <b>Текущие критерии поиска:</b>\n"
            f"• Страна / Город / Валюта: <b>{s['country_code']} / {s['city']} / {s['currency']}</b>\n"
            f"• Бюджет: цель <b>{s['target_min']:,.0f}</b> | край <b>{s['target_max']:,.0f}</b> | буфер <b>{s['watch_buffer_max']:,.0f} {s['currency']}</b>\n"
            f"• Рынок: <b>{s['market_type']}</b> | Аукционы: <b>{'Да' if s['include_auctions'] else 'Нет'}</b>\n"
            f"• Этажи 1/посл.: <b>{_floor_mode_label(s)}</b>\n"
            f"• Гео-режим: <b>{s['geo_preset']}</b> (радиус метро {s['metro_radius_m']} м)\n"
            f"• Сортировка: <b>{s['sort_by']}</b>"
        ).replace(",", " ")
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💰 Изменить бюджет", callback_data="set:bgt"), InlineKeyboardButton(text="🌍 Город / Страна", callback_data="set:loc")],
            [InlineKeyboardButton(text="🔀 Сортировка", callback_data="set:srt"), InlineKeyboardButton(text="🗺 Гео-режим", callback_data="set:geo")],
            [InlineKeyboardButton(text="🏢 Этажи (1/посл.)", callback_data="set:flr"), InlineKeyboardButton(text="🔨 Аукционы Вкл/Выкл", callback_data="set:auc")],
            [InlineKeyboardButton(text="🏠 В главное меню", callback_data="m:home")],
        ])
        await _safe_edit(cb, txt, kb)
        await cb.answer()

    @r.callback_query(F.data == "set:bgt")
    async def cb_set_budget(cb: CallbackQuery, state: FSMContext) -> None:
        await state.set_state(InputStates.waiting_budget)
        await cb.message.answer("💰 Введите 2 или 3 числа через пробел: <code>цель предел [буфер]</code>\nПример: <code>270000 300000 320000</code>")
        await cb.answer()

    @r.message(InputStates.waiting_budget)
    async def msg_budget_in(msg: Message, state: FSMContext) -> None:
        try:
            vals = [float(p) for p in (msg.text or "").replace(",", ".").split()]
            if len(vals) < 2:
                raise ValueError
            t_min, t_max = vals[0], vals[1]
            buf = vals[2] if len(vals) >= 3 else round(t_max * 1.07)
            await db.set_setting("target_min", t_min)
            await db.set_setting("target_max", t_max)
            await db.set_setting("watch_buffer_max", max(t_max, buf))
            await state.clear()
            await msg.answer(
                f"✅ Бюджет обновлён: цель <b>{t_min:,.0f}</b>, край <b>{t_max:,.0f}</b>, буфер <b>{max(t_max, buf):,.0f}</b>.".replace(",", " "),
                reply_markup=build_main_menu_kb(),
            )
        except Exception:
            await msg.answer("❌ Ошибка формата. Пример: <code>270000 300000 320000</code>")

    @r.callback_query(F.data == "set:loc")
    async def cb_set_loc(cb: CallbackQuery, state: FSMContext) -> None:
        await state.set_state(InputStates.waiting_city_country)
        await cb.message.answer("🌍 Введите <code>СТРАНА ГОРОД ВАЛЮТА</code> через пробел.\nПримеры: <code>BY minsk BYN</code>, <code>BY brest BYN</code>, <code>PL warsaw PLN</code>")
        await cb.answer()

    @r.message(InputStates.waiting_city_country)
    async def msg_loc_in(msg: Message, state: FSMContext) -> None:
        parts = (msg.text or "").split()
        if len(parts) < 2:
            await msg.answer("❌ Укажите минимум страну и город, например: <code>BY minsk BYN</code>")
            return
        cc, city = parts[0].upper()[:2], parts[1].lower()
        cur = parts[2].upper()[:3] if len(parts) >= 3 else ("BYN" if cc == "BY" else "USD")
        await db.set_setting("country_code", cc)
        await db.set_setting("city", city)
        await db.set_setting("currency", cur)
        await state.clear()
        await msg.answer(f"✅ Регион обновлён: <b>{cc} / {city} ({cur})</b>.", reply_markup=build_main_menu_kb())

    @r.callback_query(F.data == "set:srt")
    async def cb_set_sort(cb: CallbackQuery) -> None:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⭐ По скорингу ликвидности", callback_data="srt:score_desc")],
            [InlineKeyboardButton(text="📐 По макс. жилой площади", callback_data="srt:area_living_desc")],
            [InlineKeyboardButton(text="💰 Сначала дешевле", callback_data="srt:price_asc")],
            [InlineKeyboardButton(text="📊 Дешевле за м²", callback_data="srt:price_m2_asc")],
            [InlineKeyboardButton(text="🆕 Сначала новые", callback_data="srt:newest")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="m:set")],
        ])
        await _safe_edit(cb, "🔀 <b>Выберите сортировку по умолчанию:</b>", kb)
        await cb.answer()

    @r.callback_query(F.data.startswith("srt:"))
    async def cb_apply_sort(cb: CallbackQuery) -> None:
        val = cb.data.split(":", 1)[1]
        await db.set_setting("sort_by", val)
        await cb.answer(f"Сортировка: {val}")
        await cb_settings(cb)

    @r.callback_query(F.data == "set:geo")
    async def cb_set_geo(cb: CallbackQuery) -> None:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔵 Только Синяя (Михалово—Восток)", callback_data="geo:blue_core")],
            [InlineKeyboardButton(text="🚇 Расширенный ликвидный Минск", callback_data="geo:expanded_liquid")],
            [InlineKeyboardButton(text="🗺 Только зоны с интерактивной карты", callback_data="geo:map_zones")],
            [InlineKeyboardButton(text="🏙 Весь город без ограничений", callback_data="geo:all_city")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="m:set")],
        ])
        await _safe_edit(cb, "🗺 <b>Выберите режим геофильтрации:</b>", kb)
        await cb.answer()

    @r.callback_query(F.data.startswith("geo:"))
    async def cb_apply_geo(cb: CallbackQuery) -> None:
        val = cb.data.split(":", 1)[1]
        await db.set_setting("geo_preset", val)
        await cb.answer(f"Гео-режим: {val}")
        await cb_settings(cb)

    @r.callback_query(F.data == "set:flr")
    async def cb_floor_menu(cb: CallbackQuery) -> None:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📉 1/посл. при цене −8%/м²", callback_data="flr:d8")],
            [InlineKeyboardButton(text="📉 1/посл. при цене −10%/м² (рек.)", callback_data="flr:d10")],
            [InlineKeyboardButton(text="📉 1/посл. при цене −15%/м²", callback_data="flr:d15")],
            [InlineKeyboardButton(text="🚫 Строго без 1-го и последнего", callback_data="flr:strict")],
            [InlineKeyboardButton(text="✅ Любые этажи без скидки", callback_data="flr:all")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="m:set")],
        ])
        await _safe_edit(
            cb,
            "🏢 <b>Режим фильтрации 1-го и последнего этажей:</b>\n"
            "<i>При выборе скидки бот сравнивает $/м² квартиры с локальной медианой средних этажей.</i>",
            kb,
        )
        await cb.answer()

    @r.callback_query(F.data.startswith("flr:"))
    async def cb_apply_floor_mode(cb: CallbackQuery) -> None:
        mode = cb.data.split(":", 1)[1]
        if mode == "strict":
            await db.set_setting("exclude_first_floor", True)
            await db.set_setting("exclude_last_floor", True)
            await db.set_setting("allow_edge_floor_with_discount", False)
            lbl = "Строго средние этажи"
        elif mode == "all":
            await db.set_setting("exclude_first_floor", False)
            await db.set_setting("exclude_last_floor", False)
            await db.set_setting("allow_edge_floor_with_discount", True)
            lbl = "Все этажи"
        else:
            pct = float(mode.lstrip("d"))
            await db.set_setting("exclude_first_floor", True)
            await db.set_setting("exclude_last_floor", True)
            await db.set_setting("allow_edge_floor_with_discount", True)
            await db.set_setting("edge_floor_min_discount_pct", pct)
            lbl = f"1/посл. при цене от −{pct:.0f}%/м²"
        await cb.answer(lbl)
        await cb_settings(cb)

    @r.callback_query(F.data == "set:auc")
    async def cb_toggle_auc(cb: CallbackQuery) -> None:
        s = await db.load_settings(cfg.default_runtime_settings())
        nv = not bool(s["include_auctions"])
        await db.set_setting("include_auctions", nv)
        await cb.answer("Аукционы: " + ("ВКЛ" if nv else "ВЫКЛ"))
        await cb_settings(cb)

    @r.callback_query(F.data == "m:exp")
    async def cb_export_menu(cb: CallbackQuery) -> None:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📗 Excel (.xlsx) — все актуальные", callback_data="exp:xlsx")],
            [InlineKeyboardButton(text="📄 CSV (.csv) — лёгкая таблица", callback_data="exp:csv")],
            [InlineKeyboardButton(text="🌐 HTML-таблица (открыть в браузере)", callback_data="exp:html")],
            [InlineKeyboardButton(text="🗺 HTML-карта найденных квартир", callback_data="exp:map")],
            [InlineKeyboardButton(text="🏠 В главное меню", callback_data="m:home")],
        ])
        await _safe_edit(cb, "📊 <b>Выберите формат выгрузки всех предложений:</b>", kb)
        await cb.answer()

    @r.callback_query(F.data.startswith("exp:"))
    async def cb_do_export(cb: CallbackQuery) -> None:
        fmt = cb.data.split(":")[1]
        await cb.answer("Генерирую файл...")
        s = await db.load_settings(cfg.default_runtime_settings())
        city, cur = s["city"], s["currency"]
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            if fmt == "xlsx":
                out, cnt = td_p / f"flats_{city}.xlsx", await export_xlsx(db, td_p / f"flats_{city}.xlsx", currency=cur, city=city)
            elif fmt == "csv":
                out, cnt = td_p / f"flats_{city}.csv", await export_csv(db, td_p / f"flats_{city}.csv", currency=cur, city=city)
            elif fmt == "html":
                out, cnt = td_p / f"flats_{city}.html", await export_html_table(db, td_p / f"flats_{city}.html", currency=cur, city=city)
            else:
                out = td_p / f"map_{city}.html"
                c_info = cfg.presets.get("by_cities_bbox", {}).get(city)
                ctr = (float(c_info["lat"]), float(c_info["lon"])) if c_info else cfg.default_center
                cnt = await export_html_map(db, out, currency=cur, city=city, center=ctr)

            if cnt == 0:
                await cb.message.answer("В базе пока 0 активных предложений с данными для выгрузки.")
                return
            await cb.message.answer_document(FSInputFile(out, filename=out.name), caption=f"📊 Выгрузка готова: <b>{cnt}</b> объектов ({city}).")
        await db.shrink_memory()

    @r.callback_query(F.data == "m:clr")
    async def cb_clear_menu(cb: CallbackQuery) -> None:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🗑 Удалить только архивные", callback_data="clr:ask:archived")],
            [InlineKeyboardButton(text="⏳ Удалить старше 30 дней", callback_data="clr:ask:old30")],
            [InlineKeyboardButton(text="🏙 Очистить текущий город", callback_data="clr:ask:city")],
            [InlineKeyboardButton(text="⚠️ Полная очистка всех найденных", callback_data="clr:ask:all")],
            [InlineKeyboardButton(text="🏠 В главное меню", callback_data="m:home")],
        ])
        await _safe_edit(cb, "🧹 <b>Очистка базы предложений</b>\n<i>Объекты из вашего Избранного/CRM автоматически защищены.</i>", kb)
        await cb.answer()

    @r.callback_query(F.data.startswith("clr:ask:"))
    async def cb_clear_ask(cb: CallbackQuery) -> None:
        scope = cb.data.split(":")[2]
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Да, сделать бэкап и очистить", callback_data=f"clr:go:{scope}")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="m:clr")],
        ])
        await _safe_edit(cb, f"⚠️ Подтвердите очистку области <b>{scope}</b>. Перед удалением будет создан автобэкап.", kb)
        await cb.answer()

    @r.callback_query(F.data.startswith("clr:go:"))
    async def cb_clear_go(cb: CallbackQuery) -> None:
        scope = cb.data.split(":")[2]
        s = await db.load_settings(cfg.default_runtime_settings())
        await monitor.send_backup_to_admin()
        deleted = await db.cleanup(scope, s["city"])
        await _safe_edit(cb, f"🧹 Готово! Удалено записей: <b>{deleted}</b> (CRM сохранена).", build_main_menu_kb())
        await cb.answer("Очищено")

    @r.callback_query(F.data.startswith("m:crm:"))
    async def cb_crm_list(cb: CallbackQuery) -> None:
        page = int(cb.data.split(":")[2])
        s = await db.load_settings(cfg.default_runtime_settings())
        items, total = await db.query_listings(crm_only=True, sort_by="score_desc", limit=5, offset=page * 5)
        await _safe_edit(cb, _format_list_page(items, "⭐ Ваше Избранное и CRM", s["currency"], page, total), _nav_kb("m:crm", page, total))
        await cb.answer()

    @r.callback_query(F.data == "m:drops")
    async def cb_drops(cb: CallbackQuery) -> None:
        s = await db.load_settings(cfg.default_runtime_settings())
        rows = await db.get_biggest_drops(s["city"], limit=10)
        if not rows:
            txt = "📉 Пока не зафиксировано снижений цен (нужно несколько циклов мониторинга)."
        else:
            lines = ["📉 <b>Топ-10 наибольших снижений цен:</b>\n"]
            for i, row_d in enumerate(rows, 1):
                lines.append(
                    (
                        f"{i}. <b>{float(row_d['total_delta']):,.0f} {s['currency']} ({float(row_d['total_delta_pct']):+.1f}%)</b> → "
                        f"{float(row_d['price_base']):,.0f} {s['currency']} | "
                        f"<a href=\"{html.escape(row_d['url'])}\">{html.escape(row_d['source'])}</a> (/item_{row_d['id']})"
                    ).replace(",", " ")
                )
            txt = "\n".join(lines)
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🏠 В главное меню", callback_data="m:home")]])
        await _safe_edit(cb, txt, kb)
        await cb.answer()

    @r.callback_query(F.data == "m:stat")
    async def cb_status(cb: CallbackQuery) -> None:
        st = await db.get_stats()
        s = await db.load_settings(cfg.default_runtime_settings())
        usd_byn = fx.get_rate("USD", s["currency"])
        by_st = st.get("by_status", {})
        provs = "\n".join(
            f"• {p['source']}: "
            + (f"✅ ({p['last_count']} шт.)" if p['consecutive_errors'] == 0 else f"⚠️ ошибка: {html.escape(str(p['last_error'])[:80])}")
            for p in st.get("providers", [])
        ) or "• Сканирование ещё не выполнялось"
        txt = (
            f"📈 <b>Статус FlatRadar</b>\n"
            f"• Мониторинг: <b>{'⏸ Пауза' if s.get('paused') else '▶️ Активен'}</b>\n"
            f"• Курс 1 USD = <b>{usd_byn} {s['currency']}</b> ({fx.last_source})\n"
            f"• База ({st['db_size_kb']} КБ): активных <b>{by_st.get('active', 0)}</b> | "
            f"архив <b>{by_st.get('archived', 0)}</b> | скрыто <b>{by_st.get('hidden', 0)}</b>\n"
            f"• CRM-закладок: <b>{st['crm_count']}</b> | Зон с карты: <b>{st['zones_count']}</b>\n\n"
            f"<b>Состояние площадок:</b>\n{provs}"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🏠 В главное меню", callback_data="m:home")]])
        await _safe_edit(cb, txt, kb)
        await cb.answer()

    @r.callback_query(F.data.startswith("crm:"))
    async def cb_crm_action(cb: CallbackQuery, state: FSMContext) -> None:
        _, act, lid_s = cb.data.split(":")
        lid = int(lid_s)
        if act == "s":
            await db.set_crm_stage(lid, "shortlist")
            await cb.answer("⭐ Добавлено в Избранное")
        elif act == "c":
            await db.set_crm_stage(lid, "call")
            await cb.answer("📞 Статус: Звонок")
        elif act == "v":
            await db.set_crm_stage(lid, "viewed")
            await cb.answer("👀 Статус: Осмотрено")
        elif act == "h":
            await db.hide_listing(lid)
            await cb.answer("🙈 Квартира и её дубликаты скрыты навсегда")
        elif act == "n":
            await state.set_state(InputStates.waiting_crm_note)
            await state.update_data(note_listing_id=lid)
            await cb.message.answer(f"📝 Введите текстовую заметку для объекта #{lid}:")
            await cb.answer()

    @r.message(InputStates.waiting_crm_note)
    async def msg_crm_note_in(msg: Message, state: FSMContext) -> None:
        data = await state.get_data()
        lid = int(data.get("note_listing_id", 0))
        if lid:
            await db.set_crm_note(lid, (msg.text or "").strip())
            await msg.answer(f"✅ Заметка к объекту #{lid} сохранена!")
        await state.clear()

    @r.callback_query(F.data.startswith("calc:"))
    async def cb_calc(cb: CallbackQuery) -> None:
        lid = int(cb.data.split(":")[1])
        row = await db.get_listing(lid)
        if not row:
            await cb.answer("Объект не найден", show_alert=True)
            return
        s = await db.load_settings(cfg.default_runtime_settings())
        await cb.message.answer(format_deal_calculator(row, s, cfg.presets))
        await cb.answer()

    return r
