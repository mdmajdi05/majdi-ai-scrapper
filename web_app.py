#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Majdi Data Scraper — Production Web App (Flask + Waitress/Gunicorn)
===================================================================
Multi-user, non-blocking web interface powered by smart_scraper.py v3.0:
  * Supports 100–250+ concurrent async workers per job
  * Disk-backed SQLite WAL storage (ScrapeStore) — safe for huge catalogs
  * Concurrent multi-user jobs with thread-safe job state
  * Streaming downloads: JSON, JSONL (13M+ ready), CSV, and Excel (.xlsx)
"""
import csv
import io
import json
import re
import threading
import uuid
from datetime import datetime

from flask import (Flask, Response, jsonify, render_template, request,
                   stream_with_context)
from waitress import serve

import proxy_manager as pm
import scraper_ui as ui
import smart_scraper as eng

app = Flask(__name__)

JOBS_LOCK = threading.Lock()
RESULTS = {}      # result-id -> dict(products, meta, fields, log, groups, seconds)
JOBS = {}         # result-id -> live progress/status

FIELD_PRESETS = {
    "sirfnaam": ["title", "url"],
    "nameprice": ["title", "price_min", "price_max", "sku", "url"],
    "recommended": ["title", "description", "price_min", "price_max", "sku",
                    "available", "vendor", "product_type", "url",
                    "image_urls", "specs"],
    "sabkuch": list(ui.FIELD_ORDER),
}
PRESET_LABELS = {
    "sirfnaam": "Sirf Naam",
    "nameprice": "Naam + Price + SKU",
    "recommended": "Recommended",
    "sabkuch": "Sab kuch",
}


def _run_scan(rid, lines, keyword, workers=128, scan_range="auto",
              page_mode="all", page_start=1, page_end=None,
              rate_profile="balanced", log=None, on_progress=None):
    """Multi-user safe scan backed by per-job SQLite WAL store."""
    log = log if log is not None else []
    eng.GUARD.set_rate_profile(rate_profile)
    try:
        from universal_scraper.config import get_config
        get_config().apply_rate_profile(rate_profile)
    except Exception:
        pass
    if on_progress:
        try:
            eng.set_progress(on_progress)
        except Exception:
            pass

    items = []
    for ln in lines:
        c = ui.classify(ln)
        if c:
            items.append(c)
    if not items and keyword:
        items.append(ui.classify(keyword))

    search_cache = {}
    groups = []
    store_url = ""

    def println(m):
        log.append(str(m))

    domain = next((i.get("domain") for i in items if i.get("domain")), None)
    if domain:
        eng.set_site(domain)
        store_url = eng.current_site()
        println(f"🗂 Store: {store_url} · Workers: {workers}")
    else:
        store_url = items[0].get("domain") or eng.current_site() if items else eng.current_site()

    eng.WORKERS = max(1, min(eng.MAX_WORKERS, int(workers)))
    pmode = (page_mode or "all").lower()
    p_start = max(1, int(page_start or 1))
    p_end = max(p_start, int(page_end or p_start)) if pmode == "range" else (p_start if pmode == "one" else None)

    if scan_range == "all":
        kw = keyword or next((i["key"] for i in items if i["type"] == "search"), None)
        res = eng.catalog_all(
            log=println, keyword=kw, workers=eng.WORKERS,
            site=domain or eng.current_site(),
            page_mode=pmode, page_start=p_start, page_end=p_end,
        )
        groups.append({"key": kw or "all", "type": "catalog", "count": len(res)})
        dataset = res
    elif len(items) == 1:
        it = items[0]
        t = it.get("type")
        try:
            if t == "web" and keyword:
                res = eng.scrape_web(
                    it["url"], keyword=keyword, log=println, workers=eng.WORKERS,
                    page_mode=pmode, page_start=p_start, page_end=p_end,
                )
            else:
                res = ui.scrape_item(
                    it, println, search_cache,
                    page_mode=pmode, page_start=p_start, page_end=p_end,
                )
        except Exception as e:
            println(f"  ⚠ error: {str(e)[:120]}")
            res = []
        groups.append({"key": it.get("key") or it.get("url"),
                       "type": t, "count": len(res)})
        dataset = res
    else:
        merged_store = eng.ScrapeStore(f"web_multi_{rid}", reset=True)
        eng.set_active_store(merged_store)
        try:
            for it in items:
                if eng.is_stopped():
                    break
                t = it.get("type")
                try:
                    if t == "web" and keyword:
                        res = eng.scrape_web(
                            it["url"], keyword=keyword, log=println, workers=eng.WORKERS,
                            page_mode=pmode, page_start=p_start, page_end=p_end,
                        )
                    else:
                        res = ui.scrape_item(
                            it, println, search_cache,
                            page_mode=pmode, page_start=p_start, page_end=p_end,
                        )
                except Exception as e:
                    println(f"  ⚠ error: {str(e)[:120]}")
                    res = []
                if res:
                    merged_store.merge_dataset(res, source_link=it.get("raw"))
                    groups.append({"key": it.get("key") or it.get("url"),
                                   "type": t, "count": len(res)})
                eng.set_active_store(merged_store)
        finally:
            eng.set_active_store(None)
        dataset = eng.ScrapeDataset(store=merged_store)

    # Enrich _turbo items up to 500
    sample = dataset.sample(200) if hasattr(dataset, "sample") else list(dataset[:200])
    if len(dataset) <= 500 and any(p.get("_turbo") for p in sample):
        dataset = eng.enrich_products(dataset, log=println, workers=eng.WORKERS)
        println("  ⚡ details/specs enriched (async)")

    return dataset, groups, log, store_url


def build_json(products, fields, sno, meta):
    data = dict(meta)
    data["total_products"] = len(products)
    out = []
    batches = products.iter_batches(5000) if hasattr(products, "iter_batches") else [products]
    idx = 0
    for batch in batches:
        for p in batch:
            idx += 1
            rec = {}
            for f in fields:
                rec[f] = idx if f == "sno" else ui.clean_value(ui.get_field(p, f))
            out.append(rec)
    data["products"] = out
    return data


def _build_result(rid):
    with JOBS_LOCK:
        r = RESULTS.get(rid)
    if not r:
        return None
    products, fields, sno, meta, log, dt = (
        r["products"], r["fields"], r["sno"], r["meta"], r["log"], r["seconds"]
    )

    def fmt(v):
        v = ui.clean_value(v)
        if v is None or v == "" or v == [] or v == {}:
            return "—"
        if isinstance(v, list):
            head = ", ".join(str(x)[:22] for x in v[:3])
            return f"[{head}{' …' if len(v) > 3 else ''}] ({len(v)})"
        s = str(v).replace("\n", " ")
        return s[:60] + ("…" if len(s) > 60 else "")

    has_sno = "sno" in fields
    rows = []
    for i, p in enumerate(products[:50], 1):
        vals = []
        if not has_sno:
            vals.append(str(i))
        for f in fields:
            vals.append(str(i) if f == "sno" else fmt(ui.get_field(p, f)))
        rows.append(vals)

    return {
        "rid": rid,
        "total": len(products),
        "seconds": dt,
        "store": meta.get("store", ""),
        "groups": r["groups"],
        "log": log,
        "fields": [ui.FIELD_META.get(f, (f, "text"))[0] for f in fields],
        "labels": PRESET_LABELS.get(r["preset"], r["preset"]),
        "sno": sno,
        "rows": rows,
    }


def _worker(rid):
    with JOBS_LOCK:
        job = JOBS[rid]
    try:
        def on_progress(d):
            job["phase"] = d.get("phase", "")
            job["pct"] = int(float(d.get("pct", 0) or 0))
            job["msg"] = d.get("msg", "")
            if "telemetry" in d and isinstance(d["telemetry"], dict):
                job["telemetry"] = d["telemetry"]
                job["pages_done"] = d["telemetry"].get("pages_done", 0)
                job["pages_total"] = d["telemetry"].get("pages_total", 0)

        t0 = datetime.now()
        dataset, groups, log, store = _run_scan(
            rid, job["lines"], job["keyword"],
            workers=job["workers"], scan_range=job["range"],
            page_mode=job.get("page_mode", "all"),
            page_start=job.get("page_start", 1),
            page_end=job.get("page_end"),
            rate_profile=job.get("rate_profile", "balanced"),
            log=job["log"], on_progress=on_progress,
        )
        dt = round((datetime.now() - t0).total_seconds(), 2)
        total = len(dataset)
        meta = {"store": store,
                "scraped_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}

        with JOBS_LOCK:
            RESULTS[rid] = {
                "products": dataset, "fields": job["fields"],
                "sno": job["sno"], "meta": meta, "log": log,
                "preset": job["preset"], "groups": groups, "seconds": dt,
            }
            while len(RESULTS) > 30:
                RESULTS.pop(next(iter(RESULTS)))
            while len(JOBS) > 30:
                JOBS.pop(next(iter(JOBS)))

        job["status"] = "done"
        job["phase"] = "done"
        job["pct"] = 100
        job["msg"] = f"{total:,} products"
        job["total"] = total
        job["seconds"] = dt
    except Exception as e:
        import traceback
        job["log"].append(traceback.format_exc(limit=3))
        job["status"] = "error"
        job["msg"] = str(e)[:300]


@app.route("/", methods=["GET", "POST"])
def index():
    if request.method == "GET":
        return render_template("index.html", result=None)

    urls = (request.form.get("urls") or "").strip()
    keyword = (request.form.get("keyword") or "").strip()
    preset = request.form.get("fields") or "nameprice"
    sno = request.form.get("sno") == "on"
    scan_range = request.form.get("range") or "auto"
    rate_profile = (request.form.get("rate_profile") or "balanced").lower()
    if rate_profile not in ("safe", "balanced", "turbo"):
        rate_profile = "balanced"
    page_mode = (request.form.get("page_mode") or "all").lower()
    if page_mode not in ("all", "one", "range"):
        page_mode = "all"
    try:
        page_start = max(1, int(request.form.get("page_start") or 1))
    except Exception:
        page_start = 1
    try:
        page_end = max(page_start, int(request.form.get("page_end") or page_start))
    except Exception:
        page_end = page_start
    try:
        workers = max(1, min(eng.MAX_WORKERS, int(request.form.get("workers") or 128)))
    except Exception:
        workers = 128
    if rate_profile == "safe" and workers > 32:
        workers = 24

    try:
        from universal_scraper.config import get_config
        cfg = get_config()
        cfg.use_ai = (request.form.get("use_ai") == "on")
        if request.form.get("ai_provider"):
            cfg.ai_provider = request.form.get("ai_provider").strip().lower()
        if request.form.get("ai_model"):
            cfg.ai_model = request.form.get("ai_model").strip()
        cfg.use_paid_api = (request.form.get("use_paid_api") == "on")
    except Exception:
        pass

    fields = [f for f in FIELD_PRESETS.get(preset, FIELD_PRESETS["nameprice"]) if f != "sno"]
    if sno:
        fields = ["sno"] + fields

    lines = [l for l in re.split(r"[\n,;]+", urls) if l.strip()]
    if not lines:
        lines = [keyword]
    if not any(lines):
        return render_template("index.html", error="Pehle koi link daalo.")

    eng.clear_stop()
    rid = uuid.uuid4().hex[:12]
    with JOBS_LOCK:
        JOBS[rid] = {
            "status": "running", "phase": "start", "pct": 0,
            "msg": f"shuru ({workers} workers, {rate_profile} shield)…", "log": [], "lines": lines,
            "keyword": keyword, "preset": preset, "sno": sno,
            "fields": fields, "workers": workers, "range": scan_range,
            "rate_profile": rate_profile,
            "page_mode": page_mode, "page_start": page_start,
            "page_end": (page_end if page_mode == "range" else None),
            "pages_done": 0, "pages_total": 0,
        }
    threading.Thread(target=_worker, args=(rid,), daemon=True).start()
    return render_template("index.html", result={"running": True, "rid": rid})


@app.route("/result/<rid>")
def result_page(rid):
    with JOBS_LOCK:
        job = JOBS.get(rid)
    if job and job["status"] == "running":
        return render_template("index.html", result={"running": True, "rid": rid})
    r = _build_result(rid)
    if not r:
        return "Result expire ho gaya — dobara SCAN karo.", 404
    return render_template("index.html", result=r)


@app.route("/api/status/<rid>")
def api_status(rid):
    with JOBS_LOCK:
        job = JOBS.get(rid)
    if not job:
        return jsonify({"status": "missing", "msg": "Scrape expire/restart ho gaya."})
    live_store = eng.get_active_store()
    live_cnt = live_store.count() if (job.get("status") == "running" and live_store is not None) else job.get("total")
    return jsonify({
        "status": job.get("status"),
        "phase": job.get("phase"),
        "pct": int(job.get("pct", 0) or 0),
        "msg": job.get("msg", ""),
        "log": job.get("log", [])[-80:],
        "total": job.get("total"),
        "live_count": live_cnt or 0,
        "pages_done": job.get("pages_done", 0),
        "pages_total": job.get("pages_total", 0),
        "rate_limits": eng.GUARD.events,
        "seconds": job.get("seconds"),
        "telemetry": job.get("telemetry"),
    })


@app.route("/api/stop/<rid>", methods=["POST"])
def api_stop(rid):
    eng.request_stop()
    return jsonify({"ok": True})


@app.route("/download/<rid>")
def download(rid):
    with JOBS_LOCK:
        r = RESULTS.get(rid)
        job = JOBS.get(rid)
    if r:
        dataset = r["products"]
        fields = r["fields"]
        meta = r["meta"]
    elif job and job.get("status") == "running" and eng.get_active_store() is not None:
        dataset = eng.ScrapeDataset(store=eng.get_active_store())
        fields = job["fields"]
        meta = {"store": eng.current_site(), "live_snapshot": True,
                "scraped_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    else:
        return "Result expire ho gaya — dobara SCAN karo.", 404
    fmt = request.args.get("fmt", "json").lower()

    if fmt == "parquet":
        import tempfile, os as _os
        tmp_pq = _os.path.join(tempfile.gettempdir(), f"majdi_{rid}.parquet")
        try:
            eng.export_parquet_stream(tmp_pq, dataset, fields, ui.get_field, ui.clean_value)
        except Exception as exc:
            return f"Parquet unavailable: {exc}", 400
        with open(tmp_pq, "rb") as fh:
            pq_bytes = fh.read()
        try:
            _os.remove(tmp_pq)
        except OSError:
            pass
        return Response(
            pq_bytes,
            mimetype="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="majdi_scrape_{rid}.parquet"'},
        )

    if fmt == "xlsx":
        if len(dataset) > 1_000_000:
            import tempfile, zipfile, os as _os
            tmp_dir = tempfile.mkdtemp(prefix=f"xlsx_{rid}_")
            base_xl = _os.path.join(tmp_dir, f"majdi_scrape_{rid}.xlsx")
            files = eng.export_excel_split_stream(base_xl, dataset, fields, ui.get_field, ui.clean_value)
            zpath = _os.path.join(tmp_dir, f"majdi_scrape_{rid}_excel_parts.zip")
            with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
                for fp in files:
                    zf.write(fp, _os.path.basename(fp))
            with open(zpath, "rb") as fh:
                zbytes = fh.read()
            return Response(
                zbytes,
                mimetype="application/zip",
                headers={"Content-Disposition": f'attachment; filename="majdi_scrape_{rid}_excel_parts.zip"'},
            )
        data = ui.excel_bytes(dataset, fields, meta)
        fname = f"majdi_scrape_{rid}.xlsx"
        return Response(
            data,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    if fmt == "jsonl":
        def gen_jsonl():
            for rec in eng._iter_records(dataset, fields, ui.get_field, ui.clean_value):
                yield eng._json_dumps_bytes(rec) + b"\n"
        fname = f"majdi_scrape_{rid}.jsonl"
        return Response(
            stream_with_context(gen_jsonl()),
            mimetype="application/x-ndjson",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    if fmt == "csv":
        labels = [ui.FIELD_META.get(f, (f, "text"))[0] for f in fields]
        def gen_csv():
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(labels)
            yield "\ufeff" + buf.getvalue()
            buf.seek(0)
            buf.truncate(0)
            for rec in eng._iter_records(dataset, fields, ui.get_field, ui.clean_value):
                row = []
                for k in fields:
                    v = rec.get(k)
                    if isinstance(v, list):
                        v = ", ".join(str(x) for x in v[:50])
                    elif isinstance(v, dict):
                        v = eng._json_dumps(v)
                    row.append("" if v is None else v)
                w.writerow(row)
                yield buf.getvalue()
                buf.seek(0)
                buf.truncate(0)
        fname = f"majdi_scrape_{rid}.csv"
        return Response(
            stream_with_context(gen_csv()),
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    # Streaming JSON response (handles millions without RAM spike)
    def gen_json():
        header_meta = dict(meta)
        header_meta["total_products"] = len(dataset)
        meta_json = json.dumps(header_meta, ensure_ascii=False, indent=2)
        prefix = meta_json.rstrip()[:-1].rstrip()
        if not prefix.endswith("{"):
            prefix += ","
        prefix += '\n  "products": [\n'
        yield prefix.encode("utf-8")
        first = True
        for rec in eng._iter_records(dataset, fields, ui.get_field, ui.clean_value):
            if not first:
                yield b",\n"
            first = False
            yield b"    " + eng._json_dumps_bytes(rec)
        yield b"\n  ]\n}\n"

    fname = f"majdi_scrape_{rid}.json"
    return Response(
        stream_with_context(gen_json()),
        mimetype="application/json",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@app.route("/proxies")
def proxies_page():
    return render_template("proxies.html", strategies=sorted(pm.VALID_STRATEGIES))


@app.route("/api/proxies", methods=["GET", "POST"])
def api_proxies():
    pool = pm.GLOBAL_PROXY_POOL
    if request.method == "GET":
        return jsonify({
            "summary": pool.stats_summary(),
            "config": pool.config.to_dict(),
            "proxies": pool.list_proxies(include_unhealthy=True),
        })
    data = request.get_json(silent=True) or request.form.to_dict()
    try:
        rec = pool.add_proxy(
            proxy_url=data.get("proxy_url", ""),
            proxy_type=data.get("proxy_type") or None,
            provider=data.get("provider") or "custom",
            region=data.get("region") or "",
            region_verified=str(data.get("region_verified", "")).lower() in ("1", "true", "on", "yes"),
            username=data.get("username") or "",
            password=data.get("password") or "",
            weight=int(data.get("weight") or 1),
            enabled=str(data.get("enabled", "true")).lower() not in ("0", "false", "off", "no"),
        )
        return jsonify({"ok": True, "proxy": rec.to_public_dict()}), 201
    except Exception as exc:
        return jsonify({"ok": False, "error": pm.redact_secrets(str(exc))}), 400


@app.route("/api/proxies/<proxy_id>", methods=["PATCH", "DELETE"])
def api_proxy_item(proxy_id):
    pool = pm.GLOBAL_PROXY_POOL
    if request.method == "DELETE":
        if not pool.delete_proxy(proxy_id):
            return jsonify({"ok": False, "error": "Not found"}), 404
        return jsonify({"ok": True})
    data = request.get_json(silent=True) or {}
    try:
        rec = pool.update_proxy(proxy_id, **data)
    except Exception as exc:
        return jsonify({"ok": False, "error": pm.redact_secrets(str(exc))}), 400
    if not rec:
        return jsonify({"ok": False, "error": "Not found"}), 404
    return jsonify({"ok": True, "proxy": rec.to_public_dict()})


@app.route("/api/proxies/import-csv", methods=["POST"])
def api_proxies_import_csv():
    data = request.get_json(silent=True) or {}
    csv_text = data.get("csv_text") or request.form.get("csv_text") or ""
    res = pm.GLOBAL_PROXY_POOL.import_csv(csv_text)
    return jsonify(res)


@app.route("/api/proxies/validate", methods=["POST"])
def api_proxies_validate():
    res = pm.GLOBAL_HEALTH_CHECKER.validate_all()
    return jsonify({"results": res, "summary": pm.GLOBAL_PROXY_POOL.stats_summary()})


@app.route("/api/proxies/config", methods=["GET", "POST"])
def api_proxies_config():
    pool = pm.GLOBAL_PROXY_POOL
    if request.method == "GET":
        return jsonify(pool.config.to_dict())
    data = request.get_json(silent=True) or {}
    return jsonify(pool.update_config(data))


@app.route("/api/proxies/logs")
def api_proxies_logs():
    limit = int(request.args.get("limit", 100) or 100)
    logs = pm.GLOBAL_PROXY_POOL.store.get_logs(limit=limit) if pm.GLOBAL_PROXY_POOL.store else []
    return jsonify({"logs": logs})


@app.route("/health")
def health():
    return "OK"


if __name__ == "__main__":
    print("=" * 56)
    print("  MAJDI DATA SCRAPER — WEB v3.0 (128+ ASYNC WORKERS)")
    print("  Open:  http://127.0.0.1:5000")
    print("=" * 56)
    try:
        serve(app, host="0.0.0.0", port=5000, threads=16)
    except Exception:
        app.run(host="0.0.0.0", port=5000, threaded=True)
