#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
load_tester.py — Authorized Staging / Owned-System Load Testing Module
======================================================================
Separate load-testing tool integrated with Layer 9 ProxyPool.
Strictly intended ONLY for owned infrastructure, staging environments, or
systems with explicit written testing authorization.

Safeguards:
  * Explicit `authorized=True` flag required to run.
  * Configurable traffic ceilings (max_rps, max_concurrency, max_requests, duration_sec).
  * Instant emergency shutdown via `emergency_stop()`.
"""

from __future__ import annotations

import asyncio
import statistics
import threading
import time
from dataclasses import dataclass, field

from proxy_manager import (
    GLOBAL_PROXY_POOL,
    HttpProxyClientAdapter,
    ProxyPool,
    _run_coro_win_safe,
)


@dataclass
class LoadTestConfig:
    target_url: str
    authorized: bool = False          # Must be explicitly set True by authorized operator
    max_concurrency: int = 10
    max_rps: float = 20.0             # Strict traffic ceiling
    max_requests: int = 100
    duration_sec: float = 30.0
    use_proxies: bool = False


@dataclass
class LoadTestReport:
    total_requests: int = 0
    success_2xx: int = 0
    errors: int = 0
    status_counts: dict[int, int] = field(default_factory=dict)
    elapsed_sec: float = 0.0
    achieved_rps: float = 0.0
    p50_ms: float = 0.0
    p95_ms: float = 0.0
    p99_ms: float = 0.0
    aborted_by_emergency_stop: bool = False


class AuthorizedLoadTester:
    """Bounded load tester with RPS token-bucket ceiling and emergency shutdown."""

    def __init__(self, pool: ProxyPool | None = None):
        self.pool = pool or GLOBAL_PROXY_POOL
        self._stop_ev = threading.Event()

    def emergency_stop(self) -> None:
        self._stop_ev.set()

    def reset_stop(self) -> None:
        self._stop_ev.clear()

    def run(self, cfg: LoadTestConfig) -> LoadTestReport:
        if not cfg.authorized:
            raise PermissionError(
                "Load test refused: explicit authorization (authorized=True) for owned/staging targets is required."
            )
        self.reset_stop()
        return _run_coro_win_safe(self._run_async(cfg))

    async def _run_async(self, cfg: LoadTestConfig) -> LoadTestReport:
        adapter = HttpProxyClientAdapter(self.pool)
        prev_enable = self.pool.config.enable_proxy
        if cfg.use_proxies:
            self.pool.config.enable_proxy = True

        t0 = time.monotonic()
        deadline = t0 + max(0.5, cfg.duration_sec)
        min_interval = 1.0 / max(0.1, cfg.max_rps)
        rate_lock = asyncio.Lock()
        next_slot = [t0]
        issued = [0]

        latencies: list[float] = []
        status_counts: dict[int, int] = {}
        ok_cnt = [0]
        err_cnt = [0]
        stat_lock = threading.Lock()

        async def _worker():
            while not self._stop_ev.is_set() and time.monotonic() < deadline:
                async with rate_lock:
                    if issued[0] >= cfg.max_requests:
                        return
                    issued[0] += 1
                    now = time.monotonic()
                    wait = next_slot[0] - now
                    next_slot[0] = max(now, next_slot[0]) + min_interval
                if wait > 0:
                    await asyncio.sleep(wait)
                if self._stop_ev.is_set() or time.monotonic() >= deadline:
                    return
                r0 = time.monotonic()
                res = await adapter.fetch_with_failover(cfg.target_url, max_failovers=1)
                lat = (time.monotonic() - r0) * 1000.0
                st = int(res.get("status") or 0)
                with stat_lock:
                    latencies.append(lat)
                    status_counts[st] = status_counts.get(st, 0) + 1
                    if 200 <= st < 300:
                        ok_cnt[0] += 1
                    else:
                        err_cnt[0] += 1

        try:
            workers = max(1, min(cfg.max_concurrency, cfg.max_requests))
            await asyncio.gather(*(_worker() for _ in range(workers)))
        finally:
            self.pool.config.enable_proxy = prev_enable
            await adapter.aclose()

        elapsed = max(0.001, time.monotonic() - t0)
        sorted_lats = sorted(latencies)

        def _pct(p: float) -> float:
            if not sorted_lats:
                return 0.0
            idx = min(len(sorted_lats) - 1, int(round((p / 100.0) * (len(sorted_lats) - 1))))
            return round(sorted_lats[idx], 2)

        tot = ok_cnt[0] + err_cnt[0]
        return LoadTestReport(
            total_requests=tot,
            success_2xx=ok_cnt[0],
            errors=err_cnt[0],
            status_counts=status_counts,
            elapsed_sec=round(elapsed, 3),
            achieved_rps=round(tot / elapsed, 2),
            p50_ms=_pct(50),
            p95_ms=_pct(95),
            p99_ms=_pct(99),
            aborted_by_emergency_stop=self._stop_ev.is_set(),
        )
