# Universal Hybrid Web Scraper — 9-Layer System Architecture

## 1. Nine-Layer Modular Architecture

```
+-------------------------------------------------------------------------+
|                    LAYER 8: CONTROL, MONITORING & DASHBOARD             |
|   FastAPI Control Plane (uhs/api.py) · Desktop GUI (scraper_ui.py)      |
|   Flask Web UI (web_app.py) · Real-time Job & Telemetry Monitoring      |
+------------------------------------+------------------------------------+
                                     |
        +----------------------------+----------------------------+
        v                            v                            v
+-------------------+    +-----------------------+    +-------------------+
| LAYER 1: WEBSITE  |    | LAYER 5: UNIVERSAL    |    | LAYER 9: PROXY &  |
| INTELLIGENCE      |    | PAGINATION ENGINE     |    | NETWORK MGMT      |
| (uhs/intelligence)|    | (smart_scraper.py)    |    | (proxy_manager.py)|
| - CMS/Tech detect |    | - Page-number / Next  |    | - 6 strategies    |
| - Sitemap/robots  |    | - Cursor / API / Wave |    | - Health checks   |
| - WebsiteProfile  |    | - Loop/depth guards   |    | - Auth vault      |
+---------+---------+    +-----------+-----------+    | - SSRF/Policy     |
          |                          |                | - Failover (safe) |
          v                          v                | - HTTP/Browser/   |
+-------------------------------------------------+   |   Redis/SQLite    |
|            LAYER 2: SMART FETCHER               |<--+-------------------+
|                 (uhs/fetcher.py)                |
|  L1: HTTP (httpx / aiohttp / curl_cffi)         |
|  L2: Browser (Playwright / Camoufox - optional) |
|  L3: Paid APIs (disabled by default)            |
+------------------------+------------------------+
                         |
                         v
+-------------------------------------------------+
|      LAYER 3: HTML CLEANING & PROCESSING        |
|             (uhs/html_processor.py)             |
|  - Strip script/style/svg/nav/footer/ads/hidden |
|  - Preserve titles, specs, tables, prices, SKUs |
+------------------------+------------------------+
                         |
                         v
+-------------------------------------------------+
|      LAYER 4: INTELLIGENT EXTRACTION ENGINE     |
|  L1: JSON-LD / Schema.org / OpenGraph / Micro   |
|  L2: DOM & Semantic Heuristic Extraction        |
|  L3: Public Platform Adapters (Shopify/Woo/etc) |
|  L4: Optional LLM Schema Extraction (disabled)  |
+------------------------+------------------------+
                         |
                         v
+-------------------------------------------------+
|    LAYER 6: DATA QUALITY & DEDUPLICATION        |
|  - Pydantic ProductRecord validation            |
|  - SKU/MPN/Canonical URL/Content fingerprinting |
|  - Full provenance (source_url, method, score)  |
+------------------------+------------------------+
                         |
                         v
+-------------------------------------------------+
|     LAYER 7: BIG DATA STORAGE & EXPORT          |
|  - Dev: SQLite WAL / DuckDB                     |
|  - Prod: PostgreSQL / ClickHouse / Parquet / S3 |
|  - Streaming Chunked Export: CSV/XLSX/JSON/JSONL|
+-------------------------------------------------+
```

## 2. Project Folder Structure

```text
majdi-AI-DataSrcaper/
├── ARCHITECTURE.md            # Complete 9-layer technical blueprint & phase plan
├── requirements.txt           # Core open-source dependencies
├── proxy_manager.py           # Layer 9: Centralized ProxyPool, Strategies, Health,
│                              #   Vault, SSRF Guard, HTTP/Browser/Redis Adapters
├── load_tester.py             # Authorized staging/owned-system load testing module
├── smart_scraper.py           # Core high-concurrency async scraping & export engine
├── scraper_ui.py              # Desktop Tkinter App + Proxy Management Dashboard
├── web_app.py                 # Production Flask Web App + Proxy REST API
├── templates/
│   ├── index.html             # Live scraping & streaming download UI
│   └── proxies.html           # Web Proxy Management Dashboard (optional/integrated)
├── uhs/                       # Modular Enterprise Backend Package
│   ├── __init__.py
│   ├── config.py              # CostMode (FREE/AI/HYBRID/ENTERPRISE) & env settings
│   ├── models.py              # Universal Pydantic ProductRecord, WebsiteProfile, Jobs
│   ├── intelligence.py        # Layer 1: Website Intelligence Engine
│   ├── fetcher.py             # Layer 2: Multi-level Smart Fetcher (Layer 9 wired)
│   ├── html_processor.py      # Layer 3: HTML Cleaning & Content Normalization
│   └── api.py                 # Layer 8: FastAPI Control Plane & Proxy Endpoints
└── dist/
    └── MajdiDataScraper.exe   # Packaged Windows Desktop Application
```

