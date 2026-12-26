from __future__ import annotations

import csv
import html
import json
from pathlib import Path
from typing import Any, Optional

import xlsxwriter

from bot.db import Database


def _short_desc(row: dict[str, Any]) -> str:
    parts = []
    if row.get("rooms"):
        parts.append(f"{row['rooms']}к")
    if row.get("area_total"):
        a = f"{row['area_total']:.1f}"
        if row.get("area_living"):
            a += f"/{row['area_living']:.1f}"
        parts.append(f"{a} м²")
    if row.get("floor"):
        fl = f"{row['floor']}/{row['floors_total']}" if row.get("floors_total") else str(row["floor"])
        parts.append(f"эт. {fl}")
    if row.get("metro_name"):
        m = row["metro_name"] + (f" ({row['metro_dist_m']} м)" if row.get("metro_dist_m") else "")
        parts.append(f"м. {m}")
    if row.get("is_auction"):
        parts.append("АУКЦИОН")
    if row.get("auction_risks"):
        parts.append(f"Риски: {row['auction_risks']}")
    base = " | ".join(parts)
    desc = (row.get("description") or "").strip().replace("\n", " ")
    if desc:
        base = f"{base} — {desc[:160]}" if base else desc[:180]
    return base


async def export_xlsx(
    db: Database, out_path: Path, currency: str = "BYN", city: Optional[str] = None, max_price_base: Optional[float] = None
) -> int:
    wb = xlsxwriter.Workbook(str(out_path), {"constant_memory": True, "strings_to_formulas": False})
    ws = wb.add_worksheet("Квартиры")
    ws.freeze_panes(1, 0)

    hdr_fmt = wb.add_format({"bold": True, "bg_color": "#1E3A5F", "font_color": "#FFFFFF", "border": 1})
    num_fmt = wb.add_format({"num_format": "#,##0", "border": 1})
    dec_fmt = wb.add_format({"num_format": "0.0", "border": 1})
    txt_fmt = wb.add_format({"border": 1})
    url_fmt = wb.add_format({"font_color": "#1D4ED8", "underline": 1, "border": 1})

    headers = [
        "ID", "Площадка", "Тип", f"Цена ({currency})", "Цена (USD)", "$/м²",
        "Скоринг", "Дисконт %", "Доходн. %", "Комн.", "Общая м²", "Жилая м²",
        "Этаж", "Район", "Метро", "Адрес", "CRM / Заметка", "Краткое описание", "Ссылка",
    ]
    ws.write_row(0, 0, headers, hdr_fmt)
    for col_i, w in enumerate([7, 14, 10, 14, 12, 9, 9, 10, 10, 7, 10, 10, 9, 16, 18, 28, 22, 42, 16]):
        ws.set_column(col_i, col_i, w)

    row_idx = 1
    async for r in db.iter_active_for_export(city=city, max_price_base=max_price_base):
        fl_str = f"{r['floor']}/{r['floors_total']}" if r.get("floor") and r.get("floors_total") else str(r.get("floor") or "")
        crm_str = " ".join(x for x in [r.get("crm_stage") or "", r.get("crm_note") or ""] if x)
        ws.write_number(row_idx, 0, int(r["id"]), txt_fmt)
        ws.write_string(row_idx, 1, str(r["source"]), txt_fmt)
        ws.write_string(row_idx, 2, "Аукцион" if r.get("is_auction") else "Вторичка", txt_fmt)
        ws.write_number(row_idx, 3, float(r["price_base"]), num_fmt)
        ws.write_number(row_idx, 4, float(r["price_usd"]), num_fmt)
        ws.write_number(row_idx, 5, float(r.get("price_m2_usd") or 0), num_fmt)
        ws.write_number(row_idx, 6, float(r.get("liquidity_score") or 0), dec_fmt)
        ws.write_number(row_idx, 7, float(r.get("discount_pct") or 0), dec_fmt)
        ws.write_number(row_idx, 8, float(r.get("net_yield_pct") or 0), dec_fmt)
        ws.write_number(row_idx, 9, int(r.get("rooms") or 0), txt_fmt)
        ws.write_number(row_idx, 10, float(r.get("area_total") or 0), dec_fmt)
        ws.write_number(row_idx, 11, float(r.get("area_living") or 0), dec_fmt)
        ws.write_string(row_idx, 12, fl_str, txt_fmt)
        ws.write_string(row_idx, 13, str(r.get("district") or ""), txt_fmt)
        ws.write_string(row_idx, 14, str(r.get("metro_name") or ""), txt_fmt)
        ws.write_string(row_idx, 15, str(r.get("address") or r.get("title") or "")[:120], txt_fmt)
        ws.write_string(row_idx, 16, crm_str[:120], txt_fmt)
        ws.write_string(row_idx, 17, _short_desc(r)[:250], txt_fmt)
        url = str(r.get("url") or "")
        if url.startswith("http"):
            ws.write_url(row_idx, 18, url[:2079], url_fmt, string="Открыть")
        else:
            ws.write_string(row_idx, 18, url, txt_fmt)
        row_idx += 1

    if row_idx > 1:
        ws.autofilter(0, 0, row_idx - 1, len(headers) - 1)
    wb.close()
    return row_idx - 1


