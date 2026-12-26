"""
Шаблон подключения ЛЮБОЙ страны и площадки (Польша, Грузия, Сербия, Испания, Казахстан и др.).
1. Скопируйте файл в providers/<код_страны>/<имя_сайта>.py (например, providers/pl/otodom.py).
2. Реализуйте search() и check_alive().
3. Добавьте "<код_страны>.<имя_сайта>" в config.yaml -> providers.enabled.
4. Проверьте: python -m bot.test_provider <код_страны>.<имя_сайта>
"""
from __future__ import annotations

from typing import Any, AsyncIterator

from bot.models import RawListing, VerifyResult
from providers.base import BaseProvider, ProviderCapabilities


class ExampleCountryProvider(BaseProvider):
    slug = "example_site"
    display_name = "Example Portal"
    country_code = "PL"
    capabilities = ProviderCapabilities(True, False, True, "PLN", 2.5)

    async def search(self, query: dict[str, Any]) -> AsyncIterator[RawListing]:
        if False:
            yield  # pragma: no cover

    async def check_alive(self, url: str, external_id: str) -> VerifyResult:
        status, _ = await self.http.get(url, use_tls=True, min_delay=2.0)
        if status in (404, 410):
            return VerifyResult("ARCHIVED", f"HTTP {status}")
        if status in (403, 429) or status >= 500:
            return VerifyResult("TRANSIENT_ERROR", f"HTTP {status}")
        return VerifyResult("ACTIVE")


def create_provider(http, presets):
    return ExampleCountryProvider(http, presets)
