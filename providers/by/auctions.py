from __future__ import annotations

import logging
import re
from typing import Any, AsyncIterator
from urllib.parse import urljoin

from bot.html_parser import extract_plain_text, parse_html
from bot.models import RawListing, VerifyResult
from bot.scorer import detect_auction_risks
from providers.base import BaseProvider, ProviderCapabilities

log = logging.getLogger(__name__)

AUCTION_SPECS = {
    "eauction": {
        "slug": "eauction", "name": "e-auction.by (БелЮрОбеспечение)",
        "list_url": "https://e-auction.by/nedvizhimost/kvartiry_i_komnaty/",
        "link_substr": "/nedvizhimost/kvartiry_i_komnaty/",
        "archive_markers": ("завершен", "отменен", "не состоялся", "лот продан"),
    },
    "mgcn": {
        "slug": "mgcn", "name": "МГЦН (mgcn.by)",
        "list_url": "https://mgcn.by/auctions/sale/",
        "link_substr": "/auction/",
        "archive_markers": ("завершен", "торги не состоялись", "снят с торгов"),
    },
    "nca": {
        "slug": "nca", "name": "НКА / Госкомимущество (au.nca.by)",
        "list_url": "https://au.nca.by/",
        "link_substr": "/item/",
        "archive_markers": ("завершен", "не состоялся", "снят"),
    },
    "beltorgi": {
        "slug": "beltorgi", "name": "Beltorgi.by",
        "list_url": "https://beltorgi.by/kvartiryi,-doma,-kottedzhi/",
        "link_substr": "/lot",
        "archive_markers": ("состоявшиеся", "нерезультативные", "результативные", "завершен"),
    },
    "ipmtorgi": {
        "slug": "ipmtorgi", "name": "ИПМ-Торги (ipmtorgi.by)",
        "list_url": "https://ipmtorgi.by/auctions/nedvizhimost/",
        "link_substr": "/auctions/",
        "archive_markers": ("лот продан", "торги завершены", "несостоявшиеся"),
    },
}


class BelarusAuctionProvider(BaseProvider):
    country_code = "BY"
    capabilities = ProviderCapabilities(False, True, True, "BYN", 2.5)

    def __init__(self, http, presets, variant: str = "eauction"):
        super().__init__(http, presets)
        spec = AUCTION_SPECS[variant]
        self.variant, self.spec = variant, spec
        self.slug, self.display_name = f"auc_{spec['slug']}", spec["name"]

    async def search(self, query: dict[str, Any]) -> AsyncIterator[RawListing]:
        if not query.get("include_auctions", True):
            return
        city = str(query.get("city", "minsk")).lower()
        city_name_ru = self.presets.get("by_cities_bbox", {}).get(city, {}).get("name", "Минск").lower()

        try:
            status, html_text = await self.http.get(self.spec["list_url"], use_tls=True, min_delay=self.capabilities.min_delay_sec)
            if status != 200:
                log.warning("%s HTTP %s", self.slug, status)
                return
        except Exception as e:
            log.warning("%s ошибка: %s", self.slug, e)
            return

        doc = parse_html(html_text)
        seen: set[str] = set()
        for a in doc.css("a"):
            href = a.attr("href")
            if not href or self.spec["link_substr"] not in href:
                continue
            full_url = urljoin(self.spec["list_url"], href)
            if full_url.rstrip("/") == self.spec["list_url"].rstrip("/"):
                continue
            ext_id = full_url.rstrip("/").split("/")[-1][:64]
            if not ext_id or ext_id in seen:
                continue
            seen.add(ext_id)

            txt = a.text()
            low = txt.lower()
            if any(bad in low for bad in ("машино-мест", "гараж", "склад", "офис", "земельный участок")):
                continue
            if not any(good in low for good in ("квартир", "жилое помещен", "комн", "жил.")):
                continue
            if city_name_ru and city_name_ru not in low and "минск" not in low:
                if any(other in low for other in ("брест", "гомел", "гродн", "витебск", "могил")):
                    continue
            if any(m in low for m in self.spec["archive_markers"]):
                continue

            m_price = re.search(r"([\d\s]{4,}(?:[.,]\d{1,2})?)\s*(?:BYN|бел|руб|р\.)", txt, re.I)
            if not m_price:
                continue
            price_val = float(re.sub(r"\s+", "", m_price.group(1)).replace(",", "."))
            if price_val < 5000:
                continue

            m_ar = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:кв\.?\s*м|м²|м2)", txt, re.I)
            area_total = float(m_ar.group(1).replace(",", ".")) if m_ar else None
            m_dt = re.search(r"(\d{2}\.\d{2}\.20\d{2})", txt)
            deadline = m_dt.group(1) if m_dt else ""

            yield RawListing(
                source=self.slug, external_id=ext_id, url=full_url, title=f"🔨 {txt[:130]}",
                price_orig=price_val, currency_orig="BYN", city=city, country_code="BY",
                address=txt[:120], area_total=area_total, is_secondary=True, is_auction=True,
                auction_deposit=round(price_val * 0.10, 2), auction_deadline=deadline,
                auction_risks=detect_auction_risks(txt), description=txt[:380],
            )

    async def check_alive(self, url: str, external_id: str) -> VerifyResult:
        try:
            status, text = await self.http.get(url, use_tls=True, min_delay=2.5)
            if status in (404, 410):
                return VerifyResult("ARCHIVED", f"HTTP {status}")
            if status in (403, 429) or status >= 500:
                return VerifyResult("TRANSIENT_ERROR", f"HTTP {status}")
            low = extract_plain_text(text).lower()
            for marker in self.spec["archive_markers"]:
                if marker in low:
                    return VerifyResult("ARCHIVED", f"auction_marker:{marker}")
            return VerifyResult("ACTIVE")
        except Exception as e:
            return VerifyResult("TRANSIENT_ERROR", str(e))


def create_provider(http, presets, variant: str = "eauction"):
    return BelarusAuctionProvider(http, presets, variant=variant)
