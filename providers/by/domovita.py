from __future__ import annotations

import logging
import re
from typing import Any, AsyncIterator, Optional

from bot.html_parser import extract_plain_text, parse_html
from bot.models import RawListing, VerifyResult
from bot.scorer import detect_auction_risks
from providers.base import BaseProvider, ProviderCapabilities

log = logging.getLogger(__name__)

MINSK_DISTRICTS_RE = re.compile(
    r"(Центральный|Советский|Первомайский|Партизанский|Заводской|Ленинский|Октябрьский|Московский|Фрунзенский)\s+район",
    re.I,
)


def parse_domovita_card_text(txt: str) -> dict[str, Any]:
    """Извлекает полную цену (не цену за м²!), комнаты, площади, этаж, район и метро из текста карточки Domovita."""
    # Отрезаем блок "Цена за м2: ..." при поиске полной цены, чтобы случайно не взять цену квадрата
    price_orig: Optional[float] = None
    currency_orig = "BYN"

    # 1) Ищем цену в BYN до "Цена за м2" (напр. "294 011 р. Цена за м2: 6 150 р.")
    before_m2 = re.split(r"Цена\s+за\s+м", txt, maxsplit=1, flags=re.I)[0]
    m_byn = re.search(r"([\d\s\xa0]{5,})\s*(?:р\.|BYN|бел)", before_m2, re.I)
    if m_byn:
        val = float(re.sub(r"\s+", "", m_byn.group(1)))
        if val >= 20_000:
            price_orig, currency_orig = val, "BYN"

    # 2) Fallback: ориентир "≈ 97 779 $" (игнорируя "$/м2")
    if price_orig is None:
        m_usd = re.search(r"(?:≈|~)?\s*([\d\s\xa0]{4,})\s*\$(?!\s*/)", txt)
        if m_usd:
            val = float(re.sub(r"\s+", "", m_usd.group(1)))
            if val >= 10_000:
                price_orig, currency_orig = val, "USD"

    m_rm = re.search(r"(\d+)-?(?:комнатн|комн)", txt, re.I)
    rooms = int(m_rm.group(1)) if m_rm else None

    # Форматы площади на Domovita: "40.1 / 20.7 / 7.2 м²" ИЛИ "40.1. 20.7. 7.2 м2"
    area_total, area_living, area_kitchen = None, None, None
    m_ar3 = re.search(
        r"(\d+(?:[.,]\d+)?)\s*(?:/|\.\s+)\s*(\d+(?:[.,]\d+)?)(?:\s*(?:/|\.\s+)\s*(\d+(?:[.,]\d+)?))?\s*м[²2]",
        txt,
    )
    if m_ar3:
        area_total = float(m_ar3.group(1).replace(",", "."))
        area_living = float(m_ar3.group(2).replace(",", "."))
        if m_ar3.group(3):
            area_kitchen = float(m_ar3.group(3).replace(",", "."))
    else:
        m_at = re.search(r"(\d+(?:[.,]\d+)?)\s*м[²2]", txt)
        if m_at:
            area_total = float(m_at.group(1).replace(",", "."))

    # Форматы этажа: "5 этаж из 10" или "5/10 этаж"
    floor, floors_total = None, None
    m_fl1 = re.search(r"(\d+)\s*этаж\s+из\s+(\d+)", txt, re.I)
    m_fl2 = re.search(r"(\d+)\s*/\s*(\d+)\s*этаж", txt, re.I)
    m_fl = m_fl1 or m_fl2
    if m_fl:
        floor, floors_total = int(m_fl.group(1)), int(m_fl.group(2))

    m_dist = MINSK_DISTRICTS_RE.search(txt)
    district = m_dist.group(1).capitalize() if m_dist else ""

    m_mt = re.search(r"(?:м\.|метро)\s*([А-ЯЁа-яё\-\s]{3,25})", txt)
    metro = m_mt.group(1).strip() if m_mt else ""

    m_addr = re.search(r"(?:Минск|Брест|Гомель|Гродно|Витебск|Могилёв),\s*([^.\n]{5,70})", txt)
    address = m_addr.group(1).strip() if m_addr else txt[:110]

    return {
        "price_orig": price_orig,
        "currency_orig": currency_orig,
        "rooms": rooms,
        "area_total": area_total,
        "area_living": area_living,
        "area_kitchen": area_kitchen,
        "floor": floor,
        "floors_total": floors_total,
        "district": district,
        "metro_name": metro,
        "address": address,
    }


