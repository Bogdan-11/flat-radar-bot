from __future__ import annotations

import json
import logging
import re
from typing import Any, AsyncIterator, Optional

from bot.html_parser import extract_plain_text, parse_html
from bot.models import RawListing, VerifyResult
from bot.scorer import detect_auction_risks
from providers.base import BaseProvider, ProviderCapabilities

log = logging.getLogger(__name__)


def _is_cf_challenge(html_text: str) -> bool:
    head = html_text[:4000].lower()
    return "just a moment" in head or "cf-chl" in head or "challenge-platform" in head


class RealtProvider(BaseProvider):
    slug = "realt"
    display_name = "Realt.by"
    country_code = "BY"
    capabilities = ProviderCapabilities(False, True, True, "USD", 2.5)

    async def search(self, query: dict[str, Any]) -> AsyncIterator[RawListing]:
        city = str(query.get("city", "minsk")).lower()
        max_pages = min(5, max(3, int(query.get("max_pages", 4))))
        max_usd = int(float(query.get("max_price_usd") or 0) * 1.06)
        price_q = f"&priceTo={max_usd}" if max_usd > 5000 else ""

        base_urls = [(f"https://realt.by/sale/flats/?page={{page}}{price_q}", False)]
        if query.get("include_auctions", True):
            base_urls.append(("https://realt.by/auctions/prodazha-kvartir/?page={page}", True))

        first_page_ok = False
        last_err: Optional[str] = None

        for template, is_auc in base_urls:
            for page in range(1, (1 if is_auc else max_pages) + 1):
                url = template.format(page=page)
                status, html_text = await self.http.get(url, use_tls=True, min_delay=self.capabilities.min_delay_sec)
                if status != 200 or _is_cf_challenge(html_text):
                    last_err = f"HTTP {status} / антибот Cloudflare на {url}"
                    log.warning("Realt: %s", last_err)
                    break
                first_page_ok = True

                found_any = False
                m = re.search(r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>', html_text, re.S)
                if m:
                    try:
                        for obj in self._find_listings_in_json(json.loads(m.group(1))):
                            item = self._parse_next_obj(obj, city, is_auc)
                            if item:
                                found_any = True
                                yield item
                    except Exception as e:
                        log.debug("Realt __NEXT_DATA__ fallback: %s", e)

                if not found_any:
                    for item in self._parse_html_cards(html_text, city, is_auc):
                        found_any = True
                        yield item
                if not found_any:
                    break

        if not first_page_ok and last_err:
            raise RuntimeError(f"Realt.by недоступен: {last_err}")

    def _find_listings_in_json(self, obj: Any) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        if isinstance(obj, dict):
            if ("uuid" in obj or "code" in obj) and ("price" in obj or "priceRates" in obj) and ("address" in obj or "slug" in obj or "title" in obj):
                results.append(obj)
            else:
                for v in obj.values():
                    if isinstance(v, (dict, list)):
                        results.extend(self._find_listings_in_json(v))
        elif isinstance(obj, list):
            for el in obj:
                if isinstance(el, (dict, list)):
                    results.extend(self._find_listings_in_json(el))
        return results

    def _parse_next_obj(self, obj: dict[str, Any], city: str, force_auc: bool) -> Optional[RawListing]:
        code = str(obj.get("code") or obj.get("uuid") or "")
        if not code:
            return None
        rates = obj.get("priceRates") or {}
        if rates.get("933"):
            price_orig, currency_orig = float(rates["933"]), "BYN"
        elif rates.get("840"):
            price_orig, currency_orig = float(rates["840"]), "USD"
        elif obj.get("price"):
            price_orig, currency_orig = float(obj["price"]), "USD"
        else:
            return None

        slug = obj.get("slug") or f"object/{code}/"
        if str(slug).startswith("http"):
            url = str(slug)
        elif str(slug).startswith("/"):
            url = f"https://realt.by{slug}"
        else:
            url = f"https://realt.by/sale-flats/{str(slug).lstrip('/')}"

        loc = obj.get("location") or []
        lat = float(loc[1]) if isinstance(loc, list) and len(loc) == 2 else None
        lon = float(loc[0]) if isinstance(loc, list) and len(loc) == 2 else None
        if lat and lon and lat < lon:
            lat, lon = lon, lat

        title = str(obj.get("title") or obj.get("address") or f"Объект Realt #{code}")
        desc = str(obj.get("description") or "")
        full_text = f"{title} {desc}"
        return RawListing(
            source=self.slug, external_id=code, url=url, title=title[:140],
            price_orig=price_orig, currency_orig=currency_orig, city=city, country_code="BY",
            district=str(obj.get("townDistrictName") or "").replace(" район", "").strip(),
            address=str(obj.get("address") or ""), metro_name=str(obj.get("metroStationName") or ""),
            rooms=int(obj["rooms"]) if obj.get("rooms") else None,
            area_total=float(obj["areaTotal"]) if obj.get("areaTotal") else None,
            area_living=float(obj["areaLiving"]) if obj.get("areaLiving") else None,
            area_kitchen=float(obj["areaKitchen"]) if obj.get("areaKitchen") else None,
            floor=int(obj["storey"]) if obj.get("storey") else None,
            floors_total=int(obj["storeys"]) if obj.get("storeys") else None,
            year_built=int(obj["buildingYear"]) if obj.get("buildingYear") else None,
            wall_type=str(obj.get("houseType") or ""), repair_state=str(obj.get("repair") or ""),
            is_secondary=not bool(obj.get("isNewBuilding", False)),
            is_auction=force_auc or ("аукцион" in full_text.lower()),
            is_owner=not bool(obj.get("agencyName")), lat=lat, lon=lon,
            description=desc[:400], auction_risks=detect_auction_risks(full_text),
        )

    def _parse_html_cards(self, html_text: str, city: str, is_auc: bool) -> list[RawListing]:
        doc = parse_html(html_text)
        items: list[RawListing] = []
        seen: set[str] = set()
        links = doc.css('a[href*="/object/"]')
        for a in links:
            href = a.attr("href")
            if "/sale-flats/object/" not in href and "/sale/flats/object/" not in href:
                continue
            m = re.search(r"/object/(\d+)", href)
            if not m or m.group(1) in seen:
                continue
            oid = m.group(1)
            seen.add(oid)

            # Поднимаемся на 1–3 уровня вверх, чтобы захватить всю карточку (цену, площадь, адрес)
            txt = a.text()
            node = a
            for _ in range(3):
                if re.search(r"([\d\s\xa0]{4,})\s*(?:р\.|BYN|ƃ|\$|USD)", txt, re.I):
                    break
                p = node.parent()
                if p is None:
                    break
                node = p
                cand = node.text()
                if len(cand) > 1500:
                    break
                txt = cand

            pm_byn = re.search(r"([\d\s\xa0]{5,})\s*(?:р\.|BYN|ƃ)", txt, re.I)
            pm_usd = re.search(r"([\d\s\xa0]{4,})\s*(?:\$|USD)", txt, re.I)
            if pm_byn:
                price = float(re.sub(r"\s+", "", pm_byn.group(1)))
                cur = "BYN"
            elif pm_usd:
                price = float(re.sub(r"\s+", "", pm_usd.group(1)))
                cur = "USD"
            else:
                continue

            m_rm = re.search(r"(\d+)-?комн", txt, re.I)
            m_ar = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:/\s*(\d+(?:[.,]\d+)?))?\s*м", txt)
            m_fl = re.search(r"(\d+)\s*/\s*(\d+)\s*этаж", txt, re.I)
            m_mt = re.search(r"(?:м\.|метро)\s*([А-ЯЁа-яё\-\s]{3,25})", txt)
            full_url = href if href.startswith("http") else f"https://realt.by{href}"
            items.append(RawListing(
                source=self.slug, external_id=oid, url=full_url, title=txt[:130] or f"Квартира Realt #{oid}",
                price_orig=price, currency_orig=cur, city=city, country_code="BY",
                address=txt[:120], metro_name=m_mt.group(1).strip() if m_mt else "",
                rooms=int(m_rm.group(1)) if m_rm else None,
                area_total=float(m_ar.group(1).replace(",", ".")) if m_ar else None,
                area_living=float(m_ar.group(2).replace(",", ".")) if (m_ar and m_ar.group(2)) else None,
                floor=int(m_fl.group(1)) if m_fl else None,
                floors_total=int(m_fl.group(2)) if m_fl else None,
                is_secondary=("новостройк" not in txt.lower()),
                is_auction=is_auc or ("аукцион" in txt.lower()),
                description=txt[:350], auction_risks=detect_auction_risks(txt),
            ))
        return items

    async def check_alive(self, url: str, external_id: str) -> VerifyResult:
        try:
            status, text = await self.http.get(url, use_tls=True, min_delay=2.5)
            if status in (404, 410):
                return VerifyResult("ARCHIVED", f"HTTP {status}")
            if status in (403, 429) or status >= 500 or _is_cf_challenge(text):
                return VerifyResult("TRANSIENT_ERROR", f"HTTP {status}")
            low = extract_plain_text(text).lower()
            if "перемещено в архив" in low or "страница не найдена" in low or "объявление удалено" in low:
                return VerifyResult("ARCHIVED", "realt_archive_text")
            return VerifyResult("ACTIVE")
        except Exception as e:
            return VerifyResult("TRANSIENT_ERROR", str(e))


def create_provider(http, presets):
    return RealtProvider(http, presets)
