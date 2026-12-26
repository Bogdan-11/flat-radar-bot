from __future__ import annotations

import importlib
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, AsyncIterator

from bot.http_client import HttpClient
from bot.models import RawListing, VerifyResult

log = logging.getLogger(__name__)


@dataclass(slots=True)
class ProviderCapabilities:
    supports_bbox: bool = False
    supports_auctions: bool = False
    needs_tls_impersonation: bool = True
    currency_native: str = "BYN"
    min_delay_sec: float = 2.0


class BaseProvider(ABC):
    slug: str = "base"
    display_name: str = "Base"
    country_code: str = "BY"
    capabilities: ProviderCapabilities = ProviderCapabilities()

    def __init__(self, http: HttpClient, presets: dict[str, Any]):
        self.http = http
        self.presets = presets

    @abstractmethod
    async def search(self, query: dict[str, Any]) -> AsyncIterator[RawListing]:
        if False:
            yield  # pragma: no cover

    async def enrich_details(self, item: RawListing) -> RawListing:
        return item

    @abstractmethod
    async def check_alive(self, url: str, external_id: str) -> VerifyResult:
        raise NotImplementedError


def load_providers(enabled_specs: list[str], http: HttpClient, presets: dict[str, Any]) -> dict[str, BaseProvider]:
    loaded: dict[str, BaseProvider] = {}
    for spec in enabled_specs:
        try:
            mod_part, variant = spec.split(":", 1) if ":" in spec else (spec, None)
            mod = importlib.import_module(f"providers.{mod_part}")
            factory = getattr(mod, "create_provider")
            prov = factory(http, presets, variant) if variant else factory(http, presets)
            loaded[prov.slug] = prov
        except Exception as e:
            log.error("Не удалось загрузить провайдер %s: %s", spec, e)
    return loaded