class DomovitaProvider(BaseProvider):
    slug = "domovita"
    display_name = "Domovita.by"
    country_code = "BY"
    capabilities = ProviderCapabilities(False, False, True, "BYN", 2.0)

    async def search(self, query: dict[str, Any]) -> AsyncIterator[RawListing]:
        city = str(query.get("city", "minsk")).lower()
        max_pages = min(6, max(3, int(query.get("max_pages", 4))))

        # Без ложного price[to] в USD (Domovita ждёт рубли и при 112485 отдаёт 0 объектов!)
        urls: list[str] = [f"https://domovita.by/{city}/flats-new-offers/sale"]
        for page in range(1, max_pages + 1):
            urls.append(f"https://domovita.by/{city}/flats/sale" + (f"?page={page}" if page > 1 else ""))
        urls.append(f"https://domovita.by/{city}/flats-discount/sale")

        seen_global: set[str] = set()
        first_ok = False
        last_err: Optional[str] = None

        for url in urls:
            try:
                status, html_text = await self.http.get(url, use_tls=True, min_delay=self.capabilities.min_delay_sec)
                if status != 200:
                    last_err = f"HTTP {status} на {url}"
                    log.warning("Domovita: %s", last_err)
                    continue
                first_ok = True
            except Exception as e:
                last_err = str(e)
                log.warning("Domovita ошибка: %s", e)
                continue

            doc = parse_html(html_text)
            cards = (
                doc.css("div.found_item")
                or doc.css("div.object-item")
                or doc.css("div.listing-item")
                or doc.css("article")
                or doc.css('a[href*="/flats/sale/"]')
            )
            for card in cards:
                item = self._parse_card(card, city, seen_global)
                if item:
                    yield item

        if not first_ok and last_err:
            raise RuntimeError(f"Domovita.by недоступен: {last_err}")

    def _parse_card(self, card, city: str, seen: set[str]) -> Optional[RawListing]:
        link_el = card.css_first('a[href*="/flats/sale/"]') or card
        href = link_el.attr("href")
        if not href or "/flats/sale/" not in href:
            return None
        full_url = href if href.startswith("http") else f"https://domovita.by{href}"
        ext_id = full_url.rstrip("/").split("/")[-1][:64]
        if not ext_id or ext_id in seen or ext_id == "sale":
            return None

        txt = card.text()
        node = card
        for _ in range(4):
            if re.search(r"(?:р\.|BYN|\$)", txt, re.I) and len(txt) >= 60:
                break
            p = node.parent()
            if p is None:
                break
            node = p
            cand = node.text()
            if len(cand) > 2200:
                break
            txt = cand

        parsed = parse_domovita_card_text(txt)
        if not parsed["price_orig"]:
            return None

        seen.add(ext_id)
        low = txt.lower()
        return RawListing(
            source=self.slug, external_id=ext_id, url=full_url, title=txt[:130],
            price_orig=parsed["price_orig"], currency_orig=parsed["currency_orig"],
            city=city, country_code="BY", district=parsed["district"], address=parsed["address"],
            metro_name=parsed["metro_name"], rooms=parsed["rooms"],
            area_total=parsed["area_total"], area_living=parsed["area_living"], area_kitchen=parsed["area_kitchen"],
            floor=parsed["floor"], floors_total=parsed["floors_total"],
            is_secondary=("новостройк" not in low and "долевое" not in low and "от застройщика" not in low),
            is_auction=("аукцион" in low or "с торгов" in low),
            is_owner=("от собственника" in low or "без посредников" in low),
            description=txt[:350], auction_risks=detect_auction_risks(txt),
        )

    async def enrich_details(self, item: RawListing) -> RawListing:
        if item.lat is not None and item.lon is not None and item.area_living and item.floor:
            return item
        try:
            status, html_text = await self.http.get(item.url, use_tls=True, min_delay=1.5)
            if status != 200:
                return item
            if item.lat is None or item.lon is None:
                m_c = re.search(r"(53\.\d{4,7})\D{1,25}(27\.\d{4,7})", html_text)
                if m_c:
                    item.lat, item.lon = float(m_c.group(1)), float(m_c.group(2))
            txt = extract_plain_text(html_text)
            if not item.area_living:
                m = re.search(r"Жилая\s+площадь[^\d]*(\d+(?:[.,]\d+)?)", txt, re.I)
                if m:
                    item.area_living = float(m.group(1).replace(",", "."))
            if not item.floor or not item.floors_total:
                m = re.search(r"Этаж[^\d]*(\d+)\s*(?:из|/)\s*(\d+)", txt, re.I)
                if m:
                    item.floor, item.floors_total = int(m.group(1)), int(m.group(2))
            if not item.year_built:
                m = re.search(r"Год\s+постройки[^\d]*(19\d{2}|20\d{2})", txt, re.I)
                if m:
                    item.year_built = int(m.group(1))
        except Exception as e:
            log.debug("Domovita enrich error %s: %s", item.external_id, e)
        return item

    async def check_alive(self, url: str, external_id: str) -> VerifyResult:
        try:
            status, text = await self.http.get(url, use_tls=True, min_delay=2.0)
            if status in (404, 410):
                return VerifyResult("ARCHIVED", f"HTTP {status}")
            if status in (403, 429) or status >= 500:
                return VerifyResult("TRANSIENT_ERROR", f"HTTP {status}")
            low = extract_plain_text(text).lower()
            if "объект в архиве" in low or "больше не актуально" in low:
                return VerifyResult("ARCHIVED", "domovita_archive_banner")
            return VerifyResult("ACTIVE")
        except Exception as e:
            return VerifyResult("TRANSIENT_ERROR", str(e))


def create_provider(http, presets):
    return DomovitaProvider(http, presets)
