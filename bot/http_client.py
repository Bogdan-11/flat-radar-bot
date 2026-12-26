from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from typing import Any, Optional
from urllib.parse import urlparse

import aiohttp

log = logging.getLogger(__name__)

try:
    import primp  # type: ignore
except ImportError:
    primp = None

try:
    from curl_cffi.requests import AsyncSession as CurlAsyncSession  # type: ignore
except ImportError:
    CurlAsyncSession = None

DEFAULT_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
}


class HttpClient:
    """Асинхронный HTTP-клиент: primp -> curl_cffi -> aiohttp + per-domain rate-limit."""

    def __init__(self, mode: str = "auto", proxy_url: str = "", max_concurrency: int = 2):
        self.mode = mode
        self.proxy_url = proxy_url or None
        self._sem = asyncio.Semaphore(max_concurrency)
        self._domain_last_ts: dict[str, float] = {}
        self._aiohttp_session: Optional[aiohttp.ClientSession] = None
        self._primp_client: Any = None
        self._curl_session: Any = None

    @property
    def active_tls_engine(self) -> str:
        if self.mode == "aiohttp":
            return "aiohttp"
        if self.mode in ("auto", "primp") and primp is not None:
            return "primp"
        if self.mode in ("auto", "curl_cffi") and CurlAsyncSession is not None:
            return "curl_cffi"
        return "aiohttp"

    async def _ensure_aiohttp(self) -> aiohttp.ClientSession:
        if self._aiohttp_session is None or self._aiohttp_session.closed:
            timeout = aiohttp.ClientTimeout(total=25)
            self._aiohttp_session = aiohttp.ClientSession(timeout=timeout, headers=DEFAULT_HEADERS)
        return self._aiohttp_session

    def _ensure_primp(self) -> Any:
        if self._primp_client is None and primp is not None:
            kwargs: dict[str, Any] = {"impersonate": "chrome_131", "timeout": 25}
            if self.proxy_url:
                kwargs["proxy"] = self.proxy_url
            try:
                self._primp_client = primp.AsyncClient(**kwargs)
            except Exception:
                self._primp_client = primp.Client(impersonate="chrome_131", timeout=25)
        return self._primp_client

    async def _rate_limit(self, url: str, min_delay: float) -> None:
        if min_delay <= 0:
            return
        host = urlparse(url).netloc.lower()
        now = time.monotonic()
        last = self._domain_last_ts.get(host, 0.0)
        wait = (last + min_delay * random.uniform(0.85, 1.30)) - now
        if wait > 0:
            await asyncio.sleep(wait)
        self._domain_last_ts[host] = time.monotonic()

    async def get(
        self,
        url: str,
        params: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        use_tls: bool = True,
        min_delay: float = 1.8,
    ) -> tuple[int, str]:
        await self._rate_limit(url, min_delay)
        merged_headers = dict(DEFAULT_HEADERS)
        if headers:
            merged_headers.update(headers)

        async with self._sem:
            engine = self.active_tls_engine if use_tls else "aiohttp"
            if engine == "primp" and primp is not None:
                client = self._ensure_primp()
                if asyncio.iscoroutinefunction(getattr(client, "get", None)):
                    resp = await client.get(url, params=params, headers=merged_headers)
                else:
                    resp = await asyncio.to_thread(client.get, url, params=params, headers=merged_headers)
                return int(resp.status_code), str(resp.text)

            if engine == "curl_cffi" and CurlAsyncSession is not None:
                if self._curl_session is None:
                    self._curl_session = CurlAsyncSession(impersonate="chrome", timeout=25)
                resp = await self._curl_session.get(url, params=params, headers=merged_headers, proxy=self.proxy_url)
                return int(resp.status_code), str(resp.text)

            sess = await self._ensure_aiohttp()
            async with sess.get(url, params=params, headers=merged_headers, proxy=self.proxy_url) as resp:
                return int(resp.status), await resp.text(errors="replace")

    async def get_json(
        self,
        url: str,
        params: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        use_tls: bool = True,
        min_delay: float = 1.2,
    ) -> Any:
        status, text = await self.get(url, params=params, headers=headers, use_tls=use_tls, min_delay=min_delay)
        if status >= 400:
            raise RuntimeError(f"HTTP {status} при запросе {url}")
        return json.loads(text)

    async def close(self) -> None:
        if self._aiohttp_session and not self._aiohttp_session.closed:
            await self._aiohttp_session.close()
        if self._curl_session is not None:
            try:
                await self._curl_session.close()
            except Exception:
                pass
        if self._primp_client is not None and hasattr(self._primp_client, "aclose"):
            try:
                await self._primp_client.aclose()
            except Exception:
                pass
