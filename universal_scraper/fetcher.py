"""
3-Layer Anti-Bot & Smart Fallback Fetcher:
  Level 1: Free Fast HTTP (curl_cffi TLS impersonation / httpx HTTP2 / aiohttp)
  Level 2: Free Stealth Headless Browser (Camoufox / Playwright)
  Level 3: Optional Paid API Fallback (ZenRows / ScrapingBee / Firecrawl — OFF by default)

Built-in Rate-Limit Shield:
  - Per-domain asyncio.Semaphore concurrency limits
  - Adaptive jittered human-like delays
  - Exponential backoff with Retry-After respect
  - Session cookie persistence across pagination
  - Layer 9 ProxyManager integration (transport failover only; never bypasses CAPTCHAs)
"""
from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

import proxy_manager as pm
from universal_scraper.config import ScraperConfig, get_config

try:
    from curl_cffi.requests import AsyncSession as CurlAsyncSession
    CURL_CFFI_OK = True
except ImportError:
    CurlAsyncSession = None
    CURL_CFFI_OK = False

try:
    from tenacity import retry, stop_after_attempt, wait_exponential
    TENACITY_OK = True
except ImportError:
    TENACITY_OK = False

try:
    from playwright.async_api import async_playwright
    PLAYWRIGHT_OK = True
except ImportError:
    async_playwright = None
    PLAYWRIGHT_OK = False

try:
    from camoufox.async_api import AsyncCamoufox
    CAMOUFOX_OK = True
except ImportError:
    AsyncCamoufox = None
    CAMOUFOX_OK = False


_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:135.0) Gecko/20100101 Firefox/135.0",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
]

_CHALLENGE_HINTS = (
    "cf-turnstile",
    "cf-browser-verification",
    "verify you are human",
    "checking your browser before accessing",
    "just a moment...",
    "pardon our interruption",
    "splashui/challenge",
    "g-recaptcha",
    "hcaptcha-box",
    "captcha-delivery",
)


@dataclass
class FetchResponse:
    url: str
    status: int
    html: str
    layer: str
    blocked: bool = False
    error: str = ""


