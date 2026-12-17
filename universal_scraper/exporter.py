"""
Memory-Safe Multi-Format Streaming Exporter for 100M+ Records.
Supports:
  - JSONL (.jsonl) with optional row/part auto-splitting
  - Auto-Split Excel (.xlsx) at 1,000,000 rows/file (respecting 1,048,576 limit)
  - Streaming CSV (.csv)
  - Apache Parquet (.parquet) via DuckDB native COPY or PyArrow
  - Standard JSON (.json)
"""
from __future__ import annotations

import csv
import json
import os
from typing import Callable, Iterable

try:
    import xlsxwriter
    XLSXWRITER_OK = True
except ImportError:
    xlsxwriter = None
    XLSXWRITER_OK = False

try:
    import openpyxl
    OPENPYXL_OK = True
except ImportError:
    openpyxl = None
    OPENPYXL_OK = False

try:
    import pyarrow as pa
    import pyarrow.parquet as pq
    PYARROW_OK = True
except ImportError:
    pa = None
    pq = None
    PYARROW_OK = False


DEFAULT_EXPORT_FIELDS = [
    "product_id",
    "title",
    "price",
    "currency",
    "original_price",
    "sku",
    "brand",
    "category",
    "availability",
    "url",
    "image_url",
    "description",
    "source_domain",
    "extraction_method",
    "scraped_at",
]


def _flat(val):
    if val is None:
        return ""
    if isinstance(val, (list, dict)):
        return json.dumps(val, ensure_ascii=False)
    return val


