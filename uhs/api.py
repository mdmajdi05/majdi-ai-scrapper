"""Layer 8: Modular FastAPI Control Plane (Phase 1 + Layer 9 Proxy APIs)."""

from __future__ import annotations

import uuid
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from proxy_manager import GLOBAL_HEALTH_CHECKER, GLOBAL_PROXY_POOL
from uhs.config import AppConfig
from uhs.fetcher import SmartFetcher
from uhs.html_processor import HTMLProcessor
from uhs.intelligence import WebsiteIntelligenceEngine
from uhs.models import JobStatus, ScrapeJob

app = FastAPI(title="Universal Hybrid Scraper API", version="3.1.0")

CONFIG = AppConfig()
INTELLIGENCE = WebsiteIntelligenceEngine()
HTML_PROC = HTMLProcessor()
FETCHER = SmartFetcher(config=CONFIG, proxy_pool=GLOBAL_PROXY_POOL)
JOBS: dict[str, ScrapeJob] = {}


class AnalyzeRequest(BaseModel):
    url: str


class CreateJobRequest(BaseModel):
    urls: list[str]


class AddProxyRequest(BaseModel):
    proxy_url: str
    proxy_type: str | None = None
    provider: str = "custom"
    region: str = ""
    region_verified: bool = False
    username: str = ""
    password: str = ""
    weight: int = 1
    enabled: bool = True


class UpdateProxyRequest(BaseModel):
    proxy_url: str | None = None
    proxy_type: str | None = None
    provider: str | None = None
    region: str | None = None
    region_verified: bool | None = None
    username: str | None = None
    password: str | None = None
    weight: int | None = None
    enabled: bool | None = None


class ImportCSVRequest(BaseModel):
    csv_text: str


@app.get("/health")
def health():
    return {
        "status": "ok",
        "cost_mode": CONFIG.cost_mode.value,
        "use_ai": CONFIG.use_ai,
        "use_paid_api": CONFIG.use_paid_api,
        "proxy_enabled": GLOBAL_PROXY_POOL.config.enable_proxy,
    }


@app.get("/api/config")
def get_config():
    return {
        "app": CONFIG.model_dump(),
        "proxy": GLOBAL_PROXY_POOL.config.to_dict(),
    }


@app.put("/api/config")
def update_config(payload: dict):
    global CONFIG
    if "app" in payload and isinstance(payload["app"], dict):
        merged = CONFIG.model_dump()
        merged.update(payload["app"])
        CONFIG = AppConfig(**merged)
        FETCHER.config = CONFIG
    if "proxy" in payload and isinstance(payload["proxy"], dict):
        GLOBAL_PROXY_POOL.update_config(payload["proxy"])
    return get_config()


@app.post("/api/analyze")
async def analyze_url(req: AnalyzeRequest):
    try:
        res = await FETCHER.fetch(req.url)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    body = res.get("body", b"").decode("utf-8", "replace") if res.get("body") else ""
    profile = INTELLIGENCE.analyze_from_artifacts(
        req.url, headers=res.get("headers"), html_text=body
    )
    return {"profile": profile.model_dump(), "http_status": res.get("status")}


@app.post("/api/jobs")
def create_job(req: CreateJobRequest):
    if not req.urls:
        raise HTTPException(status_code=400, detail="At least one URL required")
    for u in req.urls:
        try:
            GLOBAL_PROXY_POOL.policy_guard.validate_target_url(u)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
    jid = uuid.uuid4().hex[:12]
    job = ScrapeJob(job_id=jid, target_urls=req.urls, total_discovered=len(req.urls))
    JOBS[jid] = job
    return job.model_dump()


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job.model_dump()


@app.post("/api/jobs/{job_id}/stop")
def stop_job(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    job.status = JobStatus.STOPPED
    return job.model_dump()


# ---- Layer 9 Proxy Management APIs (credentials always redacted) ----
@app.get("/api/proxies")
def list_proxies():
    return {
        "summary": GLOBAL_PROXY_POOL.stats_summary(),
        "config": GLOBAL_PROXY_POOL.config.to_dict(),
        "proxies": GLOBAL_PROXY_POOL.list_proxies(include_unhealthy=True),
    }


@app.post("/api/proxies")
def add_proxy(req: AddProxyRequest):
    try:
        rec = GLOBAL_PROXY_POOL.add_proxy(**req.model_dump())
        return rec.to_public_dict()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.patch("/api/proxies/{proxy_id}")
def edit_proxy(proxy_id: str, req: UpdateProxyRequest):
    updates = {k: v for k, v in req.model_dump().items() if v is not None}
    try:
        rec = GLOBAL_PROXY_POOL.update_proxy(proxy_id, **updates)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not rec:
        raise HTTPException(status_code=404, detail="Proxy not found")
    return rec.to_public_dict()


@app.delete("/api/proxies/{proxy_id}")
def delete_proxy(proxy_id: str):
    if not GLOBAL_PROXY_POOL.delete_proxy(proxy_id):
        raise HTTPException(status_code=404, detail="Proxy not found")
    return {"deleted": proxy_id}


@app.post("/api/proxies/import-csv")
def import_proxies_csv(req: ImportCSVRequest):
    return GLOBAL_PROXY_POOL.import_csv(req.csv_text)


@app.post("/api/proxies/validate")
async def validate_proxies():
    results = await GLOBAL_HEALTH_CHECKER.validate_all_async()
    return {"results": results, "summary": GLOBAL_PROXY_POOL.stats_summary()}


@app.get("/api/proxies/logs")
def proxy_logs(limit: int = 100):
    logs = GLOBAL_PROXY_POOL.store.get_logs(limit=limit) if GLOBAL_PROXY_POOL.store else []
    return {"logs": logs}
