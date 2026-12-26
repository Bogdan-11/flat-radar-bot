from __future__ import annotations

import re
from typing import Any, Optional

from bot.models import ScoreBreakdown


def is_first_floor(floor: Optional[int]) -> bool:
    return floor is not None and floor <= 1


def is_last_floor(floor: Optional[int], floors_total: Optional[int]) -> bool:
    return floor is not None and floors_total is not None and floors_total > 1 and floor >= floors_total


def get_reference_median_usd_m2(
    local_median_usd_m2: Optional[float],
    city: str,
    district: str,
    presets: dict[str, Any],
) -> Optional[float]:
    if local_median_usd_m2 and local_median_usd_m2 > 0:
        return float(local_median_usd_m2)
    if city.lower() == "minsk":
        med_map = presets.get("district_median_usd_m2", {})
        val = med_map.get(district, med_map.get("default", 2378))
        return float(val) if val else None
    return None


def evaluate_edge_floor_filter(
    *,
    floor: Optional[int],
    floors_total: Optional[int],
    price_usd: float,
    area_total: Optional[float],
    ref_median_usd_m2: Optional[float],
    settings: dict[str, Any],
) -> tuple[bool, str, float]:
    """
    Проверяет 1-й и последний этаж.
    Возвращает: (проходит_ли, метка_этажа, скидка_за_м2_в_процентах).
    Если крайний этаж исключён, но включён allow_edge_floor_with_discount,
    пропускает объект только если его $/м² ниже эталонной медианы средних этажей
    минимум на edge_floor_min_discount_pct%.
    """
    first = is_first_floor(floor)
    last = is_last_floor(floor, floors_total)

    restricted_first = first and bool(settings.get("exclude_first_floor", True))
    restricted_last = last and bool(settings.get("exclude_last_floor", True))
    if not restricted_first and not restricted_last:
        return True, "", 0.0

    edge_label = "1-й этаж" if restricted_first else "Последний этаж"
    if not bool(settings.get("allow_edge_floor_with_discount", True)):
        return False, edge_label, 0.0

    min_disc = float(settings.get("edge_floor_min_discount_pct", 10.0))
    if not area_total or area_total <= 10 or price_usd <= 0 or not ref_median_usd_m2 or ref_median_usd_m2 <= 0:
        return False, edge_label, 0.0

    m2_usd = price_usd / area_total
    discount_pct = round(((ref_median_usd_m2 - m2_usd) / ref_median_usd_m2) * 100.0, 1)
    return (discount_pct >= min_disc), edge_label, discount_pct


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
        bench = presets.get("rent_benchmarks_byn", {"1": 1400, "2": 1800, "3": 2200, "4": 2600})
        return float(bench.get(str(r), 1400))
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
    center_dist_m: Optional[int] = None,
    metro_name: str = "",
) -> ScoreBreakdown:
    """
    100-балльный индекс ликвидности с приоритетом близости к центру / ЖД-вокзалу
    и корректной оценкой 1-го/последнего этажа со скидкой за м².
    """
    notes: list[str] = []

    # 1. Метро + близость к центру/Вокзалу (0–32 б.)
    if metro_dist_m is not None:
        m_pts = 18.0 if metro_dist_m <= 600 else (15.0 if metro_dist_m <= 1000 else (11.0 if metro_dist_m <= 1500 else (6.0 if metro_dist_m <= 2500 else 2.0)))
    else:
        m_pts = 10.0

    c_pts = 0.0
    if city == "minsk":
        if center_dist_m is not None:
            if center_dist_m <= 2500:
                c_pts = 10.0
                notes.append("🎯 Центр / рядом с Вокзалом")
            elif center_dist_m <= 4500:
                c_pts = 6.0
            elif center_dist_m <= 6200:
                c_pts = 2.0
            elif center_dist_m <= 7200:
                c_pts = -2.0
            else:
                c_pts = -6.0
                notes.append("📍 Окраина (>7,2 км по прямой от Вокзала)")
        elif any(k in (metro_name or "").lower() for k in ("каменная горка", "кунцевщина", "малиновка", "уручье")):
            c_pts = -6.0
            notes.append("📍 Окраина (пониженный приоритет)")
        elif any(k in (metro_name or "").lower() for k in ("ленина", "вокзальн", "октябрьск", "институт культур", "грушевк", "победы", "коласа", "хоружей", "комаров")):
            c_pts = 8.0

    transport = max(0.0, min(32.0, m_pts + c_pts + metro_bonus))

    # 2. Цена к локальной медиане $/м² средних этажей (0–23 б.)
    discount_pct, price_value = 0.0, 14.0
    ref_med = get_reference_median_usd_m2(local_median_usd_m2, city, district, presets)
    if area_total and area_total > 10 and price_usd > 0 and ref_med and ref_med > 0:
        m2_usd = price_usd / area_total
        discount_pct = round(((ref_med - m2_usd) / ref_med) * 100.0, 1)
        price_value = max(0.0, min(23.0, 14.0 + (discount_pct / 15.0) * 9.0))
        if discount_pct >= 10.0:
            notes.append(f"💎 −{discount_pct:.1f}% к $/м² средних этажей")

    # 3. Дом, планировка, этаж (0–22 б.)
    w_low = (wall_type or "").lower()
    if year_built and year_built >= 2015 and any(k in w_low for k in ("монолит", "каркас", "блок")):
        house_pts = 10.0
    elif year_built and year_built >= 2005:
        house_pts = 8.0
    elif "кирпич" in w_low:
        house_pts = 7.0
    elif year_built and year_built < 1978 and "панел" in w_low:
        house_pts = 3.0
        notes.append("⚠️ Старая панель (хрущёвка/брежневка)")
    else:
        house_pts = 6.0

    layout_pts = 4.5
    if area_living and area_total and area_total > 0:
        ratio = area_living / area_total
        layout_pts = 7.0 if 0.50 <= ratio <= 0.72 else (5.5 if ratio >= 0.42 else 4.5)

    first = is_first_floor(floor)
    last = is_last_floor(floor, floors_total)
    if first:
        floor_pts = -2.0
        notes.append(f"📉 1-й этаж (дисконт {discount_pct:+.1f}%/м²)")
    elif last:
        floor_pts = -1.0
        notes.append(f"📉 Последний этаж (дисконт {discount_pct:+.1f}%/м²)")
    elif floor and floors_total and 1 < floor < floors_total:
        floor_pts = 5.0
    elif floor and floor > 1:
        floor_pts = 3.0
    else:
        floor_pts = 0.0
    building_floor = max(0.0, min(22.0, house_pts + layout_pts + floor_pts))

    # 4. Чистая арендная доходность и ремонт (0–13 б.)
    est_rent = estimate_monthly_rent_base(rooms, city, currency, price_base, presets)
    tax_mode = str(settings.get("rental_tax_mode", "fixed_per_room"))
    tax_val = float(settings.get("rental_tax_value", 56.0))
    monthly_tax = (tax_val * max(1, rooms or 1)) if tax_mode == "fixed_per_room" else (est_rent * tax_val / 100.0)

    annual_net = est_rent * 12.0 * 0.95 - (monthly_tax * 12.0) - (price_base * 0.007)
    net_yield_pct = round((annual_net / price_base) * 100.0, 2) if price_base > 0 else 0.0
    payback_years = round(price_base / annual_net, 1) if annual_net > 0 else 0.0

    yield_pts = max(0.0, min(9.0, 3.5 + (net_yield_pct - 4.0) * 2.2))
    rep_low = (repair_state or "").lower()
    if any(k in rep_low for k in ("отличн", "евро", "дизайн", "хорош", "мебел")):
        rep_pts = 4.0
    elif any(k in rep_low for k in ("без отделки", "стройотделка", "требует")):
        rep_pts = 1.0
    else:
        rep_pts = 2.0
    rental_repair = min(13.0, yield_pts + rep_pts)

    # 5. Чистота сделки и поправка аукционов (0–10 б. + штрафы)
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
    tax_val = float(settings.get("rental_tax_value", 56.0))
    monthly_tax = (tax_val * rooms) if tax_mode == "fixed_per_room" else (est_rent * tax_val / 100.0)
    annual_net = est_rent * 12.0 * 0.95 - monthly_tax * 12.0 - price_base * 0.007
    net_yield = (annual_net / price_base * 100.0) if price_base > 0 else 0.0
    payback = (price_base / annual_net) if annual_net > 0 else 0.0

    m2_str = ""
    if row.get("price_m2_usd"):
        m2_str = f" (${float(row['price_m2_usd']):,.0f}/м², дисконт {float(row.get('discount_pct') or 0):+.1f}%)".replace(",", " ")

    lines = [
        f"🧮 <b>Калькулятор сделки #{row['id']}</b>",
        f"Текущая цена: <b>{price_base:,.0f} {cur}</b> (~${price_usd:,.0f}){m2_str}".replace(",", " "),
        "",
        "<b>1. Ориентиры торга (рынок Минска 2026/2027):</b>",
        f"• Средний торг (−3,9%): <b>{bargain_4:,.0f} {cur}</b>".replace(",", " "),
        f"• Агрессивный торг (−7%): <b>{bargain_7:,.0f} {cur}</b>".replace(",", " "),
        "",
        "<b>2. Сдача в аренду (прогноз):</b>",
        f"• Ставка аренды (консерв.): ~<b>{est_rent:,.0f} {cur}/мес</b>".replace(",", " "),
        f"• Налог ({tax_val:.0f} {'BYN/комн. с 02.2027' if tax_mode == 'fixed_per_room' else '%'}): <b>{monthly_tax:,.0f} {cur}/мес</b>".replace(",", " "),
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