class StreamingExporter:
    """Export records directly from `StreamingStorage` in constant RAM."""

    def __init__(self, excel_max_rows: int = 1_000_000, batch_size: int = 50_000):
        self.excel_max_rows = max(1, min(1_048_500, int(excel_max_rows)))
        self.batch_size = max(100, int(batch_size))

    def _iter_source(self, source) -> Iterable[list[dict]]:
        if hasattr(source, "iter_batches"):
            return source.iter_batches(self.batch_size)
        return [list(source)]

    def export_jsonl(self, source, out_path: str, fields: list[str] | None = None,
                     split_rows: int | None = None) -> list[str]:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        base, ext = os.path.splitext(out_path)
        ext = ext or ".jsonl"
        flds = fields or DEFAULT_EXPORT_FIELDS

        files: list[str] = []
        part = 1
        row_in_file = 0
        fh = None

        def _open_next():
            nonlocal fh, part, row_in_file
            if fh is not None:
                fh.close()
            path = out_path if (not split_rows and part == 1) else f"{base}_part_{part}{ext}"
            fh = open(path, "w", encoding="utf-8", buffering=1 << 16)
            files.append(path)
            part += 1
            row_in_file = 0

        _open_next()
        try:
            for batch in self._iter_source(source):
                for rec in batch:
                    if split_rows and row_in_file >= split_rows:
                        _open_next()
                    obj = {k: rec.get(k) for k in flds} if fields else rec
                    fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
                    row_in_file += 1
        finally:
            if fh is not None:
                fh.close()
        return files

    def export_json(self, source, out_path: str, fields: list[str] | None = None,
                    meta: dict | None = None) -> list[str]:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        flds = fields or DEFAULT_EXPORT_FIELDS
        total = 0
        with open(out_path, "w", encoding="utf-8", buffering=1 << 16) as fh:
            hdr = json.dumps(meta or {}, ensure_ascii=False)[:-1]
            fh.write((hdr + "," if len(hdr) > 1 else "{") + '"products":[')
            first = True
            for batch in self._iter_source(source):
                for rec in batch:
                    obj = {k: rec.get(k) for k in flds} if fields else rec
                    fh.write(("" if first else ",") + json.dumps(obj, ensure_ascii=False))
                    first = False
                    total += 1
            fh.write(f'],"total_products":{total}}}')
        return [out_path]

    def export_csv(self, source, out_path: str, fields: list[str] | None = None) -> list[str]:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        flds = fields or DEFAULT_EXPORT_FIELDS
        with open(out_path, "w", encoding="utf-8-sig", newline="", buffering=1 << 16) as fh:
            w = csv.writer(fh)
            w.writerow(flds)
            for batch in self._iter_source(source):
                for rec in batch:
                    w.writerow([_flat(rec.get(k)) for k in flds])
        return [out_path]

    def export_excel_split(self, source, out_path: str,
                           fields: list[str] | None = None) -> list[str]:
        """
        Export dataset to Excel with automatic multi-file splitting at `excel_max_rows`
        (default 1,000,000 rows per file). Uses xlsxwriter constant_memory or openpyxl write_only.
        """
        if not XLSXWRITER_OK and not OPENPYXL_OK:
            raise RuntimeError("Install openpyxl or xlsxwriter for Excel export")
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        flds = fields or DEFAULT_EXPORT_FIELDS
        base, ext = os.path.splitext(out_path)
        ext = ext or ".xlsx"

        files: list[str] = []
        part = 1
        row_in_part = 0
        wb = None
        ws = None

        def _start_workbook():
            nonlocal wb, ws, part, row_in_part
            _close_workbook()
            path = f"{base}_part_{part}{ext}" if part > 1 else out_path
            if XLSXWRITER_OK:
                wb = xlsxwriter.Workbook(path, {"constant_memory": True, "strings_to_urls": False})
                ws = wb.add_worksheet("Products")
                for col, h in enumerate(flds):
                    ws.write(0, col, h)
                row_in_part = 1
            else:
                wb = openpyxl.Workbook(write_only=True)
                ws = wb.create_sheet("Products")
                ws.append(list(flds))
                row_in_part = 0
            files.append(path)
            part += 1

        def _close_workbook():
            nonlocal wb, ws
            if wb is not None:
                if XLSXWRITER_OK:
                    wb.close()
                else:
                    wb.save(files[-1])
                    wb.close()
                wb = None
                ws = None

        _start_workbook()
        try:
            for batch in self._iter_source(source):
                for rec in batch:
                    if row_in_part >= self.excel_max_rows:
                        # Rename single-part filename to _part_1 cleanly if first split triggers
                        if part == 2 and len(files) == 1 and files[0] == out_path:
                            _close_workbook()
                            first_split = f"{base}_part_1{ext}"
                            os.replace(out_path, first_split)
                            files[0] = first_split
                        _start_workbook()
                    row_vals = [_flat(rec.get(k)) for k in flds]
                    if XLSXWRITER_OK:
                        for col, val in enumerate(row_vals):
                            ws.write(row_in_part, col, val)
                    else:
                        ws.append(row_vals)
                    row_in_part += 1
        finally:
            _close_workbook()
        return files

    def export_parquet(self, source, out_path: str, fields: list[str] | None = None) -> list[str]:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        flds = fields or DEFAULT_EXPORT_FIELDS
        if hasattr(source, "use_duckdb") and source.use_duckdb and hasattr(source, "_conn"):
            source.flush()
            safe_out = out_path.replace("'", "''")
            source._conn.execute(f"COPY products TO '{safe_out}' (FORMAT PARQUET, COMPRESSION ZSTD)")
            return [out_path]
        if not PYARROW_OK:
            raise RuntimeError("Parquet export requires `pyarrow` or `duckdb` (`python -m pip install pyarrow duckdb`).")
        writer = None
        try:
            for batch in self._iter_source(source):
                cols = {k: [str(_flat(rec.get(k))) for rec in batch] for k in flds}
                table = pa.table(cols)
                if writer is None:
                    writer = pq.ParquetWriter(out_path, table.schema, compression="zstd")
                writer.write_table(table)
        finally:
            if writer is not None:
                writer.close()
        return [out_path]


class DataExporter(StreamingExporter):
    """Compatibility alias providing `export_all` over StreamingExporter."""

    def export_all(self, source, out_dir: str = "scraped_data", stem: str = "output",
                   fields: list[str] | None = None) -> dict[str, list[str]]:
        out = {}
        out["jsonl"] = self.export_jsonl(source, os.path.join(out_dir, f"{stem}.jsonl"), fields=fields)
        out["csv"] = self.export_csv(source, os.path.join(out_dir, f"{stem}.csv"), fields=fields)
        out["xlsx"] = self.export_excel_split(source, os.path.join(out_dir, f"{stem}.xlsx"), fields=fields)
        try:
            out["parquet"] = self.export_parquet(source, os.path.join(out_dir, f"{stem}.parquet"), fields=fields)
        except Exception:
            out["parquet"] = []
        return out
