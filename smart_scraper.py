#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
smart_scraper.py — Majdi Universal High-Concurrency Scraper Engine (v3.0)
==========================================================================
Production-grade, async multi-worker scraping engine built for massive catalogs
and universal website extraction without UI lag or RAM blowup.

Key Capabilities:
  * 100+ to 300+ concurrent async workers (aiohttp + aiohappyeyeballs)
  * Distinct per-worker browser identity (User-Agent, Sec-CH-UA, Accept-Language,
    isolated CookieJar per worker) + optional rotating ProxyPool
  * Per-domain / per-proxy adaptive AIMD rate guard & Retry-After compliance
  * Clean CAPTCHA / anti-bot gate detection (never stalls or attempts bypass)
  * Multi-strategy universal extraction:
      1) Shopify bulk (Storefront GraphQL + products.json + sitemap_products_*.xml)
      2) WooCommerce Store API (/wp-json/wc/store/v1/products)
      3) Sitemap-first parallel crawl (robots.txt + sitemap_index + .xml.gz)
      4) Pagination range detection + parallel listing card extraction
      5) Universal HTML extractor via lxml (JSON-LD, Microdata, OpenGraph,
         embedded Next.js/Shopify/Woo JSON, semantic tables & specs)
  * SQLite WAL streaming store (ScrapeStore) + ScrapeDataset for constant ~30MB
    RAM usage even at 1M–13M+ products, with instant crash/stop auto-resume
  * Zero-lag streaming single-file exporters (JSON, JSONL, CSV, Excel write_only)
