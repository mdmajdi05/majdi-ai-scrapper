"""
Async Orchestrator & CLI Entrypoint for the Universal Hybrid Web Scraper (`universal_scraper`).
Zero-AI & Zero-Paid-API out-of-the-box, with 100M+ DuckDB/SQLite WAL streaming and multi-format export.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from typing import Callable
from urllib.parse import urlparse

from universal_scraper.config import ScraperConfig, get_config
from universal_scraper.exporter import StreamingExporter
from universal_scraper.extractors import extract_products_cascade
from universal_scraper.fetcher import SmartFetcher
from universal_scraper.pagination import discover_pagination_urls, normalize_scope
from universal_scraper.storage import StreamingStorage


class UniversalScraperEngine:
    """End-to-end orchestrator uniting Fetcher, Extractors, Pagination, Storage & Exporter."""

    def __init__(self, cfg: ScraperConfig | None = None):
        self.cfg = cfg or get_config()
        self.fetcher = SmartFetcher(self.cfg)
        self.exporter = StreamingExporter(
            excel_max_rows=self.cfg.excel_max_rows,
            batch_size=self.cfg.export_chunk_size,
        )

    async def scrape_url(
        self,
        url: str,
        page_mode: str = "all",
        page_start: int = 1,
        page_end: int | None = None,
        job_name: str | None = None,
        reset: bool = True,
        on_progress: Callable[[dict], None] | None = None,
        live_writer=None,
    ) -> tuple[StreamingStorage, dict]:
        mode, p_start, p_end = normalize_scope(page_mode, page_start, page_end)
        slug = job_name or re.sub(r"[^a-zA-Z0-9]+", "_", urlparse(url).netloc + urlparse(url).path).strip("_")
        storage = StreamingStorage(
            slug, data_dir=self.cfg.data_dir, batch_size=self.cfg.batch_size, reset=reset
        )
        if live_writer is not None:
            storage.set_live_writer(live_writer)

        stats = {"pages_done": 0, "pages_total": 1, "products": 0, "blocked": False, "method": "none"}
        try:
            res1 = await self.fetcher.fetch(url, worker_id=0)
            if res1.blocked:
                stats["blocked"] = True
                return storage, stats
            if res1.status != 200 or not res1.html:
                return storage, stats

            pending = discover_pagination_urls(
                res1.html,
                url,
                page_mode=mode,
                page_start=p_start,
                page_end=p_end,
                max_pages=self.cfg.max_pages,
            )

            include_first = (mode == "all") or (p_start == 1)
            if include_first:
                items1, m1 = await extract_products_cascade(res1.html, url, self.cfg)
                if items1:
                    storage.add_batch(items1)
                    stats["method"] = m1
                storage.mark_url_done(url)
                stats["pages_done"] += 1

            visited = {url}
            todo = [u for u in pending if u not in visited]
            stats["pages_total"] = stats["pages_done"] + len(todo)
            if on_progress:
                on_progress({"pages_done": stats["pages_done"], "pages_total": stats["pages_total"], "count": storage.count()})

            sem = asyncio.Semaphore(max(1, min(self.cfg.global_workers, 64)))
            wave_cap = self.cfg.max_pages

            while todo and stats["pages_done"] < wave_cap:
                batch = todo[:max(1, wave_cap - stats["pages_done"])]
                todo = []
                visited.update(batch)
                next_discovered: list[str] = []

                async def _worker(idx: int, pg_url: str):
                    if storage.is_url_done(pg_url):
                        return
                    async with sem:
                        r = await self.fetcher.fetch(pg_url, worker_id=idx + 1, referer=url)
                    if r.blocked or r.status != 200 or not r.html:
                        return
                    items, method = await extract_products_cascade(r.html, pg_url, self.cfg)
                    if items:
                        storage.add_batch(items)
                        stats["method"] = method
                    storage.mark_url_done(pg_url)
                    stats["pages_done"] += 1
                    if mode == "all":
                        more = discover_pagination_urls(
                            r.html, pg_url, page_mode="all", max_pages=self.cfg.max_pages
                        )
                        next_discovered.extend(more)
                    if on_progress:
                        on_progress({"pages_done": stats["pages_done"], "pages_total": stats["pages_total"], "count": storage.count()})

                await asyncio.gather(*(_worker(i, u) for i, u in enumerate(batch)))
                if mode == "all":
                    todo = [u for u in dict.fromkeys(next_discovered) if u not in visited]
                    stats["pages_total"] = max(stats["pages_total"], stats["pages_done"] + len(todo))

            storage.flush()
            stats["products"] = storage.count()
            return storage, stats
        finally:
            await self.fetcher.close()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Universal Hybrid Web Scraper (Zero-AI Default, 100M+ Ready)")
    p.add_argument("--url", required=True, help="Target product or listing/category URL")
    p.add_argument("--pages", choices=["one", "range", "all"], default="all", help="Pagination scope")
    p.add_argument("--start", type=int, default=1, help="Start page number")
    p.add_argument("--end", type=int, default=None, help="End page number (when --pages range)")
    p.add_argument("--rate-profile", choices=["safe", "balanced", "turbo"], default="balanced")
    p.add_argument("--workers", type=int, default=None, help="Override global concurrency")
    p.add_argument("--use-ai", action="store_true", help="Enable optional LLM fallback")
    p.add_argument("--ai-provider", default="ollama", help="ollama | gemini | openai | groq | anthropic")
    p.add_argument("--use-paid-api", action="store_true", help="Enable optional Paid API fallback")
    p.add_argument("--export", default="jsonl", help="Comma-separated formats: jsonl,json,csv,xlsx,parquet")
    p.add_argument("--out-dir", default="scraped_data", help="Output folder")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    cfg = get_config()
    cfg.apply_rate_profile(args.rate_profile)
    if args.workers:
        cfg.global_workers = max(1, min(300, args.workers))
    if args.use_ai:
        cfg.use_ai = True
        cfg.ai_provider = args.ai_provider.lower()
    if args.use_paid_api:
        cfg.use_paid_api = True
    cfg.data_dir = args.out_dir

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    eng = UniversalScraperEngine(cfg)
    storage, stats = asyncio.run(
        eng.scrape_url(args.url, page_mode=args.pages, page_start=args.start, page_end=args.end)
    )
    print(f"Scraped {stats['products']} products across {stats['pages_done']} pages (method={stats['method']})")

    stem = re.sub(r"[^a-zA-Z0-9]+", "_", urlparse(args.url).netloc).strip("_") or "export"
    out_files: list[str] = []
    for fmt in [f.strip().lower() for f in args.export.split(",") if f.strip()]:
        target = os.path.join(args.out_dir, f"{stem}.{fmt}")
        if fmt == "jsonl":
            out_files.extend(eng.exporter.export_jsonl(storage, target))
        elif fmt == "json":
            out_files.extend(eng.exporter.export_json(storage, target))
        elif fmt == "csv":
            out_files.extend(eng.exporter.export_csv(storage, target))
        elif fmt in ("xlsx", "excel"):
            out_files.extend(eng.exporter.export_excel_split(storage, os.path.join(args.out_dir, f"{stem}.xlsx")))
        elif fmt == "parquet":
            out_files.extend(eng.exporter.export_parquet(storage, target))
    storage.close()
    print("Exported files:", out_files)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
