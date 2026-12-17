"""Layer 2: Multi-Level Smart Fetcher Engine integrated with Layer 9 ProxyPool."""

from __future__ import annotations

from typing import Protocol
from urllib.parse import urlparse

from proxy_manager import (
    BrowserProxyAdapter,
    FailureCategory,
    GLOBAL_PROXY_POOL,
    HttpProxyClientAdapter,
    ProxyPool,
)
from uhs.config import AppConfig


class PaidProviderAdapter(Protocol):
    """Pluggable interface for optional paid scraping providers (disabled by default)."""

    name: str

    async def fetch(self, url: str) -> dict: ...


class SmartFetcher:
    """
    Three-level fetcher decoupled from HTTP libraries and wired to Layer 9 ProxyPool:
      Level 1: Free HTTP (httpx / aiohttp / curl_cffi via HttpProxyClientAdapter)
      Level 2: Free Browser (Playwright / Camoufox via BrowserProxyAdapter)
      Level 3: Optional Paid Providers (strictly disabled by default)
    """

    def __init__(self, config: AppConfig | None = None, proxy_pool: ProxyPool | None = None):
        self.config = config or AppConfig()
        self.proxy_pool = proxy_pool or GLOBAL_PROXY_POOL
        self.http_adapter = HttpProxyClientAdapter(self.proxy_pool)
        self.browser_adapter = BrowserProxyAdapter(self.proxy_pool)
        self.paid_providers: dict[str, PaidProviderAdapter] = {}

    def register_paid_provider(self, name: str, provider: PaidProviderAdapter) -> None:
        self.paid_providers[name.lower()] = provider

    async def fetch(
        self,
        url: str,
        headers: dict | None = None,
        region: str | None = None,
        session_id: str | None = None,
        require_browser: bool = False,
    ) -> dict:
        self.proxy_pool.policy_guard.validate_target_url(url)

        if require_browser and self.config.use_browser:
            return await self._fetch_browser(url, region=region, session_id=session_id)

        res = await self.http_adapter.fetch_with_failover(
            url, headers=headers, region=region, session_id=session_id
        )
        # Never escalate to paid APIs or rotate IPs on 403/429/CAPTCHA access restrictions
        if res.get("category") in (
            FailureCategory.TARGET_RATE_LIMIT.value,
            FailureCategory.TARGET_FORBIDDEN.value,
            FailureCategory.TARGET_CHALLENGE.value,
        ):
            return res

        # Optional Level 3 Paid Provider fallback ONLY when explicitly enabled by user
        if (
            res.get("status", 0) == 0
            and self.config.use_paid_api
            and self.config.paid_provider in self.paid_providers
        ):
            prov = self.paid_providers[self.config.paid_provider]
            return await prov.fetch(url)
        return res

    async def _fetch_browser(self, url: str, region: str | None = None,
                             session_id: str | None = None) -> dict:
        ctx, rec, cleanup = await self.browser_adapter.launch_with_proxy(
            engine="playwright", target_url=url, session_id=session_id, headless=True
        )
        domain = urlparse(url).netloc.lower()
        try:
            page = await ctx.new_page()
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            html = await page.content()
            st = resp.status if resp else 200
            if rec is not None and st < 400:
                self.proxy_pool.record_success(rec.proxy_id, domain=domain)
            return {
                "status": st,
                "body": html.encode("utf-8"),
                "headers": {},
                "proxy_id": rec.proxy_id if rec else None,
                "category": FailureCategory.NONE.value,
                "error": "",
            }
        except Exception as exc:
            cat = self.browser_adapter.detect_browser_proxy_error(exc, rec, domain=domain)
            return {
                "status": 0, "body": b"", "headers": {},
                "proxy_id": rec.proxy_id if rec else None,
                "category": cat.value, "error": str(exc)[:150],
            }
        finally:
            await cleanup()

    async def aclose(self) -> None:
        await self.http_adapter.aclose()