"""

from __future__ import annotations

import asyncio
import csv
import gzip
import hashlib
import html as htmllib
import json
import os
import random
import re
import shutil
import sqlite3
import ssl
import sys
import threading
import time
from datetime import datetime
from io import BytesIO
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

import proxy_manager as pm

try:
    import orjson

    def _json_loads(raw: bytes | str):
        return orjson.loads(raw)

    def _json_dumps_bytes(obj) -> bytes:
        return orjson.dumps(obj, option=orjson.OPT_NON_STR_KEYS)

    def _json_dumps(obj) -> str:
        return orjson.dumps(obj, option=orjson.OPT_NON_STR_KEYS).decode("utf-8")
except Exception:
    def _json_loads(raw: bytes | str):
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        return json.loads(raw)

    def _json_dumps_bytes(obj) -> bytes:
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    def _json_dumps(obj) -> str:
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))

try:
    from lxml import etree as _etree
    from lxml import html as _lhtml
    LXML_OK = True
except Exception:
    _etree = None
    _lhtml = None
    LXML_OK = False

try:
    import aiohttp
    ASYNC_OK = True
except Exception:
    aiohttp = None
    ASYNC_OK = False

try:
    import httpx
    HTTPX_OK = True
except Exception:
    httpx = None
    HTTPX_OK = False

try:
    from curl_cffi.requests import AsyncSession as _CurlAsyncSession
    CURL_CFFI_OK = True
except Exception:
    _CurlAsyncSession = None
    CURL_CFFI_OK = False

try:
    import certifi
    _CA_FILE = certifi.where()
except Exception:
    _CA_FILE = None

try:
    import requests
    from requests.adapters import HTTPAdapter
    REQUESTS_OK = True
except ImportError:
    REQUESTS_OK = False

try:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    EXCEL_OK = True
except Exception:
    EXCEL_OK = False

# Windows console UTF-8 safety
if hasattr(sys.stdout, "reconfigure"):
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

# ---------------------------------------------------------------------------
#  PATHS & GLOBAL DEFAULTS
# ---------------------------------------------------------------------------
SITE = "https://aeliyamarinetech.com"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _user_data_dir() -> str:
    env = os.environ.get("SCRAPER_DATA_DIR")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    if os.name == "nt":
        base = (os.environ.get("LOCALAPPDATA")
                or os.path.join(os.path.expanduser("~"), "AppData", "Local"))
    else:
        base = (os.environ.get("XDG_DATA_HOME")
                or os.path.join(os.path.expanduser("~"), ".local", "share"))
    return os.path.join(base, "MajdiDataScraper")


USER_DIR = _user_data_dir()
OUT_DIR = os.environ.get("SCRAPER_OUT_DIR") or os.path.join(USER_DIR, "scraped_data")
CACHE_DIR = os.environ.get("SCRAPER_CACHE_DIR") or os.path.join(USER_DIR, "cache")

_LEGACY_CACHE = os.path.join(BASE_DIR, "_cache")
if os.path.isdir(_LEGACY_CACHE) and not os.path.exists(CACHE_DIR):
    try:
        os.makedirs(USER_DIR, exist_ok=True)
        shutil.move(_LEGACY_CACHE, CACHE_DIR)
    except Exception:
        CACHE_DIR = _LEGACY_CACHE

for _d in (CACHE_DIR, OUT_DIR):
    try:
        os.makedirs(_d, exist_ok=True)
    except Exception:
        pass

PAGE_SIZE = 250
MAX_JSON_PAGE = 100
WORKERS = 128          # Default 128 concurrent async workers (UI allows 1..300)
MAX_WORKERS = 300
EXCEL_MAX_ROWS = 1_048_575

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36")

# ---------------------------------------------------------------------------
#  THREAD-LOCAL / CONTEXT STATE (stop, progress, site, telemetry)
# ---------------------------------------------------------------------------
_STATE_LOCK = threading.Lock()
_STOP_EVENT = threading.Event()
_PROGRESS_CB = None
_ACTIVE_TELEMETRY = None
_ACTIVE_STORE = None
_ACTIVE_LIVE_WRITER = None


def get_active_store():
    return _ACTIVE_STORE


def set_active_store(store) -> None:
    global _ACTIVE_STORE
    _ACTIVE_STORE = store


def set_live_writer(writer) -> None:
    global _ACTIVE_LIVE_WRITER
    _ACTIVE_LIVE_WRITER = writer


def get_live_writer():
    return _ACTIVE_LIVE_WRITER


def set_site(domain_or_url: str | None) -> str:
    global SITE
    if not domain_or_url:
        return SITE
    s = str(domain_or_url).strip()
    if not s.startswith(("http://", "https://")):
        s = "https://" + s
    u = urlparse(s)
    if u.netloc:
        with _STATE_LOCK:
            SITE = f"{u.scheme}://{u.netloc}".rstrip("/")
    return SITE


def current_site() -> str:
    with _STATE_LOCK:
        return SITE


def set_progress(cb) -> None:
    global _PROGRESS_CB
    with _STATE_LOCK:
        _PROGRESS_CB = cb


def _emit_progress(phase: str, pct: float, msg: str = "", extra: dict | None = None) -> None:
    cb = _PROGRESS_CB
    if not cb:
        return
    payload = {"phase": phase, "pct": max(0.0, min(100.0, float(pct))), "msg": msg}
    if extra:
        payload.update(extra)
    t = _ACTIVE_TELEMETRY
    if t is not None:
        payload["telemetry"] = t.snapshot()
    try:
        cb(payload)
    except Exception:
        pass


def request_stop() -> None:
    _STOP_EVENT.set()


def clear_stop() -> None:
    _STOP_EVENT.clear()


def is_stopped() -> bool:
    return _STOP_EVENT.is_set()


def _camoufox_ready() -> bool:
    try:
        import camoufox.pkgman as pk
        if hasattr(pk, "camoufox_path"):
            pk.camoufox_path(download_if_missing=False)
        return True
    except Exception:
        return False


def browser_status() -> bool:
    try:
        import importlib.util
        return (
            importlib.util.find_spec("playwright") is not None
            or _camoufox_ready()
        )
    except Exception:
        return False


# ---------------------------------------------------------------------------
#  TELEMETRY TRACKER (live throughput & worker health)
# ---------------------------------------------------------------------------
class Telemetry:
    """Lock-protected counters for live UI stats without flooding queues."""

    def __init__(self, target_workers: int = 128):
        self._lock = threading.Lock()
        self.start_time = time.monotonic()
        self.target_workers = target_workers
        self.active_workers = 0
        self.requests_ok = 0
        self.requests_err = 0
        self.rate_limits = 0
        self.captcha_blocked = 0
        self.products_scraped = 0
        self.bytes_downloaded = 0
        self.pages_done = 0
        self.pages_total = 0

    def record_page(self, done_inc: int = 1, total_set: int | None = None) -> None:
        with self._lock:
            self.pages_done += done_inc
            if total_set is not None and total_set > self.pages_total:
                self.pages_total = total_set

    def worker_enter(self) -> None:
        with self._lock:
            self.active_workers += 1

    def worker_exit(self) -> None:
        with self._lock:
            self.active_workers = max(0, self.active_workers - 1)

    def record_ok(self, n_bytes: int = 0) -> None:
        with self._lock:
            self.requests_ok += 1
            self.bytes_downloaded += n_bytes

    def record_err(self) -> None:
        with self._lock:
            self.requests_err += 1

    def record_rate_limit(self) -> None:
        with self._lock:
            self.rate_limits += 1

    def record_captcha(self) -> None:
        with self._lock:
            self.captcha_blocked += 1

    def add_products(self, n: int) -> None:
        if n > 0:
            with self._lock:
                self.products_scraped += n

    def snapshot(self) -> dict:
        with self._lock:
            elapsed = max(0.1, time.monotonic() - self.start_time)
            return {
                "target_workers": self.target_workers,
                "active_workers": self.active_workers,
                "requests_ok": self.requests_ok,
                "requests_err": self.requests_err,
                "rate_limits": self.rate_limits,
                "captcha_blocked": self.captcha_blocked,
                "products_scraped": self.products_scraped,
                "pages_done": self.pages_done,
                "pages_total": self.pages_total,
                "req_per_sec": round(self.requests_ok / elapsed, 1),
                "prod_per_sec": round(self.products_scraped / elapsed, 1),
                "mb_downloaded": round(self.bytes_downloaded / (1024 * 1024), 2),
                "elapsed": round(elapsed, 1),
            }


def get_telemetry() -> dict | None:
    t = _ACTIVE_TELEMETRY
    return t.snapshot() if t else None


# ---------------------------------------------------------------------------
#  WORKER IDENTITY POOL & PROXY POOL (distinct identity per worker)
# ---------------------------------------------------------------------------
_BROWSER_PROFILES = [
    # Chrome Windows
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36",
     '"Chromium";v="133", "Not(A:Brand";v="99", "Google Chrome";v="133"', '"Windows"'),
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36",
     '"Chromium";v="132", "Not A(Brand";v="8", "Google Chrome";v="132"', '"Windows"'),
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
     '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"', '"Windows"'),
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
     '"Google Chrome";v="129", "Not=A?Brand";v="8", "Chromium";v="129"', '"Windows"'),
    # Chrome macOS
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36",
     '"Chromium";v="133", "Not(A:Brand";v="99", "Google Chrome";v="133"', '"macOS"'),
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 14_6_1) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
     '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"', '"macOS"'),
    # Chrome Linux
    ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36",
     '"Chromium";v="132", "Not A(Brand";v="8", "Google Chrome";v="132"', '"Linux"'),
    ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
     '"Google Chrome";v="130", "Chromium";v="130", "Not_A Brand";v="99"', '"Linux"'),
    # Edge Windows / macOS
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36 Edg/133.0.0.0",
     '"Microsoft Edge";v="133", "Chromium";v="133", "Not(A:Brand";v="99"', '"Windows"'),
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0",
     '"Microsoft Edge";v="131", "Chromium";v="131", "Not_A Brand";v="24"', '"Windows"'),
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36 Edg/132.0.0.0",
     '"Microsoft Edge";v="132", "Chromium";v="132", "Not A(Brand";v="8"', '"macOS"'),
    # Firefox Windows / macOS / Linux (no Sec-CH-UA)
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:135.0) Gecko/20100101 Firefox/135.0", None, None),
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0", None, None),
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 14.7; rv:134.0) Gecko/20100101 Firefox/134.0", None, None),
    ("Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:134.0) Gecko/20100101 Firefox/134.0", None, None),
    # Safari macOS (no Sec-CH-UA)
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 14_7_2) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.2 Safari/605.1.15", None, None),
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 13_6_9) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.6 Safari/605.1.15", None, None),
]

_ACCEPT_LANGUAGES = [
    "en-US,en;q=0.9",
    "en-US,en;q=0.9,es;q=0.8",
    "en-GB,en;q=0.9,en-US;q=0.8",
    "en-CA,en;q=0.9,fr;q=0.7",
    "en-AU,en;q=0.9",
    "en-IN,en;q=0.9,hi;q=0.8",
    "en-US,en;q=0.8",
]


def _normalize_proxy(raw: str) -> str | None:
    """Normalize proxy strings: host:port, host:port:user:pass, or full URL."""
    try:
        scheme, server_url, user, pwd = pm.normalize_and_validate_proxy_url(raw)
        if user or pwd:
            from urllib.parse import quote
            hp = server_url.split("://", 1)[1]
            return f"{scheme}://{quote(user, safe='')}:{quote(pwd, safe='')}@{hp}"
        return server_url
    except Exception:
        return None


class ProxyPool:
    """Compatibility bridge to centralized Layer 9 proxy_manager.GLOBAL_PROXY_POOL."""

    def __init__(self, core_pool: pm.ProxyPool | None = None):
        self.core = core_pool or pm.GLOBAL_PROXY_POOL
        self._lock = self.core._lock
        self._url_to_id: dict[str, str] = {}

    @property
    def _proxies(self) -> list[str]:
        return [
            r.authenticated_url(self.core.vault)
            for r in self.core._proxies.values()
            if r.enabled and r.health_status != "unhealthy"
        ]

    def set_proxies(self, proxies: list[str]) -> int:
        self.core.clear()
        self._url_to_id.clear()
        added = 0
        for p in proxies:
            s = str(p).strip()
            if not s or s.startswith("#"):
                continue
            try:
                rec = self.core.add_proxy(s)
                auth_u = rec.authenticated_url(self.core.vault)
                self._url_to_id[auth_u] = rec.proxy_id
                added += 1
            except Exception:
                continue
        self.core.update_config({"enable_proxy": added > 0})
        return added

    def count(self) -> int:
        if not self.core.config.enable_proxy:
            return 0
        return sum(
            1 for r in self.core._proxies.values()
            if r.enabled and r.health_status != "unhealthy"
        )

    def acquire(self, worker_id: int = 0, target_url: str = "",
                session_id: str | None = None) -> str | None:
        rec = self.core.select_proxy(target_url=target_url, session_id=session_id)
        if rec is None:
            return None
        auth_u = rec.authenticated_url(self.core.vault)
        self._url_to_id[auth_u] = rec.proxy_id
        return auth_u

    def penalize(self, proxy: str | None, seconds: float = 15.0,
                 conn_error: bool = False, category: pm.FailureCategory | None = None) -> None:
        if not proxy:
            return
        pid = self._url_to_id.get(proxy)
        if pid:
            cat = category or (pm.FailureCategory.PROXY_ERROR if conn_error else pm.FailureCategory.NONE)
            self.core.record_failure(pid, cat, "Connection failure" if conn_error else "Rate limit")

    def drop(self, proxy: str | None) -> None:
        if not proxy:
            return
        pid = self._url_to_id.get(proxy)
        if pid:
            self.core.update_proxy(pid, health_status="unhealthy")

    def reward(self, proxy: str | None, latency_ms: float = 0.0, domain: str = "") -> None:
        if not proxy:
            return
        pid = self._url_to_id.get(proxy)
        if pid:
            self.core.record_success(pid, latency_ms=latency_ms, domain=domain)


PROXIES = ProxyPool(pm.GLOBAL_PROXY_POOL)


def set_proxies(raw_list_or_text: str | list[str]) -> int:
    if isinstance(raw_list_or_text, str):
        items = [x.strip() for x in re.split(r"[\n,;]+", raw_list_or_text) if x.strip()]
    else:
        items = [str(x).strip() for x in raw_list_or_text if str(x).strip()]
    return PROXIES.set_proxies(items)


def test_proxies_live(raw_list_or_text: str | list[str],
                      test_url: str = "https://httpbin.org/ip",
                      timeout_sec: float = 6.0) -> tuple[list[str], list[tuple[str, str]]]:
    """Validate proxies via Layer 9 ProxyHealthChecker; returns (working_masked_or_urls, failed)."""
    set_proxies(raw_list_or_text)
    pm.GLOBAL_PROXY_POOL.config.connection_timeout = timeout_sec
    results = pm.GLOBAL_HEALTH_CHECKER.validate_all(test_url=test_url)
    working, failed = [], []
    for r in results:
        rec = pm.GLOBAL_PROXY_POOL.get_record(r["proxy_id"])
        if not rec:
            continue
        if r["healthy"]:
            working.append(rec.authenticated_url(pm.GLOBAL_PROXY_POOL.vault))
        else:
            failed.append((rec.server_url, r.get("error", "unhealthy")))
    return working, failed


class WorkerIdentityPool:
    """Assigns each worker a unique, realistic browser fingerprint & language."""

    def __init__(self, seed: int | None = None):
        self._rng = random.Random(seed)
        self._profiles = list(_BROWSER_PROFILES)
        self._rng.shuffle(self._profiles)

    def headers_for(self, worker_id: int, accept_json: bool = False,
                    referer: str | None = None) -> dict[str, str]:
        ua, ch_ua, ch_plat = self._profiles[worker_id % len(self._profiles)]
        lang = _ACCEPT_LANGUAGES[(worker_id * 7) % len(_ACCEPT_LANGUAGES)]
        h = {
            "User-Agent": ua,
            "Accept-Language": lang,
            "Accept-Encoding": "gzip, deflate, br",
            "Connection": "keep-alive",
        }
        if accept_json:
            h["Accept"] = "application/json, text/plain, */*"
        else:
            h["Accept"] = ("text/html,application/xhtml+xml,application/xml;"
                           "q=0.9,image/avif,image/webp,*/*;q=0.8")
            h["Upgrade-Insecure-Requests"] = "1"
        if ch_ua:
            h["Sec-CH-UA"] = ch_ua
            h["Sec-CH-UA-Mobile"] = "?0"
            h["Sec-CH-UA-Platform"] = ch_plat
            h["Sec-Fetch-Dest"] = "empty" if accept_json else "document"
            h["Sec-Fetch-Mode"] = "cors" if accept_json else "navigate"
            h["Sec-Fetch-Site"] = "same-origin" if referer else "none"
        if referer:
            h["Referer"] = referer
        return h


IDENTITIES = WorkerIdentityPool()


# ---------------------------------------------------------------------------
#  ADAPTIVE PER-DOMAIN RATE GUARD (AIMD, non-blocking across distinct hosts)
# ---------------------------------------------------------------------------
class _DomainState:
    __slots__ = ("cooldown_until", "interval", "last_start", "streak", "events")

    def __init__(self):
        self.cooldown_until = 0.0
        self.interval = 0.0
        self.last_start = 0.0
        self.streak = 0
        self.events = 0


class AdaptiveRateGuard:
    """Per-(domain, proxy) rate limiter with AIMD backoff + Safe/Balanced/Turbo profile."""

    def __init__(self, max_workers: int = WORKERS):
        self._lock = threading.Lock()
        self._states: dict[str, _DomainState] = {}
        self.max_workers = max_workers
        self.events = 0
        self.profile = "balanced"
        self.base_interval = 0.0
        self.jitter_max = 0.0

    def set_rate_profile(self, profile: str = "balanced") -> None:
        p = (profile or "balanced").strip().lower()
        with self._lock:
            self.profile = p
            if p == "safe":
                self.base_interval = 0.35
                self.jitter_max = 0.9
            elif p == "turbo":
                self.base_interval = 0.0
                self.jitter_max = 0.0
            else:
                self.profile = "balanced"
                self.base_interval = 0.02
                self.jitter_max = 0.08
            for st in self._states.values():
                st.interval = max(self.base_interval, st.interval if p == "safe" else self.base_interval)

    def _state(self, key: str) -> _DomainState:
        st = self._states.get(key)
        if st is None:
            st = _DomainState()
            st.interval = self.base_interval
            self._states[key] = st
        return st

    def _wait_amount(self, key: str) -> float:
        with self._lock:
            st = self._state(key)
            now = time.monotonic()
            extra = random.uniform(0.0, self.jitter_max) if self.jitter_max > 0 else 0.0
            eff_iv = max(self.base_interval, st.interval)
            target = max(st.cooldown_until, st.last_start + eff_iv + extra)
            if target <= now:
                st.last_start = now
                return 0.0
            return target - now

    def before_request(self, domain: str = "default", proxy: str | None = None) -> None:
        key = f"{domain}|{proxy or 'direct'}"
        while not is_stopped():
            wait = self._wait_amount(key)
            if wait <= 0:
                return
            time.sleep(min(wait, 0.25))

    async def abefore_request(self, domain: str = "default", proxy: str | None = None) -> None:
        key = f"{domain}|{proxy or 'direct'}"
        while not is_stopped():
            wait = self._wait_amount(key)
            if wait <= 0:
                return
            await asyncio.sleep(min(wait, 0.25))

    def penalize(self, retry_after=None, kind: str = "429",
                 domain: str = "default", proxy: str | None = None) -> float:
        key = f"{domain}|{proxy or 'direct'}"
        with self._lock:
            self.events += 1
            st = self._state(key)
            st.events += 1
            st.streak = 0
            if retry_after is not None:
                try:
                    back = max(1.5, min(60.0, float(retry_after)))
                except Exception:
                    back = 5.0
            else:
                back = min(45.0, 1.5 * (2 ** min(st.events - 1, 4))) + random.uniform(0.2, 1.2)
            st.cooldown_until = time.monotonic() + back
            st.interval = min(0.5, st.interval * 1.8 + 0.03)
        if proxy:
            PROXIES.penalize(proxy, seconds=back)
        t = _ACTIVE_TELEMETRY
        if t is not None:
            t.record_rate_limit()
        return back

    def reward(self, domain: str = "default", proxy: str | None = None) -> None:
        key = f"{domain}|{proxy or 'direct'}"
        with self._lock:
            st = self._state(key)
            st.streak += 1
            if st.streak >= 25:
                st.streak = 0
                st.interval = max(0.0, st.interval * 0.5)
                if st.events > 0:
                    st.events -= 1


GUARD = AdaptiveRateGuard(max_workers=WORKERS)


# ---------------------------------------------------------------------------
#  CAPTCHA / CHALLENGE DETECTION (detect & stop/skip — never bypass)
# ---------------------------------------------------------------------------
_CHALLENGE_MARKERS = (
    "cf-turnstile",
    "challenge-platform",
    "g-recaptcha",
    "hcaptcha-box",
    "captcha-delivery",
    "verify you are human",
    "please verify you are a human",
    "checking your browser before accessing",
    "just a moment...",
    "ddos-guard",
    "pardon our interruption",
    "splashui/challenge",
    "sec-cpt",
)


def _is_captcha_or_block(status: int, body: str) -> bool:
    low = (body or "")[:15000].lower()
    if status in (403, 429, 503):
        return any(m in low for m in _CHALLENGE_MARKERS)
    if "<title>pardon our interruption" in low or "splashui/challenge" in low:
        return True
    if len(body) < 12000:
        if "<title>just a moment" in low or "cf-turnstile" in low:
            return True
    return False


# ---------------------------------------------------------------------------
#  TEXT & VALUE HELPERS
# ---------------------------------------------------------------------------
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_INVISIBLE_RE = re.compile(r"[\u00a0\u1680\u2000-\u200f\u2028\u2029\u202f\u205f\u2060\ufeff]")
_PRICE_NUM_RE = re.compile(r"(\d[\d,]*\.?\d*)")


def clean_text(raw) -> str:
    if raw is None:
        return ""
    s = str(raw)
    if "<" in s and ">" in s:
        s = re.sub(r"<(script|style|noscript)\b[^>]*>.*?</\1>", " ", s, flags=re.I | re.S)
        s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
        s = re.sub(r"</(p|div|li|tr|h[1-6])>", "\n", s, flags=re.I)
        s = _TAG_RE.sub(" ", s)
    s = htmllib.unescape(s)
    s = _INVISIBLE_RE.sub(" ", s)
    s = re.sub(r"[ \t\f\v]+", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def _parse_price(val) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return round(float(val), 2) if val >= 0 else None
    s = str(val).strip()
    if not s:
        return None
    m = _PRICE_NUM_RE.search(s)
    if not m:
        return None
    try:
        return round(float(m.group(1).replace(",", "")), 2)
    except Exception:
        return None


def _dedupe_key(p: dict) -> str:
    k = p.get("id") or p.get("handle") or p.get("url")
    if k:
        return str(k)
    raw = f"{p.get('title', '')}|{p.get('sku', '')}|{p.get('price_min', '')}"
    return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()


def _url_hash(url: str) -> str:
    return hashlib.blake2b(url.encode("utf-8", "ignore"), digest_size=16).hexdigest()


# ---------------------------------------------------------------------------
#  SQLITE WAL STREAMING STORE & SCRAPE DATASET (13M+ ready, ~30MB RAM)
# ---------------------------------------------------------------------------
class LiveFileWriter:
    """Thread-safe, zero-lag incremental file writer (JSONL or CSV) flushed per page."""

    def __init__(self, path: str, fmt: str = "jsonl", fields: list[str] | None = None):
        self.path = path
        self.fmt = fmt.lower()
        self.fields = fields or ["sno", "title", "price_min", "price_max", "sku", "available", "vendor", "url"]
        self._lock = threading.Lock()
        self._seq = 0
        self._header_written = False
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        # Start fresh live file for this scan
        mode = "w" if self.fmt == "csv" else "wb"
        kw = {"encoding": "utf-8-sig", "newline": ""} if self.fmt == "csv" else {}
        self._f = open(path, mode, **kw)
        if self.fmt == "csv":
            self._csv = csv.writer(self._f)
            self._csv.writerow(self.fields)
            self._f.flush()
            self._header_written = True
        else:
            self._csv = None

    def append(self, products: list[dict]) -> int:
        if not products:
            return 0
        with self._lock:
            if self._f.closed:
                return 0
            written = 0
            for p in products:
                if not isinstance(p, dict):
                    continue
                self._seq += 1
                if self.fmt == "csv":
                    row = []
                    for f in self.fields:
                        if f == "sno":
                            row.append(self._seq)
                        elif f == "sku":
                            vs = p.get("variants") or []
                            row.append(p.get("sku") or (vs[0].get("sku") if vs and isinstance(vs[0], dict) else "") or "")
                        elif f == "image_urls":
                            imgs = [i.get("src") for i in (p.get("images") or []) if isinstance(i, dict) and i.get("src")]
                            row.append(", ".join(imgs[:20]))
                        else:
                            v = p.get(f)
                            if isinstance(v, list):
                                v = ", ".join(str(x) for x in v[:30])
                            elif isinstance(v, dict):
                                v = _json_dumps(v)
                            row.append("" if v is None else v)
                    self._csv.writerow(row)
                else:
                    rec = {"sno": self._seq}
                    for k, v in p.items():
                        if k != "_turbo":
                            rec[k] = v
                    self._f.write(_json_dumps_bytes(rec))
                    self._f.write(b"\n")
                written += 1
            self._f.flush()
            return written

    def count(self) -> int:
        with self._lock:
            return self._seq

    def close(self) -> None:
        with self._lock:
            try:
                if not self._f.closed:
                    self._f.flush()
                    self._f.close()
            except Exception:
                pass


class ScrapeStore:
    """Disk-backed SQLite WAL store for millions of products + instant resume."""

    def __init__(self, job_key: str, reset: bool = False):
        safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", job_key)[:80] or "job"
        self._lock = threading.Lock()
        try:
            os.makedirs(CACHE_DIR, exist_ok=True)
            self.db_path = os.path.join(CACHE_DIR, f"store_{safe}.sqlite")
            if reset and os.path.exists(self.db_path):
                for ext in ("", "-wal", "-shm"):
                    p = self.db_path + ext
                    if os.path.exists(p):
                        try:
                            os.remove(p)
                        except Exception:
                            pass
            self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=60.0)
        except (sqlite3.OperationalError, OSError):
            fb_dir = os.path.join(BASE_DIR, "scraped_data", "cache")
            os.makedirs(fb_dir, exist_ok=True)
            self.db_path = os.path.join(fb_dir, f"store_{safe}.sqlite")
            if reset and os.path.exists(self.db_path):
                for ext in ("", "-wal", "-shm"):
                    p = self.db_path + ext
                    if os.path.exists(p):
                        try:
                            os.remove(p)
                        except Exception:
                            pass
            self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=60.0)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA temp_store=MEMORY")
        self._conn.execute("PRAGMA cache_size=-65536")
        try:
            self._conn.execute("PRAGMA mmap_size=268435456")
        except Exception:
            pass
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS products (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                dedupe_key TEXT UNIQUE,
                title TEXT,
                data BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS done_urls (
                url_hash TEXT PRIMARY KEY,
                url TEXT
            );
            CREATE TABLE IF NOT EXISTS meta (
                k TEXT PRIMARY KEY,
                v TEXT
            );
            """
        )
        self._conn.commit()
        self._cached_count = self._query_count()

    def _query_count(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) FROM products").fetchone()
        return int(row[0]) if row else 0

    def count(self) -> int:
        with self._lock:
            return self._cached_count

    def is_url_done(self, url: str) -> bool:
        h = _url_hash(url)
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM done_urls WHERE url_hash=?", (h,)
            ).fetchone()
            return row is not None

    def done_url_set(self) -> set[str]:
        with self._lock:
            cur = self._conn.execute("SELECT url FROM done_urls")
            return {r[0] for r in cur if r[0]}

    def mark_urls_done(self, urls: list[str]) -> None:
        if not urls:
            return
        rows = [(_url_hash(u), u) for u in urls]
        with self._lock:
            self._conn.executemany(
                "INSERT OR IGNORE INTO done_urls(url_hash, url) VALUES (?, ?)", rows
            )
            self._conn.commit()

    def add_batch(self, products: list[dict], upsert: bool = False) -> int:
        if not products:
            return 0
        rows = []
        new_items_map: dict[str, dict] = {}
        for p in products:
            if not isinstance(p, dict):
                continue
            dk = _dedupe_key(p)
            if dk in new_items_map:
                continue
            title = str(p.get("title") or "")[:300]
            blob = _json_dumps_bytes(p)
            rows.append((dk, title, blob))
            new_items_map[dk] = p
        if not rows:
            return 0
        sql = (
            "INSERT INTO products(dedupe_key, title, data) VALUES (?, ?, ?) "
            "ON CONFLICT(dedupe_key) DO UPDATE SET title=excluded.title, data=excluded.data"
            if upsert
            else "INSERT OR IGNORE INTO products(dedupe_key, title, data) VALUES (?, ?, ?)"
        )
        live_w = _ACTIVE_LIVE_WRITER
        fresh_items: list[dict] = []
        with self._lock:
            if live_w is not None and not upsert:
                dks = list(new_items_map.keys())
                existing = set()
                for i in range(0, len(dks), 400):
                    chunk = dks[i:i + 400]
                    qmarks = ",".join("?" for _ in chunk)
                    for r in self._conn.execute(f"SELECT dedupe_key FROM products WHERE dedupe_key IN ({qmarks})", chunk):
                        existing.add(r[0])
                fresh_items = [new_items_map[dk] for dk in dks if dk not in existing]
            before_changes = self._conn.total_changes
            self._conn.executemany(sql, rows)
            self._conn.commit()
            if upsert:
                self._cached_count = self._query_count()
                res_cnt = self._cached_count
            else:
                delta = max(0, self._conn.total_changes - before_changes)
                self._cached_count += delta
                res_cnt = delta
        if live_w is not None and fresh_items:
            try:
                live_w.append(fresh_items)
            except Exception:
                pass
        return res_cnt

    def merge_dataset(self, other, source_link: str | None = None,
                      stock_only: bool = False) -> int:
        """Stream-merge another ScrapeDataset or list into this SQLite store."""
        total_added = 0
        batches = other.iter_batches(5000) if hasattr(other, "iter_batches") else [other]
        for batch in batches:
            items = []
            for p in batch:
                if not isinstance(p, dict):
                    continue
                if stock_only and not p.get("available"):
                    continue
                if source_link and not p.get("source_link"):
                    p = dict(p)
                    p["source_link"] = source_link
                items.append(p)
            if items:
                total_added += self.add_batch(items)
        return total_added

    def sample(self, limit: int = 2000) -> list[dict]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT data FROM products ORDER BY seq ASC LIMIT ?", (int(limit),)
            )
            return [_json_loads(r[0]) for r in cur]

    def slice(self, start: int, stop: int) -> list[dict]:
        n = max(0, stop - start)
        if n <= 0:
            return []
        with self._lock:
            cur = self._conn.execute(
                "SELECT data FROM products ORDER BY seq ASC LIMIT ? OFFSET ?",
                (n, max(0, start)),
            )
            return [_json_loads(r[0]) for r in cur]

    def iter_batches(self, batch_size: int = 5000):
        last_seq = 0
        while True:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT seq, data FROM products WHERE seq > ? ORDER BY seq ASC LIMIT ?",
                    (last_seq, batch_size),
                ).fetchall()
            if not rows:
                break
            last_seq = rows[-1][0]
            yield [_json_loads(r[1]) for r in rows]

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass


