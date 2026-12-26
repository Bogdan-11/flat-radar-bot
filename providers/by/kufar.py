from __future__ import annotations

import logging
import re
from typing import Any, AsyncIterator, Optional

from bot.models import RawListing, VerifyResult
from bot.scorer import detect_auction_risks
from providers.base import BaseProvider, ProviderCapabilities

log = logging.getLogger(__name__)


def _to_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    m = re.search(r"\d+(?:[.,]\d+)?", str(val).replace(" ", ""))
    return float(m.group(0).replace(",", ".")) if m else None


def _to_int(val: Any) -> Optional[int]:
    f = _to_float(val)
    return int(round(f)) if f is not None else None


class KufarProvider(BaseProvider):
    slug = "kufar"
    display_name = "Kufar"
    country_code = "BY"
    capabilities = ProviderCapabilities(False, False, True, "BYN", 1.8)

    API_URLS = (
        "https://api.kufar.by/search-api/v2/search/rendered-paginated",
        "https://cre-api.kufar.by/ads-search/v1/engine/v1/search/rendered-paginated",
    )
    ITEM_URL = "https://api.kufar.by/search-api/v2/item/{ad_id}/rendered"

    async def _fetch_page(self, params: dict[str, Any]) -> dict[str, Any]:
        errs: list[str] = []
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://re.kufar.by",
            "Referer": "https://re.kufar.by/",
        }
        for url in self.API_URLS:
            try:
                data = await self.http.get_json(
                    url, params=params, headers=headers,
                    use_tls=True, min_delay=self.capabilities.min_delay_sec,
                )
                if isinstance(data, dict) and "ads" in data:
                    return data
                errs.append(f"{url}: ответ без поля ads")
            except Exception as e:
                errs.append(f"{e}")
                log.debug("Kufar endpoint %s failed: %s", url, e)
        raise RuntimeError("Kufar API недоступен: " + " | ".join(errs))

    async def search(self, query: dict[str, Any]) -> AsyncIterator[RawListing]:
        city = str(query.get("city", "minsk")).lower()
        rgn = self.presets.get("by_cities_bbox", {}).get(city, {}).get("kufar_rgn", 7)
        max_pages = max(6, int(query.get("max_pages", 8)))

        params: dict[str, Any] = {
            "cat": "1010",
            "typ": "sell",
            "rgn": str(rgn),
            "size": "42",
            "lang": "ru",
            "sort": "lst.d",
        }
        # Серверный фильтр цены в копейках BYN (чтобы не тратить страницы на квартиры за $300k+)
        max_byn = float(query.get("max_price_byn") or 0)
        if max_byn > 10_000:
            params["cur"] = "BYR"
            params["prc"] = f"r:0,{int(max_byn * 100)}"

        cursor: Optional[str] = None
        for page_i in range(max_pages):
            req_params = dict(params)
            if cursor:
                req_params["cursor"] = cursor
            try:
                data = await self._fetch_page(req_params)
            except Exception as e:
                if page_i == 0:
                    raise  # Пробрасываем ошибку 1-й страницы в provider_health!
                log.warning("Kufar остановка на стр. %d: %s", page_i + 1, e)
                break

            ads = data.get("ads") or []
            if not ads:
                break
            for ad in ads:
                item = self._parse_ad(ad, city)
                if item:
                    yield item

            next_cursor = None
            for p in (data.get("pagination", {}).get("pages") or []):
                if p.get("label") == "next" and p.get("token"):
                    next_cursor = str(p["token"])
                    break
            if not next_cursor:
                break
            cursor = next_cursor

    def _parse_ad(self, ad: dict[str, Any], city: str) -> Optional[RawListing]:
        ad_id, url = str(ad.get("ad_id") or ""), str(ad.get("ad_link") or "")
        if not ad_id or not url:
            return None

        price_byn_raw, price_usd_raw = _to_float(ad.get("price_byn")), _to_float(ad.get("price_usd"))
        if price_byn_raw and price_byn_raw > 1000:
            price_orig, currency_orig = round(price_byn_raw / 100.0, 2), "BYN"
        elif price_usd_raw and price_usd_raw > 1000:
            price_orig, currency_orig = round(price_usd_raw / 100.0, 2), "USD"
        else:
            return None

        p_map: dict[str, Any] = {}
        p_vl: dict[str, str] = {}
        for p in (ad.get("ad_parameters") or []):
            key = str(p.get("p") or "")
            if key:
                p_map[key] = p.get("v")
                vl = p.get("vl")
                p_vl[key] = ", ".join(str(x) for x in vl) if isinstance(vl, list) else (str(vl) if vl is not None else "")

        lat, lon = None, None
        coords = p_map.get("coordinates")
        if isinstance(coords, list) and len(coords) == 2:
            c0, c1 = float(coords[0]), float(coords[1])
            if 50.0 <= c1 <= 57.0 and 22.0 <= c0 <= 34.0:
                lon, lat = c0, c1
            elif 50.0 <= c0 <= 57.0 and 22.0 <= c1 <= 34.0:
                lat, lon = c0, c1

        fl_val = p_map.get("floor")
        floor = _to_int(fl_val[0]) if isinstance(fl_val, list) and fl_val else _to_int(fl_val)
        address = next((str(ap["v"]) for ap in (ad.get("account_parameters") or []) if ap.get("p") == "address" and ap.get("v")), "")
        title = str(ad.get("subject") or f"{_to_int(p_map.get('rooms')) or ''}-комн. квартира")
        body = str(ad.get("body_short") or ad.get("body") or "")
        full_text = f"{title} {body}".lower()

        is_new = (
            str(p_map.get("new_building", "")).lower() in ("true", "1", "yes")
            or "новостройк" in p_vl.get("flat_building_type", "").lower()
            or "долевое строительство" in full_text
        )
        return RawListing(
            source=self.slug, external_id=ad_id, url=url, title=title[:140],
            price_orig=price_orig, currency_orig=currency_orig, city=city, country_code="BY",
            district=p_vl.get("area", "").replace(" район", "").strip(),
            address=address or title[:100], metro_name=p_vl.get("metro", ""),
            rooms=_to_int(p_map.get("rooms")), area_total=_to_float(p_map.get("size")),
            area_living=_to_float(p_map.get("size_living_space")), area_kitchen=_to_float(p_map.get("size_kitchen")),
            floor=floor, floors_total=_to_int(p_map.get("re_number_floors")),
            year_built=_to_int(p_map.get("year_built")), wall_type=p_vl.get("house_type", ""),
            repair_state=p_vl.get("flat_repair", ""), is_secondary=not is_new,
            is_auction=any(w in full_text for w in ("аукцион", "торги", "с торгов")),
            is_owner=not bool(ad.get("company_ad", False)), lat=lat, lon=lon,
            description=body[:400], auction_risks=detect_auction_risks(full_text),
        )

    async def check_alive(self, url: str, external_id: str) -> VerifyResult:
        try:
            status, text = await self.http.get(self.ITEM_URL.format(ad_id=external_id), use_tls=True, min_delay=1.5)
            if status in (404, 410):
                return VerifyResult("ARCHIVED", f"HTTP {status}")
            if status in (403, 429) or status >= 500:
                return VerifyResult("TRANSIENT_ERROR", f"HTTP {status}")
            low = text.lower()
            if '"deactivated"' in low or "объявление не найдено" in low:
                return VerifyResult("ARCHIVED", "deactivated")
            return VerifyResult("ACTIVE")
        except Exception as e:
            return VerifyResult("TRANSIENT_ERROR", str(e))


def create_provider(http, presets):
    return KufarProvider(http, presets)
