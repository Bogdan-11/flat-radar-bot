from __future__ import annotations

import re
from typing import Any, Optional

from bot.models import ScoreBreakdown


def detect_auction_risks(text: str) -> str:
    low = (text or "").lower()
    risks: list[str] = []
    if re.search(r"\b(1/[234568]|дол[яией]|долев)", low):
        risks.append("доля")
    if (
        re.search(r"(зарегистрирован|прописан|прожива[юе]т|выселен)", low)
        and "не зарегистрирован" not in low
        and "никто не прописан" not in low
    ):
        risks.append("прописанные")
    if re.search(r"(ипотек|залог|арест|обременен|запрет отчужден)", low) and "без обременен" not in low:
        risks.append("обременение/арест")
    if "бизнес-апартамент" in low or "апартамент" in low:
        risks.append("апартаменты")
    return ", ".join(risks)


def estimate_monthly_rent_base(
    rooms: Optional[int], city: str, currency: str, price_base: float, presets: dict[str, Any]
) -> float:
    r = max(1, min(4, rooms or 1))
    if city == "minsk" and currency == "BYN":
        bench = presets.get("rent_benchmarks_byn", {"1": 1350, "2": 1750, "3": 2150, "4": 2500})
        return float(bench.get(str(r), 1350))
    return round((price_base * 0.062) / 12.0, 2)


def compute_liquidity_score(
    *,
    price_base: float,
    price_usd: float,
    area_total: Optional[float],
    area_living: Optional[float],
    rooms: Optional[int],
    floor: Optional[int],
    floors_total: Optional[int],
    year_built: Optional[int],
    wall_type: str,
    repair_state: str,
    metro_dist_m: Optional[int],
    metro_bonus: float,
    is_owner: bool,
    is_auction: bool,
    auction_risks: str,
    city: str,
    district: str,
    currency: str,
    local_median_usd_m2: Optional[float],
    presets: dict[str, Any],
    settings: dict[str, Any],
) -> ScoreBreakdown:
    notes: list[str] = []

    if metro_dist_m is not None:
        t_pts = 22.0 if metro_dist_m <= 600 else (18.0 if metro_dist_m <= 1000 else (13.0 if metro_dist_m <= 1500 else (7.0 if metro_dist_m <= 2500 else 3.0)))
        transport = min(25.0, t_pts + metro_bonus)
    else:
        transport = min(25.0, 12.0 + metro_bonus)

    discount_pct, price_value = 0.0, 15.0
    if area_total and area_total > 10 and price_usd > 0:
        m2_usd = price_usd / area_total
        ref_med = local_median_usd_m2
        if not ref_med and city == "minsk":
            med_map = presets.get("district_median_usd_m2", {})
            ref_med = float(med_map.get(district, med_map.get("default", 2378)))
        if ref_med and ref_med > 0:
            discount_pct = round(((ref_med - m2_usd) / ref_med) * 100.0, 1)
            price_value = max(0.0, min(25.0, 15.0 + (discount_pct / 15.0) * 10.0))
            if discount_pct >= 10.0:
                notes.append(f"💎 Дешевле медианы на {discount_pct:.1f}%")

    w_low = (wall_type or "").lower()
    if year_built and year_built >= 2015 and any(k in w_low for k in ("монолит", "каркас", "блок")):
        house_pts = 11.5
    elif year_built and year_built >= 2005:
        house_pts = 9.0
    elif "кирпич" in w_low:
        house_pts = 7.5
    elif year_built and year_built < 1978 and "панел" in w_low:
        house_pts = 3.0
        notes.append("⚠️ Старая панель (хрущёвка/брежневка)")
    else:
        house_pts = 6.5

    layout_pts = 5.0
    if area_living and area_total and area_total > 0:
        ratio = area_living / area_total
        layout_pts = 7.5 if 0.50 <= ratio <= 0.72 else (6.0 if ratio >= 0.42 else 5.0)

    floor_pts = 5.0 if (floor and floors_total and 1 < floor < floors_total) else (3.5 if floor and floor > 1 else 0.0)
    building_floor = min(25.0, house_pts + layout_pts + floor_pts)

    est_rent = estimate_monthly_rent_base(rooms, city, currency, price_base, presets)
    tax_mode = str(settings.get("rental_tax_mode", "fixed_per_room"))
    tax_val = float(settings.get("rental_tax_value", 53.0))
    monthly_tax = (tax_val * max(1, rooms or 1)) if tax_mode == "fixed_per_room" else (est_rent * tax_val / 100.0)

    annual_net = est_rent * 12.0 * 0.95 - (monthly_tax * 12.0) - (price_base * 0.007)
    net_yield_pct = round((annual_net / price_base) * 100.0, 2) if price_base > 0 else 0.0
    payback_years = round(price_base / annual_net, 1) if annual_net > 0 else 0.0

    yield_pts = max(0.0, min(10.0, 4.0 + (net_yield_pct - 4.0) * 2.4))
    rep_low = (repair_state or "").lower()
    if any(k in rep_low for k in ("отличн", "евро", "дизайн", "хорош", "мебел")):
        rep_pts = 4.5
    elif any(k in rep_low for k in ("без отделки", "стройотделка", "требует")):
        rep_pts = 1.0
    else:
        rep_pts = 2.5
    rental_repair = min(15.0, yield_pts + rep_pts)

    purity = 9.0 if is_owner else 7.0
    r_low = (auction_risks or "").lower()
    if is_auction:
        purity -= 3.0
        notes.append("🔨 Аукцион (задаток/издержки)")
    if "доля" in r_low:
        purity -= 30.0
        notes.append("🚨 Риск: продаётся доля")
    if "прописан" in r_low:
        purity -= 14.0
        notes.append("⚠️ Риск: есть зарегистрированные жильцы")
    if "обременен" in r_low or "арест" in r_low:
        purity -= 7.0
        notes.append("⚠️ Риск: обременение / арест")
    if "апартамент" in r_low:
        purity -= 12.0
        notes.append("⚠️ Бизнес-апартаменты (нежилой фонд)")

    total = round(max(0.0, min(100.0, transport + price_value + building_floor + rental_repair + purity)), 1)
    return ScoreBreakdown(
        total=total, transport=round(transport, 1), price_value=round(price_value, 1),
        building_floor=round(building_floor, 1), rental_repair=round(rental_repair, 1),
        purity_auction=round(purity, 1), discount_pct=discount_pct,
        est_rent_month_base=round(est_rent, 0), net_yield_pct=net_yield_pct,
        payback_years=payback_years, notes=notes,
    )


