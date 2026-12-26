from __future__ import annotations

import logging
import re
from typing import Any, AsyncIterator, Optional

from bot.html_parser import extract_plain_text, parse_html
from bot.models import RawListing, VerifyResult
from bot.scorer import detect_auction_risks
from providers.base import BaseProvider, ProviderCapabilities

log = logging.getLogger(__name__)


class DomovitaProvider(BaseProvider):
    slug = "domovita"
    display_name = "Domovita.by"
    country_code = "BY"
    capabilities = ProviderCapabilities(False, False, True, "USD", 2.2)

    async def search(self, query: dict[str, Any]) -> AsyncIterator[RawListing]:
        city = str(query.get("city", "minsk")).lower()
        max_pages = min(4, int(query.get("max_pages", 3)))
        base_url = f"https://domovita.by/{city}/flats/sale"

        for page in range(1, max_pages + 1):
            url = f"{base_url}?page={page}" if page > 1 else base_url
            try:
                status, html_text = await self.http.get(url, use_tls=True, min_delay=self.capabilities.min_delay_sec)
                if status != 200:
                    log.warning("Domovita HTTP %s на %s", status, url)
                    break
            except Exception as e:
                log.warning("Domovita ошибка: %s", e)
                break

            doc = parse_html(html_text)
            cards = doc.css("div.found_item") or doc.css("div.object-item") or doc.css("article") or doc.css('a[href*="/flats/sale/"]')
            if not cards:
                break
            seen: set[str] = set()
            for card in cards:
                item = self._parse_card(card, city, seen)
                if item:
                    yield item

    def _parse_card(self, card, city: str, seen: set[str]) -> Optional[RawListing]:
        link_el = card.css_first('a[href*="/flats/sale/"]') or card
        href = link_el.attr("href")
        if not href or "/flats/sale/" not in href:
            return None
        full_url = href if href.startswith("http") else f"https://domovita.by{href}"
        ext_id = full_url.rstrip("/").split("/")[-1][:64]
        if ext_id in seen:
            return None
        seen.add(ext_id)

        txt = card.text()
        m_byn = re.search(r"([\d\s]{5,})\s*(?:р\.|BYN|бел)", txt, re.I)
        m_usd = re.search(r"([\d\s]{4,})\s*(?:\$|USD)", txt, re.I)
        if m_byn:
            price_orig, currency_orig = float(re.sub(r"\s+", "", m_byn.group(1))), "BYN"
        elif m_usd:
            price_orig, currency_orig = float(re.sub(r"\s+", "", m_usd.group(1))), "USD"
        else:
            return None

        m_rm = re.search(r"(\d+)-?комн", txt, re.I)
        rooms = int(m_rm.group(1)) if m_rm else None

        area_total, area_living, area_kitchen = None, None, None
        m_ar = re.search(r"(\d+(?:[.,]\d+)?)\s*/\s*(\d+(?:[.,]\d+)?)(?:\s*/\s*(\d+(?:[.,]\d+)?))?\s*м", txt)
        if m_ar:
            area_total, area_living = float(m_ar.group(1).replace(",", ".")), float(m_ar.group(2).replace(",", "."))
            if m_ar.group(3):
                area_kitchen = float(m_ar.group(3).replace(",", "."))
        else:
            m_at = re.search(r"(\d+(?:[.,]\d+)?)\s*м²", txt)
            if m_at:
                area_total = float(m_at.group(1).replace(",", "."))

        m_fl = re.search(r"(\d+)\s*/\s*(\d+)\s*этаж", txt, re.I)
        floor, floors_total = (int(m_fl.group(1)), int(m_fl.group(2))) if m_fl else (None, None)
        m_mt = re.search(r"(?:м\.|метро)\s*([А-ЯЁа-яё\-\s]{3,25})", txt)
        metro = m_mt.group(1).strip() if m_mt else ""
        low = txt.lower()

        return RawListing(
            source=self.slug, external_id=ext_id, url=full_url, title=txt[:120],
            price_orig=price_orig, currency_orig=currency_orig, city=city, country_code="BY",
            metro_name=metro, rooms=rooms, area_total=area_total, area_living=area_living,
            area_kitchen=area_kitchen, floor=floor, floors_total=floors_total,
            is_secondary=("новостройк" not in low and "долевое" not in low),
            is_auction=("аукцион" in low or "с торгов" in low),
            description=txt[:350], auction_risks=detect_auction_risks(txt),
        )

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