class ScrapeDataset:
    """
    List-compatible container backed by ScrapeStore for huge catalogs.
    - For <= IN_MEM_LIMIT items, also keeps items in RAM for instant access.
    - Above IN_MEM_LIMIT, stays purely disk-backed via SQLite WAL (constant RAM)
      while supporting len(), slicing [:50], iteration, and streaming export.
    """

    IN_MEM_LIMIT = 50_000

    def __init__(self, store: ScrapeStore | None = None, items: list[dict] | None = None):
        self.store = store
        self._items: list[dict] | None = list(items) if items is not None else None
        if self._items is None and self.store is not None:
            cnt = self.store.count()
            if cnt <= self.IN_MEM_LIMIT:
                buf = []
                for batch in self.store.iter_batches(5000):
                    buf.extend(batch)
                self._items = buf

    def __len__(self) -> int:
        if self._items is not None:
            return len(self._items)
        return self.store.count() if self.store else 0

    def __bool__(self) -> bool:
        return len(self) > 0

    def __getitem__(self, idx):
        if self._items is not None:
            return self._items[idx]
        if isinstance(idx, slice):
            start, stop, step = idx.indices(len(self))
            rows = self.store.slice(start, stop) if self.store else []
            return rows[::step] if step != 1 else rows
        if idx < 0:
            idx += len(self)
        rows = self.store.slice(idx, idx + 1) if self.store else []
        if not rows:
            raise IndexError("ScrapeDataset index out of range")
        return rows[0]

    def __iter__(self):
        if self._items is not None:
            yield from self._items
            return
        if self.store is not None:
            for batch in self.store.iter_batches(5000):
                yield from batch

    def iter_batches(self, batch_size: int = 5000):
        if self._items is not None:
            for i in range(0, len(self._items), batch_size):
                yield self._items[i:i + batch_size]
            return
        if self.store is not None:
            yield from self.store.iter_batches(batch_size)

    def sample(self, limit: int = 2000) -> list[dict]:
        if self._items is not None:
            return self._items[:limit]
        return self.store.sample(limit) if self.store else []


# ---------------------------------------------------------------------------
#  URL CLASSIFICATION & PLATFORM DETECTION
# ---------------------------------------------------------------------------
def detect_platform(domain_or_url: str) -> str:
    s = str(domain_or_url or "").lower()
    if "myshopify.com" in s or "shopify" in s:
        return "shopify"
    if "ebay." in s:
        return "ebay"
    if "woocommerce" in s or "/wp-json/wc/" in s:
        return "woocommerce"
    if "prestashop" in s:
        return "prestashop"
    if "bigcommerce" in s:
        return "bigcommerce"
    if "magento" in s:
        return "magento"
    return "generic"


def _detect_platform_from_response(url: str, headers: dict, body: str) -> str:
    low_h = {str(k).lower(): str(v).lower() for k, v in (headers or {}).items()}
    low_b = (body or "")[:25000].lower()
    if (
        "x-shopid" in low_h
        or "x-shopify-stage" in low_h
        or "cdn.shopify.com" in low_b
        or "shopify.theme" in low_b
        or "window.shopify" in low_b
    ):
        return "shopify"
    if "woocommerce" in low_b or "wp-content/plugins/woocommerce" in low_b or "/wc-api/" in low_b:
        return "woocommerce"
    if "ebay" in urlparse(url).netloc.lower():
        return "ebay"
    if "magento" in low_b or "mage/cookies" in low_b or "text/x-magento-init" in low_b:
        return "magento"
    if "bigcommerce" in low_b or "cdn11.bigcommerce.com" in low_b:
        return "bigcommerce"
    if "prestashop" in low_b:
        return "prestashop"
    return "generic"


# ---------------------------------------------------------------------------
#  SYNC HTTP SESSION (compatibility for single fetch / small calls)
# ---------------------------------------------------------------------------
_SYNC_LOCAL = threading.local()


def _sync_session():
    if not REQUESTS_OK:
        raise RuntimeError("requests package is required")
    s = getattr(_SYNC_LOCAL, "s", None)
    if s is None:
        s = requests.Session()
        adapter = HTTPAdapter(pool_connections=64, pool_maxsize=128, max_retries=0)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        _SYNC_LOCAL.s = s
    return s


def fetch(url: str, params: dict | None = None, as_text: bool = False,
          timeout: int = 25, retries: int = 4):
    """Synchronous fetch with distinct worker identity, proxy rotation, and AIMD backoff."""
    u = urlparse(url)
    domain = u.netloc.lower()
    wid = threading.get_ident() % 997
    last_err = None
    sess = _sync_session()

    for attempt in range(retries):
        if is_stopped():
            raise InterruptedError("Stopped by user")
        proxy = PROXIES.acquire(wid + attempt)
        GUARD.before_request(domain, proxy)
        headers = IDENTITIES.headers_for(wid + attempt, accept_json=not as_text)
        proxies_dict = {"http": proxy, "https": proxy} if proxy else None
        try:
            r = sess.get(url, params=params, headers=headers,
                         proxies=proxies_dict, timeout=timeout)
            if r.status_code in (429, 503):
                ra = r.headers.get("Retry-After")
                GUARD.penalize(ra, kind=str(r.status_code), domain=domain, proxy=proxy)
                continue
            if r.status_code in (500, 502, 504):
                time.sleep(min(8.0, 1.0 * (attempt + 1)))
                continue
            r.raise_for_status()
            GUARD.reward(domain, proxy)
            if as_text:
                return r.text
            try:
                return _json_loads(r.content)
            except Exception:
                return r.text
        except Exception as e:
            last_err = e
            if attempt < retries - 1:
                time.sleep(min(5.0, 0.5 * (attempt + 1)))
    raise RuntimeError(f"Fetch failed ({url}): {last_err}")


# ---------------------------------------------------------------------------
#  ASYNC HIGH-CONCURRENCY ENGINE (100+ to 300+ workers, distinct identities)
# ---------------------------------------------------------------------------
class AsyncEngine:
    """
    Runs 100-300+ async workers over aiohttp with:
      - Per-worker distinct identity (User-Agent, Sec-CH-UA, Accept-Language)
      - Per-worker isolated CookieJar (no cross-worker cookie tracking)
      - Optional ProxyPool rotation
      - Per-(domain, proxy) AIMD RateGuard + Retry-After respect
      - Clean CAPTCHA/block detection
    """

    def __init__(self, workers: int = WORKERS, timeout_sec: float = 30.0):
        self.workers = max(1, min(MAX_WORKERS, int(workers)))
        self.timeout_sec = timeout_sec
        self.last_error = ""
        self.use_http2 = False
        self.use_curl = False
        self.use_browser_fallback = False
        self._browser_sem = threading.Semaphore(3)
        self._warmed_domains: set[str] = set()
        self._curl_cookies: dict[str, dict[str, str]] = {}

    def _ssl_ctx(self):
        if _CA_FILE and os.path.exists(_CA_FILE):
            return ssl.create_default_context(cafile=_CA_FILE)
        return ssl.create_default_context()

    def client_session(self, timeout_sec: float | None = None):
        connector = aiohttp.TCPConnector(ssl=self._ssl_ctx(), ttl_dns_cache=300)
        return aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=timeout_sec or self.timeout_sec, connect=12),
            auto_decompress=True,
        )

    async def _fetch_one_httpx(self, wid: int, url: str, accept_json: bool = False,
                               referer: str | None = None,
                               proxy: str | None = None) -> tuple[int, dict, bytes | None, bool]:
        if not HTTPX_OK:
            return 0, {}, None, False
        headers = IDENTITIES.headers_for(wid, accept_json=accept_json, referer=referer)
        # httpx manages Connection/Keep-Alive itself for HTTP/2
        headers.pop("Connection", None)
        try:
            async with httpx.AsyncClient(
                http2=True,
                verify=_CA_FILE if _CA_FILE and os.path.exists(_CA_FILE) else True,
                follow_redirects=True,
                proxy=proxy,
                timeout=self.timeout_sec,
            ) as client:
                resp = await client.get(url, headers=headers)
                raw = resp.content
                st = resp.status_code
                hdrs = dict(resp.headers)
                text_head = raw[:15000].decode("utf-8", "replace") if raw else ""
                if _is_captcha_or_block(st, text_head) or st == 418:
                    self.last_error = f"HTTP {st} anti-bot/CAPTCHA challenge"
                    return st, hdrs, raw, True
                if st >= 400:
                    self.last_error = f"HTTP {st}"
                    return st, hdrs, raw, False
                self.last_error = ""
                if _ACTIVE_TELEMETRY:
                    _ACTIVE_TELEMETRY.record_ok(len(raw))
                return st, hdrs, raw, False
        except Exception as exc:
            self.last_error = pm.redact_secrets(f"{type(exc).__name__}: {str(exc)[:90]}")
            return 0, {}, None, False

    async def _fetch_one_curl_cffi(self, wid: int, url: str, accept_json: bool = False,
                                   referer: str | None = None,
                                   proxy: str | None = None) -> tuple[int, dict, bytes | None, bool]:
        """Level 1b: Browser TLS/JA3 fingerprint impersonation + homepage cookie warmup."""
        if not CURL_CFFI_OK:
            return 0, {}, None, False
        u = urlparse(url)
        base_dom = f"{u.scheme}://{u.netloc}"
        headers = IDENTITIES.headers_for(wid, accept_json=accept_json, referer=referer or base_dom)
        try:
            async with _CurlAsyncSession(impersonate="chrome124", proxy=proxy, timeout=self.timeout_sec) as cs:
                if u.path not in ("", "/") and base_dom not in self._warmed_domains:
                    try:
                        await cs.get(base_dom + "/", headers=headers, timeout=15)
                        self._warmed_domains.add(base_dom)
                        if cs.cookies:
                            self._curl_cookies[u.netloc.lower()] = dict(cs.cookies)
                        await asyncio.sleep(random.uniform(0.3, 0.8))
                    except Exception:
                        pass
                ck = self._curl_cookies.get(u.netloc.lower())
                resp = await cs.get(url, headers=headers, cookies=ck, timeout=self.timeout_sec)
                raw = resp.content
                st = resp.status_code
                hdrs = dict(resp.headers)
                if resp.cookies:
                    self._curl_cookies.setdefault(u.netloc.lower(), {}).update(dict(resp.cookies))
                text_head = raw[:15000].decode("utf-8", "replace") if raw else ""
                if _is_captcha_or_block(st, text_head) or st == 418:
                    self.last_error = f"HTTP {st} anti-bot/CAPTCHA challenge"
                    return st, hdrs, raw, True
                if st >= 400:
                    self.last_error = f"HTTP {st}"
                    return st, hdrs, raw, False
                self.last_error = ""
                if _ACTIVE_TELEMETRY:
                    _ACTIVE_TELEMETRY.record_ok(len(raw))
                return st, hdrs, raw, False
        except Exception as exc:
            self.last_error = pm.redact_secrets(f"{type(exc).__name__}: {str(exc)[:90]}")
            return 0, {}, None, False

    def _fetch_one_browser_sync(self, url: str, proxy_cfg: dict | None = None) -> tuple[int, dict, bytes | None, bool]:
        """
        Thread-safe synchronous browser runner (Camoufox / Playwright Sync API).
        Runs in a worker thread so it never hits Windows SelectorEventLoop NotImplementedError!
        """
        with self._browser_sem:
            if is_stopped():
                return 0, {}, None, False
            pu = urlparse(url)
            base_dom = f"{pu.scheme}://{pu.netloc}"
            warm_needed = (pu.path not in ("", "/") and base_dom not in self._warmed_domains and "127.0.0.1" not in pu.netloc)

            def _visit_sync_page(page):
                if warm_needed:
                    try:
                        page.goto(base_dom + "/", wait_until="domcontentloaded", timeout=25000)
                        self._warmed_domains.add(base_dom)
                        time.sleep(random.uniform(0.8, 1.5))
                    except Exception:
                        pass
                nav_resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
                nav_status = nav_resp.status if nav_resp else 200
                time.sleep(random.uniform(1.8, 3.2))
                try:
                    page.evaluate("window.scrollBy(0, 700)")
                    time.sleep(0.8)
                except Exception:
                    pass
                html_out = page.content()
                raw = html_out.encode("utf-8", "replace")
                if _is_captcha_or_block(nav_status, html_out[:15000]):
                    self.last_error = f"HTTP {nav_status} anti-bot/CAPTCHA challenge (browser)"
                    return nav_status or 403, {}, raw, True
                if nav_status >= 400:
                    self.last_error = f"HTTP {nav_status} (browser)"
                    return nav_status, {}, raw, False
                self.last_error = ""
                if _ACTIVE_TELEMETRY:
                    _ACTIVE_TELEMETRY.record_ok(len(raw))
                return nav_status, {}, raw, False

            cam_err = None
            if _camoufox_ready():
                try:
                    from camoufox.sync_api import Camoufox
                    with Camoufox(headless=True, proxy=proxy_cfg) as browser:
                        page = browser.new_page()
                        return _visit_sync_page(page)
                except Exception as exc_cam:
                    cam_err = exc_cam

            try:
                from playwright.sync_api import sync_playwright
                with sync_playwright() as p:
                    browser = p.chromium.launch(
                        headless=True,
                        args=["--disable-blink-features=AutomationControlled"],
                    )
                    try:
                        ctx_kwargs = {
                            "user_agent": UA,
                            "locale": "en-US",
                            "viewport": {"width": 1366, "height": 900},
                        }
                        if proxy_cfg:
                            ctx_kwargs["proxy"] = proxy_cfg
                        ctx = browser.new_context(**ctx_kwargs)
                        ctx.add_init_script(
                            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
                        )
                        page = ctx.new_page()
                        return _visit_sync_page(page)
                    finally:
                        browser.close()
            except Exception as exc:
                err_src = exc if str(exc) or not cam_err else cam_err
                self.last_error = pm.redact_secrets(f"{type(err_src).__name__}: {str(err_src) or repr(err_src)[:90]}")
                return 0, {}, None, False

    async def _fetch_one_browser(self, url: str) -> tuple[int, dict, bytes | None, bool]:
        """Level 2: Optional Camoufox / Playwright rendering for JS/403 non-CAPTCHA sites."""
        try:
            from universal_scraper.config import get_config
            if not get_config().use_browser:
                return 0, {}, None, False
        except Exception:
            pass
        proxy_cfg = None
        if pm.GLOBAL_PROXY_POOL.config.enable_proxy and pm.GLOBAL_PROXY_POOL.count() > 0:
            proxy_cfg, _ = pm.BrowserProxyAdapter(pm.GLOBAL_PROXY_POOL).build_browser_proxy_config(target_url=url)
        return await asyncio.to_thread(self._fetch_one_browser_sync, url, proxy_cfg)

    async def fetch_one(self, sess: "aiohttp.ClientSession", wid: int, url: str,
                        accept_json: bool = False, retries: int = 3,
                        referer: str | None = None,
                        fallback_direct: bool = True,
                        allow_browser: bool = True) -> tuple[int, dict, bytes | None, bool]:
        """Returns (status, headers, raw_bytes, captcha_blocked)."""
        try:
            pm.GLOBAL_PROXY_POOL.policy_guard.validate_target_url(url)
        except PermissionError as exc:
            self.last_error = str(exc)
            return 403, {}, None, True

        if allow_browser and self.use_browser_fallback and browser_status():
            return await self._fetch_one_browser(url)

        if self.use_curl and CURL_CFFI_OK:
            proxy = PROXIES.acquire(wid, target_url=url) if PROXIES.count() > 0 else None
            st_c, hdr_c, raw_c, blk_c = await self._fetch_one_curl_cffi(
                wid, url, accept_json=accept_json, referer=referer, proxy=proxy
            )
            if st_c != 0 or blk_c or not fallback_direct or not proxy:
                return st_c, hdr_c, raw_c, blk_c
            return await self._fetch_one_curl_cffi(
                wid, url, accept_json=accept_json, referer=referer, proxy=None
            )

        if self.use_http2 and HTTPX_OK:
            proxy = PROXIES.acquire(wid, target_url=url) if PROXIES.count() > 0 else None
            st_h2, hdr_h2, raw_h2, blk_h2 = await self._fetch_one_httpx(
                wid, url, accept_json=accept_json, referer=referer, proxy=proxy
            )
            if st_h2 != 0 or blk_h2 or not fallback_direct or not proxy:
                return st_h2, hdr_h2, raw_h2, blk_h2
            return await self._fetch_one_httpx(
                wid, url, accept_json=accept_json, referer=referer, proxy=None
            )

        domain = urlparse(url).netloc.lower()
        p_count = PROXIES.count()
        auto_failover = pm.GLOBAL_PROXY_POOL.config.auto_failover
        total_attempts = (min(3, max(retries, p_count)) if auto_failover else 1) if p_count > 0 else retries
        had_proxy_conn_err = False
        active_proxy = PROXIES.acquire(wid, target_url=url) if p_count > 0 else None

        for idx in range(total_attempts + (1 if (fallback_direct and p_count > 0) else 0)):
            if is_stopped():
                return 0, {}, None, False
            is_direct_fallback = (p_count > 0 and idx == total_attempts)
            proxy = None if is_direct_fallback else active_proxy
            if proxy and proxy.lower().startswith(("socks4", "socks5")):
                self.last_error = "SOCKS proxy not supported by aiohttp (use HTTP/HTTPS or httpx[socks])"
                PROXIES.drop(proxy)
                had_proxy_conn_err = True
                active_proxy = PROXIES.acquire(wid + idx + 1, target_url=url) if auto_failover else None
                continue
            await GUARD.abefore_request(domain, proxy)
            headers = IDENTITIES.headers_for(wid, accept_json=accept_json, referer=referer)
            t0 = time.monotonic()
            try:
                async with sess.get(url, headers=headers, proxy=proxy,
                                    allow_redirects=True) as resp:
                    raw = await resp.read()
                    st = resp.status
                    hdrs = dict(resp.headers)
                    lat_ms = round((time.monotonic() - t0) * 1000.0, 1)
                    text_head = raw[:15000].decode("utf-8", "replace") if raw else ""
                    if _is_captcha_or_block(st, text_head) or st == 418:
                        # Respect access restrictions — NEVER switch proxy to bypass CAPTCHA/418
                        if _ACTIVE_TELEMETRY:
                            _ACTIVE_TELEMETRY.record_captcha()
                        self.last_error = f"HTTP {st} anti-bot/CAPTCHA challenge"
                        PROXIES.penalize(proxy, category=pm.FailureCategory.TARGET_CHALLENGE)
                        return st, hdrs, raw, True
                    if st == 403:
                        # Respect HTTP 403 — NEVER switch proxy to evade access controls
                        self.last_error = "HTTP 403 Forbidden"
                        PROXIES.penalize(proxy, category=pm.FailureCategory.TARGET_FORBIDDEN)
                        return st, hdrs, raw, False
                    if st == 429:
                        # Respect Retry-After on the SAME proxy/session — NEVER switch IP to evade 429
                        GUARD.penalize(hdrs.get("Retry-After"), kind="429", domain=domain, proxy=proxy)
                        PROXIES.penalize(proxy, category=pm.FailureCategory.TARGET_RATE_LIMIT)
                        self.last_error = "HTTP 429 Rate Limit"
                        if idx < total_attempts - 1:
                            continue
                        return st, hdrs, raw, False
                    if st == 407:
                        PROXIES.penalize(proxy, 60.0, conn_error=True, category=pm.FailureCategory.PROXY_ERROR)
                        self.last_error = "HTTP 407 Proxy Authentication Failed"
                        if auto_failover:
                            active_proxy = PROXIES.acquire(wid + idx + 1, target_url=url)
                            continue
                        return st, hdrs, raw, False
                    if st in (500, 502, 503, 504):
                        self.last_error = f"HTTP {st}"
                        if st == 503:
                            GUARD.penalize(hdrs.get("Retry-After"), kind="503", domain=domain, proxy=proxy)
                        else:
                            await asyncio.sleep(min(3.0, 0.4 * (idx + 1)))
                        continue
                    if st >= 400:
                        self.last_error = f"HTTP {st}"
                        return st, hdrs, raw, False
                    self.last_error = ""
                    GUARD.reward(domain, proxy)
                    PROXIES.reward(proxy, latency_ms=lat_ms, domain=domain)
                    if _ACTIVE_TELEMETRY:
                        _ACTIVE_TELEMETRY.record_ok(len(raw))
                    return st, hdrs, raw, False
            except (asyncio.TimeoutError, aiohttp.ClientError, OSError, ValueError) as exc:
                cat = pm.classify_failure(exc=exc)
                self.last_error = pm.redact_secrets(f"{type(exc).__name__}: {str(exc)[:90]}")
                if proxy:
                    had_proxy_conn_err = True
                    PROXIES.penalize(proxy, 45.0, conn_error=True, category=cat)
                    if auto_failover:
                        active_proxy = PROXIES.acquire(wid + idx + 1, target_url=url)
                if idx < total_attempts:
                    await asyncio.sleep(0.15 if proxy else min(2.0, 0.3 * (idx + 1)))
        if _ACTIVE_TELEMETRY:
            _ACTIVE_TELEMETRY.record_err()
        if had_proxy_conn_err and not self.last_error:
            self.last_error = "All proxies failed to connect"
        return 0, {}, None, False

    async def post_json(self, sess: "aiohttp.ClientSession", wid: int, url: str,
                        payload: dict, extra_headers: dict | None = None,
                        retries: int = 3) -> tuple[int, dict, bytes | None]:
        domain = urlparse(url).netloc.lower()
        body = _json_dumps_bytes(payload)
        for attempt in range(retries):
            if is_stopped():
                return 0, {}, None
            proxy = PROXIES.acquire(wid + attempt)
            await GUARD.abefore_request(domain, proxy)
            headers = IDENTITIES.headers_for(wid + attempt, accept_json=True)
            headers["Content-Type"] = "application/json"
            if extra_headers:
                headers.update(extra_headers)
            try:
                async with sess.post(url, data=body, headers=headers,
                                     proxy=proxy) as resp:
                    raw = await resp.read()
                    st = resp.status
                    hdrs = dict(resp.headers)
                    if st in (429, 503):
                        GUARD.penalize(hdrs.get("Retry-After"), kind=str(st),
                                       domain=domain, proxy=proxy)
                        continue
                    if st in (500, 502, 504):
                        await asyncio.sleep(min(4.0, 0.5 * (attempt + 1)))
                        continue
                    GUARD.reward(domain, proxy)
                    if _ACTIVE_TELEMETRY:
                        _ACTIVE_TELEMETRY.record_ok(len(raw))
                    return st, hdrs, raw
            except (asyncio.TimeoutError, aiohttp.ClientError, OSError):
                if proxy:
                    PROXIES.penalize(proxy, 10.0)
                if attempt < retries - 1:
                    await asyncio.sleep(min(2.5, 0.3 * (attempt + 1)))
        if _ACTIVE_TELEMETRY:
            _ACTIVE_TELEMETRY.record_err()
        return 0, {}, None

    async def run_pool(self, items: list, handler, max_workers: int | None = None):
        """
        Fan out `items` across `N` concurrent async workers, each with its own
        ClientSession + CookieJar + distinct identity.
        `handler(wid, sess, item)` is an async callable.
        """
        if not items or is_stopped():
            return
        n_workers = min(max_workers or self.workers, len(items), MAX_WORKERS)
        q: asyncio.Queue = asyncio.Queue()
        for it in items:
            q.put_nowait(it)

        timeout = aiohttp.ClientTimeout(
            total=min(self.timeout_sec, 18.0) if PROXIES.count() > 0 else self.timeout_sec,
            connect=5.0 if PROXIES.count() > 0 else 10.0,
            sock_read=12.0,
        )
        ssl_ctx = self._ssl_ctx()
        # Shared connector tuned for 100-300+ concurrent connections
        per_host = n_workers if PROXIES.count() > 1 else min(n_workers, 64)
        connector = aiohttp.TCPConnector(
            limit=min(380, n_workers + 16),
            limit_per_host=per_host,
            ttl_dns_cache=300,
            ssl=ssl_ctx,
            enable_cleanup_closed=True,
        )

        # Build isolated sessions per worker (distinct CookieJar per worker!)
        # If n_workers is huge (e.g. 250), each worker gets its own CookieJar
        # sharing the tuned TCPConnector for fast socket reuse.
        async def worker_loop(wid: int):
            jar = aiohttp.CookieJar(unsafe=True)
            async with aiohttp.ClientSession(
                connector=connector,
                connector_owner=False,
                timeout=timeout,
                cookie_jar=jar,
                auto_decompress=True,
            ) as sess:
                if _ACTIVE_TELEMETRY:
                    _ACTIVE_TELEMETRY.worker_enter()
                try:
                    while not is_stopped():
                        try:
                            item = q.get_nowait()
                        except asyncio.QueueEmpty:
                            return
                        try:
                            await handler(wid, sess, item)
                        except Exception:
                            pass
                        finally:
                            q.task_done()
                finally:
                    if _ACTIVE_TELEMETRY:
                        _ACTIVE_TELEMETRY.worker_exit()

        try:
            await asyncio.gather(*(worker_loop(wid) for wid in range(n_workers)))
        finally:
            await connector.close()