def format_deal_calculator(row: dict[str, Any], settings: dict[str, Any], presets: dict[str, Any]) -> str:
    price_base, price_usd = float(row["price_base"]), float(row["price_usd"])
    cur = str(settings.get("currency", "BYN"))
    rooms = row.get("rooms") or 1
    city = str(row.get("city", "minsk"))

    bargain_4, bargain_7 = round(price_base * 0.961), round(price_base * 0.930)
    est_rent = estimate_monthly_rent_base(rooms, city, cur, price_base, presets)
    tax_mode = str(settings.get("rental_tax_mode", "fixed_per_room"))
    tax_val = float(settings.get("rental_tax_value", 53.0))
    monthly_tax = (tax_val * rooms) if tax_mode == "fixed_per_room" else (est_rent * tax_val / 100.0)
    annual_net = est_rent * 12.0 * 0.95 - monthly_tax * 12.0 - price_base * 0.007
    net_yield = (annual_net / price_base * 100.0) if price_base > 0 else 0.0
    payback = (price_base / annual_net) if annual_net > 0 else 0.0

    lines = [
        f"🧮 <b>Калькулятор сделки #{row['id']}</b>",
        f"Текущая цена: <b>{price_base:,.0f} {cur}</b> (~${price_usd:,.0f})".replace(",", " "),
        "",
        "<b>1. Ориентиры торга (рынок Минска 2026):</b>",
        f"• Средний торг (−3,9%): <b>{bargain_4:,.0f} {cur}</b>".replace(",", " "),
        f"• Агрессивный торг (−7%): <b>{bargain_7:,.0f} {cur}</b>".replace(",", " "),
        "",
        "<b>2. Сдача в аренду (прогноз):</b>",
        f"• Ставка аренды: ~<b>{est_rent:,.0f} {cur}/мес</b>".replace(",", " "),
        f"• Налог ({tax_val:.0f} {'/комн.' if tax_mode == 'fixed_per_room' else '%'}): <b>{monthly_tax:,.0f} {cur}/мес</b>".replace(",", " "),
        f"• Чистый доход/год (5% простой, 0,7% резерв): <b>{annual_net:,.0f} {cur}</b>".replace(",", " "),
        f"• Чистая доходность (Net Yield): <b>{net_yield:.2f}%</b> | Окупаемость: <b>{payback:.1f} лет</b>",
    ]
    if row.get("is_auction"):
        dep = row.get("auction_deposit") or round(price_base * 0.10)
        single_bid = round(price_base * 1.05)
        lines.extend([
            "",
            "<b>3. Параметры аукциона:</b>",
            f"• Ориентир задатка (10%): <b>{dep:,.0f} {cur}</b>".replace(",", " "),
            f"• Цена единственного участника (+5%): <b>{single_bid:,.0f} {cur}</b>".replace(",", " "),
            f"• Риски: <i>{row.get('auction_risks') or 'явных рисков в тексте не найдено — проверьте лот вручную'}</i>",
        ])
    return "\n".join(lines)
