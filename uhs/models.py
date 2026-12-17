"""Universal Pydantic v2 Data Schemas with Provenance & Extensibility."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any
from pydantic import BaseModel, Field, field_validator


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ProductRecord(BaseModel):
    """Universal product schema tailored for e-commerce, industrial automation, & spare parts."""

    product_id: str | None = None
    product_name: str
    brand: str | None = None
    manufacturer: str | None = None
    sku: str | None = None
    mpn: str | None = None
    gtin: str | None = None
    description: str | None = None
    short_description: str | None = None
    category: str | None = None
    subcategory: str | None = None
    price: float | None = None
    currency: str | None = None
    availability: bool | str | None = None
    product_url: str
    canonical_url: str | None = None
    image_urls: list[str] = Field(default_factory=list)
    specifications: dict[str, Any] = Field(default_factory=dict)
    attributes: dict[str, Any] = Field(default_factory=dict)

    # Provenance & Data Quality metadata
    source_domain: str = ""
    source_url: str = ""
    extraction_method: str = "deterministic"
    extraction_status: str = "ok"
    confidence_score: float = Field(default=1.0, ge=0.0, le=1.0)
    extraction_timestamp: str = Field(default_factory=_utc_now)
    last_updated: str = Field(default_factory=_utc_now)

    @field_validator("price")
    @classmethod
    def _non_negative_price(cls, v: float | None) -> float | None:
        if v is not None and v < 0:
            raise ValueError("price cannot be negative")
        return round(v, 4) if v is not None else None


class WebsiteProfile(BaseModel):
    """Layer 1 Website Intelligence output profile."""

    domain: str
    website_type: str = "unknown"       # ecommerce, marketplace, supplier, catalog, directory, unknown
    detected_cms: str = "unknown"       # shopify, woocommerce, magento, bigcommerce, prestashop, custom, unknown
    fetch_strategy: str = "http"        # http, api, browser
    extraction_strategy: str = "heuristic"  # structured_data, api, heuristic
    pagination_type: str = "unknown"    # page_number, next_url, cursor, api, infinite_scroll, unknown
    has_json_ld: bool = False
    has_opengraph: bool = False
    has_microdata: bool = False
    js_dependent: bool = False
    sitemaps: list[str] = Field(default_factory=list)
    public_apis: list[str] = Field(default_factory=list)
    crawl_restrictions: list[str] = Field(default_factory=list)
    rate_limit_rpm: int = 60
    last_crawl_status: str = "analyzed"
    analyzed_at: str = Field(default_factory=_utc_now)


class JobStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    STOPPED = "stopped"


class ScrapeJob(BaseModel):
    job_id: str
    status: JobStatus = JobStatus.PENDING
    target_urls: list[str]
    total_discovered: int = 0
    total_processed: int = 0
    successful_extractions: int = 0
    failed_extractions: int = 0
    total_extracted: int = 0
    duplicate_records: int = 0
    invalid_records: int = 0
    created_at: str = Field(default_factory=_utc_now)
    updated_at: str = Field(default_factory=_utc_now)