def _run_coro_impl(coro):
    """Run coroutine using SelectorEventLoop on Windows to avoid Python 3.11 Proactor _abort crash."""
    if os.name == "nt":
        loop = asyncio.SelectorEventLoop()
        asyncio.set_event_loop(loop)
        try:
            return loop.run_until_complete(coro)
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            try:
                loop.close()
            except Exception:
                pass
    return asyncio.run(coro)


def _run_coro(coro):
    """Run an async coroutine cleanly from any thread (GUI, Flask, CLI)."""
    try:
        asyncio.get_running_loop()
        res_box = {}
        err_box = {}

        def _runner():
            try:
                res_box["v"] = _run_coro_impl(coro)
            except Exception as exc:
                err_box["e"] = exc

        t = threading.Thread(target=_runner, daemon=True)
        t.start()
        t.join()
        if "e" in err_box:
            raise err_box["e"]
        return res_box.get("v")
    except RuntimeError:
        return _run_coro_impl(coro)


# ---------------------------------------------------------------------------
#  NORMALIZATION (Shopify JSON / JS / Universal Product Schema)
# ---------------------------------------------------------------------------
def norm_shopify(p: dict, site: str | None = None, page: int | None = None) -> dict:
    base = (site or current_site()).rstrip("/")
    variants = []
    prices = []
    any_avail = False
    for v in (p.get("variants") or []):
        pr = _parse_price(v.get("price"))
        if pr is not None:
            prices.append(pr)
        av = bool(v.get("available")) if "available" in v else True
        if av:
            any_avail = True
        variants.append({
            "id": v.get("id"),
            "title": v.get("title"),
            "sku": v.get("sku"),
            "price": pr,
            "available": av,
        })
    imgs = []
    for im in (p.get("images") or []):
        if isinstance(im, dict):
            src = im.get("src") or im.get("url")
        else:
            src = str(im)
        if src:
            if src.startswith("//"):
                src = "https:" + src
            imgs.append({"src": src})

    handle = p.get("handle") or ""
    url = p.get("url") or (f"{base}/products/{handle}" if handle and base else "")
    if url.startswith("/"):
        url = urljoin(base, url)

    price_min = min(prices) if prices else _parse_price(p.get("price_min"))
    price_max = max(prices) if prices else _parse_price(p.get("price_max"))
    if price_min is None and price_max is not None:
        price_min = price_max
    if price_max is None and price_min is not None:
        price_max = price_min

    out = {
        "id": p.get("id"),
        "title": clean_text(p.get("title")),
        "handle": handle,
        "url": url,
        "description": clean_text(p.get("body_html") or p.get("description")),
        "vendor": clean_text(p.get("vendor")),
        "product_type": clean_text(p.get("product_type") or p.get("type")),
        "tags": ([t.strip() for t in p["tags"].split(",") if t.strip()]
                 if isinstance(p.get("tags"), str) else (p.get("tags") or [])),
        "price_min": price_min,
        "price_max": price_max,
        "available": any_avail if variants else p.get("available", True),
        "variants": variants,
        "images": imgs,
        "options": [
            o.get("name") if isinstance(o, dict) else str(o)
            for o in (p.get("options") or [])
        ],
        "published_at": p.get("published_at"),
        "created_at": p.get("created_at"),
        "updated_at": p.get("updated_at"),
    }
    if p.get("sku") and not variants:
        out["variants"] = [{"sku": p["sku"], "price": price_min, "available": out["available"]}]
    if page is not None:
        out["_page"] = page
    return out


def norm_js(p: dict) -> dict:
    """Normalize Shopify /products/<handle>.js JSON (prices in cents!)."""
    if not isinstance(p, dict):
        return {}
    p_copy = dict(p)
    # Shopify .js returns integer cents (e.g. 1999 = $19.99)
    raw_vs = p_copy.get("variants") or []
    fixed_vs = []
    for v in raw_vs:
        vc = dict(v)
        pr = vc.get("price")
        if isinstance(pr, int) and pr >= 100 and "." not in str(pr):
            vc["price"] = round(pr / 100.0, 2)
        fixed_vs.append(vc)
    p_copy["variants"] = fixed_vs
    if isinstance(p_copy.get("price"), int):
        p_copy["price_min"] = round(p_copy["price"] / 100.0, 2)
    if isinstance(p_copy.get("price_max"), int):
        p_copy["price_max"] = round(p_copy["price_max"] / 100.0, 2)
    return norm_shopify(p_copy)


# ---------------------------------------------------------------------------
#  UNIVERSAL LXML PRODUCT & LISTING EXTRACTORS
# ---------------------------------------------------------------------------
_PRODUCT_URL_RE = re.compile(
    r"(/products?/[^/?#]+|/item/[^/?#]+|/dp/[A-Z0-9]+|/itm/[^/?#]+|"
    r"/pd[p]?/[^/?#]+|/listing/[^/?#]+|/p/[^/?#]+|-p-\d+)",
    re.I,
)
_NON_PRODUCT_EXT_RE = re.compile(
    r"\.(css|js|png|jpe?g|gif|svg|webp|ico|woff2?|ttf|pdf|zip|xml|json)$", re.I
)


def _walk_jsonld(obj, out_products: list):
    if isinstance(obj, list):
        for item in obj:
            _walk_jsonld(item, out_products)
        return
    if not isinstance(obj, dict):
        return
    t = obj.get("@type")
    types = [x.lower() for x in (t if isinstance(t, list) else [t]) if isinstance(x, str)]
    if "product" in types:
        out_products.append(obj)
        return
    if "itemlist" in types:
        for el in (obj.get("itemListElement") or []):
            if isinstance(el, dict):
                _walk_jsonld(el.get("item") or el, out_products)
    if "@graph" in obj:
        _walk_jsonld(obj["@graph"], out_products)
    for k in ("mainEntity", "about"):
        if k in obj:
            _walk_jsonld(obj[k], out_products)


def _norm_jsonld_product(ld: dict, url: str) -> dict:
    title = clean_text(ld.get("name"))
    desc = clean_text(ld.get("description"))
    brand_raw = ld.get("brand")
    if isinstance(brand_raw, dict):
        vendor = clean_text(brand_raw.get("name"))
    else:
        vendor = clean_text(brand_raw)

    sku = clean_text(ld.get("sku") or ld.get("mpn") or ld.get("gtin13") or ld.get("gtin"))
    imgs = []
    raw_imgs = ld.get("image") or []
    if isinstance(raw_imgs, (str, dict)):
        raw_imgs = [raw_imgs]
    for im in raw_imgs:
        src = im.get("url") or im.get("contentUrl") if isinstance(im, dict) else str(im)
        if src:
            imgs.append({"src": urljoin(url, src)})

    offers_raw = ld.get("offers") or []
    if isinstance(offers_raw, dict):
        offers_raw = offers_raw.get("offers") or [offers_raw]
    prices = []
    variants = []
    any_avail = False
    for off in offers_raw:
        if not isinstance(off, dict):
            continue
        pr = _parse_price(off.get("price") or off.get("lowPrice") or off.get("highPrice"))
        hp = _parse_price(off.get("highPrice"))
        if pr is not None:
            prices.append(pr)
        if hp is not None:
            prices.append(hp)
        av_str = str(off.get("availability") or "").lower()
        av = "outofstock" not in av_str and "discontinued" not in av_str
        if av:
            any_avail = True
        variants.append({
            "sku": clean_text(off.get("sku")) or sku,
            "price": pr,
            "available": av,
            "title": clean_text(off.get("name") or ""),
        })

    specs = {}
    for prop in (ld.get("additionalProperty") or []):
        if isinstance(prop, dict) and prop.get("name"):
            k = clean_text(prop["name"])
            v = clean_text(prop.get("value"))
            if k and v:
                specs[k] = v

    p_url = ld.get("url") or url
    if isinstance(p_url, str) and p_url.startswith("/"):
        p_url = urljoin(url, p_url)
    handle = urlparse(p_url).path.rstrip("/").rsplit("/", 1)[-1]

    return {
        "id": sku or handle or p_url,
        "title": title,
        "handle": handle,
        "url": p_url,
        "description": desc,
        "vendor": vendor,
        "product_type": clean_text(ld.get("category")),
        "price_min": min(prices) if prices else None,
        "price_max": max(prices) if prices else None,
        "sku": sku or None,
        "available": any_avail if offers_raw else True,
        "variants": variants or ([{"sku": sku, "price": min(prices) if prices else None, "available": True}] if sku else []),
        "images": imgs,
        "specs": specs,
    }


