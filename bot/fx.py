from __future__ import annotations

import logging
import time
from typing import Optional

from bot.http_client import HttpClient

log = logging.getLogger(__name__)

FALLBACK_USD_RATES = {
    "USD": 1.0, "BYN": 3.0166, "EUR": 0.92, "PLN": 4.02, "RUB": 92.0,
    "GEL": 2.75, "KZT": 495.0, "RSD": 108.0, "AED": 3.6725, "TRY": 34.5, "UAH": 41.5,
}


class FXService:
    """Бесплатный каскад курсов без API-ключей: Frankfurter v2 + ExchangeRate-API + НБРБ."""

    def __init__(self, http: HttpClient, cache_ttl_hours: int = 12):
        self.http = http
        self.cache_ttl_sec = max(1, cache_ttl_hours) * 3600
        self._rates_per_usd: dict[str, float] = dict(FALLBACK_USD_RATES)
        self._updated_at: float = 0.0
        self._last_source: str = "fallback"

    @property
    def last_source(self) -> str:
        return self._last_source

    async def refresh(self, force: bool = False) -> dict[str, float]:
        if not force and (time.time() - self._updated_at) < self.cache_ttl_sec and self._updated_at > 0:
            return self._rates_per_usd

        loaded_global = False
        try:
            data = await self.http.get_json("https://api.frankfurter.dev/v2/rates?base=USD", use_tls=False)
            if isinstance(data, list):
                for item in data:
                    q, r = str(item.get("quote", "")).upper(), item.get("rate")
                    if q and r:
                        self._rates_per_usd[q] = float(r)
                loaded_global = True
                self._last_source = "Frankfurter v2"
            elif isinstance(data, dict) and isinstance(data.get("rates"), dict):
                for q, r in data["rates"].items():
                    self._rates_per_usd[str(q).upper()] = float(r)
                loaded_global = True
                self._last_source = "Frankfurter v2"
        except Exception as e:
            log.warning("Frankfurter v2 недоступен: %s", e)

        if not loaded_global or "BYN" not in self._rates_per_usd:
            try:
                data = await self.http.get_json("https://open.er-api.com/v6/latest/USD", use_tls=False)
                if isinstance(data, dict) and isinstance(data.get("rates"), dict):
                    for q, r in data["rates"].items():
                        self._rates_per_usd[str(q).upper()] = float(r)
                    loaded_global = True
                    self._last_source = "ExchangeRate-API"
            except Exception as e:
                log.warning("ExchangeRate-API недоступен: %s", e)

        try:
            nbrb = await self.http.get_json("https://api.nbrb.by/exrates/rates?periodicity=0", use_tls=False)
            if isinstance(nbrb, list):
                byn_per_unit: dict[str, float] = {}
                for row in nbrb:
                    code = str(row.get("Cur_Abbreviation", "")).upper()
                    scale = float(row.get("Cur_Scale", 1) or 1)
                    rate = float(row.get("Cur_OfficialRate", 0) or 0)
                    if code and rate > 0:
                        byn_per_unit[code] = rate / scale
                if "USD" in byn_per_unit and byn_per_unit["USD"] > 0:
                    usd_byn = byn_per_unit["USD"]
                    self._rates_per_usd["BYN"] = usd_byn
                    for code, byn_val in byn_per_unit.items():
                        if code != "USD" and byn_val > 0:
                            self._rates_per_usd[code] = usd_byn / byn_val
                    self._last_source = "НБРБ + Global" if loaded_global else "НБРБ"
        except Exception as e:
            log.warning("API НБРБ недоступен: %s", e)

        self._rates_per_usd["USD"] = 1.0
        self._updated_at = time.time()
        return self._rates_per_usd

    def convert(self, amount: float, src: str, dst: str) -> float:
        s, d = src.upper().strip(), dst.upper().strip()
        if s == d:
            return round(amount, 2)
        rs, rd = self._rates_per_usd.get(s), self._rates_per_usd.get(d)
        if not rs or not rd:
            return round(amount, 2)
        return round((amount / rs) * rd, 2)

    def get_rate(self, base: str, quote: str) -> Optional[float]:
        rb, rq = self._rates_per_usd.get(base.upper()), self._rates_per_usd.get(quote.upper())
        if not rb or not rq:
            return None
        return round(rq / rb, 4)
