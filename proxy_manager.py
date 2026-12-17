#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
proxy_manager.py — Layer 9: Intelligent Proxy & Network Management Engine
=======================================================================
Centralized, library-independent proxy & network infrastructure reusable across:
  * HTTP clients (aiohttp, httpx, curl_cffi)
  * Browser automation (Playwright, Camoufox)
  * Authorized distributed scraping workers (SQLite WAL + optional Redis)
  * Authorized staging/owned-system load testing (load_tester.py)

Compliance & Security Guarantees:
  * Proxy usage is strictly optional (scraper works with 0 proxies configured).
  * Credentials are encrypted at rest and NEVER exposed in logs, APIs, UI, or exports.
  * Strict proxy URL validation, DNS/SSRF private-network safeguards, and domain policies.
  * Never rotates IPs on HTTP 403, 429, or CAPTCHA challenges; respects Retry-After
    and access restrictions. Automatic failover applies only to genuine proxy/transport
    failures when enabled and permitted by domain policy.
"""

from __future__ import annotations

import asyncio
import base64
import csv
import hashlib
import hmac
import ipaddress
import json
import os
import random
import re
import secrets
import socket
import sqlite3
import ssl
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from io import StringIO
from typing import Any
from urllib.parse import quote, unquote, urlparse, urlunparse

try:
    import aiohttp
    AIOHTTP_OK = True
except Exception:
    aiohttp = None
    AIOHTTP_OK = False

try:
    import httpx
    HTTPX_OK = True
except Exception:
    httpx = None
    HTTPX_OK = False

try:
    import curl_cffi.requests as curl_requests
    CURL_CFFI_OK = True
except Exception:
    curl_requests = None
    CURL_CFFI_OK = False

try:
    import certifi
    _CA_FILE = certifi.where()
except Exception:
    _CA_FILE = None

try:
    import redis as _redis_mod
    REDIS_OK = True
except Exception:
    _redis_mod = None
    REDIS_OK = False


# ---------------------------------------------------------------------------
#  DATA DIRECTORY & CONSTANTS
# ---------------------------------------------------------------------------
def _default_data_dir() -> str:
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


DATA_DIR = _default_data_dir()
try:
    os.makedirs(DATA_DIR, exist_ok=True)
    _probe_f = os.path.join(DATA_DIR, ".write_probe")
    with open(_probe_f, "wb") as _pf:
        _pf.write(b"1")
    os.remove(_probe_f)
except Exception:
    import tempfile as _tf
    DATA_DIR = os.path.join(_tf.gettempdir(), "MajdiDataScraper")
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
    except Exception:
        pass

ALLOWED_PROXY_SCHEMES = {"http", "https", "socks5", "socks5h", "socks4"}
PROXY_CATEGORIES = {"http", "https", "socks5", "datacenter", "residential", "mobile", "custom"}
VALID_STRATEGIES = {
    "round_robin",
    "weighted",
    "least_failure",
    "lowest_latency",
    "geographic",
    "sticky_session",
}

_CRED_URL_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^:@/\s]+):([^@/\s]+)@")


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int, lo: int = 1, hi: int = 86400) -> int:
    try:
        v = int(os.environ.get(name, default))
        return max(lo, min(hi, v))
    except Exception:
        return default


def _env_float(name: str, default: float, lo: float = 0.5, hi: float = 300.0) -> float:
    try:
        v = float(os.environ.get(name, default))
        return max(lo, min(hi, v))
    except Exception:
        return default


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
#  CREDENTIAL VAULT (ENCRYPTED AT REST) & LOG REDACTION
# ---------------------------------------------------------------------------
def mask_proxy_url(url: str) -> str:
    """Return URL with credentials masked so secrets never appear in logs/UI/exports."""
    if not url:
        return ""
    try:
        p = urlparse(url)
        if p.username or p.password:
            host_port = p.hostname or ""
            if p.port:
                host_port = f"{host_port}:{p.port}"
            netloc = f"***:***@{host_port}"
            return urlunparse((p.scheme, netloc, p.path or "", "", "", ""))
        return url
    except Exception:
        return _CRED_URL_RE.sub(r"\1***:***@", str(url))


def redact_secrets(text: str) -> str:
    """Scrub embedded proxy credentials from arbitrary log or error strings."""
    if not text:
        return ""
    return _CRED_URL_RE.sub(r"\1***:***@", str(text))


class CredentialVault:
    """
    Authenticated symmetric encryption (HMAC-SHA256 + SHA256-CTR stream cipher)
    requiring zero native extensions, storing key with owner-only permissions.
    """

    def __init__(self, key_bytes: bytes | None = None, key_file: str | None = None):
        self._key = key_bytes or self._load_or_create_key(key_file)

    @staticmethod
    def _load_or_create_key(key_file: str | None = None) -> bytes:
        env_key = os.environ.get("PROXY_SECRET_KEY", "").strip()
        if env_key:
            return hashlib.sha256(env_key.encode("utf-8")).digest()
        path = key_file or os.path.join(DATA_DIR, ".proxy_vault.key")
        if os.path.exists(path):
            try:
                raw = open(path, "rb").read().strip()
                if len(raw) >= 32:
                    return hashlib.sha256(raw).digest()
            except Exception:
                pass
        secret = secrets.token_bytes(32)
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(path, "wb") as f:
                f.write(base64.urlsafe_b64encode(secret))
            try:
                os.chmod(path, 0o600)
            except Exception:
                pass
        except Exception:
            pass
        return hashlib.sha256(secret).digest()

    @staticmethod
    def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
        out = bytearray()
        ctr = 0
        while len(out) < length:
            blk = hashlib.sha256(enc_key + nonce + ctr.to_bytes(4, "big")).digest()
            out.extend(blk)
            ctr += 1
        return bytes(out[:length])

    def encrypt(self, plaintext: str) -> str:
        if not plaintext:
            return ""
        pt = plaintext.encode("utf-8")
        nonce = secrets.token_bytes(16)
        enc_key = hashlib.sha256(self._key + b"|enc").digest()
        mac_key = hashlib.sha256(self._key + b"|mac").digest()
        ks = self._keystream(enc_key, nonce, len(pt))
        ct = bytes(a ^ b for a, b in zip(pt, ks))
        tag = hmac.new(mac_key, nonce + ct, hashlib.sha256).digest()
        return "v1:" + base64.urlsafe_b64encode(nonce + tag + ct).decode("ascii")

    def decrypt(self, token: str) -> str:
        if not token:
            return ""
        if not token.startswith("v1:"):
            return token
        raw = base64.urlsafe_b64decode(token[3:].encode("ascii"))
        if len(raw) < 48:
            raise ValueError("Corrupted credential token")
        nonce, tag, ct = raw[:16], raw[16:48], raw[48:]
        enc_key = hashlib.sha256(self._key + b"|enc").digest()
        mac_key = hashlib.sha256(self._key + b"|mac").digest()
        expected = hmac.new(mac_key, nonce + ct, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected):
            raise ValueError("Credential integrity check failed")
        ks = self._keystream(enc_key, nonce, len(ct))
        return bytes(a ^ b for a, b in zip(ct, ks)).decode("utf-8")


# ---------------------------------------------------------------------------
#  CONFIGURATION & FAILURE TAXONOMY
# ---------------------------------------------------------------------------
@dataclass
class ProxyConfig:
    enable_proxy: bool = field(default_factory=lambda: _env_bool("ENABLE_PROXY", False))
    strategy: str = field(
        default_factory=lambda: (
            os.environ.get("PROXY_STRATEGY", "round_robin").strip().lower()
            if os.environ.get("PROXY_STRATEGY", "round_robin").strip().lower() in VALID_STRATEGIES
            else "round_robin"
        )
    )
    health_check: bool = field(default_factory=lambda: _env_bool("PROXY_HEALTH_CHECK", True))
    auto_failover: bool = field(default_factory=lambda: _env_bool("PROXY_AUTO_FAILOVER", True))
    max_proxy_failures: int = field(default_factory=lambda: _env_int("MAX_PROXY_FAILURES", 3, 1, 50))
    validation_concurrency: int = field(
        default_factory=lambda: _env_int("PROXY_VALIDATION_CONCURRENCY", 10, 1, 100)
    )
    connection_timeout: float = field(
        default_factory=lambda: _env_float("PROXY_CONNECTION_TIMEOUT", 10.0, 1.0, 120.0)
    )
    health_check_interval: int = field(
        default_factory=lambda: _env_int("PROXY_HEALTH_CHECK_INTERVAL", 300, 10, 86400)
    )
    health_check_url: str = field(
        default_factory=lambda: os.environ.get("PROXY_HEALTH_CHECK_URL", "https://httpbin.org/ip").strip()
    )
    sticky_session_ttl: int = field(
        default_factory=lambda: _env_int("PROXY_STICKY_TTL", 300, 10, 86400)
    )
    allow_private_targets: bool = field(
        default_factory=lambda: _env_bool("PROXY_ALLOW_PRIVATE_TARGETS", False)
    )
    preferred_region: str = field(
        default_factory=lambda: os.environ.get("PROXY_PREFERRED_REGION", "").strip().upper()
    )
    approved_providers: list[str] = field(
        default_factory=lambda: [
            p.strip().lower()
            for p in os.environ.get("PROXY_APPROVED_PROVIDERS", "").split(",")
            if p.strip()
        ]
    )

    def to_dict(self) -> dict:
        return {
            "enable_proxy": self.enable_proxy,
            "strategy": self.strategy,
            "health_check": self.health_check,
            "auto_failover": self.auto_failover,
            "max_proxy_failures": self.max_proxy_failures,
            "validation_concurrency": self.validation_concurrency,
            "connection_timeout": self.connection_timeout,
            "health_check_interval": self.health_check_interval,
            "health_check_url": self.health_check_url,
            "sticky_session_ttl": self.sticky_session_ttl,
            "allow_private_targets": self.allow_private_targets,
            "preferred_region": self.preferred_region,
            "approved_providers": list(self.approved_providers),
        }

    def update(self, data: dict) -> None:
        if "enable_proxy" in data:
            self.enable_proxy = bool(data["enable_proxy"])
        if "strategy" in data and str(data["strategy"]).lower() in VALID_STRATEGIES:
            self.strategy = str(data["strategy"]).lower()
        if "health_check" in data:
            self.health_check = bool(data["health_check"])
        if "auto_failover" in data:
            self.auto_failover = bool(data["auto_failover"])
        if "max_proxy_failures" in data:
            self.max_proxy_failures = max(1, min(50, int(data["max_proxy_failures"])))
        if "validation_concurrency" in data:
            self.validation_concurrency = max(1, min(100, int(data["validation_concurrency"])))
        if "connection_timeout" in data:
            self.connection_timeout = max(1.0, min(120.0, float(data["connection_timeout"])))
        if "health_check_interval" in data:
            self.health_check_interval = max(10, min(86400, int(data["health_check_interval"])))
        if "health_check_url" in data and str(data["health_check_url"]).startswith(("http://", "https://")):
            self.health_check_url = str(data["health_check_url"]).strip()
        if "sticky_session_ttl" in data:
            self.sticky_session_ttl = max(10, min(86400, int(data["sticky_session_ttl"])))
        if "allow_private_targets" in data:
            self.allow_private_targets = bool(data["allow_private_targets"])
        if "preferred_region" in data:
            self.preferred_region = str(data["preferred_region"] or "").strip().upper()
        if "approved_providers" in data:
            raw = data["approved_providers"]
            if isinstance(raw, str):
                raw = [x.strip() for x in raw.split(",") if x.strip()]
            self.approved_providers = [str(x).strip().lower() for x in raw if str(x).strip()]


class FailureCategory(str, Enum):
    NONE = "none"
    PROXY_ERROR = "proxy_error"
    NETWORK_TIMEOUT = "network_timeout"
    TARGET_RATE_LIMIT = "target_rate_limit"      # HTTP 429 — NEVER rotate proxy to evade
    TARGET_FORBIDDEN = "target_forbidden"        # HTTP 403 — NEVER rotate proxy to evade
    TARGET_CHALLENGE = "target_challenge"        # CAPTCHA / 418 — NEVER rotate proxy to evade
    TARGET_SERVER_ERROR = "target_server_error"  # HTTP 5xx
    POLICY_BLOCKED = "policy_blocked"            # SSRF / domain restriction
    APP_ERROR = "app_error"


def classify_failure(status: int | None = None, exc: Exception | None = None,
                     is_challenge: bool = False) -> FailureCategory:
    """Separately identify proxy errors, network timeouts, target restrictions, and app errors."""
    if is_challenge or status == 418:
        return FailureCategory.TARGET_CHALLENGE
    if status == 429:
        return FailureCategory.TARGET_RATE_LIMIT
    if status == 403:
        return FailureCategory.TARGET_FORBIDDEN
    if status in (407,):
        return FailureCategory.PROXY_ERROR
    if status and status >= 500:
        return FailureCategory.TARGET_SERVER_ERROR
    if exc is not None:
        name = type(exc).__name__.lower()
        msg = str(exc).lower()
        if "proxy" in name or "proxy" in msg or "407" in msg:
            return FailureCategory.PROXY_ERROR
        if isinstance(exc, (TimeoutError, asyncio.TimeoutError)) or "timeout" in name or "timed out" in msg:
            return FailureCategory.NETWORK_TIMEOUT
        if isinstance(exc, OSError) or "connect" in name or "reset" in msg or "refused" in msg:
            return FailureCategory.PROXY_ERROR
        return FailureCategory.APP_ERROR
    return FailureCategory.NONE


def should_failover(category: FailureCategory, config: ProxyConfig) -> bool:
    """
    Only allow automatic proxy failover for genuine proxy/transport failures.
    Strictly forbids rotating IPs on HTTP 403, 429, or CAPTCHA challenges.
    """
    if not config.auto_failover:
        return False
    return category in (FailureCategory.PROXY_ERROR, FailureCategory.NETWORK_TIMEOUT)


# ---------------------------------------------------------------------------
#  SECURITY, SSRF PROTECTION & DOMAIN POLICIES
# ---------------------------------------------------------------------------
@dataclass
class DomainPolicy:
    domain: str
    allow_proxies: bool = True
    allowed_regions: list[str] = field(default_factory=list)
    allowed_providers: list[str] = field(default_factory=list)
    sticky_required: bool = False
    respect_retry_after: bool = True


def _is_private_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str.split("%")[0])
        return (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )
    except Exception:
        return True


def normalize_and_validate_proxy_url(raw: str) -> tuple[str, str, str, str]:
    """
    Validate and parse proxy URL.
    Supports:
      - scheme://[user:pass@]host:port
      - host:port
      - host:port:user:pass
    Returns: (scheme, host_port_url, username, password)
    """
    s = (raw or "").strip()
    if not s or s.startswith("#"):
        raise ValueError("Empty proxy URL")

    if "://" not in s:
        parts = s.split(":")
        if len(parts) == 2:
            s = f"http://{parts[0]}:{parts[1]}"
        elif len(parts) == 4:
            s = f"http://{quote(parts[2], safe='')}:{quote(parts[3], safe='')}@{parts[0]}:{parts[1]}"
        else:
            s = f"http://{s}"

    p = urlparse(s)
    scheme = (p.scheme or "").lower()
    if scheme not in ALLOWED_PROXY_SCHEMES:
        raise ValueError(f"Unsupported proxy scheme '{scheme}' (allowed: {sorted(ALLOWED_PROXY_SCHEMES)})")
    if not p.hostname:
        raise ValueError("Proxy URL missing hostname")
    if p.port is None or not (1 <= p.port <= 65535):
        raise ValueError("Proxy URL missing valid port (1-65535)")

    user = unquote(p.username) if p.username else ""
    pwd = unquote(p.password) if p.password else ""
    host = p.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    server_url = f"{scheme}://{host}:{p.port}"
    return scheme, server_url, user, pwd


class NetworkPolicyGuard:
    """Enforces SSRF/private-network protection, DNS validation, and domain policies."""

    def __init__(self, config: ProxyConfig):
        self.config = config
        self._lock = threading.Lock()
        self._policies: dict[str, DomainPolicy] = {}

    def set_domain_policy(self, policy: DomainPolicy) -> None:
        with self._lock:
            self._policies[policy.domain.lower().lstrip("www.")] = policy

    def get_domain_policy(self, domain: str) -> DomainPolicy:
        d = (domain or "").lower().lstrip("www.")
        with self._lock:
            if d in self._policies:
                return self._policies[d]
            for k, v in self._policies.items():
                if d.endswith("." + k):
                    return v
        return DomainPolicy(domain=d)

    def validate_target_url(self, target_url: str) -> None:
        p = urlparse(target_url or "")
        if p.scheme.lower() not in ("http", "https"):
            raise PermissionError(f"Blocked non-HTTP target scheme: {p.scheme!r}")
        host = p.hostname
        if not host:
            raise PermissionError("Target URL missing hostname")
        if self.config.allow_private_targets:
            return
        if host.lower() in ("localhost", "ip6-localhost", "metadata.google.internal"):
            raise PermissionError(f"SSRF safeguard blocked private/internal host: {host}")
        # Check literal IP first
        try:
            ipaddress.ip_address(host)
            if _is_private_ip(host):
                raise PermissionError(f"SSRF safeguard blocked private IP target: {host}")
            return
        except ValueError:
            pass
        # Resolve DNS and block any private/link-local A/AAAA answers
        try:
            infos = socket.getaddrinfo(host, p.port or (443 if p.scheme == "https" else 80), type=socket.SOCK_STREAM)
            for info in infos:
                addr = info[4][0]
                if _is_private_ip(addr):
                    raise PermissionError(f"SSRF safeguard blocked DNS resolution to private IP {addr} for {host}")
        except PermissionError:
            raise
        except socket.gaierror:
            # DNS failure will be handled cleanly by transport layer
            pass

    def validate_proxy_endpoint(self, server_url: str, provider: str = "custom") -> None:
        p = urlparse(server_url)
        host = p.hostname or ""
        if not self.config.allow_private_targets:
            if host.lower() in ("localhost", "ip6-localhost"):
                raise PermissionError(f"Private proxy host blocked by policy: {host}")
            try:
                ipaddress.ip_address(host)
                if _is_private_ip(host):
                    raise PermissionError(f"Private proxy IP blocked by policy: {host}")
            except ValueError:
                pass
        if self.config.approved_providers and provider.lower() not in self.config.approved_providers:
            raise PermissionError(
                f"Provider '{provider}' is not in approved providers: {self.config.approved_providers}"
            )


# ---------------------------------------------------------------------------
#  PROXY RECORD & SQLITE WAL REGISTRY (WITH ENCRYPTED SECRETS)
# ---------------------------------------------------------------------------
@dataclass
class ProxyRecord:
    proxy_id: str
    server_url: str               # scheme://host:port (no credentials)
    proxy_type: str = "http"      # http, https, socks5, datacenter, residential, mobile, custom
    provider: str = "custom"
    region: str = ""
    region_verified: bool = False
    username: str = ""
    password_enc: str = ""
    enabled: bool = True
    health_status: str = "unknown"  # healthy, unhealthy, unknown
    latency_ms: float = 0.0
    failure_count: int = 0
    consecutive_failures: int = 0
    success_count: int = 0
    weight: int = 1
    last_success_at: str = ""
    last_used_at: str = ""
    last_error: str = ""

    def authenticated_url(self, vault: CredentialVault) -> str:
        """Build full proxy URL for internal HTTP/browser client use only."""
        p = urlparse(self.server_url)
        if not self.username and not self.password_enc:
            return self.server_url
        pwd = vault.decrypt(self.password_enc) if self.password_enc else ""
        u_q = quote(self.username, safe="")
        p_q = quote(pwd, safe="")
        host_port = p.hostname or ""
        if ":" in host_port and not host_port.startswith("["):
            host_port = f"[{host_port}]"
        if p.port:
            host_port = f"{host_port}:{p.port}"
        return f"{p.scheme}://{u_q}:{p_q}@{host_port}"

    def to_public_dict(self) -> dict:
        """Safe serialization for logs, UI tables, REST APIs, and exports (zero secrets)."""
        return {
            "proxy_id": self.proxy_id,
            "proxy_url": self.server_url,
            "has_auth": bool(self.username or self.password_enc),
            "proxy_type": self.proxy_type,
            "provider": self.provider,
            "region": self.region if self.region_verified else "",
            "region_verified": self.region_verified,
            "health_status": self.health_status,
            "latency_ms": round(self.latency_ms, 1),
            "failure_count": self.failure_count,
            "consecutive_failures": self.consecutive_failures,
            "success_count": self.success_count,
            "weight": self.weight,
            "last_success_at": self.last_success_at,
            "last_used_at": self.last_used_at,
            "enabled": self.enabled,
            "availability": "available" if (self.enabled and self.health_status != "unhealthy") else "unavailable",
            "last_error": redact_secrets(self.last_error),
        }


class ProxyRegistryStore:
    """Thread-safe SQLite WAL persistence for proxy pool, audit logs, and coordination."""

    def __init__(self, db_path: str | None = None):
        self.db_path = db_path or os.path.join(DATA_DIR, "proxy_registry.sqlite")
        try:
            os.makedirs(os.path.dirname(self.db_path) or ".", exist_ok=True)
            self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30.0)
            self._conn.execute("PRAGMA journal_mode=WAL")
        except Exception:
            import tempfile as _tf
            try:
                fb_dir = os.path.join(_tf.gettempdir(), "MajdiDataScraper")
                os.makedirs(fb_dir, exist_ok=True)
                self.db_path = os.path.join(fb_dir, "proxy_registry.sqlite")
                self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30.0)
                self._conn.execute("PRAGMA journal_mode=WAL")
            except Exception:
                self.db_path = ":memory:"
                self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        self._lock = threading.Lock()
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS proxies (
                proxy_id TEXT PRIMARY KEY,
                server_url TEXT NOT NULL,
                proxy_type TEXT NOT NULL,
                provider TEXT NOT NULL,
                region TEXT NOT NULL,
                region_verified INTEGER NOT NULL DEFAULT 0,
                username TEXT NOT NULL DEFAULT '',
                password_enc TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                health_status TEXT NOT NULL DEFAULT 'unknown',
                latency_ms REAL NOT NULL DEFAULT 0.0,
                failure_count INTEGER NOT NULL DEFAULT 0,
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                success_count INTEGER NOT NULL DEFAULT 0,
                weight INTEGER NOT NULL DEFAULT 1,
                last_success_at TEXT NOT NULL DEFAULT '',
                last_used_at TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS usage_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                proxy_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                domain TEXT NOT NULL,
                event TEXT NOT NULL,
                category TEXT NOT NULL,
                latency_ms REAL NOT NULL DEFAULT 0.0,
                detail TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS sticky_sessions (
                session_key TEXT PRIMARY KEY,
                proxy_id TEXT NOT NULL,
                expires_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS worker_assignments (
                worker_id TEXT PRIMARY KEY,
                proxy_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                heartbeat_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings (
                k TEXT PRIMARY KEY,
                v TEXT NOT NULL
            );
            """
        )
        self._conn.commit()

    def load_all(self) -> list[ProxyRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT proxy_id, server_url, proxy_type, provider, region, region_verified, "
                "username, password_enc, enabled, health_status, latency_ms, failure_count, "
                "consecutive_failures, success_count, weight, last_success_at, last_used_at, last_error "
                "FROM proxies ORDER BY rowid ASC"
            ).fetchall()
        out = []
        for r in rows:
            out.append(ProxyRecord(
                proxy_id=r[0], server_url=r[1], proxy_type=r[2], provider=r[3],
                region=r[4], region_verified=bool(r[5]), username=r[6], password_enc=r[7],
                enabled=bool(r[8]), health_status=r[9], latency_ms=float(r[10]),
                failure_count=int(r[11]), consecutive_failures=int(r[12]),
                success_count=int(r[13]), weight=int(r[14]),
                last_success_at=r[15], last_used_at=r[16], last_error=r[17],
            ))
        return out

    def upsert_proxy(self, rec: ProxyRecord) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO proxies (
                    proxy_id, server_url, proxy_type, provider, region, region_verified,
                    username, password_enc, enabled, health_status, latency_ms, failure_count,
                    consecutive_failures, success_count, weight, last_success_at, last_used_at, last_error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(proxy_id) DO UPDATE SET
                    server_url=excluded.server_url,
                    proxy_type=excluded.proxy_type,
                    provider=excluded.provider,
                    region=excluded.region,
                    region_verified=excluded.region_verified,
                    username=excluded.username,
                    password_enc=excluded.password_enc,
                    enabled=excluded.enabled,
                    health_status=excluded.health_status,
                    latency_ms=excluded.latency_ms,
                    failure_count=excluded.failure_count,
                    consecutive_failures=excluded.consecutive_failures,
                    success_count=excluded.success_count,
                    weight=excluded.weight,
                    last_success_at=excluded.last_success_at,
                    last_used_at=excluded.last_used_at,
                    last_error=excluded.last_error
                """,
                (
                    rec.proxy_id, rec.server_url, rec.proxy_type, rec.provider,
                    rec.region, int(rec.region_verified), rec.username, rec.password_enc,
                    int(rec.enabled), rec.health_status, rec.latency_ms, rec.failure_count,
                    rec.consecutive_failures, rec.success_count, rec.weight,
                    rec.last_success_at, rec.last_used_at, redact_secrets(rec.last_error),
                ),
            )
            self._conn.commit()

    def delete_proxy(self, proxy_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM proxies WHERE proxy_id=?", (proxy_id,))
            self._conn.execute("DELETE FROM sticky_sessions WHERE proxy_id=?", (proxy_id,))
            self._conn.execute("DELETE FROM worker_assignments WHERE proxy_id=?", (proxy_id,))
            self._conn.commit()

    def clear_proxies(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM proxies")
            self._conn.execute("DELETE FROM sticky_sessions")
            self._conn.execute("DELETE FROM worker_assignments")
            self._conn.commit()

    def append_log(self, proxy_id: str, provider: str, domain: str,
                   event: str, category: str, latency_ms: float = 0.0,
                   detail: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO usage_logs (ts, proxy_id, provider, domain, event, category, latency_ms, detail) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (_now_iso(), proxy_id, provider, domain, event, category,
                 round(float(latency_ms), 1), redact_secrets(detail)[:300]),
            )
            # Keep audit table bounded to latest 5,000 events
            self._conn.execute(
                "DELETE FROM usage_logs WHERE id <= (SELECT MAX(id) - 5000 FROM usage_logs)"
            )
            self._conn.commit()

    def get_logs(self, limit: int = 100) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts, proxy_id, provider, domain, event, category, latency_ms, detail "
                "FROM usage_logs ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [
            {
                "ts": r[0], "proxy_id": r[1], "provider": r[2], "domain": r[3],
                "event": r[4], "category": r[5], "latency_ms": r[6], "detail": r[7],
            }
            for r in rows
        ]

    def set_sticky(self, session_key: str, proxy_id: str, expires_at: float) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO sticky_sessions(session_key, proxy_id, expires_at) VALUES (?, ?, ?) "
                "ON CONFLICT(session_key) DO UPDATE SET proxy_id=excluded.proxy_id, expires_at=excluded.expires_at",
                (session_key, proxy_id, expires_at),
            )
            self._conn.commit()

    def get_sticky(self, session_key: str) -> tuple[str, float] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT proxy_id, expires_at FROM sticky_sessions WHERE session_key=?",
                (session_key,),
            ).fetchone()
        return (row[0], float(row[1])) if row else None

    def assign_worker(self, worker_id: str, proxy_id: str, provider: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO worker_assignments(worker_id, proxy_id, provider, heartbeat_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(worker_id) DO UPDATE SET "
                "proxy_id=excluded.proxy_id, provider=excluded.provider, heartbeat_at=excluded.heartbeat_at",
                (worker_id, proxy_id, provider, time.time()),
            )
            self._conn.commit()

    def release_worker(self, worker_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM worker_assignments WHERE worker_id=?", (worker_id,))
            self._conn.commit()

    def list_workers(self, max_age_sec: float = 300.0) -> list[dict]:
        cutoff = time.time() - max_age_sec
        with self._lock:
            rows = self._conn.execute(
                "SELECT worker_id, proxy_id, provider, heartbeat_at FROM worker_assignments "
                "WHERE heartbeat_at >= ? ORDER BY heartbeat_at DESC",
                (cutoff,),
            ).fetchall()
        return [
            {"worker_id": r[0], "proxy_id": r[1], "provider": r[2], "heartbeat_at": r[3]}
            for r in rows
        ]

    def save_config(self, cfg_dict: dict) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO settings(k, v) VALUES ('config', ?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (json.dumps(cfg_dict),),
            )
            self._conn.commit()

    def load_config(self) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT v FROM settings WHERE k='config'").fetchone()
        if not row:
            return None
        try:
            return json.loads(row[0])
        except Exception:
            return None

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
#  CENTRALIZED PROXY POOL (CRUD, STRATEGIES, STATS, CSV IMPORT)
# ---------------------------------------------------------------------------
class ProxyPool:
    """Centralized, thread-safe proxy manager supporting 6 selection strategies."""

    def __init__(self, db_path: str | None = None, config: ProxyConfig | None = None,
                 vault: CredentialVault | None = None, persist: bool = True):
        self.config = config or ProxyConfig()
        self.vault = vault or CredentialVault()
        self.policy_guard = NetworkPolicyGuard(self.config)
        self.store = ProxyRegistryStore(db_path) if persist else None
        self._lock = threading.Lock()
        self._proxies: dict[str, ProxyRecord] = {}
        self._order: list[str] = []
        self._rr_idx = 0
        self._sticky_mem: dict[str, tuple[str, float]] = {}

        if self.store is not None:
            saved_cfg = self.store.load_config()
            if saved_cfg and not os.environ.get("PROXY_STRATEGY"):
                self.config.update(saved_cfg)
            for rec in self.store.load_all():
                self._proxies[rec.proxy_id] = rec
                self._order.append(rec.proxy_id)

    # ---- CRUD ----
    def add_proxy(
        self,
        proxy_url: str,
        proxy_type: str | None = None,
        provider: str = "custom",
        region: str = "",
        region_verified: bool = False,
        username: str = "",
        password: str = "",
        weight: int = 1,
        enabled: bool = True,
        proxy_id: str | None = None,
    ) -> ProxyRecord:
        scheme, server_url, url_user, url_pwd = normalize_and_validate_proxy_url(proxy_url)
        self.policy_guard.validate_proxy_endpoint(server_url, provider=provider)
        final_user = username or url_user
        final_pwd = password or url_pwd
        ptype = (proxy_type or scheme).lower()
        if ptype not in PROXY_CATEGORIES:
            ptype = "custom"

        pid = proxy_id or f"px_{hashlib.blake2b((server_url + '|' + final_user).encode(), digest_size=6).hexdigest()}"
        pwd_enc = self.vault.encrypt(final_pwd) if final_pwd else ""
        rec = ProxyRecord(
            proxy_id=pid,
            server_url=server_url,
            proxy_type=ptype,
            provider=(provider or "custom").strip().lower(),
            region=(region or "").strip().upper() if region_verified else "",
            region_verified=bool(region_verified and region),
            username=final_user,
            password_enc=pwd_enc,
            enabled=bool(enabled),
            weight=max(1, int(weight or 1)),
        )
        with self._lock:
            self._proxies[pid] = rec
            if pid not in self._order:
                self._order.append(pid)
        if self.store is not None:
            self.store.upsert_proxy(rec)
            self.store.append_log(pid, rec.provider, "-", "add", "none", detail="Proxy registered")
        return rec

    def update_proxy(self, proxy_id: str, **updates) -> ProxyRecord | None:
        with self._lock:
            rec = self._proxies.get(proxy_id)
            if not rec:
                return None
            if "proxy_url" in updates and updates["proxy_url"]:
                scheme, server_url, u, p = normalize_and_validate_proxy_url(updates["proxy_url"])
                self.policy_guard.validate_proxy_endpoint(server_url, provider=updates.get("provider", rec.provider))
                rec.server_url = server_url
                if u:
                    rec.username = u
                if p:
                    rec.password_enc = self.vault.encrypt(p)
            if "proxy_type" in updates and updates["proxy_type"]:
                pt = str(updates["proxy_type"]).lower()
                if pt in PROXY_CATEGORIES:
                    rec.proxy_type = pt
            if "provider" in updates and updates["provider"] is not None:
                rec.provider = str(updates["provider"]).strip().lower() or "custom"
            if "region_verified" in updates:
                rec.region_verified = bool(updates["region_verified"])
            if "region" in updates:
                r = str(updates["region"] or "").strip().upper()
                rec.region = r if rec.region_verified else ""
            if "username" in updates and updates["username"] is not None:
                rec.username = str(updates["username"])
            if "password" in updates and updates["password"] is not None and updates["password"] != "":
                rec.password_enc = self.vault.encrypt(str(updates["password"]))
            if "weight" in updates and updates["weight"] is not None:
                rec.weight = max(1, int(updates["weight"]))
            if "enabled" in updates:
                rec.enabled = bool(updates["enabled"])
            if "health_status" in updates and updates["health_status"] in ("healthy", "unhealthy", "unknown"):
                rec.health_status = updates["health_status"]
        if self.store is not None:
            self.store.upsert_proxy(rec)
        return rec

    def delete_proxy(self, proxy_id: str) -> bool:
        with self._lock:
            existed = proxy_id in self._proxies
            self._proxies.pop(proxy_id, None)
            if proxy_id in self._order:
                self._order.remove(proxy_id)
            for sk in [k for k, (pid, _) in self._sticky_mem.items() if pid == proxy_id]:
                self._sticky_mem.pop(sk, None)
        if self.store is not None and existed:
            self.store.delete_proxy(proxy_id)
        return existed

    def set_enabled(self, proxy_id: str, enabled: bool) -> bool:
        return self.update_proxy(proxy_id, enabled=bool(enabled)) is not None

    def clear(self) -> None:
        with self._lock:
            self._proxies.clear()
            self._order.clear()
            self._sticky_mem.clear()
            self._rr_idx = 0
        if self.store is not None:
            self.store.clear_proxies()

    def import_csv(self, csv_text: str) -> dict:
        """
        Import proxies from CSV text.
        Supported columns: proxy_url (or url/ip), proxy_type, provider, region,
        region_verified, username, password, weight, enabled.
        Also accepts plain one-proxy-per-line fallback.
        """
        added, errors = 0, []
        lines = [l for l in (csv_text or "").splitlines() if l.strip()]
        if not lines:
            return {"added": 0, "errors": ["Empty CSV input"]}

        first_low = lines[0].lower()
        if any(h in first_low for h in ("proxy_url", "url", "host", "ip")):
            reader = csv.DictReader(StringIO("\n".join(lines)))
            for idx, row in enumerate(reader, 2):
                norm_row = {str(k).strip().lower(): (v or "").strip() for k, v in row.items() if k}
                url_val = norm_row.get("proxy_url") or norm_row.get("url") or norm_row.get("proxy")
                if not url_val and norm_row.get("host") and norm_row.get("port"):
                    url_val = f"{norm_row['host']}:{norm_row['port']}"
                if not url_val:
                    continue
                try:
                    rv = norm_row.get("region_verified", "").lower() in ("1", "true", "yes")
                    en = norm_row.get("enabled", "true").lower() not in ("0", "false", "no")
                    w = int(norm_row.get("weight") or 1)
                    self.add_proxy(
                        proxy_url=url_val,
                        proxy_type=norm_row.get("proxy_type") or norm_row.get("type") or None,
                        provider=norm_row.get("provider") or "custom",
                        region=norm_row.get("region") or "",
                        region_verified=rv,
                        username=norm_row.get("username") or norm_row.get("user") or "",
                        password=norm_row.get("password") or norm_row.get("pass") or "",
                        weight=w,
                        enabled=en,
                    )
                    added += 1
                except Exception as exc:
                    errors.append(f"Row {idx}: {redact_secrets(str(exc))}")
        else:
            for idx, line in enumerate(lines, 1):
                try:
                    self.add_proxy(line)
                    added += 1
                except Exception as exc:
                    errors.append(f"Line {idx}: {redact_secrets(str(exc))}")
        return {"added": added, "errors": errors}

    def list_proxies(self, include_unhealthy: bool = True) -> list[dict]:
        with self._lock:
            recs = [self._proxies[pid] for pid in self._order if pid in self._proxies]
        if not include_unhealthy:
            recs = [r for r in recs if r.enabled and r.health_status != "unhealthy"]
        return [r.to_public_dict() for r in recs]

    def get_record(self, proxy_id: str) -> ProxyRecord | None:
        with self._lock:
            return self._proxies.get(proxy_id)

    def count(self) -> int:
        with self._lock:
            return len(self._proxies)

    def update_config(self, data: dict) -> dict:
        self.config.update(data)
        if self.store is not None:
            self.store.save_config(self.config.to_dict())
        return self.config.to_dict()

    # ---- SELECTION STRATEGIES ----
    def _eligible_candidates(
        self,
        domain: str = "",
        region: str | None = None,
        exclude_ids: set[str] | None = None,
    ) -> list[ProxyRecord]:
        policy = self.policy_guard.get_domain_policy(domain) if domain else DomainPolicy(domain="")
        if not policy.allow_proxies:
            return []
        req_region = (region or self.config.preferred_region or "").strip().upper()
        with self._lock:
            cands = [
                self._proxies[pid]
                for pid in self._order
                if pid in self._proxies
                and self._proxies[pid].enabled
                and self._proxies[pid].health_status != "unhealthy"
                and (not exclude_ids or pid not in exclude_ids)
            ]
        if policy.allowed_providers:
            allowed_p = {p.lower() for p in policy.allowed_providers}
            cands = [r for r in cands if r.provider.lower() in allowed_p]
        if self.config.approved_providers:
            app_p = set(self.config.approved_providers)
            cands = [r for r in cands if r.provider.lower() in app_p]
        if policy.allowed_regions:
            allowed_r = {r.upper() for r in policy.allowed_regions}
            cands = [r for r in cands if r.region_verified and r.region in allowed_r]
        if req_region:
            # Strict geographic safeguard: only return proxies with VERIFIED matching region
            cands = [r for r in cands if r.region_verified and r.region == req_region]
        return cands

    def select_proxy(
        self,
        target_url: str = "",
        strategy: str | None = None,
        region: str | None = None,
        session_id: str | None = None,
        exclude_ids: set[str] | None = None,
        force_enable: bool = False,
    ) -> ProxyRecord | None:
        """
        Select an approved, healthy proxy according to configured strategy & domain policy.
        Returns None cleanly when proxies are disabled or none are configured.
        """
        if target_url:
            self.policy_guard.validate_target_url(target_url)

        if not self.config.enable_proxy and not force_enable:
            return None

        domain = urlparse(target_url).netloc.lower() if target_url else ""
        cands = self._eligible_candidates(domain=domain, region=region, exclude_ids=exclude_ids)
        if not cands:
            return None

        strat = (strategy or self.config.strategy or "round_robin").lower()
        policy = self.policy_guard.get_domain_policy(domain) if domain else DomainPolicy(domain="")
        if policy.sticky_required and session_id:
            strat = "sticky_session"

        chosen: ProxyRecord | None = None

        if strat == "sticky_session" and session_id:
            skey = f"{session_id}|{domain}"
            now = time.time()
            with self._lock:
                pair = self._sticky_mem.get(skey)
            if pair is None and self.store is not None:
                pair = self.store.get_sticky(skey)
            if pair is not None:
                pid, exp = pair
                if exp > now and (not exclude_ids or pid not in exclude_ids):
                    rec = self.get_record(pid)
                    if rec and rec.enabled and rec.health_status != "unhealthy":
                        if not region or (rec.region_verified and rec.region == region.upper()):
                            chosen = rec

        if chosen is None:
            if strat == "weighted":
                weights = []
                for r in cands:
                    total = r.success_count + r.failure_count
                    rel = (r.success_count + 1) / (total + 2)
                    lat_factor = 1.0 / (1.0 + (r.latency_ms / 1000.0)) if r.latency_ms > 0 else 1.0
                    weights.append(max(0.01, r.weight * rel * lat_factor))
                chosen = random.choices(cands, weights=weights, k=1)[0]
            elif strat == "least_failure":
                chosen = min(
                    cands,
                    key=lambda r: (r.consecutive_failures, r.failure_count, r.latency_ms or 99999.0),
                )
            elif strat in ("lowest_latency", "geographic"):
                chosen = min(
                    cands,
                    key=lambda r: (
                        0 if r.latency_ms > 0 else 1,
                        r.latency_ms if r.latency_ms > 0 else 99999.0,
                        r.consecutive_failures,
                    ),
                )
            else:
                # round_robin (also fallback for sticky_session initial bind)
                with self._lock:
                    idx = self._rr_idx % len(cands)
                    self._rr_idx = (self._rr_idx + 1) % max(1, len(cands))
                chosen = cands[idx]

            if strat == "sticky_session" and session_id and chosen is not None:
                skey = f"{session_id}|{domain}"
                exp = time.time() + self.config.sticky_session_ttl
                with self._lock:
                    self._sticky_mem[skey] = (chosen.proxy_id, exp)
                if self.store is not None:
                    self.store.set_sticky(skey, chosen.proxy_id, exp)

        if chosen is not None:
            with self._lock:
                chosen.last_used_at = _now_iso()
        return chosen

    # ---- OUTCOME RECORDING ----
    def record_success(self, proxy_id: str, latency_ms: float = 0.0, domain: str = "") -> None:
        with self._lock:
            rec = self._proxies.get(proxy_id)
            if not rec:
                return
            rec.success_count += 1
            rec.consecutive_failures = 0
            rec.health_status = "healthy"
            if latency_ms > 0:
                rec.latency_ms = latency_ms if rec.latency_ms <= 0 else (0.7 * rec.latency_ms + 0.3 * latency_ms)
            rec.last_success_at = _now_iso()
            rec.last_error = ""
        if self.store is not None:
            self.store.upsert_proxy(rec)
            self.store.append_log(proxy_id, rec.provider, domain, "success", FailureCategory.NONE.value, latency_ms)

    def record_failure(self, proxy_id: str, category: FailureCategory,
                       error_msg: str = "", domain: str = "") -> None:
        """
        Record connection outcome.
        Only proxy/network transport failures count toward marking a proxy unhealthy.
        Target HTTP 403/429/CAPTCHA responses do NOT penalize proxy health.
        """
        safe_err = redact_secrets(error_msg)[:200]
        counts_toward_health = category in (FailureCategory.PROXY_ERROR, FailureCategory.NETWORK_TIMEOUT)
        with self._lock:
            rec = self._proxies.get(proxy_id)
            if not rec:
                return
            if counts_toward_health:
                rec.failure_count += 1
                rec.consecutive_failures += 1
                rec.last_error = safe_err
                if rec.consecutive_failures >= self.config.max_proxy_failures:
                    rec.health_status = "unhealthy"
            else:
                rec.last_error = safe_err
        if self.store is not None:
            self.store.upsert_proxy(rec)
            self.store.append_log(
                proxy_id, rec.provider, domain,
                "unhealthy" if (counts_toward_health and rec.health_status == "unhealthy") else "failure",
                category.value,
                detail=safe_err,
            )

    def stats_summary(self) -> dict:
        with self._lock:
            recs = list(self._proxies.values())
        total = len(recs)
        active = sum(1 for r in recs if r.enabled)
        healthy = sum(1 for r in recs if r.enabled and r.health_status == "healthy")
        unhealthy = sum(1 for r in recs if r.health_status == "unhealthy")
        lats = [r.latency_ms for r in recs if r.latency_ms > 0 and r.health_status != "unhealthy"]
        avg_lat = round(sum(lats) / len(lats), 1) if lats else 0.0
        tot_ok = sum(r.success_count for r in recs)
        tot_fail = sum(r.failure_count for r in recs)
        providers: dict[str, dict] = {}
        for r in recs:
            p = providers.setdefault(r.provider, {"total": 0, "healthy": 0, "success": 0, "failures": 0})
            p["total"] += 1
            if r.enabled and r.health_status != "unhealthy":
                p["healthy"] += 1
            p["success"] += r.success_count
            p["failures"] += r.failure_count
        return {
            "enable_proxy": self.config.enable_proxy,
            "strategy": self.config.strategy,
            "total_proxies": total,
            "active_proxies": active,
            "healthy_proxies": healthy,
            "unhealthy_proxies": unhealthy,
            "avg_latency_ms": avg_lat,
            "total_success": tot_ok,
            "total_failures": tot_fail,
            "providers": providers,
        }


# ---------------------------------------------------------------------------
#  PROXY HEALTH CHECK ENGINE (ASYNC VALIDATION + PERIODIC RECOVERY)
# ---------------------------------------------------------------------------
class ProxyHealthChecker:
    """Validates proxy connectivity, auth, and latency; auto-recovers unhealthy proxies."""

    def __init__(self, pool: ProxyPool):
        self.pool = pool
        self._stop_ev = threading.Event()
        self._thread: threading.Thread | None = None

    async def _check_one_async(self, rec: ProxyRecord, test_url: str, timeout_sec: float) -> dict:
        t0 = time.monotonic()
        auth_url = rec.authenticated_url(self.pool.vault)
        try:
            if HTTPX_OK:
                async with httpx.AsyncClient(
                    proxy=auth_url,
                    verify=_CA_FILE if _CA_FILE and os.path.exists(_CA_FILE) else True,
                    timeout=timeout_sec,
                    follow_redirects=True,
                ) as client:
                    resp = await client.get(test_url, headers={"User-Agent": "MajdiHealthCheck/1.0"})
                    lat = round((time.monotonic() - t0) * 1000.0, 1)
                    if resp.status_code == 407:
                        self.pool.record_failure(rec.proxy_id, FailureCategory.PROXY_ERROR, "HTTP 407 Proxy Auth Failed")
                        return {"proxy_id": rec.proxy_id, "healthy": False, "latency_ms": lat, "error": "Proxy Auth Failed (407)"}
                    if resp.status_code < 500:
                        self.pool.record_success(rec.proxy_id, latency_ms=lat, domain=urlparse(test_url).netloc)
                        return {"proxy_id": rec.proxy_id, "healthy": True, "latency_ms": lat, "error": ""}
                    self.pool.record_failure(rec.proxy_id, FailureCategory.TARGET_SERVER_ERROR, f"HTTP {resp.status_code}")
                    return {"proxy_id": rec.proxy_id, "healthy": False, "latency_ms": lat, "error": f"HTTP {resp.status_code}"}
            elif AIOHTTP_OK:
                if rec.server_url.startswith("socks"):
                    self.pool.record_failure(rec.proxy_id, FailureCategory.PROXY_ERROR, "Install httpx[socks] for SOCKS5 health checks")
                    return {"proxy_id": rec.proxy_id, "healthy": False, "latency_ms": 0.0, "error": "SOCKS5 requires httpx[socks]"}
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout_sec)) as sess:
                    async with sess.get(test_url, proxy=auth_url) as resp:
                        lat = round((time.monotonic() - t0) * 1000.0, 1)
                        if resp.status == 407:
                            self.pool.record_failure(rec.proxy_id, FailureCategory.PROXY_ERROR, "HTTP 407 Proxy Auth Failed")
                            return {"proxy_id": rec.proxy_id, "healthy": False, "latency_ms": lat, "error": "Proxy Auth Failed (407)"}
                        if resp.status < 500:
                            self.pool.record_success(rec.proxy_id, latency_ms=lat, domain=urlparse(test_url).netloc)
                            return {"proxy_id": rec.proxy_id, "healthy": True, "latency_ms": lat, "error": ""}
            return {"proxy_id": rec.proxy_id, "healthy": False, "latency_ms": 0.0, "error": "No HTTP client installed"}
        except Exception as exc:
            lat = round((time.monotonic() - t0) * 1000.0, 1)
            cat = classify_failure(exc=exc)
            self.pool.record_failure(rec.proxy_id, cat, f"{type(exc).__name__}: {str(exc)[:80]}")
            return {
                "proxy_id": rec.proxy_id,
                "healthy": False,
                "latency_ms": lat,
                "error": redact_secrets(f"{type(exc).__name__}: {str(exc)[:80]}"),
            }

    async def validate_all_async(self, test_url: str | None = None,
                                 only_enabled: bool = True) -> list[dict]:
        url = test_url or self.pool.config.health_check_url
        self.pool.policy_guard.validate_target_url(url)
        with self.pool._lock:
            recs = [r for r in self.pool._proxies.values() if (not only_enabled or r.enabled)]
        if not recs:
            return []
        sem = asyncio.Semaphore(max(1, self.pool.config.validation_concurrency))
        to = self.pool.config.connection_timeout

        async def _run(r: ProxyRecord):
            async with sem:
                return await self._check_one_async(r, url, to)

        return list(await asyncio.gather(*(_run(r) for r in recs)))

    def validate_all(self, test_url: str | None = None, only_enabled: bool = True) -> list[dict]:
        return _run_sync(self.validate_all_async(test_url=test_url, only_enabled=only_enabled))

    def start_periodic(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_ev.clear()

        def _loop():
            while not self._stop_ev.wait(max(10, self.pool.config.health_check_interval)):
                if self.pool.config.health_check and self.pool.count() > 0:
                    try:
                        self.validate_all()
                    except Exception:
                        pass

        self._thread = threading.Thread(target=_loop, daemon=True)
        self._thread.start()

    def stop_periodic(self) -> None:
        self._stop_ev.set()


# ---------------------------------------------------------------------------
#  LIBRARY-INDEPENDENT HTTP & BROWSER ADAPTERS + FAILOVER
# ---------------------------------------------------------------------------
class HttpProxyClientAdapter:
    """
    Unified proxy adapter supporting httpx, aiohttp, and curl_cffi with
    pooled sessions, resource cleanup, and policy-compliant automatic failover.
    """

    def __init__(self, pool: ProxyPool):
        self.pool = pool
        self._httpx_clients: dict[str, "httpx.AsyncClient"] = {}
        self._lock = asyncio.Lock() if False else threading.Lock()

    def build_client_config(self, library: str, target_url: str = "",
                            region: str | None = None, session_id: str | None = None) -> tuple[dict, ProxyRecord | None]:
        """Return library-specific proxy kwargs without binding caller to one client."""
        rec = self.pool.select_proxy(target_url=target_url, region=region, session_id=session_id)
        if rec is None:
            return {}, None
        auth_url = rec.authenticated_url(self.pool.vault)
        lib = library.lower()
        if lib == "httpx":
            return {"proxy": auth_url}, rec
        if lib == "aiohttp":
            return {"proxy": auth_url}, rec
        if lib == "curl_cffi":
            return {"proxies": {"http": auth_url, "https": auth_url}}, rec
        raise ValueError(f"Unsupported HTTP client library: {library}")

    async def get_httpx_client(self, proxy_rec: ProxyRecord | None) -> "httpx.AsyncClient":
        if not HTTPX_OK:
            raise RuntimeError("httpx is required")
        key = proxy_rec.proxy_id if proxy_rec else "__direct__"
        with self._lock:
            cli = self._httpx_clients.get(key)
            if cli is not None and not cli.is_closed:
                return cli
            auth_url = proxy_rec.authenticated_url(self.pool.vault) if proxy_rec else None
            cli = httpx.AsyncClient(
                http2=True,
                proxy=auth_url,
                verify=_CA_FILE if _CA_FILE and os.path.exists(_CA_FILE) else True,
                timeout=self.pool.config.connection_timeout,
                limits=httpx.Limits(max_connections=128, max_keepalive_connections=64),
                follow_redirects=True,
            )
            self._httpx_clients[key] = cli
            return cli

    async def aclose(self) -> None:
        with self._lock:
            clients = list(self._httpx_clients.values())
            self._httpx_clients.clear()
        for c in clients:
            try:
                await c.aclose()
            except Exception:
                pass

    async def fetch_with_failover(
        self,
        url: str,
        headers: dict | None = None,
        region: str | None = None,
        session_id: str | None = None,
        max_failovers: int = 2,
    ) -> dict:
        """
        Execute GET through pooled httpx client with automatic failover ONLY on
        proxy/transport failures. Never switches IP on HTTP 403, 429, or CAPTCHA.
        """
        self.pool.policy_guard.validate_target_url(url)
        domain = urlparse(url).netloc.lower()
        excluded: set[str] = set()
        attempts = 0
        last_cat = FailureCategory.NONE
        last_err = ""

        while True:
            rec = self.pool.select_proxy(
                target_url=url, region=region, session_id=session_id, exclude_ids=excluded
            )
            if self.pool.config.enable_proxy and rec is None and excluded:
                # No more healthy proxies available for failover
                return {"status": 0, "body": b"", "headers": {}, "proxy_id": None,
                        "category": last_cat.value, "error": last_err or "No healthy proxy available"}

            client = await self.get_httpx_client(rec)
            t0 = time.monotonic()
            try:
                resp = await client.get(url, headers=headers or {})
                lat = round((time.monotonic() - t0) * 1000.0, 1)
                st = resp.status_code
                cat = classify_failure(status=st)
                if cat in (FailureCategory.TARGET_RATE_LIMIT, FailureCategory.TARGET_FORBIDDEN, FailureCategory.TARGET_CHALLENGE):
                    # Respect access restrictions — do NOT switch proxy/IP
                    if rec is not None:
                        self.pool.record_failure(rec.proxy_id, cat, f"HTTP {st}", domain=domain)
                    return {
                        "status": st, "body": resp.content, "headers": dict(resp.headers),
                        "proxy_id": rec.proxy_id if rec else None,
                        "category": cat.value, "error": f"Target returned HTTP {st}",
                    }
                if cat == FailureCategory.PROXY_ERROR and rec is not None:
                    self.pool.record_failure(rec.proxy_id, cat, f"HTTP {st}", domain=domain)
                    excluded.add(rec.proxy_id)
                    last_cat, last_err = cat, f"HTTP {st}"
                    if should_failover(cat, self.pool.config) and attempts < max_failovers:
                        attempts += 1
                        if self.pool.store is not None:
                            self.pool.store.append_log(rec.proxy_id, rec.provider, domain, "failover", cat.value, lat, f"Retry failover #{attempts}")
                        continue
                if rec is not None and st < 500:
                    self.pool.record_success(rec.proxy_id, latency_ms=lat, domain=domain)
                return {
                    "status": st, "body": resp.content, "headers": dict(resp.headers),
                    "proxy_id": rec.proxy_id if rec else None,
                    "category": cat.value, "error": "" if st < 400 else f"HTTP {st}",
                }
            except Exception as exc:
                lat = round((time.monotonic() - t0) * 1000.0, 1)
                cat = classify_failure(exc=exc)
                last_cat = cat
                last_err = redact_secrets(f"{type(exc).__name__}: {str(exc)[:100]}")
                if rec is not None:
                    self.pool.record_failure(rec.proxy_id, cat, last_err, domain=domain)
                    excluded.add(rec.proxy_id)
                    if should_failover(cat, self.pool.config) and attempts < max_failovers:
                        attempts += 1
                        if self.pool.store is not None:
                            self.pool.store.append_log(rec.proxy_id, rec.provider, domain, "failover", cat.value, lat, last_err)
                        continue
                return {
                    "status": 0, "body": b"", "headers": {},
                    "proxy_id": rec.proxy_id if rec else None,
                    "category": cat.value, "error": last_err,
                }

    def fetch_curl_cffi_sync(self, url: str, headers: dict | None = None,
                             region: str | None = None, session_id: str | None = None) -> dict:
        if not CURL_CFFI_OK:
            raise RuntimeError("curl_cffi is not installed (optional adapter)")
        self.pool.policy_guard.validate_target_url(url)
        domain = urlparse(url).netloc.lower()
        kwargs, rec = self.build_client_config("curl_cffi", target_url=url, region=region, session_id=session_id)
        t0 = time.monotonic()
        try:
            with curl_requests.Session() as sess:
                r = sess.get(url, headers=headers or {}, timeout=self.pool.config.connection_timeout, **kwargs)
                lat = round((time.monotonic() - t0) * 1000.0, 1)
                cat = classify_failure(status=r.status_code)
                if rec is not None:
                    if cat == FailureCategory.NONE or r.status_code < 400:
                        self.pool.record_success(rec.proxy_id, latency_ms=lat, domain=domain)
                    else:
                        self.pool.record_failure(rec.proxy_id, cat, f"HTTP {r.status_code}", domain=domain)
                return {"status": r.status_code, "body": r.content, "headers": dict(r.headers),
                        "proxy_id": rec.proxy_id if rec else None, "category": cat.value}
        except Exception as exc:
            cat = classify_failure(exc=exc)
            err = redact_secrets(f"{type(exc).__name__}: {str(exc)[:100]}")
            if rec is not None:
                self.pool.record_failure(rec.proxy_id, cat, err, domain=domain)
            return {"status": 0, "body": b"", "headers": {}, "proxy_id": rec.proxy_id if rec else None,
                    "category": cat.value, "error": err}


class BrowserProxyAdapter:
    """
    Playwright & Camoufox proxy integration with context-level sticky sessions,
    cookie persistence, proxy failure detection, and graceful restarts.
    Never randomizes browser fingerprints to evade website security systems.
    """

    def __init__(self, pool: ProxyPool):
        self.pool = pool

    def build_browser_proxy_config(
        self,
        target_url: str = "",
        region: str | None = None,
        session_id: str | None = None,
        worker_id: str | None = None,
    ) -> tuple[dict | None, ProxyRecord | None]:
        """
        Return Playwright/Camoufox launch/context `proxy` dict:
        {"server": "http://host:port", "username": "...", "password": "..."}
        """
        rec = self.pool.select_proxy(
            target_url=target_url,
            strategy="sticky_session" if session_id else None,
            region=region,
            session_id=session_id or worker_id,
        )
        if rec is None:
            return None, None
        cfg: dict[str, Any] = {"server": rec.server_url}
        if rec.username:
            cfg["username"] = rec.username
        if rec.password_enc:
            cfg["password"] = self.pool.vault.decrypt(rec.password_enc)
        return cfg, rec

    def build_context_options(
        self,
        target_url: str = "",
        storage_state_path: str | None = None,
        region: str | None = None,
        session_id: str | None = None,
    ) -> tuple[dict, ProxyRecord | None]:
        proxy_cfg, rec = self.build_browser_proxy_config(
            target_url=target_url, region=region, session_id=session_id
        )
        opts: dict[str, Any] = {}
        if proxy_cfg:
            opts["proxy"] = proxy_cfg
        if storage_state_path and os.path.exists(storage_state_path):
            opts["storage_state"] = storage_state_path
        return opts, rec

    def detect_browser_proxy_error(self, exc: Exception, rec: ProxyRecord | None,
                                   domain: str = "") -> FailureCategory:
        cat = classify_failure(exc=exc)
        if rec is not None:
            self.pool.record_failure(rec.proxy_id, cat, str(exc)[:120], domain=domain)
        return cat

    async def launch_with_proxy(self, engine: str = "playwright", target_url: str = "",
                                session_id: str | None = None, headless: bool = True,
                                storage_state_path: str | None = None):
        """
        Launch Playwright or Camoufox browser/context bound to an approved sticky proxy,
        returning (browser_or_ctx, proxy_record, cleanup_coro).
        """
        proxy_cfg, rec = self.build_browser_proxy_config(target_url=target_url, session_id=session_id)
        eng = engine.lower()
        if eng == "camoufox":
            try:
                from camoufox.async_api import AsyncCamoufox
            except Exception as exc:
                raise RuntimeError("camoufox is not installed") from exc
            ctx_mgr = AsyncCamoufox(headless=headless, proxy=proxy_cfg)
            browser = await ctx_mgr.__aenter__()
            return browser, rec, lambda: ctx_mgr.__aexit__(None, None, None)

        try:
            from playwright.async_api import async_playwright
        except Exception as exc:
            raise RuntimeError("playwright is not installed") from exc
        pw = await async_playwright().start()
        launch_kw: dict[str, Any] = {"headless": headless}
        if proxy_cfg:
            launch_kw["proxy"] = proxy_cfg
        browser = await pw.chromium.launch(**launch_kw)
        ctx_kw: dict[str, Any] = {}
        if storage_state_path and os.path.exists(storage_state_path):
            ctx_kw["storage_state"] = storage_state_path
        context = await browser.new_context(**ctx_kw)

        async def _cleanup():
            try:
                if storage_state_path:
                    await context.storage_state(path=storage_state_path)
            except Exception:
                pass
            try:
                await context.close()
                await browser.close()
                await pw.stop()
            except Exception:
                pass

        return context, rec, _cleanup


# ---------------------------------------------------------------------------
#  DISTRIBUTED WORKER COORDINATOR (REDIS + SQLITE WAL FALLBACK)
# ---------------------------------------------------------------------------
class DistributedProxyCoordinator:
    """
    Coordinates authorized distributed workers across a central proxy registry.
    Uses Redis when REDIS_URL + redis-py are available, otherwise SQLite WAL.
    """

    def __init__(self, pool: ProxyPool, redis_url: str | None = None):
        self.pool = pool
        self.redis_url = (redis_url or os.environ.get("REDIS_URL", "")).strip()
        self._redis = None
        if self.redis_url and REDIS_OK:
            try:
                self._redis = _redis_mod.from_url(self.redis_url, decode_responses=True)
                self._redis.ping()
            except Exception:
                self._redis = None

    def backend_name(self) -> str:
        return "redis" if self._redis is not None else "sqlite_wal"

    def assign_worker(self, worker_id: str, target_url: str = "",
                      region: str | None = None) -> ProxyRecord | None:
        rec = self.pool.select_proxy(
            target_url=target_url, region=region, session_id=f"worker:{worker_id}"
        )
        if rec is None:
            return None
        if self._redis is not None:
            self._redis.hset(
                f"majdi:worker:{worker_id}",
                mapping={"proxy_id": rec.proxy_id, "provider": rec.provider, "ts": str(time.time())},
            )
            self._redis.expire(f"majdi:worker:{worker_id}", 300)
        elif self.pool.store is not None:
            self.pool.store.assign_worker(worker_id, rec.proxy_id, rec.provider)
        return rec

    def release_worker(self, worker_id: str) -> None:
        if self._redis is not None:
            try:
                self._redis.delete(f"majdi:worker:{worker_id}")
            except Exception:
                pass
        elif self.pool.store is not None:
            self.pool.store.release_worker(worker_id)

    def active_workers(self) -> list[dict]:
        if self._redis is not None:
            out = []
            for key in self._redis.scan_iter("majdi:worker:*"):
                data = self._redis.hgetall(key)
                if data:
                    out.append({
                        "worker_id": key.removeprefix("majdi:worker:"),
                        "proxy_id": data.get("proxy_id", ""),
                        "provider": data.get("provider", ""),
                        "heartbeat_at": float(data.get("ts") or 0),
                    })
            return out
        if self.pool.store is not None:
            return self.pool.store.list_workers()
        return []


# ---------------------------------------------------------------------------
#  COROUTINE HELPER & GLOBAL SINGLETON
# ---------------------------------------------------------------------------
def _run_sync(coro):
    try:
        asyncio.get_running_loop()
        box: dict[str, Any] = {}

        def _t():
            try:
                box["res"] = _run_coro_win_safe(coro)
            except Exception as exc:
                box["err"] = exc

        th = threading.Thread(target=_t, daemon=True)
        th.start()
        th.join()
        if "err" in box:
            raise box["err"]
        return box.get("res")
    except RuntimeError:
        return _run_coro_win_safe(coro)


def _run_coro_win_safe(coro):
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


GLOBAL_PROXY_POOL = ProxyPool()
GLOBAL_HEALTH_CHECKER = ProxyHealthChecker(GLOBAL_PROXY_POOL)
GLOBAL_COORDINATOR = DistributedProxyCoordinator(GLOBAL_PROXY_POOL)