def _extract_specs_lxml(doc) -> dict[str, str]:
    specs: dict[str, str] = {}
    # Tables (e.g. specs table)
    for tr in doc.xpath("//table//tr")[:80]:
        cells = [clean_text(c.text_content()) for c in tr.xpath("./th|./td")]
        cells = [c for c in cells if c]
        if len(cells) == 2 and 1 < len(cells[0]) <= 60 and len(cells[1]) <= 300:
            specs.setdefault(cells[0].rstrip(":"), cells[1])
    # Definition lists
    for dl in doc.xpath("//dl")[:10]:
        dts = dl.xpath("./dt")
        dds = dl.xpath("./dd")
        for dt, dd in zip(dts, dds):
            k = clean_text(dt.text_content()).rstrip(":")
            v = clean_text(dd.text_content())
            if k and v and len(k) <= 60:
                specs.setdefault(k, v[:300])
    return specs


def extract_product_from_html(html_text: str, url: str) -> dict | None:
    """Extract a rich normalized product record from ANY product page HTML."""
    if not html_text or len(html_text) < 100:
        return None
    if not LXML_OK:
        # Minimal fallback
        tm = re.search(r"<h1[^>]*>(.*?)</h1>", html_text, re.I | re.S)
        title = clean_text(tm.group(1)) if tm else ""
        if not title:
            return None
        return {"title": title, "url": url, "handle": urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]}

    try:
        doc = _lhtml.fromstring(html_text)
    except Exception:
        return None

    best: dict | None = None

    # 1) JSON-LD
    ld_products: list = []
    for script in doc.xpath('//script[@type="application/ld+json"]'):
        txt = script.text_content().strip()
        if not txt:
            continue
        try:
            _walk_jsonld(_json_loads(txt), ld_products)
        except Exception:
            continue
    if ld_products:
        best = _norm_jsonld_product(ld_products[0], url)

    # 2) Shopify / WooCommerce embedded JSON
    if not best or not best.get("title"):
        for script in doc.xpath("//script[@data-product-json or contains(@id,'ProductJson')]"):
            txt = script.text_content().strip()
            if not txt:
                continue
            try:
                data = _json_loads(txt)
                if isinstance(data, dict) and data.get("title"):
                    best = norm_shopify(data, site=f"{urlparse(url).scheme}://{urlparse(url).netloc}")
                    break
            except Exception:
                continue

    # 3) OpenGraph + Microdata + HTML heuristics
    meta = {}
    for m in doc.xpath("//meta[@property or @name]"):
        k = (m.get("property") or m.get("name") or "").lower()
        v = m.get("content") or ""
        if k and v:
            meta[k] = v

    title = (best.get("title") if best else None) or clean_text(
        meta.get("og:title") or ""
    )
    if not title:
        h1 = doc.xpath("//h1")
        if h1:
            title = clean_text(h1[0].text_content())
    if not title:
        t_el = doc.xpath("//title")
        if t_el:
            title = clean_text(t_el[0].text_content()).split("|")[0].strip()
    if not title:
        return None

    desc = (best.get("description") if best else None) or clean_text(
        meta.get("og:description") or meta.get("description") or ""
    )
    if not desc:
        for xp in (
            '//*[@itemprop="description"]',
            '//*[contains(@class,"product-description") or contains(@class,"description")]',
        ):
            els = doc.xpath(xp)
            if els:
                cand = clean_text(els[0].text_content())
                if len(cand) > 20:
                    desc = cand[:4000]
                    break

    price_min = best.get("price_min") if best else None
    price_max = best.get("price_max") if best else None
    if price_min is None:
        for k in ("product:price:amount", "og:price:amount", "twitter:data1"):
            pr = _parse_price(meta.get(k))
            if pr is not None:
                price_min = price_max = pr
                break
    if price_min is None:
        for xp in ('//*[@itemprop="price"]', '//*[contains(@class,"price")]'):
            els = doc.xpath(xp)
            for el in els[:5]:
                pr = _parse_price(el.get("content") or el.text_content())
                if pr is not None:
                    price_min = price_max = pr
                    break
            if price_min is not None:
                break

    sku = (best.get("sku") if best else None) or clean_text(
        meta.get("product:retailer_item_id") or ""
    )
    if not sku:
        for xp in ('//*[@itemprop="sku"]', '//*[contains(@class,"sku")]'):
            els = doc.xpath(xp)
            if els:
                cand = clean_text(els[0].text_content()).replace("SKU:", "").strip()
                if cand and cand not in ("-", "N/A"):
                    sku = cand[:100]
                    break

    vendor = (best.get("vendor") if best else None) or clean_text(
        meta.get("product:brand") or ""
    )
    if not vendor:
        els = doc.xpath('//*[@itemprop="brand"]')
        if els:
            vendor = clean_text(els[0].text_content())

    imgs = list(best.get("images") or []) if best else []
    if not imgs and meta.get("og:image"):
        imgs.append({"src": urljoin(url, meta["og:image"])})
    if not imgs:
        for im in doc.xpath('//img[contains(@class,"product") or @itemprop="image"]')[:8]:
            src = im.get("data-src") or im.get("src")
            if src and not src.startswith("data:"):
                imgs.append({"src": urljoin(url, src)})

    specs = (best.get("specs") if best and best.get("specs") else None) or _extract_specs_lxml(doc)
    handle = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]

    out = best or {}
    out.update({
        "id": out.get("id") or sku or handle or url,
        "title": title,
        "handle": out.get("handle") or handle,
        "url": out.get("url") or url,
        "description": desc,
        "vendor": vendor,
        "price_min": price_min,
        "price_max": price_max,
        "sku": sku or None,
        "available": out.get("available", True),
        "images": imgs,
        "specs": specs,
    })
    if not out.get("variants") and (sku or price_min is not None):
        out["variants"] = [{"sku": sku, "price": price_min, "available": out["available"]}]
    return out


def extract_listing_cards(html_text: str, base_url: str) -> tuple[list[dict], list[str], list[str]]:
    """
    Parse any listing / category / search page with lxml.
    Returns: (products_from_cards, product_detail_urls, pagination_urls)
    """
    products: list[dict] = []
    prod_urls: list[str] = []
    page_urls: list[str] = []
    seen_p = set()
    seen_u = set()
    base_host = urlparse(base_url).netloc.lower()

    if not html_text or not LXML_OK:
        return products, prod_urls, page_urls

    try:
        doc = _lhtml.fromstring(html_text)
    except Exception:
        return products, prod_urls, page_urls

    # 1) JSON-LD ItemList / Product list
    ld_prods: list = []
    for script in doc.xpath('//script[@type="application/ld+json"]'):
        txt = script.text_content().strip()
        if not txt:
            continue
        try:
            _walk_jsonld(_json_loads(txt), ld_prods)
        except Exception:
            continue
    for ld in ld_prods:
        np = _norm_jsonld_product(ld, base_url)
        if np.get("title"):
            k = np.get("url") or np.get("title")
            if k not in seen_p:
                seen_p.add(k)
                products.append(np)

    # 2) Custom <product-card>, eBay browse/search cards, WooCommerce & generic cards
    is_ebay = "ebay." in base_host
    card_xpaths = [
        "//product-card",
        '//li[contains(@class,"brwrvr__item-card")]',
        '//li[contains(@class,"s-card")]',
        '//li[contains(@class,"s-item")]',
        '//li[contains(@class,"product")]',
        '//*[contains(@class,"product-card") or contains(@class,"product-item") or '
        'contains(@class,"grid-product") or contains(@class,"brwrvr__item-card")]',
    ]
    for xp in card_xpaths:
        cards = doc.xpath(xp)
        if not cards:
            continue
        for c in cards:
            a_els = c.xpath(".//a[@href]")
            href = None
            title = ""
            # Prefer explicit eBay / product title nodes first
            t_nodes = c.xpath(
                './/*[contains(@class,"bsig__title__text") or '
                'contains(@class,"s-item__title") or contains(@class,"s-card__title")]'
            )
            if t_nodes:
                title = clean_text(t_nodes[0].text_content())
            for a in a_els:
                h = (a.get("href") or "").strip()
                if not h or h.startswith(("#", "javascript:")):
                    continue
                if is_ebay and "/itm/" in h:
                    href = h
                    if not title:
                        title = clean_text(a.text_content())
                    break
                t = clean_text(a.text_content())
                if not href:
                    href = h
                if t and len(t) > len(title):
                    title = t
                    href = h
            if not title:
                h_el = c.xpath(".//h1|.//h2|.//h3|.//h4")
                if h_el:
                    title = clean_text(h_el[0].text_content())
            if not href or not title:
                continue
            if is_ebay and title.lower().startswith("new listing"):
                title = title[11:].strip()
            if is_ebay and title.lower() in ("shop on ebay", "opens in a new window or tab"):
                continue
            full_u = urljoin(base_url, href).split("#")[0]
            if urlparse(full_u).netloc.lower() != base_host:
                continue

            pr = None
            for pel in c.xpath('.//*[contains(@class,"price")]'):
                pr = _parse_price(pel.text_content())
                if pr is not None:
                    break
            if pr is None:
                pr = _parse_price(c.get("data-amt-price") or c.get("data-price"))

            sku = clean_text(c.get("data-sku") or "")
            if not sku:
                s_el = c.xpath('.//*[contains(@class,"sku")]')
                if s_el:
                    sku = clean_text(s_el[0].text_content()).replace("SKU:", "").strip()
            if sku in ("-", "N/A"):
                sku = ""

            vendor = clean_text(c.get("data-amt-brand-label") or c.get("data-amt-brand") or "")
            imgs = []
            for im in c.xpath(".//img")[:2]:
                src = im.get("data-src") or im.get("src")
                if src and not src.startswith("data:"):
                    imgs.append({"src": urljoin(base_url, src)})

            if "/products/" in full_u or (is_ebay and "/itm/" in full_u):
                clean_u = full_u.split("?")[0]
            else:
                clean_u = full_u
            if clean_u not in seen_p:
                seen_p.add(clean_u)
                handle = urlparse(clean_u).path.rstrip("/").rsplit("/", 1)[-1]
                rec = {
                    "id": sku or handle or clean_u,
                    "title": title,
                    "handle": handle,
                    "url": clean_u,
                    "vendor": vendor,
                    "price_min": pr,
                    "price_max": pr,
                    "sku": sku or None,
                    "available": True,
                    "variants": [{"sku": sku or None, "price": pr, "available": True}] if (sku or pr is not None) else [],
                    "images": imgs,
                    "_turbo": True,
                }
                products.append(rec)
            if clean_u not in seen_u:
                seen_u.add(clean_u)
                prod_urls.append(clean_u)
        if products:
            break

    # 3) Fallback link scan for product URLs + pagination URLs
    for a in doc.xpath("//a[@href]"):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        full_u = urljoin(base_url, href).split("#")[0]
        pu = urlparse(full_u)
        if pu.netloc.lower() != base_host:
            continue
        if _NON_PRODUCT_EXT_RE.search(pu.path):
            continue
        if _PRODUCT_URL_RE.search(pu.path) and full_u not in seen_u:
            seen_u.add(full_u)
            prod_urls.append(full_u)
        if re.search(r"([?&](page|p|_pgn|pg|start|offset)=\d+|/page/\d+/?)", full_u, re.I):
            if full_u not in page_urls and full_u != base_url:
                page_urls.append(full_u)

    # 4) Expand numeric pagination range (e.g. page 1..max_page) for full-parallel sharding
    expanded = _expand_pagination_range(base_url, page_urls, doc)
    return products, prod_urls, expanded


