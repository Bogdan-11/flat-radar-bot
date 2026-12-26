from __future__ import annotations

import logging
import re
from typing import Any, AsyncIterator, Optional

from bot.html_parser import extract_plain_text
from bot.models import RawListing, VerifyResult
from bot.scorer import detect_auction_risks
from providers.base import BaseProvider, ProviderCapabilities

log = logging.getLogger(__name__)


class OnlinerProvider(BaseProvider):
    slug = "onliner"
    display_name = "Onliner"
    country_code = "BY"
    capabilities = ProviderCapabilities(True, False, False, "USD", 1.3)
    API_URL = "https://pk.api.onliner.by/search/apartments"

    async def search(self, query: dict[str, Any]) -> AsyncIterator[RawListing]:
        city = str(query.get("city", "minsk")).lower()
        city_info = self.presets.get("by_cities_bbox", {}).get(city, {})
        lb, rt = city_info.get("lb", [53.820, 27.400]), city_info.get("rt", [53.975, 27.710])
        max_pages = max(8, int(query.get("max_pages", 10)))

        base_params: dict[str, Any] = {
            "bounds[lb][lat]": str(lb[0]), "bounds[lb][long]": str(lb[1]),
            "bounds[rt][lat]": str(rt[0]), "bounds[rt][long]": str(rt[1]),
            "order": "created_at:desc",
        }
        max_usd = float(query.get("max_price_usd") or 0)
        if max_usd > 5000:
            # +6% запас на курсовую разницу Onliner vs НБРБ
            base_params["price[max]"] = str(int(max_usd * 1.06))
            base_params["currency"] = "usd"
        if query.get("market_type") == "secondary":
            base_params["resale"] = "true"

        for page in range(1, max_pages + 1):
            params = dict(base_params)
            params["page"] = str(page)
            try:
                data = await self.http.get_json(
                    self.API_URL, params=params, headers={"Accept": "application/json"},
                    use_tls=False, min_delay=self.capabilities.min_delay_sec,
                )
            except Exception as e:
                if page == 1:
                    raise
                log.warning("Onliner ошибка стр. %s: %s", page, e)
                break

            apts = data.get("apartments") or []
            if not apts:
                break
            for apt in apts:
                item = self._parse_apt(apt, city)
                if item:
                    yield item
            if page >= int((data.get("page") or {}).get("last", 1)):
                break

    def _parse_apt(self, apt: dict[str, Any], city: str) -> Optional[RawListing]:
        aid = str(apt.get("id") or "")
        if not aid:
            return None
        url = str(apt.get("url") or f"https://r.onliner.by/pk/apartments/{aid}")
        price_obj = apt.get("price") or {}
        conv = price_obj.get("converted") or {}
        if conv.get("BYN") and conv["BYN"].get("amount"):
            price_orig, currency_orig = float(conv["BYN"]["amount"]), "BYN"
        elif price_obj.get("amount"):
            price_orig, currency_orig = float(price_obj["amount"]), str(price_obj.get("currency") or "USD").upper()
        else:
            return None

        loc = apt.get("location") or {}
        lat = float(loc["latitude"]) if loc.get("latitude") is not None else None
        lon = float(loc["longitude"]) if loc.get("longitude") is not None else None
        address = str(loc.get("address") or loc.get("user_address") or "")
        try:
            rooms = int(apt["number_of_rooms"]) if apt.get("number_of_rooms") is not None else None
        except Exception:
            rooms = None
        area = apt.get("area") or {}
        resale = apt.get("resale")
        return RawListing(
            source=self.slug, external_id=aid, url=url,
            title=(f"{rooms or ''}-комн., {address}" if address else f"Квартира #{aid}")[:140],
            price_orig=price_orig, currency_orig=currency_orig, city=city, country_code="BY",
            address=address, rooms=rooms,
            area_total=float(area["total"]) if area.get("total") else None,
            area_living=float(area["living"]) if area.get("living") else None,
            area_kitchen=float(area["kitchen"]) if area.get("kitchen") else None,
            floor=int(apt["floor"]) if apt.get("floor") is not None else None,
            floors_total=int(apt["number_of_floors"]) if apt.get("number_of_floors") is not None else None,
            is_secondary=True if resale is None else bool(resale),
            is_auction=bool(apt.get("auction_bid")),
            is_owner=str((apt.get("seller") or {}).get("type") or "").lower() == "owner",
            lat=lat, lon=lon,
        )

    async def enrich_details(self, item: RawListing) -> RawListing:
        if item.area_living and item.floor and item.floors_total and item.year_built:
            return item
        try:
            status, html_text = await self.http.get(item.url, use_tls=False, min_delay=1.2)
            if status != 200:
                return item
            txt = extract_plain_text(html_text)
            if not item.area_living:
                m = re.search(r"Жилая\s+площадь[^\d]*(\d+(?:[.,]\d+)?)", txt, re.I)
                if m:
                    item.area_living = float(m.group(1).replace(",", "."))
            if not item.area_kitchen:
                m = re.search(r"Площадь\s+кухни[^\d]*(\d+(?:[.,]\d+)?)", txt, re.I)
                if m:
                    item.area_kitchen = float(m.group(1).replace(",", "."))
            if not item.floor or not item.floors_total:
                m = re.search(r"Этаж[^\d]*(\d+)\s*(?:из|/)\s*(\d+)", txt, re.I)
                if m:
                    item.floor, item.floors_total = int(m.group(1)), int(m.group(2))
            if not item.year_built:
                m = re.search(r"Год\s+постройки[^\d]*(19\d{2}|20\d{2})", txt, re.I)
                if m:
                    item.year_built = int(m.group(1))
            if not item.wall_type:
                m = re.search(r"(Панельный|Кирпичный|Каркасно-блочный|Монолитный|Блок-комнаты)", txt, re.I)
                if m:
                    item.wall_type = m.group(1)
            item.auction_risks = detect_auction_risks(txt)
            if any(w in txt.lower() for w in ("с торгов", "аукцион")):
                item.is_auction = True
        except Exception as e:
            log.debug("Onliner enrich error %s: %s", item.external_id, e)
        return item

    async def check_alive(self, url: str, external_id: str) -> VerifyResult:
        try:
            status, text = await self.http.get(url, use_tls=False, min_delay=1.2)
            if status in (404, 410):
                return VerifyResult("ARCHIVED", f"HTTP {status}")
            if status in (403, 429) or status >= 500:
                return VerifyResult("TRANSIENT_ERROR", f"HTTP {status}")
            if "объявление не найдено" in text.lower() or "снято с публикации" in text.lower():
                return VerifyResult("ARCHIVED", "removed_banner")
            return VerifyResult("ACTIVE")
        except Exception as e:
            return VerifyResult("TRANSIENT_ERROR", str(e))


def create_provider(http, presets):
    return OnlinerProvider(http, presets)
