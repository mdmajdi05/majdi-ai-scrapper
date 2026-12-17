"""
100M+ Scale Memory-Safe Streaming Storage (`DuckDB` primary with seamless `SQLite WAL` fallback).
Buffers small chunks (BATCH_SIZE=1000), deduplicates via INSERT OR IGNORE on `product_id`,
tracks visited pagination URLs for resume-after-crash, and holds <200MB RAM.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from typing import Iterator

try:
    import duckdb
    DUCKDB_OK = True
except ImportError:
    duckdb = None
    DUCKDB_OK = False


def _serialize_record(item: dict) -> tuple[str, str, str, str]:
    from universal_scraper.models import compute_product_id

    url = str(item.get("url") or "").strip()
    title = str(item.get("title") or "").strip()
    sku = str(item.get("sku") or "").strip()
    pid = str(item.get("product_id") or item.get("id") or "")
    if not pid:
        pid = compute_product_id(url, title, sku)
    payload = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
    return pid, url, title, payload


class StreamingStorage:
    """Thread-safe buffered disk storage supporting DuckDB and SQLite WAL."""

    def __init__(self, job_name: str, data_dir: str = "scraped_data",
                 batch_size: int = 1000, reset: bool = False,
                 prefer_duckdb: bool = True):
        os.makedirs(data_dir, exist_ok=True)
        safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", job_name or "universal").strip("_")[:64] or "universal"
        self.job_name = safe
        self.data_dir = data_dir
        self.batch_size = max(1, int(batch_size))
        self._lock = threading.Lock()
        self._buffer: list[dict] = []
        self._live_writer = None
        self.use_duckdb = bool(prefer_duckdb and DUCKDB_OK)

        if self.use_duckdb:
            self.db_path = os.path.join(data_dir, f"uhs_{safe}.duckdb")
            if reset and os.path.exists(self.db_path):
                try:
                    os.remove(self.db_path)
                except OSError:
                    pass
            self._conn = duckdb.connect(self.db_path)
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS products ("
                "product_id VARCHAR PRIMARY KEY, url VARCHAR, title VARCHAR, data_json VARCHAR)"
            )
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS done_urls (url VARCHAR PRIMARY KEY)"
            )
        else:
            self.db_path = os.path.join(data_dir, f"uhs_{safe}.sqlite")
            if reset:
                for p in (self.db_path, self.db_path + "-wal", self.db_path + "-shm"):
                    if os.path.exists(p):
                        try:
                            os.remove(p)
                        except OSError:
                            pass
            self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=60.0)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA cache_size=-32000")
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS products ("
                "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
                "product_id TEXT UNIQUE, url TEXT, title TEXT, data_json TEXT)"
            )
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS done_urls (url TEXT PRIMARY KEY)"
            )
            self._conn.commit()

    def set_live_writer(self, writer) -> None:
        with self._lock:
            self._live_writer = writer

    def add_item(self, item: dict) -> int:
        with self._lock:
            self._buffer.append(item)
            if len(self._buffer) >= self.batch_size:
                return self._flush_locked()
        return 0

    def add_batch(self, items: list[dict], flush_now: bool = True) -> int:
        if not items:
            return 0
        with self._lock:
            self._buffer.extend(items)
            if flush_now or len(self._buffer) >= self.batch_size:
                return self._flush_locked()
        return 0

    def flush(self) -> int:
        with self._lock:
            return self._flush_locked()

    def _flush_locked(self) -> int:
        if not self._buffer:
            return 0
        chunk = self._buffer
        self._buffer = []
        rows = [_serialize_record(it) for it in chunk if isinstance(it, dict)]
        if not rows:
            return 0

        deduped: list[tuple[tuple[str, str, str, str], dict]] = []
        seen_batch: set[str] = set()
        for idx, rec in enumerate(rows):
            pid = rec[0]
            if pid not in seen_batch:
                seen_batch.add(pid)
                deduped.append((rec, chunk[idx]))

        pids = [r[0][0] for r in deduped]
        existing: set[str] = set()
        for off in range(0, len(pids), 400):
            part = pids[off:off + 400]
            ph = ",".join("?" for _ in part)
            cur = self._conn.execute(
                f"SELECT product_id FROM products WHERE product_id IN ({ph})", part
            )
            existing.update(r[0] for r in cur.fetchall())

        fresh_rows = [rec for rec, _ in deduped if rec[0] not in existing]
        fresh_items = [item for rec, item in deduped if rec[0] not in existing]
        if fresh_rows:
            if self.use_duckdb:
                self._conn.executemany(
                    "INSERT OR IGNORE INTO products (product_id, url, title, data_json) VALUES (?, ?, ?, ?)",
                    fresh_rows,
                )
            else:
                self._conn.executemany(
                    "INSERT OR IGNORE INTO products (product_id, url, title, data_json) VALUES (?, ?, ?, ?)",
                    fresh_rows,
                )
                self._conn.commit()
            if self._live_writer is not None:
                try:
                    self._live_writer.append(fresh_items)
                except Exception:
                    pass
        return len(fresh_rows)

    def mark_url_done(self, url: str) -> None:
        if not url:
            return
        with self._lock:
            if self.use_duckdb:
                self._conn.execute("INSERT OR IGNORE INTO done_urls (url) VALUES (?)", [url])
            else:
                self._conn.execute("INSERT OR IGNORE INTO done_urls (url) VALUES (?)", (url,))
                self._conn.commit()

    def is_url_done(self, url: str) -> bool:
        with self._lock:
            cur = self._conn.execute("SELECT 1 FROM done_urls WHERE url = ? LIMIT 1", (url,))
            return cur.fetchone() is not None

    def count(self) -> int:
        with self._lock:
            self._flush_locked()
            cur = self._conn.execute("SELECT COUNT(*) FROM products")
            row = cur.fetchone()
            return int(row[0]) if row else 0

    def iter_batches(self, batch_size: int = 50_000) -> Iterator[list[dict]]:
        """Stream rows from disk via cursor.fetchmany without holding dataset in RAM."""
        self.flush()
        with self._lock:
            order = "" if self.use_duckdb else " ORDER BY seq"
            cur = self._conn.execute(f"SELECT data_json FROM products{order}")
            while True:
                rows = cur.fetchmany(batch_size)
                if not rows:
                    break
                yield [json.loads(r[0]) for r in rows]

    def sample(self, n: int = 200) -> list[dict]:
        self.flush()
        with self._lock:
            order = "" if self.use_duckdb else " ORDER BY seq"
            cur = self._conn.execute(f"SELECT data_json FROM products{order} LIMIT ?", (int(n),))
            return [json.loads(r[0]) for r in cur.fetchall()]

    def close(self) -> None:
        with self._lock:
            try:
                self._flush_locked()
            except Exception:
                pass
            try:
                self._conn.close()
            except Exception:
                pass


class DuckDBStorage(StreamingStorage):
    """Compatibility alias supporting `add_items`, `mark_url_visited`, `is_url_visited`, `get_total_count`."""

    def __init__(self, job_name: str = "default", data_dir: str = "scraped_data",
                 batch_size: int = 1000, reset: bool = False):
        super().__init__(job_name=job_name, data_dir=data_dir, batch_size=batch_size, reset=reset)

    def add_items(self, items: list[dict]) -> int:
        normed = [it.to_scraper_dict() if hasattr(it, "to_scraper_dict") else it for it in items]
        return self.add_batch(normed, flush_now=True)

    def mark_url_visited(self, url: str) -> None:
        self.mark_url_done(url)

    def is_url_visited(self, url: str) -> bool:
        return self.is_url_done(url)

    def get_total_count(self) -> int:
        return self.count()
