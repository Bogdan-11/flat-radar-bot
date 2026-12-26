from __future__ import annotations

import asyncio
import inspect
import json
import logging
import random
import time
from typing import Any, Optional
from urllib.parse import urlparse

try:
    import aiohttp
except ImportError:
    aiohttp = None  # type: ignore

log = logging.getLogger(__name__)

try:
    import primp  # type: ignore
except ImportError:
    primp = None

try:
    from curl_cffi.requests import AsyncSession as CurlAsyncSession  # type: ignore
except ImportError:
    CurlAsyncSession = None

AIOHTTP_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
    ),
}

PRIMP_BASE_HEADERS = {
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
}

PRIMP_PROFILES = ("chrome", "chrome_146", "chrome_145", "chrome_144", "chrome_131", None)


class HttpClient:
    """
    Асинхронный HTTP-клиент с корректной поддержкой Rust/PyO3 primp 2.x:
      1) primp.AsyncClient (прямой await в event loop — без asyncio.iscoroutinefunction,
         т.к. для PyO3 Rust-методов он возвращает False!)
      2) primp.Client (синхронный Rust-клиент через asyncio.to_thread — освобождает GIL,
         сохраняет Chrome TLS и не требует event loop)
      3) curl_cffi -> aiohttp (аварийный fallback)
    """

    def __init__(self, mode: str = "auto", proxy_url: str = "", max_concurrency: int = 2):
        self.mode = mode
        self.proxy_url = proxy_url or None
        self._sem = asyncio.Semaphore(max_concurrency)
        self._domain_last_ts: dict[str, float] = {}
        self._aiohttp_session: Optional[aiohttp.ClientSession] = None
        self._primp_async: Any = None
        self._primp_sync: Any = None
        self._primp_async_broken: bool = False
        self._primp_sync_broken: bool = False
        self._primp_profile: str = ""
        self._curl_session: Any = None

    @property
    def active_tls_engine(self) -> str:
        if self.mode == "aiohttp":
            return "aiohttp"
        if self.mode in ("auto", "primp") and primp is not None:
            if not self._primp_async_broken and getattr(primp, "AsyncClient", None) is not None:
                prof = f":{self._primp_profile}" if self._primp_profile else ""
                return f"primp-async{prof}"
            if not self._primp_sync_broken and getattr(primp, "Client", None) is not None:
                prof = f":{self._primp_profile}" if self._primp_profile else ""
                return f"primp-sync{prof}"
        if self.mode in ("auto", "curl_cffi") and CurlAsyncSession is not None:
            return "curl_cffi"
        return "aiohttp"

    async def _ensure_aiohttp(self) -> Any:
        if aiohttp is None:
            raise RuntimeError('aiohttp не установлен')
        if self._aiohttp_session is None or self._aiohttp_session.closed:
            timeout = aiohttp.ClientTimeout(total=25)
            self._aiohttp_session = aiohttp.ClientSession(timeout=timeout, headers=AIOHTTP_HEADERS)
        return self._aiohttp_session

    def _build_primp_instance(self, cls_name: str) -> Any:
        if primp is None:
            return None
        cls = getattr(primp, cls_name, None)
        if cls is None:
            return None
        for prof in PRIMP_PROFILES:
            kwargs: dict[str, Any] = {"timeout": 25}
            if prof is not None:
                kwargs["impersonate"] = prof
            if self.proxy_url:
                kwargs["proxy"] = self.proxy_url
            try:
                inst = cls(**kwargs)
                self._primp_profile = prof or "default"
                log.info("Инициализирован primp.%s (impersonate=%s)", cls_name, self._primp_profile)
                return inst
            except Exception:
                continue
        return None

    async def _get_via_primp_async(
        self, url: str, params: Optional[dict[str, Any]], p_headers: dict[str, str]
    ) -> tuple[int, str]:
        if self._primp_async is None:
            self._primp_async = self._build_primp_instance("AsyncClient")
            if self._primp_async is None:
                self._primp_async_broken = True
                raise RuntimeError("primp.AsyncClient недоступен")
            if hasattr(self._primp_async, "__aenter__"):
                try:
                    await self._primp_async.__aenter__()
                except Exception:
                    pass
        # КРИТИЧНО: вызываем напрямую в event loop и проверяем inspect.isawaitable()
        res = self._primp_async.get(url, params=params, headers=p_headers)
        resp = await res if inspect.isawaitable(res) else res
        return int(resp.status_code), str(resp.text)

    async def _get_via_primp_sync(
        self, url: str, params: Optional[dict[str, Any]], p_headers: dict[str, str]
    ) -> tuple[int, str]:
        if self._primp_sync is None:
            self._primp_sync = self._build_primp_instance("Client")
            if self._primp_sync is None:
                self._primp_sync_broken = True
                raise RuntimeError("primp.Client недоступен")
        resp = await asyncio.to_thread(self._primp_sync.get, url, params=params, headers=p_headers)
        return int(resp.status_code), str(resp.text)

    async def _rate_limit(self, url: str, min_delay: float) -> None:
        if min_delay <= 0:
            return
        host = urlparse(url).netloc.lower()
        now = time.monotonic()
        last = self._domain_last_ts.get(host, 0.0)
        wait = (last + min_delay * random.uniform(0.85, 1.25)) - now
        if wait > 0:
            await asyncio.sleep(wait)
        self._domain_last_ts[host] = time.monotonic()

    async def _get_via_aiohttp(
        self, url: str, params: Optional[dict[str, Any]], headers: Optional[dict[str, str]]
    ) -> tuple[int, str]:
        merged = dict(AIOHTTP_HEADERS)
        if headers:
            merged.update(headers)
        sess = await self._ensure_aiohttp()
        async with sess.get(url, params=params, headers=merged, proxy=self.proxy_url) as resp:
            return int(resp.status), await resp.text(errors="replace")

    async def get(
        self,
        url: str,
        params: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        use_tls: bool = True,
        min_delay: float = 1.8,
    ) -> tuple[int, str]:
        await self._rate_limit(url, min_delay)

        async with self._sem:
            if use_tls and self.mode in ("auto", "primp") and primp is not None:
                p_headers = dict(PRIMP_BASE_HEADERS)
                if headers:
                    for k, v in headers.items():
                        if k.lower() != "user-agent":
                            p_headers[k] = v

                # Попытка 1: primp.AsyncClient (прямой await)
                if not self._primp_async_broken and getattr(primp, "AsyncClient", None) is not None:
                    try:
                        return await self._get_via_primp_async(url, params, p_headers)
                    except Exception as e:
                        log.warning("primp.AsyncClient ошибка на %s (%s) — переключаюсь на primp.Client", url, e)
                        if "event loop" in str(e).lower():
                            self._primp_async_broken = True

                # Попытка 2: primp.Client (синхронный Rust в потоке — сохраняет Chrome TLS!)
                if not self._primp_sync_broken and getattr(primp, "Client", None) is not None:
                    try:
                        return await self._get_via_primp_sync(url, params, p_headers)
                    except Exception as e:
                        log.warning("primp.Client ошибка на %s (%s) — пробую fallback через aiohttp", url, e)

            if use_tls and self.mode in ("auto", "curl_cffi") and CurlAsyncSession is not None:
                try:
                    if self._curl_session is None:
                        self._curl_session = CurlAsyncSession(impersonate="chrome", timeout=25)
                    resp = await self._curl_session.get(url, params=params, headers=headers, proxy=self.proxy_url)
                    return int(resp.status_code), str(resp.text)
                except Exception as e:
                    log.warning("curl_cffi ошибка на %s (%s) — пробую fallback через aiohttp", url, e)

            return await self._get_via_aiohttp(url, params, headers)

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
        if self._primp_async is not None:
            try:
                if hasattr(self._primp_async, "__aexit__"):
                    await self._primp_async.__aexit__(None, None, None)
                elif hasattr(self._primp_async, "aclose"):
                    await self._primp_async.aclose()
            except Exception:
                pass