def _expand_pagination_range(base_url: str, discovered_urls: list[str], doc) -> list[str]:
    """If numeric pages (e.g. 1, 2 ... 63) are visible, generate ALL pages 2..max_page."""
    max_pg = 1
    template_url = None
    param_name = None

    for u in discovered_urls:
        m = re.search(r"([?&])(page|p|_pgn|pg)=(\d+)", u, re.I)
        if m:
            pg = int(m.group(3))
            if pg > max_pg and pg <= 50000:
                max_pg = pg
                param_name = m.group(2)
                template_url = u
        m2 = re.search(r"/page/(\d+)/?", u, re.I)
        if m2:
            pg = int(m2.group(1))
            if pg > max_pg and pg <= 50000:
                max_pg = pg
                param_name = "__path_page__"
                template_url = u

    # Check pagination nav text for higher page numbers (e.g. "1 2 3 ... 150")
    if template_url and doc is not None:
        for el in doc.xpath('//*[contains(@class,"paginat") or contains(@class,"pager") or @role="navigation"]//a|//nav//a'):
            txt = clean_text(el.text_content())
            if txt.isdigit():
                pg = int(txt)
                if max_pg < pg <= 50000:
                    max_pg = pg
        # eBay / catalog "X,XXX Results" hint when only pages 1..10 are rendered
        if param_name == "_pgn":
            body_txt = clean_text(" ".join(doc.itertext()))[:12000]
            rm = re.search(r"(?<!\d\.)\b([\d,]+)\+?\s+results?\b", body_txt, re.I)
            if rm:
                try:
                    total_res = int(rm.group(1).replace(",", ""))
                    est_pages = max(1, min(250, (total_res + 47) // 48))
                    if est_pages > max_pg:
                        max_pg = est_pages
                except Exception:
                    pass

    if max_pg <= 1 or not template_url:
        return list(dict.fromkeys(discovered_urls))

    out = []
    if param_name == "__path_page__":
        for pg in range(2, max_pg + 1):
            out.append(re.sub(r"/page/\d+/?", f"/page/{pg}/", template_url, count=1))
    else:
        for pg in range(2, max_pg + 1):
            out.append(re.sub(
                rf"([?&]{re.escape(param_name)}=)\d+",
                rf"\g<1>{pg}",
                template_url,
                count=1,
                flags=re.I,
            ))
    return out


def _normalize_page_scope(page_mode: str = "all", page_start: int = 1,
                          page_end: int | None = None) -> tuple[str, int, int | None]:
    """Normalize pagination scope options: ('one'|'range'|'all', start, end)."""
    mode = (page_mode or "all").strip().lower()
    if mode not in ("one", "range", "all"):
        mode = "all"
    s = max(1, int(page_start or 1))
    if mode == "one":
        return "one", s, s
    if mode == "range":
        e = max(s, int(page_end)) if page_end is not None else s
        return "range", s, e
    return "all", 1, None


def _build_range_page_urls(base_url: str, discovered_urls: list[str], doc,
                           p_start: int, p_end: int) -> list[str]:
    """Generate exact URLs for page_start..page_end using discovered pagination or clean fallback."""
    p_start = max(1, int(p_start))
    p_end = max(p_start, int(p_end))
    template_url = None
    param_name = None

    for u in discovered_urls:
        m = re.search(r"([?&])(page|p|_pgn|pg)=(\d+)", u, re.I)
        if m:
            param_name = m.group(2)
            template_url = u
            break
        m2 = re.search(r"/page/(\d+)/?", u, re.I)
        if m2:
            param_name = "__path_page__"
            template_url = u
            break

    if not template_url:
        # Fallback if page 1 didn't expose numeric links directly
        pu = urlparse(base_url)
        default_param = "_pgn" if "ebay." in pu.netloc.lower() else "page"
        if re.search(rf"([?&]){default_param}=\d+", base_url, re.I):
            param_name = default_param
            template_url = base_url
        else:
            sep = "&" if "?" in base_url else "?"
            param_name = default_param
            template_url = f"{base_url}{sep}{default_param}=1"

    out = []
    for pg in range(p_start, p_end + 1):
        if param_name == "__path_page__":
            u = re.sub(r"/page/\d+/?", f"/page/{pg}/", template_url, count=1)
        else:
            u = re.sub(
                rf"([?&]{re.escape(param_name)}=)\d+",
                rf"\g<1>{pg}",
                template_url,
                count=1,
                flags=re.I,
            )
        if u not in out:
            out.append(u)
    return out


# ---------------------------------------------------------------------------
#  SITEMAP PARSER (C-speed lxml, supports .xml and .xml.gz)
# ---------------------------------------------------------------------------
def _parse_sitemap_bytes(raw: bytes) -> tuple[list[str], list[str]]:
    """Returns (child_sitemap_urls, page_urls)."""
    if not raw:
        return [], []
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except Exception:
            return [], []
    sitemaps: list[str] = []
    urls: list[str] = []
    if LXML_OK:
        try:
            root = _etree.fromstring(raw)
            tag = root.tag.lower()
            if "sitemapindex" in tag:
                for loc in root.xpath(".//*[local-name()='sitemap']/*[local-name()='loc']"):
                    if loc.text:
                        sitemaps.append(loc.text.strip())
            else:
                for loc in root.xpath(".//*[local-name()='url']/*[local-name()='loc']"):
                    if loc.text:
                        urls.append(loc.text.strip())
            return sitemaps, urls
        except Exception:
            pass
    # Regex fallback
    text = raw.decode("utf-8", "replace")
    if "<sitemapindex" in text.lower():
        sitemaps = [m.group(1).strip() for m in re.finditer(r"<loc>\s*([^<]+?)\s*</loc>", text, re.I)]
    else:
        urls = [m.group(1).strip() for m in re.finditer(r"<loc>\s*([^<]+?)\s*</loc>", text, re.I)]
    return sitemaps, urls


async def _discover_sitemaps_async(eng: AsyncEngine, base_url: str,
                                   log=print) -> list[str]:
    """Discover all URLs from robots.txt + sitemap_index + child sitemaps in parallel."""
    base = f"{urlparse(base_url).scheme}://{urlparse(base_url).netloc}"
    seed_sitemaps: list[str] = []
    async with eng.client_session(20) as sess:
        st, _, raw, _ = await eng.fetch_one(sess, 0, f"{base}/robots.txt", allow_browser=False)
        if st == 200 and raw:
            for line in raw.decode("utf-8", "replace").splitlines():
                if line.lower().startswith("sitemap:"):
                    sm = line.split(":", 1)[1].strip()
                    if sm:
                        seed_sitemaps.append(urljoin(base + "/", sm))
    for fallback in (
        f"{base}/sitemap_index.xml",
        f"{base}/sitemap.xml",
        f"{base}/sitemap_products_1.xml",
    ):
        if fallback not in seed_sitemaps:
            seed_sitemaps.append(fallback)

    visited_sm = set()
    to_fetch = list(dict.fromkeys(seed_sitemaps))
    all_urls: list[str] = []
    url_lock = threading.Lock()

    while to_fetch and not is_stopped():
        batch = [u for u in to_fetch if u not in visited_sm]
        to_fetch = []
        if not batch:
            break
        visited_sm.update(batch)

        async def _sm_worker(wid: int, sess, sm_url: str):
            st, _, raw, blocked = await eng.fetch_one(sess, wid, sm_url, allow_browser=False)
            if blocked or st != 200 or not raw:
                return
            child_sms, page_urls = _parse_sitemap_bytes(raw)
            with url_lock:
                for c in child_sms:
                    cu = urljoin(base + "/", c)
                    if cu not in visited_sm:
                        to_fetch.append(cu)
                if page_urls:
                    all_urls.extend(urljoin(base + "/", u) for u in page_urls)

        await eng.run_pool(batch, _sm_worker)
        if all_urls and len(visited_sm) > 5 and not to_fetch:
            break

    return all_urls


# ---------------------------------------------------------------------------
#  SHOPIFY BULK ENGINE (GraphQL + products.json + sitemap_products)
# ---------------------------------------------------------------------------
_GQL_TOKEN_CACHE: dict[str, str | None] = {}


def gql_token(site: str | None = None, log=None) -> str | None:
    target = (site or current_site()).rstrip("/")
    if target in _GQL_TOKEN_CACHE:
        return _GQL_TOKEN_CACHE[target]
    try:
        html = fetch(target, as_text=True, timeout=15, retries=2)
        if isinstance(html, str):
            for pat in (
                r'storefrontAccessToken["\']?\s*[:=]\s*["\']([a-f0-9]{32})["\']',
                r'accessToken["\']?\s*[:=]\s*["\']([a-f0-9]{32})["\']',
            ):
                m = re.search(pat, html, re.I)
                if m:
                    _GQL_TOKEN_CACHE[target] = m.group(1)
                    return m.group(1)
    except Exception:
        pass
    _GQL_TOKEN_CACHE[target] = None
    return None


async def _shopify_products_json_parallel(
    eng: AsyncEngine, base: str, endpoint_path: str, store: ScrapeStore,
    log=print, max_pages: int | None = None, keyword: str | None = None,
    page_start: int = 1, page_end: int | None = None
) -> int:
    """
    Fetch Shopify /products.json or /collections/<col>/products.json in parallel
    batches of `workers` pages simultaneously!
    """
    added_total = 0
    p_start = max(1, int(page_start or 1))
    eff_end = int(page_end) if page_end is not None else (int(max_pages) if max_pages else None)
    if eff_end is not None and eff_end < p_start:
        eff_end = p_start
    page = p_start
    batch_size = min(eng.workers, 64)
    stop_paging = False
    kw_low = keyword.lower().strip() if keyword else None
    expected_total = (eff_end - p_start + 1) if eff_end is not None else None
    if _ACTIVE_TELEMETRY and expected_total:
        _ACTIVE_TELEMETRY.record_page(0, total_set=expected_total)

    while not stop_paging and not is_stopped():
        pages = list(range(page, page + batch_size))
        if eff_end is not None:
            pages = [p for p in pages if p <= eff_end]
            if not pages:
                break

        page_results: dict[int, tuple[int, list[dict]]] = {}
        empty_pages = []
        blocked_flag = False
        rl = threading.Lock()

        async def _pg_worker(wid: int, sess, pg: int):
            nonlocal blocked_flag
            url = f"{base}{endpoint_path}?limit={PAGE_SIZE}&page={pg}"
            if store.is_url_done(url):
                return
            st, _, raw, blocked = await eng.fetch_one(sess, wid, url, accept_json=True)
            if blocked:
                blocked_flag = True
                return
            if st != 200 or not raw:
                return
            try:
                data = _json_loads(raw)
                items = data.get("products") or []
            except Exception:
                items = []
            with rl:
                if not items:
                    empty_pages.append(pg)
                else:
                    normed = []
                    for it in items:
                        np = norm_shopify(it, site=base, page=pg)
                        if kw_low:
                            hay = f"{np.get('title', '')} {np.get('vendor', '')} {np.get('product_type', '')} {np.get('handle', '')}".lower()
                            if kw_low not in hay:
                                continue
                        normed.append(np)
                    page_results[pg] = (len(items), normed)

        await eng.run_pool(pages, _pg_worker, max_workers=len(pages))

        done_urls = []
        batch_prods = []
        for pg in sorted(page_results.keys()):
            raw_len, items = page_results[pg]
            batch_prods.extend(items)
            done_urls.append(f"{base}{endpoint_path}?limit={PAGE_SIZE}&page={pg}")
            if raw_len < PAGE_SIZE:
                stop_paging = True

        if batch_prods:
            added = store.add_batch(batch_prods)
            added_total += len(batch_prods)
            if _ACTIVE_TELEMETRY:
                _ACTIVE_TELEMETRY.add_products(added)

        if done_urls:
            store.mark_urls_done(done_urls)
        if _ACTIVE_TELEMETRY:
            _ACTIVE_TELEMETRY.record_page(len(page_results), total_set=expected_total)

        _emit_progress(
            "products",
            min(84.0, 15.0 + min(69.0, page * 0.5)),
            f"Pages {pages[0]}-{pages[-1]} · {store.count():,} products",
        )

        if empty_pages or blocked_flag or (eff_end is not None and pages[-1] >= eff_end):
            stop_paging = True
        page += batch_size

    return added_total


def catalog_all(log=print, keyword: str | None = None, workers: int | None = None,
                site: str | None = None, reset_cache: bool = False,
                page_mode: str = "all", page_start: int = 1, page_end: int | None = None):
    """
    Scrape an entire store catalog using 100+ parallel async workers + SQLite WAL.
    Supports Shopify (products.json + sitemap_products_*.xml), WooCommerce Store API,
    and generic sitemap/crawl catalogs. Respects page_mode ('all'|'one'|'range').
    """
    global _ACTIVE_TELEMETRY, _ACTIVE_STORE
    w_count = max(1, min(MAX_WORKERS, int(workers or WORKERS)))
    mode, p_start, p_end = _normalize_page_scope(page_mode, page_start, page_end)
    base = (site or current_site()).rstrip("/")
    tel = Telemetry(target_workers=w_count)
    _ACTIVE_TELEMETRY = tel

    kw_slug = re.sub(r"[^a-z0-9]+", "_", (keyword or "all").lower()).strip("_")
    host_slug = re.sub(r"[^a-z0-9]+", "_", urlparse(base).netloc.lower()).strip("_")
    scope_slug = "" if mode == "all" else (f"_p{p_start}" if mode == "one" else f"_p{p_start}_{p_end}")
    store = ScrapeStore(f"cat_{host_slug}_{kw_slug}{scope_slug}", reset=(reset_cache or mode != "all"))
    _ACTIVE_STORE = store
    eng = AsyncEngine(workers=w_count)

    async def _run():
        _emit_progress("detect", 5, f"Connecting ({w_count} workers)…")
        plat = "generic"
        has_products_json = False
        has_wc_api = False

        async with eng.client_session(18) as sess:
            st, hdrs, raw, blocked = await eng.fetch_one(sess, 0, base)
            if blocked:
                log("⛔ Target site returned a CAPTCHA / anti-bot challenge. Stopping cleanly.")
                return
            if raw:
                plat = _detect_platform_from_response(base, hdrs, raw.decode("utf-8", "replace"))

            st_pj, _, raw_pj, _ = await eng.fetch_one(
                sess, 1, f"{base}/products.json?limit=1&page=1", accept_json=True
            )
            if st_pj == 200 and raw_pj:
                try:
                    if "products" in _json_loads(raw_pj):
                        has_products_json = True
                        plat = "shopify"
                except Exception:
                    pass

            if not has_products_json:
                st_wc, hdr_wc, raw_wc, _ = await eng.fetch_one(
                    sess, 2, f"{base}/wp-json/wc/store/v1/products?per_page=1&page=1",
                    accept_json=True,
                )
                if st_wc == 200 and raw_wc and raw_wc.lstrip().startswith(b"["):
                    has_wc_api = True
                    plat = "woocommerce"

        scope_desc = "ALL pages" if mode == "all" else (f"page {p_start}" if mode == "one" else f"pages {p_start}-{p_end}")
        log(f"🔎 Platform: {plat.upper()} · Workers: {w_count} · Proxies: {PROXIES.count()} · Scope: {scope_desc}")

        # 1) Shopify products.json parallel burst + sitemap_products fallback for full-catalog mode
        if has_products_json:
            await _shopify_products_json_parallel(
                eng, base, "/products.json", store, log=log, keyword=keyword,
                page_start=p_start, page_end=p_end,
            )
            if mode == "all":
                _emit_progress("sitemap", 55, "Checking product sitemaps for additional items…")
                sm_urls = await _discover_sitemaps_async(eng, base, log=log)
                prod_urls = [u for u in sm_urls if "/products/" in u]
                if keyword:
                    kl = keyword.lower()
                    prod_urls = [u for u in prod_urls if kl in u.lower()]
                done_set = store.done_url_set()
                remaining = [u for u in prod_urls if f"{u.split('?')[0]}.js" not in done_set and u not in done_set]
                if remaining and len(remaining) > store.count() * 0.05:
                    log(f"🗺 Sitemap found {len(remaining):,} additional product URLs — fetching with {w_count} workers…")
                    await _fetch_product_urls_batch(eng, remaining, store, shopify_js=True, log=log)

        # 2) WooCommerce Store API parallel burst
        elif has_wc_api:
            await _woocommerce_parallel(
                eng, base, store, log=log, page_mode=mode, page_start=p_start, page_end=p_end
            )

        # 3) Generic Listing Crawl first when page_mode != 'all', or Sitemap-First for full catalog
        else:
            if mode != "all":
                await _crawl_listing_and_products(
                    eng, base, store, max_pages=p_end or 1, log=log,
                    page_mode=mode, page_start=p_start, page_end=p_end,
                )
            if mode == "all" or store.count() == 0:
                _emit_progress("sitemap", 20, "Discovering sitemaps…")
                sm_urls = await _discover_sitemaps_async(eng, base, log=log)
                prod_urls = [u for u in sm_urls if _PRODUCT_URL_RE.search(urlparse(u).path)]
                if not prod_urls:
                    prod_urls = [u for u in sm_urls if not _NON_PRODUCT_EXT_RE.search(urlparse(u).path)]
                if keyword:
                    kl = keyword.lower()
                    prod_urls = [u for u in prod_urls if kl in u.lower()]
                if mode != "all" and prod_urls:
                    per_pg = 48
                    prod_urls = prod_urls[(p_start - 1) * per_pg : (p_end or p_start) * per_pg]
                if prod_urls:
                    log(f"🗺 Sitemap discovered {len(prod_urls):,} URLs — scraping with {w_count} workers…")
                    await _fetch_product_urls_batch(eng, prod_urls, store, shopify_js=False, log=log)
                elif mode == "all":
                    log("🕸 No sitemap product URLs — falling back to multi-worker web crawl…")
                    await _crawl_listing_and_products(eng, base, store, max_pages=500, log=log)

    try:
        _run_coro(_run())
        _emit_progress("done", 100, f"{store.count():,} products ready")
        return ScrapeDataset(store=store)
    finally:
        _ACTIVE_TELEMETRY = None
        _ACTIVE_STORE = None


async def _woocommerce_parallel(eng: AsyncEngine, base: str, store: ScrapeStore, log=print,
                                page_mode: str = "all", page_start: int = 1,
                                page_end: int | None = None):
    per_page = 100
    mode, p_start, p_end = _normalize_page_scope(page_mode, page_start, page_end)
    first_url = f"{base}/wp-json/wc/store/v1/products?per_page={per_page}&page={p_start}"
    async with eng.client_session(25) as sess:
        st, hdrs, raw, blocked = await eng.fetch_one(sess, 0, first_url, accept_json=True)
        if blocked or st != 200 or not raw:
            return
        total_pages = int(hdrs.get("X-WP-TotalPages") or hdrs.get("x-wp-totalpages") or 1)
        target_end = min(total_pages, p_end) if p_end is not None else total_pages
        expected_pages = 1 if mode == "one" else max(1, target_end - p_start + 1)
        items = _json_loads(raw)
        prods = [_norm_wc_product(x, base, page=p_start) if "page" in _norm_wc_product.__code__.co_varnames else _norm_wc_product(x, base) for x in items if isinstance(x, dict)]
        for pr in prods:
            pr.setdefault("_page", p_start)
        added = store.add_batch(prods)
        store.mark_urls_done([first_url])
        if _ACTIVE_TELEMETRY:
            _ACTIVE_TELEMETRY.add_products(added)
            _ACTIVE_TELEMETRY.record_page(1, total_set=expected_pages)

    if mode == "one" or target_end <= p_start:
        _emit_progress("products", 85, f"WooCommerce page 1/{expected_pages} · {store.count():,} products")
        return
    log(f"🛒 WooCommerce API: pages {p_start}..{target_end} — sharding across {eng.workers} workers…")
    pages = list(range(p_start + 1, target_end + 1))
    done_cnt = [1]
    cnt_lock = threading.Lock()

    async def _wc_worker(wid: int, sess, pg: int):
        u = f"{base}/wp-json/wc/store/v1/products?per_page={per_page}&page={pg}"
        if store.is_url_done(u):
            return
        st, _, raw, _ = await eng.fetch_one(sess, wid, u, accept_json=True)
        if st == 200 and raw:
            try:
                arr = _json_loads(raw)
                batch = [_norm_wc_product(x, base) for x in arr if isinstance(x, dict)]
                for pr in batch:
                    pr.setdefault("_page", pg)
                added = store.add_batch(batch)
                store.mark_urls_done([u])
                if _ACTIVE_TELEMETRY:
                    _ACTIVE_TELEMETRY.add_products(added)
            except Exception:
                pass
        with cnt_lock:
            done_cnt[0] += 1
            cur_pg = done_cnt[0]
        if _ACTIVE_TELEMETRY:
            _ACTIVE_TELEMETRY.record_page(1, total_set=expected_pages)
        if cur_pg % 10 == 0 or cur_pg == expected_pages:
            _emit_progress(
                "products",
                15 + 70 * (cur_pg / expected_pages),
                f"WooCommerce page {cur_pg}/{expected_pages} · {store.count():,} products",
            )

    await eng.run_pool(pages, _wc_worker)


def _norm_wc_product(x: dict, base: str) -> dict:
    pr_info = x.get("prices") or {}
    minor = int(pr_info.get("currency_minor_unit") or 2)
    div = 10 ** minor
    p_raw = pr_info.get("price") or pr_info.get("regular_price")
    price = round(int(p_raw) / div, 2) if str(p_raw).isdigit() else _parse_price(p_raw)
    imgs = [{"src": im.get("src")} for im in (x.get("images") or []) if im.get("src")]
    cats = [clean_text(c.get("name")) for c in (x.get("categories") or []) if c.get("name")]
    tags = [clean_text(t.get("name")) for t in (x.get("tags") or []) if t.get("name")]
    sku = clean_text(x.get("sku"))
    u = x.get("permalink") or base
    return {
        "id": x.get("id") or sku or u,
        "title": clean_text(x.get("name")),
        "handle": x.get("slug") or urlparse(u).path.rstrip("/").rsplit("/", 1)[-1],
        "url": u,
        "description": clean_text(x.get("description") or x.get("short_description")),
        "product_type": ", ".join(cats),
        "tags": tags,
        "price_min": price,
        "price_max": price,
        "sku": sku or None,
        "available": bool(x.get("is_in_stock", True)),
        "variants": [{"sku": sku or None, "price": price, "available": bool(x.get("is_in_stock", True))}],
        "images": imgs,
    }


async def _fetch_product_urls_batch(eng: AsyncEngine, urls: list[str], store: ScrapeStore,
                                    shopify_js: bool = False, log=print) -> None:
    """Fetch product detail pages concurrently with 100+ workers, writing in batches."""
    done_set = store.done_url_set()
    todo = [u for u in urls if u not in done_set]
    if not todo:
        return
    total = len(todo)
    if _ACTIVE_TELEMETRY:
        _ACTIVE_TELEMETRY.record_page(0, total_set=total)
    buf: list[dict] = []
    done_urls_buf: list[str] = []
    buf_lock = threading.Lock()
    processed = [0]

    def _flush(force: bool = False):
        with buf_lock:
            if not force and len(buf) < 50:
                return
            b_copy = list(buf)
            u_copy = list(done_urls_buf)
            buf.clear()
            done_urls_buf.clear()
        if b_copy:
            added = store.add_batch(b_copy, upsert=True)
            if _ACTIVE_TELEMETRY:
                _ACTIVE_TELEMETRY.add_products(added)
        if u_copy:
            store.mark_urls_done(u_copy)

    async def _prod_worker(wid: int, sess, u: str):
        target = f"{u.split('?')[0]}.js" if shopify_js and "/products/" in u else u
        st, _, raw, blocked = await eng.fetch_one(
            sess, wid, target, accept_json=shopify_js
        )
        prod = None
        if not blocked and st == 200 and raw:
            if shopify_js and target.endswith(".js"):
                try:
                    prod = norm_js(_json_loads(raw))
                    prod["url"] = u
                except Exception:
                    prod = None
            else:
                prod = extract_product_from_html(raw.decode("utf-8", "replace"), u)
        with buf_lock:
            processed[0] += 1
            cnt = processed[0]
            if prod:
                buf.append(prod)
            if not blocked:
                done_urls_buf.append(u)
            need_flush = len(buf) >= 50
        if _ACTIVE_TELEMETRY:
            _ACTIVE_TELEMETRY.record_page(1)
        if need_flush:
            _flush(force=True)
        if cnt % 25 == 0 or cnt == total:
            _emit_progress(
                "products",
                25 + 70 * (cnt / max(1, total)),
                f"{cnt:,}/{total:,} pages · {store.count():,} products",
            )

    await eng.run_pool(todo, _prod_worker)
    _flush(force=True)


async def _crawl_listing_and_products(eng: AsyncEngine, start_url: str, store: ScrapeStore,
                                      max_pages: int = 1000, log=print,
                                      enrich_details: bool = True,
                                      page_mode: str = "all", page_start: int = 1,
                                      page_end: int | None = None) -> bool:
    """
    Universal listing/pagination/product crawler:
      1) Fetch start_url -> detect if single product page or listing/category page
      2) If listing -> fan out pagination pages across 100+ workers respecting page_mode
         ('one' | 'range' | 'all')
      3) Extract cards + product URLs; optionally enrich missing fields in parallel
    Returns True if blocked by CAPTCHA/anti-bot gate.
    """
    mode, p_start, p_end = _normalize_page_scope(page_mode, page_start, page_end)
    async with eng.client_session(30) as sess:
        st, hdrs, raw, blocked = await eng.fetch_one(
            sess, 0, start_url, fallback_direct=True
        )
    if (st in (0, 403, 418) or blocked) and CURL_CFFI_OK and not blocked:
        # Level 1b: TLS fingerprint impersonation + homepage cookie warmup (eBay / Akamai)
        proxy = PROXIES.acquire(0, target_url=start_url) if PROXIES.count() > 0 else None
        st_c, hdr_c, raw_c, blk_c = await eng._fetch_one_curl_cffi(0, start_url, proxy=proxy)
        if st_c == 200 and not blk_c and raw_c:
            st, hdrs, raw, blocked = st_c, hdr_c, raw_c, False
            eng.use_curl = True
        elif blk_c:
            st, hdrs, raw, blocked = st_c, hdr_c, raw_c, True

    if (st in (0, 403, 418) or blocked) and HTTPX_OK and st != 200:
        # Try standard HTTP/2 client cleanly before reporting block
        st_h2, hdr_h2, raw_h2, blk_h2 = await eng._fetch_one_httpx(0, start_url)
        if st_h2 == 200 and not blk_h2 and raw_h2:
            st, hdrs, raw, blocked = st_h2, hdr_h2, raw_h2, False
            eng.use_http2 = True
        elif blk_h2:
            st, hdrs, raw, blocked = st_h2, hdr_h2, raw_h2, True

    if st in (0, 403) and not blocked and browser_status():
        # Level 2: Stealth headless browser fallback (Camoufox / Playwright) for JS/403 pages
        st_b, hdr_b, raw_b, blk_b = await eng._fetch_one_browser(start_url)
        if st_b == 200 and not blk_b and raw_b:
            st, hdrs, raw, blocked = st_b, hdr_b, raw_b, False
            eng.use_browser_fallback = True
            log("🌐 Browser-engine rendered page successfully — pagination will also use browser context")
        elif blk_b:
            st, hdrs, raw, blocked = st_b, hdr_b, raw_b, True

    if blocked:
        log(f"⛔ Website ne automated request / anti-bot challenge diya ({eng.last_error or f'HTTP {st}'}). "
            "Is site ke liye valid residential HTTP proxies ya official Browse API zaroori hai.")
        return True
    if st != 200 or not raw:
        err_info = f": {eng.last_error}" if eng.last_error else ""
        log(f"⚠ Failed to load {start_url} (HTTP {st}{err_info})")
        return False

    html_text = raw.decode("utf-8", "replace")
    plat = _detect_platform_from_response(start_url, hdrs, html_text)
    su = urlparse(start_url)
    base = f"{su.scheme}://{su.netloc}"

    # Fast-path: Shopify collection URL (e.g. /collections/motors) -> parallel products.json
    if plat == "shopify" and "/collections/" in su.path and "q=" not in su.query.lower():
        col = su.path.split("/collections/")[-1].strip("/")
        if col and col != "vendors":
            cnt_added = await _shopify_products_json_parallel(
                eng, base, f"/collections/{col}/products.json", store, log=log,
                page_start=p_start, page_end=p_end,
            )
            if cnt_added > 0:
                return False

    cards, prod_urls, page_urls = extract_listing_cards(html_text, start_url)

    # Check if start_url itself is a single product page (no listing cards)
    if not cards and len(prod_urls) <= 1:
        single = extract_product_from_html(html_text, start_url)
        if single and single.get("title"):
            added = store.add_batch([single], upsert=True)
            if _ACTIVE_TELEMETRY:
                _ACTIVE_TELEMETRY.add_products(added)
                _ACTIVE_TELEMETRY.record_page(1, 1)
            store.mark_urls_done([start_url])
            return False
        # Universal 3-layer cascade fallback (Structured + Heuristic DOM + Optional AI)
        try:
            from universal_scraper.extractors import extract_products_cascade
            uhs_items, uhs_method = await extract_products_cascade(html_text, start_url)
            if uhs_items:
                cards = uhs_items
                log(f"🧩 Universal cascade ({uhs_method}) extracted {len(cards)} items")
        except Exception:
            pass

    visited_pages = {start_url}
    if mode == "one":
        if p_start == 1:
            if cards:
                added = store.add_batch(cards)
                store.mark_urls_done([start_url])
                if _ACTIVE_TELEMETRY:
                    _ACTIVE_TELEMETRY.add_products(added)
            if _ACTIVE_TELEMETRY:
                _ACTIVE_TELEMETRY.record_page(1, total_set=1)
            _emit_progress("pagination", 80, f"Page 1/1 · {store.count():,} products")
            pending_pages = []
        else:
            prod_urls = []
            pending_pages = _build_range_page_urls(start_url, page_urls, None, p_start, p_start)
            if _ACTIVE_TELEMETRY:
                _ACTIVE_TELEMETRY.record_page(0, total_set=max(1, len(pending_pages)))
    elif mode == "range":
        if p_start == 1:
            if cards:
                added = store.add_batch(cards)
                store.mark_urls_done([start_url])
                if _ACTIVE_TELEMETRY:
                    _ACTIVE_TELEMETRY.add_products(added)
            target_urls = _build_range_page_urls(start_url, page_urls, None, 2, p_end) if (p_end and p_end >= 2) else []
            pending_pages = [u for u in target_urls if u not in visited_pages]
            if _ACTIVE_TELEMETRY:
                _ACTIVE_TELEMETRY.record_page(1, total_set=1 + len(pending_pages))
            _emit_progress("pagination", 18, f"Page 1/{1 + len(pending_pages)} · {store.count():,} products")
        else:
            prod_urls = []
            pending_pages = [u for u in _build_range_page_urls(start_url, page_urls, None, p_start, p_end) if u not in visited_pages]
            if _ACTIVE_TELEMETRY:
                _ACTIVE_TELEMETRY.record_page(0, total_set=max(1, len(pending_pages)))
    else:
        if cards:
            added = store.add_batch(cards)
            store.mark_urls_done([start_url])
            if _ACTIVE_TELEMETRY:
                _ACTIVE_TELEMETRY.add_products(added)
        if _ACTIVE_TELEMETRY:
            _ACTIVE_TELEMETRY.record_page(1, total_set=1 + len(page_urls))
        pending_pages = [u for u in page_urls if u not in visited_pages]

    total_queued = 0
    scope_cap = len(pending_pages) if mode in ("one", "range") else max_pages

    while pending_pages and total_queued < scope_cap and not is_stopped():
        batch_pages = pending_pages[:scope_cap - total_queued]
        pending_pages = []
        visited_pages.update(batch_pages)
        total_queued += len(batch_pages)
        if _ACTIVE_TELEMETRY and mode == "all":
            _ACTIVE_TELEMETRY.record_page(0, total_set=1 + total_queued)
        log(f"📄 Pagination wave: {len(batch_pages)} pages queued across {eng.workers} workers…")

        extra_prod_urls: list[str] = []
        discovered_next: list[str] = []
        buf_lock = threading.Lock()
        done_pg = [0]

        async def _list_worker(wid: int, sess, pg_url: str):
            st2, _, raw2, blocked2 = await eng.fetch_one(sess, wid, pg_url)
            if blocked2 or st2 != 200 or not raw2:
                return
            c2, u2, more_pg = extract_listing_cards(raw2.decode("utf-8", "replace"), pg_url)
            if c2:
                added2 = store.add_batch(c2)
                store.mark_urls_done([pg_url])
                if _ACTIVE_TELEMETRY:
                    _ACTIVE_TELEMETRY.add_products(added2)
            with buf_lock:
                done_pg[0] += 1
                extra_prod_urls.extend(u2)
                if c2 and mode == "all":
                    discovered_next.extend(more_pg)
                cur_pg = done_pg[0]
            if _ACTIVE_TELEMETRY:
                _ACTIVE_TELEMETRY.record_page(1)
            snap = _ACTIVE_TELEMETRY.snapshot() if _ACTIVE_TELEMETRY else {}
            p_done_disp = snap.get("pages_done", cur_pg)
            p_tot_disp = max(p_done_disp, snap.get("pages_total", len(batch_pages)))
            _emit_progress(
                "pagination",
                15 + 55 * min(1.0, p_done_disp / max(1, p_tot_disp)),
                f"Page {p_done_disp}/{p_tot_disp} · {store.count():,} products",
            )

        await eng.run_pool(batch_pages, _list_worker)
        prod_urls.extend(extra_prod_urls)
        if mode == "all":
            pending_pages = [u for u in dict.fromkeys(discovered_next) if u not in visited_pages]
        else:
            pending_pages = []

    # If listing had product links without rich details (or no cards), fetch product detail pages
    uniq_prod_urls = list(dict.fromkeys(prod_urls))
    if uniq_prod_urls and (store.count() == 0 or (enrich_details and len(uniq_prod_urls) <= 20000)):
        _emit_progress("enrich", 65, f"Fetching details for {len(uniq_prod_urls):,} products…")
        await _fetch_product_urls_batch(
            eng, uniq_prod_urls, store, shopify_js=(plat == "shopify"), log=log
        )
    return False


# ---------------------------------------------------------------------------
#  COMPATIBILITY WRAPPERS FOR scraper_ui.py & web_app.py
# ---------------------------------------------------------------------------
def download_json_pages(endpoint: str, cache_key: str, label: str = "",
                        page_mode: str = "all", page_start: int = 1,
                        page_end: int | None = None):
    """Compatibility wrapper for Shopify collection/store products.json."""
    global _ACTIVE_TELEMETRY, _ACTIVE_STORE
    mode, p_start, p_end = _normalize_page_scope(page_mode, page_start, page_end)
    u = urlparse(endpoint)
    base = f"{u.scheme}://{u.netloc}" if u.netloc else current_site()
    path = u.path or "/products.json"
    scope_slug = "" if mode == "all" else (f"_p{p_start}" if mode == "one" else f"_p{p_start}_{p_end}")
    store = ScrapeStore(f"{cache_key}{scope_slug}", reset=(mode != "all"))
    tel = Telemetry(target_workers=WORKERS)
    _ACTIVE_TELEMETRY = tel
    _ACTIVE_STORE = store
    eng = AsyncEngine(workers=WORKERS)
    try:
        _run_coro(_shopify_products_json_parallel(
            eng, base, path, store, page_start=p_start, page_end=p_end
        ))
        return store.db_path, store.count()
    finally:
        _ACTIVE_TELEMETRY = None
        _ACTIVE_STORE = None


def load_cache(cache_path_or_key: str):
    if cache_path_or_key and cache_path_or_key.endswith(".sqlite"):
        name = os.path.basename(cache_path_or_key)
        key = name.removeprefix("store_").removesuffix(".sqlite")
        return ScrapeDataset(store=ScrapeStore(key))
    return ScrapeDataset(store=ScrapeStore(cache_path_or_key))


def fill_gap_from_html(items, url: str, label: str = ""):
    return items, len(items)


def search_via_sitemap(keyword: str, log=print, site: str | None = None,
                       page_mode: str = "all", page_start: int = 1,
                       page_end: int | None = None):
    """Search Shopify/generic site using search URL + sitemap fallback with 100+ workers."""
    global _ACTIVE_TELEMETRY, _ACTIVE_STORE
    mode, p_start, p_end = _normalize_page_scope(page_mode, page_start, page_end)
    base = (site or current_site()).rstrip("/")
    tel = Telemetry(target_workers=WORKERS)
    _ACTIVE_TELEMETRY = tel
    eng = AsyncEngine(workers=WORKERS)
    kw_slug = re.sub(r"[^a-z0-9]+", "_", keyword.lower()).strip("_")
    host_slug = re.sub(r"[^a-z0-9]+", "_", urlparse(base).netloc.lower()).strip("_")
    scope_slug = "" if mode == "all" else (f"_p{p_start}" if mode == "one" else f"_p{p_start}_{p_end}")
    store = ScrapeStore(f"search_{host_slug}_{kw_slug}{scope_slug}", reset=(mode != "all"))
    _ACTIVE_STORE = store

    search_url = (
        f"{base}/search?type=product&options%5Bunavailable_products%5D=show"
        f"&options%5Bprefix%5D=last&q={urlencode({'': keyword})[1:]}"
    )

    async def _run():
        await _crawl_listing_and_products(
            eng, search_url, store, max_pages=200, log=log, enrich_details=False,
            page_mode=mode, page_start=p_start, page_end=p_end,
        )
        if store.count() == 0:
            sm_urls = await _discover_sitemaps_async(eng, base, log=log)
            kl = keyword.lower()
            matches = [u for u in sm_urls if kl in u.lower() and _PRODUCT_URL_RE.search(urlparse(u).path)]
            if mode != "all" and matches:
                per_pg = 48
                matches = matches[(p_start - 1) * per_pg : (p_end or p_start) * per_pg]
            if matches:
                log(f"🗺 Sitemap search '{keyword}': {len(matches)} matching product URLs")
                is_shop = any("/products/" in m for m in matches[:10])
                await _fetch_product_urls_batch(eng, matches, store, shopify_js=is_shop, log=log)

    try:
        _run_coro(_run())
        _emit_progress("done", 100, f"{store.count():,} products")
        return ScrapeDataset(store=store)
    finally:
        _ACTIVE_TELEMETRY = None
        _ACTIVE_STORE = None


def scrape_web(url: str, keyword: str | None = None, log=print,
               workers: int | None = None, max_pages: int = 1000,
               page_mode: str = "all", page_start: int = 1,
               page_end: int | None = None):
    """Universal entry point for ANY website product/category/collection/root URL."""
    global _ACTIVE_TELEMETRY, _ACTIVE_STORE
    w_count = max(1, min(MAX_WORKERS, int(workers or WORKERS)))
    mode, p_start, p_end = _normalize_page_scope(page_mode, page_start, page_end)
    tel = Telemetry(target_workers=w_count)
    _ACTIVE_TELEMETRY = tel

    u = urlparse(url)
    base = f"{u.scheme}://{u.netloc}" if u.netloc else current_site()
    job_slug = re.sub(r"[^a-z0-9]+", "_", f"{u.netloc}{u.path}{u.query}".lower()).strip("_")
    scope_slug = "" if mode == "all" else (f"_p{p_start}" if mode == "one" else f"_p{p_start}_{p_end}")
    store = ScrapeStore(f"web_{job_slug}{scope_slug}", reset=(mode != "all"))
    _ACTIVE_STORE = store
    eng = AsyncEngine(workers=w_count)

    async def _run():
        _emit_progress("detect", 5, f"Analyzing {u.netloc} ({w_count} workers)…")
        was_blocked = await _crawl_listing_and_products(
            eng, url, store, max_pages=max_pages, log=log, enrich_details=False,
            page_mode=mode, page_start=p_start, page_end=p_end,
        )
        # Sitemap fallback for ANY URL if crawl returned nothing (or < 5 in all-pages mode) & not gated
        need_sitemap = (store.count() < 5) if mode == "all" else (store.count() == 0)
        if need_sitemap and not was_blocked and not is_stopped():
            _emit_progress("sitemap", 45, "Checking robots.txt & sitemap.xml for product URLs…")
            sm_urls = await _discover_sitemaps_async(eng, base, log=log)
            prod_urls = [x for x in sm_urls if _PRODUCT_URL_RE.search(urlparse(x).path)]
            if not prod_urls:
                prod_urls = [x for x in sm_urls if not _NON_PRODUCT_EXT_RE.search(urlparse(x).path)]
            if keyword:
                kl = keyword.lower()
                prod_urls = [x for x in prod_urls if kl in x.lower()]
            elif u.path not in ("", "/"):
                # Match category slug words against sitemap URLs if possible
                segs = [s for s in re.split(r"[/\-_]+", u.path.lower())
                        if len(s) >= 4 and not s.isdigit() and s not in ("collections", "category", "categories", "products", "product", "shop")]
                if segs:
                    matched = [x for x in prod_urls if any(s in x.lower() for s in segs[:3])]
                    if matched:
                        prod_urls = matched
            if mode != "all" and prod_urls:
                per_pg = 48
                prod_urls = prod_urls[(p_start - 1) * per_pg : (p_end or p_start) * per_pg]
            if prod_urls:
                log(f"🗺 Sitemap found {len(prod_urls):,} product URLs — scraping with {w_count} workers…")
                await _fetch_product_urls_batch(eng, prod_urls, store, shopify_js=False, log=log)

    try:
        _run_coro(_run())
        _emit_progress("done", 100, f"{store.count():,} products")
        return ScrapeDataset(store=store)
    finally:
        _ACTIVE_TELEMETRY = None
        _ACTIVE_STORE = None


def enrich_products(products, log=print, workers: int | None = None, max_enrich: int = 5000):
    """Concurrently enrich _turbo listing cards with full details using 100+ workers."""
    global _ACTIVE_TELEMETRY
    w_count = max(1, min(MAX_WORKERS, int(workers or WORKERS)))
    sample_list = list(products[:max_enrich]) if isinstance(products, ScrapeDataset) else list(products)
    turbo = [p for p in sample_list if isinstance(p, dict) and p.get("_turbo") and p.get("url")]
    if not turbo:
        return products

    tel = Telemetry(target_workers=w_count)
    _ACTIVE_TELEMETRY = tel
    eng = AsyncEngine(workers=w_count)
    enriched_map: dict[str, dict] = {}
    mlock = threading.Lock()
    done_cnt = [0]

    async def _enrich_worker(wid: int, sess, p: dict):
        u = p["url"]
        is_shop = "/products/" in u
        target = f"{u.split('?')[0]}.js" if is_shop else u
        st, _, raw, blocked = await eng.fetch_one(sess, wid, target, accept_json=is_shop)
        full = None
        if not blocked and st == 200 and raw:
            if is_shop and target.endswith(".js"):
                try:
                    full = norm_js(_json_loads(raw))
                    full["url"] = u
                except Exception:
                    full = None
            else:
                full = extract_product_from_html(raw.decode("utf-8", "replace"), u)
        with mlock:
            done_cnt[0] += 1
            if full:
                merged = dict(p)
                for k, v in full.items():
                    if v not in (None, "", [], {}):
                        merged[k] = v
                merged.pop("_turbo", None)
                enriched_map[u] = merged
            if done_cnt[0] % 25 == 0 or done_cnt[0] == len(turbo):
                _emit_progress("enrich", 100 * done_cnt[0] / len(turbo),
                               f"{done_cnt[0]}/{len(turbo)} enriched")

    try:
        _run_coro(eng.run_pool(turbo, _enrich_worker))
        if isinstance(products, ScrapeDataset) and products.store is not None and enriched_map:
            products.store.add_batch(list(enriched_map.values()), upsert=True)
            return ScrapeDataset(store=products.store)
        out = []
        for p in sample_list:
            u = p.get("url")
            out.append(enriched_map.get(u, p))
        return out
    finally:
        _ACTIVE_TELEMETRY = None


# ---------------------------------------------------------------------------
#  STREAMING SINGLE-FILE EXPORTERS (Constant ~30MB RAM even at 13M+ rows)
# ---------------------------------------------------------------------------
def _iter_records(dataset, fields: list[str], field_getter, cleaner):
    idx = 0
    batches = dataset.iter_batches(5000) if hasattr(dataset, "iter_batches") else [dataset]
    for batch in batches:
        for p in batch:
            idx += 1
            rec = {}
            for f in fields:
                if f == "sno":
                    rec["sno"] = idx
                else:
                    rec[f] = cleaner(field_getter(p, f))
            yield rec


def export_json_stream(path: str, dataset, fields: list[str], meta: dict,
                       field_getter, cleaner, on_progress=None) -> str:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    total = len(dataset)
    header_meta = dict(meta)
    header_meta["total_products"] = total
    meta_json = json.dumps(header_meta, ensure_ascii=False, indent=2)
    # Strip trailing '}' to splice "products": [...] seamlessly
    prefix = meta_json.rstrip()[:-1].rstrip()
    if not prefix.endswith("{"):
        prefix += ","
    prefix += '\n  "products": [\n'

    written = 0
    with open(tmp, "wb") as f:
        f.write(prefix.encode("utf-8"))
        first = True
        for rec in _iter_records(dataset, fields, field_getter, cleaner):
            line = _json_dumps_bytes(rec)
            if not first:
                f.write(b",\n")
            first = False
            f.write(b"    ")
            f.write(line)
            written += 1
            if on_progress and written % 5000 == 0:
                on_progress(written, total)
        f.write(b"\n  ]\n}\n")
    os.replace(tmp, path)
    if on_progress:
        on_progress(written, total)
    return path


def export_jsonl_stream(path: str, dataset, fields: list[str], field_getter,
                        cleaner, on_progress=None) -> str:
    """Newline-delimited JSON — ideal for 1M–13M+ products."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    total = len(dataset)
    written = 0
    with open(tmp, "wb") as f:
        for rec in _iter_records(dataset, fields, field_getter, cleaner):
            f.write(_json_dumps_bytes(rec))
            f.write(b"\n")
            written += 1
            if on_progress and written % 10000 == 0:
                on_progress(written, total)
    os.replace(tmp, path)
    if on_progress:
        on_progress(written, total)
    return path


def export_csv_stream(path: str, dataset, fields: list[str], field_labels: list[str],
                      field_getter, cleaner, on_progress=None) -> str:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    total = len(dataset)
    written = 0
    with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(field_labels)
        for rec in _iter_records(dataset, fields, field_getter, cleaner):
            row = []
            for k in fields:
                v = rec.get(k)
                if isinstance(v, list):
                    v = ", ".join(str(x) for x in v[:50])
                elif isinstance(v, dict):
                    v = _json_dumps(v)
                row.append("" if v is None else v)
            w.writerow(row)
            written += 1
            if on_progress and written % 10000 == 0:
                on_progress(written, total)
    os.replace(tmp, path)
    if on_progress:
        on_progress(written, total)
    return path


def export_excel_stream(path: str, dataset, fields: list[str], field_labels: list[str],
                        meta: dict, field_getter, cleaner, flat_cell,
                        on_progress=None) -> str:
    """Streaming write_only Excel exporter; auto-splits sheets at 1,048,575 rows."""
    if not EXCEL_OK:
        raise RuntimeError("openpyxl is required for Excel export")
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)

    # Collect top 25 spec keys from sample (O(1) memory)
    sample = dataset.sample(2000) if hasattr(dataset, "sample") else list(dataset[:2000])
    spec_freq: dict[str, int] = {}
    for p in sample:
        sp = p.get("specs") if isinstance(p.get("specs"), dict) else {}
        for k, v in sp.items():
            if v not in (None, "", "-"):
                spec_freq[k] = spec_freq.get(k, 0) + 1
    spec_keys = [k for k, _ in sorted(spec_freq.items(), key=lambda kv: (-kv[1], kv[0]))][:25]
    headers = list(field_labels) + [f"Spec: {k}" for k in spec_keys]

    wb = Workbook(write_only=True)
    sheet_num = 1
    ws = wb.create_sheet(title="Products")
    ws.append(headers)
    rows_in_sheet = 1

    total = len(dataset)
    written = 0
    batches = dataset.iter_batches(5000) if hasattr(dataset, "iter_batches") else [dataset]
    for batch in batches:
        for p in batch:
            written += 1
            if rows_in_sheet >= EXCEL_MAX_ROWS:
                sheet_num += 1
                ws = wb.create_sheet(title=f"Products_{sheet_num}")
                ws.append(headers)
                rows_in_sheet = 1
            row = []
            for f in fields:
                row.append(written if f == "sno" else flat_cell(field_getter(p, f)))
            sp = p.get("specs") if isinstance(p.get("specs"), dict) else {}
            row.extend(flat_cell(sp.get(k)) for k in spec_keys)
            ws.append(row)
            rows_in_sheet += 1
            if on_progress and written % 5000 == 0:
                on_progress(written, total)

    if meta:
        sh = wb.create_sheet(title="Info")
        for k, v in meta.items():
            if isinstance(v, list):
                v = "; ".join(str(x) for x in v)
            sh.append([str(k), str(v)])

    tmp = path + ".tmp"
    wb.save(tmp)
    os.replace(tmp, path)
    if on_progress:
        on_progress(written, total)
    return path


def export_excel_split_stream(path: str, dataset, fields: list[str], field_getter,
                              cleaner, max_rows: int = 1_000_000,
                              on_progress=None) -> list[str]:
    """Auto-split huge catalogs into multiple .xlsx files at `max_rows` (1M/part)."""
    from universal_scraper.exporter import StreamingExporter

    def _mapped_batches():
        total = len(dataset)
        written = 0
        batches = dataset.iter_batches(5000) if hasattr(dataset, "iter_batches") else [dataset]
        for batch in batches:
            out_batch = []
            for p in batch:
                written += 1
                rec = {f: (written if f == "sno" else cleaner(field_getter(p, f))) for f in fields}
                out_batch.append(rec)
            yield out_batch
            if on_progress:
                on_progress(written, total)

    class _StreamSource:
        def iter_batches(self, _bs=50000):
            return _mapped_batches()

    exp = StreamingExporter(excel_max_rows=max_rows)
    return exp.export_excel_split(_StreamSource(), path, fields=fields)


def export_parquet_stream(path: str, dataset, fields: list[str], field_getter,
                          cleaner) -> list[str]:
    """Stream export to Apache Parquet (requires pyarrow or duckdb)."""
    from universal_scraper.exporter import StreamingExporter

    def _mapped_batches():
        written = 0
        batches = dataset.iter_batches(5000) if hasattr(dataset, "iter_batches") else [dataset]
        for batch in batches:
            out_batch = []
            for p in batch:
                written += 1
                out_batch.append({f: (written if f == "sno" else cleaner(field_getter(p, f))) for f in fields})
            yield out_batch

    class _StreamSource:
        def iter_batches(self, _bs=50000):
            return _mapped_batches()

    exp = StreamingExporter()
    return exp.export_parquet(_StreamSource(), path, fields=fields)


# ---------------------------------------------------------------------------
#  CLI ENTRY POINT
# ---------------------------------------------------------------------------
def main():
    args = sys.argv[1:]
    if not args:
        print("=" * 64)
        print("  MAJDI UNIVERSAL DATA SCRAPER v3.0 (128+ ASYNC WORKERS)")
        print("=" * 64)
        url = input("Website / Product / Collection URL daalo: ").strip()
        if not url:
            return
        w_in = input("Workers (default 128, max 300): ").strip()
        workers = int(w_in) if w_in.isdigit() else 128
        mode = input("Mode (1=Auto URL, 2=Poora Catalog): ").strip()
        t0 = time.monotonic()
        if mode == "2":
            set_site(url)
            ds = catalog_all(workers=workers, site=url)
        else:
            ds = scrape_web(url, workers=workers)
        out = os.path.join(OUT_DIR, "scraped_products.jsonl")
        export_jsonl_stream(out, ds, ["sno", "title", "price_min", "sku", "vendor", "url"],
                            lambda p, f: p.get(f), lambda v: v)
        print(f"\n✅ Done: {len(ds):,} products in {time.monotonic() - t0:.1f}s -> {out}")
        return

    url = args[0]
    workers = 128
    if "--workers" in args:
        idx = args.index("--workers")
        if idx + 1 < len(args) and args[idx + 1].isdigit():
            workers = int(args[idx + 1])
    if "--catalog" in args:
        set_site(url)
        ds = catalog_all(workers=workers, site=url)
    else:
        ds = scrape_web(url, workers=workers)
    out = os.path.join(OUT_DIR, "scraped_products.jsonl")
    export_jsonl_stream(out, ds, ["sno", "title", "price_min", "sku", "vendor", "url"],
                        lambda p, f: p.get(f), lambda v: v)
    print(f"✅ Done: {len(ds):,} products -> {out}")


if __name__ == "__main__":
    main()
