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
        "link_substr": ".html",
        "archive_markers": ("состоявшиеся", "нерезультативные", "результативные", "завершен"),
    },
    "ipmtorgi": {
        "slug": "ipmtorgi", "name": "ИПМ-Торги (ipmtorgi.by)",
        "list_url": "https://ipmtorgi.by/auctions/nedvizhimost/",
        "link_substr": "/auctions/nedvizhimost/",
        "archive_markers": ("лот продан", "торги завершены", "несостоявшиеся"),
    },
}


class BelarusAuctionProvider(BaseProvider):
    country_code = "BY"
    capabilities = ProviderCapabilities(False, True, True, "BYN", 2.0)

    def __init__(self, http, presets, variant: str = "eauction"):
        super().__init__(http, presets)
        spec = AUCTION_SPECS[variant]
        self.variant, self.spec = variant, spec
        self.slug, self.display_name = f"auc_{spec['slug']}", spec["name"]

    async def _search_mgcn_details(self, doc, city: str) -> AsyncIterator[RawListing]:
        """
        На mgcn.by цены квартир находятся НЕ на списке, а в таблице внутри страниц /auction/<slug>/.
        Заходим в актуальные торги по квартирам и извлекаем стартовые цены.
        """
        candidates: list[tuple[str, str, str]] = []
        seen_urls: set[str] = set()
        for a in doc.css("a"):
            href = a.attr("href")
            if not href or "/auction/" not in href:
                continue
            full_url = urljoin(self.spec["list_url"], href)
            if full_url in seen_urls or full_url.rstrip("/").endswith("/auction"):
                continue
            txt = a.text()
            p = a.parent()
            block_txt = p.text() if p is not None and len(p.text()) < 600 else txt
            low = block_txt.lower()
            if any(m in low for m in self.spec["archive_markers"]):
                continue
            if not any(g in low for g in ("квартир", "жилое помещен")):
                continue
            seen_urls.add(full_url)
            candidates.append((full_url, txt[:130] or block_txt[:130], block_txt))
            if len(candidates) >= 8:
                break

        for full_url, title, block_txt in candidates:
            ext_id = full_url.rstrip("/").split("/")[-1][:64]
            try:
                st, detail_html = await self.http.get(full_url, use_tls=True, min_delay=1.5)
                if st != 200:
                    continue
                dtxt = extract_plain_text(detail_html)
            except Exception:
                continue
            # Ищем минимальную валидную стартовую цену квартиры в таблице (от 40 000 до 2 000 000 BYN)
            prices = []
            for m in re.finditer(r"(\d{2,3}[\s\xa0]\d{3}(?:[.,]\d{2})?)", dtxt):
                val = float(re.sub(r"[\s\xa0]+", "", m.group(1)).replace(",", "."))
                if 40_000 <= val <= 2_000_000:
                    prices.append(val)
            if not prices:
                continue
            min_price = min(prices)
            m_ar = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:кв\.?\s*м|м²|м2)", dtxt, re.I)
            area_total = float(m_ar.group(1).replace(",", ".")) if m_ar else None
            m_dt = re.search(r"(\d{2}\.\d{2}\.20\d{2})", block_txt + " " + dtxt[:600])
            deadline = m_dt.group(1) if m_dt else ""
            yield RawListing(
                source=self.slug, external_id=ext_id, url=full_url, title=f"🔨 {title}",
                price_orig=min_price, currency_orig="BYN", city=city, country_code="BY",
                address=title, area_total=area_total, is_secondary=True, is_auction=True,
                auction_deposit=round(min_price * 0.10, 2), auction_deadline=deadline,
                auction_risks=detect_auction_risks(dtxt[:2000]), description=f"{title} (мин. лот {min_price:,.0f} BYN)".replace(",", " "),
            )

    async def search(self, query: dict[str, Any]) -> AsyncIterator[RawListing]:
        if not query.get("include_auctions", True):
            return
        city = str(query.get("city", "minsk")).lower()
        city_name_ru = self.presets.get("by_cities_bbox", {}).get(city, {}).get("name", "Минск").lower()

        status, html_text = await self.http.get(
            self.spec["list_url"], use_tls=True, min_delay=self.capabilities.min_delay_sec
        )
        if status != 200:
            raise RuntimeError(f"{self.slug}: HTTP {status} на {self.spec['list_url']}")

        doc = parse_html(html_text)
        if self.variant == "mgcn":
            async for item in self._search_mgcn_details(doc, city):
                yield item
            return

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

            txt = a.text()
            node = a
            for _ in range(4):
                if re.search(r"([\d\s\xa0]{4,}(?:[.,]\d{1,2})?)\s*(?:BYN|бел|руб|р\.)", txt, re.I):
                    break
                p = node.parent()
                if p is None:
                    break
                node = p
                cand = node.text()
                if len(cand) > 1800:
                    break
                txt = cand

            low = txt.lower()
            if any(bad in low for bad in ("машино-мест", "гараж", "склад", "офис", "земельный участок", "капитальн")):
                if "квартир" not in low and "жилое помещен" not in low:
                    continue
            if not any(good in low for good in ("квартир", "жилое помещен", "комн", "жил.")):
                continue
            if city_name_ru and city_name_ru not in low and "минск" not in low:
                if any(other in low for other in ("брест", "гомел", "гродн", "витебск", "могил")):
                    continue
            if any(m in low for m in self.spec["archive_markers"]):
                continue

            # Если в карточке есть старая и новая сниженная цена (как на beltorgi "-60%"), берём последнюю (актуальную)
            price_matches = list(re.finditer(r"([\d\s\xa0]{4,}(?:[.,]\d{1,2})?)\s*(?:BYN|бел\.?\s*руб|руб|р\.)", txt, re.I))
            if not price_matches:
                continue
            price_val = float(re.sub(r"[\s\xa0]+", "", price_matches[-1].group(1)).replace(",", "."))
            if price_val < 5000:
                continue

            seen.add(ext_id)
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