## 3. Database Schema

### A. Proxy & Network Registry (`proxy_registry.sqlite` / PostgreSQL)
- `proxies (proxy_id PK, server_url, proxy_type, provider, region, region_verified, username, password_enc, enabled, health_status, latency_ms, failure_count, consecutive_failures, success_count, weight, last_success_at, last_used_at, last_error)`
- `usage_logs (id PK, ts, proxy_id, provider, domain, event, category, latency_ms, detail)`
- `sticky_sessions (session_key PK, proxy_id, expires_at)`
- `worker_assignments (worker_id PK, proxy_id, provider, heartbeat_at)`
- `settings (k PK, v)`

### B. Scraping Store & Checkpoints (`store_<job>.sqlite` / DuckDB / PostgreSQL)
- `products (seq PK, dedupe_key UNIQUE, title, data BLOB)`
- `done_urls (url_hash PK, url)`
- `failed_urls (url_hash PK, url, category, error, retries, updated_at)`
- `website_profiles (domain PK, website_type, cms, fetch_strategy, extract_strategy, pagination_type, rate_limit_rpm, last_crawl_status, profile_json, updated_at)`
- `jobs (job_id PK, status, mode, target_urls_json, total_discovered, total_processed, total_extracted, duplicates, invalid, created_at, updated_at)`

## 4. API Design (`uhs/api.py` FastAPI + `web_app.py` Flask)

| Endpoint | Method | Purpose |
|---|---|---|
| `/health` | GET | Health & mode probe |
| `/api/config` | GET / PUT | Read/update `AppConfig` & `ProxyConfig` |
| `/api/analyze` | POST | Layer 1 `WebsiteIntelligenceEngine.analyze(url)` |
| `/api/jobs` | POST | Create & enqueue scraping job |
| `/api/jobs/{job_id}` | GET | Live job telemetry, pages, counts |
| `/api/jobs/{job_id}/stop` | POST | Graceful stop / checkpoint |
| `/api/proxies` | GET | List proxies (masked credentials) + stats summary |
| `/api/proxies` | POST | Add proxy (validated & password encrypted) |
| `/api/proxies/{proxy_id}` | PATCH / DELETE | Edit, enable/disable, or delete proxy |
| `/api/proxies/import-csv` | POST | Bulk CSV proxy import |
| `/api/proxies/validate` | POST | Concurrent health check across pool |
| `/api/proxies/logs` | GET | Redacted proxy usage & failover audit logs |

## 5. Updated Phase-Wise Implementation Plan

- **Phase 1 — Core Foundation** *(Implemented & Validated)*: `uhs/` package structure, `AppConfig` (Free-first defaults), Pydantic `ProductRecord` / `WebsiteProfile`, `HTMLProcessor` (Layer 3), `WebsiteIntelligenceEngine` (Layer 1), `SmartFetcher` (Layer 2 Level 1), and FastAPI backend (`uhs/api.py`).
- **Phase 2 — Extraction & Quality**: Multi-strategy JSON-LD / Microdata / OpenGraph / Heuristic DOM extraction, SKU/MPN/GTIN fingerprinting, provenance tracking. *(Active in `smart_scraper.py`, extensible via `uhs/extraction.py`)*.
- **Phase 3 — Advanced Fetching**: Playwright & Camoufox browser rendering fallback, Retry-After compliance, per-domain rate limiting.
- **Phase 4 — Proxy & Network Management (Layer 9)** *(Implemented & Integrated)*: `proxy_manager.py` (ProxyPool, 6 selection strategies, encrypted vault, SSRF guard, health check engine with auto-recovery, policy-compliant failover, `httpx`/`aiohttp`/`curl_cffi` adapters, Playwright/Camoufox adapters, Redis/SQLite distributed coordinator, `load_tester.py`, Desktop & Web Proxy Dashboards).
- **Phase 5 — Universal Pagination**: Page-number, Next-URL, multi-wave parallel sharding, cursor, API, Load-More/Infinite scroll, loop/depth guards, checkpoint recovery.
- **Phase 6 — Optional AI Extraction**: Schema-valid Pydantic LLM extraction (Ollama/Gemini/Groq/OpenAI/Anthropic), disabled by default, confidence-scored.
- **Phase 7 — Big Data Storage & Export**: SQLite WAL / DuckDB / PostgreSQL / Parquet / S3 adapters, streaming chunked exports (CSV, XLSX auto-split at 1,048,575 rows, JSON, JSONL, ZIP).
- **Phase 8 — Enterprise Dashboard & Production Hardening**: RBAC auth, job pause/resume/retry-failed, analytics, Docker & systemd deployment.