class SmartFetcher:
    """Reusable session-aware 3-layer async fetcher with per-domain rate shielding."""

    def __init__(self, cfg: ScraperConfig | None = None):
        self.cfg = cfg or get_config()
        self._semaphores: dict[str, asyncio.Semaphore] = {}
        self._cookies: dict[str, dict[str, str]] = {}
        self._warmed_domains: set[str] = set()
        self._httpx_clients: dict[str, httpx.AsyncClient] = {}
        self._browser = None
        self._playwright = None

    def _domain_sem(self, domain: str) -> asyncio.Semaphore:
        if domain not in self._semaphores:
            lim = max(1, int(self.cfg.per_domain_concurrency))
            self._semaphores[domain] = asyncio.Semaphore(lim)
        return self._semaphores[domain]

    def _headers(self, worker_id: int = 0, referer: str | None = None) -> dict[str, str]:
        ua = _USER_AGENTS[worker_id % len(_USER_AGENTS)]
        hdrs = {
            "User-Agent": ua,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate, br",
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "same-origin" if referer else "none",
            "Sec-Fetch-User": "?1",
        }
        if referer:
            hdrs["Referer"] = referer
        return hdrs

    def _is_challenge(self, status: int, text: str) -> bool:
        low = (text or "")[:12000].lower()
        if any(h in low for h in _CHALLENGE_HINTS):
            return True
        return status == 403 and ("cloudflare" in low or "attention required" in low)

    async def _human_pause(self) -> None:
        if self.cfg.max_delay > 0:
            lo = max(0.0, self.cfg.min_delay)
            hi = max(lo, self.cfg.max_delay)
            await asyncio.sleep(random.uniform(lo, hi))

    async def _level1_http(self, url: str, worker_id: int, referer: str | None) -> FetchResponse:
        pm.GLOBAL_PROXY_POOL.policy_guard.validate_target_url(url)
        pu = urlparse(url)
        domain = pu.netloc.lower()
        base_root = f"{pu.scheme}://{pu.netloc}/"
        proxy_rec = None
        proxy_url = None
        if pm.GLOBAL_PROXY_POOL.config.enable_proxy and pm.GLOBAL_PROXY_POOL.count() > 0:
            proxy_rec = pm.GLOBAL_PROXY_POOL.select_proxy(target_url=url, session_id=f"w{worker_id}")
            if proxy_rec:
                proxy_url = proxy_rec.authenticated_url(pm.GLOBAL_PROXY_POOL.vault)

        hdrs = self._headers(worker_id, referer or (base_root if pu.path not in ("", "/") else None))
        cookies = self._cookies.get(domain, {})

        for attempt in range(1, max(1, self.cfg.max_retries) + 1):
            try:
                if CURL_CFFI_OK:
                    async with CurlAsyncSession(impersonate="chrome124", timeout=self.cfg.request_timeout) as cs:
                        if pu.path not in ("", "/") and domain not in self._warmed_domains and "127.0.0.1" not in domain:
                            try:
                                await cs.get(base_root, headers=self._headers(worker_id), timeout=15)
                                self._warmed_domains.add(domain)
                                if cs.cookies:
                                    self._cookies.setdefault(domain, {}).update(dict(cs.cookies))
                                await asyncio.sleep(random.uniform(0.5, 1.5))
                            except Exception:
                                pass
                        resp = await cs.get(url, headers=hdrs, cookies=self._cookies.get(domain, cookies), proxy=proxy_url)
                        status = resp.status_code
                        text = resp.text or ""
                        resp_hdrs = dict(resp.headers)
                        if resp.cookies:
                            self._cookies.setdefault(domain, {}).update(dict(resp.cookies))
                        layer = "http_curl_cffi"
                else:
                    client_key = f"{domain}|{proxy_rec.proxy_id if proxy_rec else 'direct'}"
                    client = self._httpx_clients.get(client_key)
                    if client is None:
                        client = httpx.AsyncClient(
                            http2=True,
                            follow_redirects=True,
                            timeout=self.cfg.request_timeout,
                            proxy=proxy_url,
                        )
                        self._httpx_clients[client_key] = client
                    if pu.path not in ("", "/") and domain not in self._warmed_domains and "127.0.0.1" not in domain:
                        try:
                            warm_r = await client.get(base_root, headers=self._headers(worker_id))
                            self._warmed_domains.add(domain)
                            if warm_r.cookies:
                                self._cookies.setdefault(domain, {}).update(dict(warm_r.cookies))
                        except Exception:
                            pass
                    resp = await client.get(url, headers=hdrs, cookies=self._cookies.get(domain, cookies))
                    status = resp.status_code
                    text = resp.text or ""
                    resp_hdrs = dict(resp.headers)
                    if resp.cookies:
                        self._cookies.setdefault(domain, {}).update(dict(resp.cookies))
                    layer = "http_httpx"

                if self._is_challenge(status, text):
                    return FetchResponse(url=url, status=status, html=text, layer=layer, blocked=True)

                if status in (429, 503):
                    ra = resp_hdrs.get("retry-after") or resp_hdrs.get("Retry-After")
                    wait_s = min(30.0, float(ra)) if (ra and str(ra).replace(".", "").isdigit()) else (2.0 ** attempt + random.uniform(0.2, 0.8))
                    if attempt < self.cfg.max_retries:
                        await asyncio.sleep(wait_s)
                        continue
                    return FetchResponse(url=url, status=status, html=text, layer=layer, blocked=(status == 429))

                if proxy_rec and status < 400:
                    pm.GLOBAL_PROXY_POOL.record_success(proxy_rec.proxy_id, latency_ms=10.0, domain=domain)
                # Non-challenge 403 allows optional Level 2 browser rendering fallback without flagging CAPTCHA block
                return FetchResponse(url=url, status=status, html=text, layer=layer, blocked=False)
            except Exception as exc:
                if proxy_rec:
                    cat = pm.classify_failure(exc=exc)
                    pm.GLOBAL_PROXY_POOL.record_failure(proxy_rec.proxy_id, cat, str(exc)[:80], domain=domain)
                    proxy_rec = None
                    proxy_url = None  # direct fallback on transport failure
                if attempt < self.cfg.max_retries:
                    await asyncio.sleep(0.6 * (2 ** (attempt - 1)) + random.uniform(0.1, 0.4))
                    continue
                return FetchResponse(url=url, status=0, html="", layer="http_error", error=str(exc))

        return FetchResponse(url=url, status=0, html="", layer="http_error")

    def _level2_browser_sync(self, url: str, proxy_cfg: dict | None) -> FetchResponse:
        """Thread-safe sync Camoufox / Playwright runner (works on Windows SelectorEventLoop)."""
        import time as _time
        cam_err = None
        cam_ok = False
        try:
            import camoufox.pkgman as _pk
            if hasattr(_pk, "camoufox_path"):
                _pk.camoufox_path(download_if_missing=False)
            cam_ok = True
        except Exception:
            cam_ok = False
        if cam_ok:
            try:
                from camoufox.sync_api import Camoufox
                with Camoufox(headless=True, proxy=proxy_cfg) as browser:
                    page = browser.new_page()
                    nav = page.goto(url, wait_until="domcontentloaded", timeout=int(self.cfg.request_timeout * 1000))
                    st_nav = nav.status if nav else 200
                    _time.sleep(1.2)
                    html = page.content()
                    blk = self._is_challenge(st_nav, html)
                    return FetchResponse(url=url, status=st_nav, html=html, layer="browser_camoufox", blocked=blk)
            except Exception as exc_cam:
                cam_err = exc_cam

        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled"])
                try:
                    ctx = browser.new_context(proxy=proxy_cfg) if proxy_cfg else browser.new_context()
                    page = ctx.new_page()
                    nav = page.goto(url, wait_until="domcontentloaded", timeout=int(self.cfg.request_timeout * 1000))
                    st_nav = nav.status if nav else 200
                    _time.sleep(1.2)
                    html = page.content()
                    blk = self._is_challenge(st_nav, html)
                    return FetchResponse(url=url, status=st_nav, html=html, layer="browser_playwright", blocked=blk)
                finally:
                    browser.close()
        except Exception as exc:
            err_src = exc if (str(exc) or not cam_err) else cam_err
            return FetchResponse(url=url, status=0, html="", layer="browser_error", error=str(err_src) or repr(err_src))

    async def _level2_browser(self, url: str) -> FetchResponse:
        if not self.cfg.use_browser or (not CAMOUFOX_OK and not PLAYWRIGHT_OK):
            return FetchResponse(url=url, status=0, html="", layer="browser_unavailable")
        proxy_cfg = None
        if pm.GLOBAL_PROXY_POOL.config.enable_proxy and pm.GLOBAL_PROXY_POOL.count() > 0:
            proxy_cfg, _ = pm.BrowserProxyAdapter(pm.GLOBAL_PROXY_POOL).build_browser_proxy_config(target_url=url)
        return await asyncio.to_thread(self._level2_browser_sync, url, proxy_cfg)

    async def _level3_paid_api(self, url: str) -> FetchResponse:
        if not self.cfg.use_paid_api:
            return FetchResponse(url=url, status=0, html="", layer="paid_disabled")
        prov = self.cfg.paid_api_provider.lower()
        async with httpx.AsyncClient(timeout=45.0) as client:
            try:
                if prov == "zenrows" and self.cfg.zenrows_api_key:
                    r = await client.get(
                        "https://api.zenrows.com/v1/",
                        params={"apikey": self.cfg.zenrows_api_key, "url": url, "js_render": "true"},
                    )
                    return FetchResponse(url=url, status=r.status_code, html=r.text, layer="paid_zenrows")
                if prov == "scrapingbee" and self.cfg.scrapingbee_api_key:
                    r = await client.get(
                        "https://app.scrapingbee.com/api/v1/",
                        params={"api_key": self.cfg.scrapingbee_api_key, "url": url, "render_js": "true"},
                    )
                    return FetchResponse(url=url, status=r.status_code, html=r.text, layer="paid_scrapingbee")
                if prov == "firecrawl" and self.cfg.firecrawl_api_key:
                    r = await client.post(
                        "https://api.firecrawl.dev/v1/scrape",
                        headers={"Authorization": f"Bearer {self.cfg.firecrawl_api_key}"},
                        json={"url": url, "formats": ["rawHtml"]},
                    )
                    html = ((r.json().get("data") or {}).get("rawHtml") or "") if r.status_code == 200 else ""
                    return FetchResponse(url=url, status=r.status_code, html=html, layer="paid_firecrawl")
            except Exception as exc:
                return FetchResponse(url=url, status=0, html="", layer="paid_error", error=str(exc))
        return FetchResponse(url=url, status=0, html="", layer="paid_unconfigured")

    async def fetch(self, url: str, worker_id: int = 0, referer: str | None = None) -> FetchResponse:
        """Fetch URL using 3-layer fallback under domain rate-limit guard."""
        domain = urlparse(url).netloc.lower() or "default"
        async with self._domain_sem(domain):
            await self._human_pause()
            res = await self._level1_http(url, worker_id=worker_id, referer=referer)
            # Only fallback to Level 2 if enabled AND HTTP failed or returned empty JS shell
            needs_browser = (
                res.status in (0, 403, 418)
                or (res.status == 200 and len(res.html) < 800 and "<div" in res.html.lower())
            )
            if needs_browser and not res.blocked and self.cfg.use_browser:
                res2 = await self._level2_browser(url)
                if res2.status == 200 and res2.html and not res2.blocked:
                    return res2
            # Optional Level 3 Paid API only if explicitly enabled & previous layers failed
            if self.cfg.use_paid_api and (res.status != 200 or res.blocked):
                res3 = await self._level3_paid_api(url)
                if res3.status == 200 and res3.html:
                    return res3
            return res

    async def fetch_level1_curl(self, url: str) -> str | None:
        r = await self._level1_http(url, worker_id=0, referer=None)
        return r.html if (r.status == 200 and not r.blocked and r.html) else None

    async def fetch_level2_browser(self, url: str) -> str | None:
        r = await self._level2_browser(url)
        return r.html if (r.status == 200 and not r.blocked and r.html) else None

    async def fetch_level3_paid_api(self, url: str) -> str | None:
        r = await self._level3_paid_api(url)
        return r.html if (r.status == 200 and r.html) else None

    async def get_html(self, url: str) -> str | None:
        res = await self.fetch(url)
        return res.html if (res.status == 200 and not res.blocked and res.html) else None

    async def close(self) -> None:
        for cl in list(self._httpx_clients.values()):
            try:
                await cl.aclose()
            except Exception:
                pass
        self._httpx_clients.clear()