async def export_csv(
    db: Database, out_path: Path, currency: str = "BYN", city: Optional[str] = None, max_price_base: Optional[float] = None
) -> int:
    count = 0
    with open(out_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow([
            "ID", "Площадка", "Тип", f"Цена ({currency})", "Цена (USD)", "Скоринг",
            "Комн.", "Общая м2", "Жилая м2", "Этаж", "Район", "Метро", "Краткое описание", "Ссылка",
        ])
        async for r in db.iter_active_for_export(city=city, max_price_base=max_price_base):
            fl = f"{r['floor']}/{r['floors_total']}" if r.get("floor") and r.get("floors_total") else str(r.get("floor") or "")
            w.writerow([
                r["id"], r["source"], "Аукцион" if r.get("is_auction") else "Вторичка",
                round(float(r["price_base"])), round(float(r["price_usd"])),
                r.get("liquidity_score", 0), r.get("rooms") or "",
                r.get("area_total") or "", r.get("area_living") or "", fl,
                r.get("district") or "", r.get("metro_name") or "", _short_desc(r), r.get("url") or "",
            ])
            count += 1
    return count


async def export_html_table(
    db: Database, out_path: Path, currency: str = "BYN", city: Optional[str] = None, max_price_base: Optional[float] = None
) -> int:
    count = 0
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(
            "<!DOCTYPE html><html lang='ru'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>FlatRadar — Таблица квартир</title>"
            "<style>body{font-family:system-ui,sans-serif;margin:14px;background:#f8fafc;color:#0f172a}"
            "table{border-collapse:collapse;width:100%;background:#fff;font-size:13px}"
            "th,td{border:1px solid #e2e8f0;padding:7px 9px;text-align:left}"
            "th{background:#1e3a5f;color:#fff;position:sticky;top:0}"
            "tr:nth-child(even){background:#f1f5f9}.badge{padding:2px 6px;border-radius:6px;font-weight:600}"
            ".auc{background:#fee2e2;color:#991b1b}.top{background:#dcfce7;color:#166534}</style></head><body>"
            f"<h2>Актуальные предложения ({html.escape(city or 'все города')})</h2>"
            f"<table><thead><tr><th>#</th><th>Площадка</th><th>Цена ({html.escape(currency)})</th>"
            "<th>USD</th><th>Скоринг</th><th>Площадь</th><th>Этаж</th><th>Локация</th>"
            "<th>Описание</th><th>Ссылка</th></tr></thead><tbody>"
        )
        async for r in db.iter_active_for_export(city=city, max_price_base=max_price_base):
            fl = f"{r['floor']}/{r['floors_total']}" if r.get("floor") and r.get("floors_total") else str(r.get("floor") or "—")
            area = f"{r.get('area_total') or '—'} / {r.get('area_living') or '—'} м²"
            loc = ", ".join(x for x in [r.get("district"), r.get("metro_name"), r.get("address")] if x)
            cls = "auc" if r.get("is_auction") else ("top" if float(r.get("liquidity_score") or 0) >= 75 else "")
            f.write(
                f"<tr><td>{r['id']}</td><td>{html.escape(str(r['source']))}</td>"
                f"<td><b>{float(r['price_base']):,.0f}</b></td><td>${float(r['price_usd']):,.0f}</td>"
                f"<td><span class='badge {cls}'>{float(r.get('liquidity_score') or 0):.1f}</span></td>"
                f"<td>{html.escape(area)}</td><td>{html.escape(fl)}</td>"
                f"<td>{html.escape(loc[:90])}</td><td>{html.escape(_short_desc(r)[:180])}</td>"
                f"<td><a href='{html.escape(str(r['url']))}' target='_blank'>Открыть</a></td></tr>"
            )
            count += 1
        f.write("</tbody></table></body></html>")
    return count


async def export_html_map(
    db: Database, out_path: Path, currency: str = "BYN", city: Optional[str] = None, center: tuple[float, float] = (53.9006, 27.5590)
) -> int:
    points: list[dict[str, Any]] = []
    async for r in db.iter_active_for_export(city=city):
        if r.get("lat") is None or r.get("lon") is None:
            continue
        points.append({
            "id": r["id"], "lat": round(float(r["lat"]), 5), "lon": round(float(r["lon"]), 5),
            "price": f"{float(r['price_base']):,.0f} {currency} (${float(r['price_usd']):,.0f})".replace(",", " "),
            "score": float(r.get("liquidity_score") or 0), "auc": bool(r.get("is_auction")),
            "info": _short_desc(r)[:180], "url": r["url"], "src": r["source"],
        })
        if len(points) >= 1500:
            break

    data_json = json.dumps(points, ensure_ascii=False)
    html_body = f"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<meta name="referrer" content="strict-origin-when-cross-origin"/>
<title>FlatRadar — Карта найденных квартир ({len(points)})</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"/>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>html,body,#map{{margin:0;padding:0;width:100%;height:100vh;font-family:system-ui,sans-serif}}
.legend{{position:fixed;bottom:14px;left:12px;z-index:1000;background:#fff;padding:8px 10px;border-radius:8px;box-shadow:0 2px 8px rgba(0,0,0,.25);font-size:12px}}</style>
</head><body><div id="map"></div>
<div class="legend">🟢 Топ (≥75) &nbsp; 🔵 Обычные &nbsp; 🔴 Аукцион &nbsp; | Всего: <b>{len(points)}</b></div>
<script>
const pts = {data_json};
const map = L.map('map').setView([{center[0]}, {center[1]}], 12);
L.tileLayer('https://tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png', {{
  maxZoom: 19, attribution: '&copy; OpenStreetMap contributors'
}}).addTo(map);
pts.forEach(p => {{
  const color = p.auc ? '#dc2626' : (p.score >= 75 ? '#16a34a' : '#2563eb');
  L.circleMarker([p.lat, p.lon], {{ radius: 7, color, fillColor: color, fillOpacity: 0.8 }}).addTo(map)
    .bindPopup(`<b>${{p.price}}</b><br>Скоринг: <b>${{p.score}}</b> (${{p.src}})<br>${{p.info}}<br><a href="${{p.url}}" target="_blank">Открыть объявление →</a>`);
}});
</script></body></html>"""
    out_path.write_text(html_body, encoding="utf-8")
    return len(points)
