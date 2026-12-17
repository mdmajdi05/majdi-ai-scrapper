"""Standardized Pydantic schema for extracted product records."""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator


def compute_product_id(url: str | None = None, title: str | None = None, sku: str | None = None) -> str:
    """Deterministic content/URL hash used for 100M+ deduplication."""
    key = f"{(url or '').strip().lower()}|{(sku or '').strip().lower()}|{(title or '').strip().lower()}"
    return hashlib.sha1(key.encode("utf-8", errors="ignore")).hexdigest()[:24]


class UniversalProduct(BaseModel):
    """Normalized product record across all extraction strategies."""

    product_id: str = ""
    title: str = ""
    price: float | None = None
    currency: str | None = None
    original_price: float | None = None
    url: str = ""
    image_url: str | None = None
    image_urls: list[str] = Field(default_factory=list)
    sku: str | None = None
    brand: str | None = None
    category: str | None = None
    description: str | None = None
    availability: bool | str | None = None
    specs: dict[str, Any] = Field(default_factory=dict)
    source_domain: str = ""
    extraction_method: str = "structured_data"
    confidence_score: float = 1.0
    scraped_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )

    @field_validator("title", mode="before")
    @classmethod
    def _clean_title(cls, v: Any) -> str:
        return " ".join(str(v or "").split())

    def finalize(self) -> "UniversalProduct":
        if not self.source_domain and self.url:
            self.source_domain = urlparse(self.url).netloc.lower()
        if not self.image_url and self.image_urls:
            self.image_url = self.image_urls[0]
        elif self.image_url and self.image_url not in self.image_urls:
            self.image_urls = [self.image_url, *self.image_urls]
        if not self.product_id:
            self.product_id = compute_product_id(self.url, self.title, self.sku)
        return self

    def to_scraper_dict(self) -> dict[str, Any]:
        """Convert to dict shape compatible with smart_scraper / exporters."""
        self.finalize()
        return {
            "id": self.product_id,
            "product_id": self.product_id,
            "title": self.title,
            "price_min": self.price,
            "price_max": self.original_price if self.original_price is not None else self.price,
            "price": self.price,
            "currency": self.currency,
            "original_price": self.original_price,
            "url": self.url,
            "image_url": self.image_url,
            "image_urls": self.image_urls,
            "images": [{"src": u} for u in self.image_urls],
            "sku": self.sku,
            "vendor": self.brand,
            "brand": self.brand,
            "product_type": self.category,
            "description": self.description,
            "available": self.availability if isinstance(self.availability, bool) else True,
            "specs": self.specs,
            "source_domain": self.source_domain,
            "extraction_method": self.extraction_method,
            "confidence_score": self.confidence_score,
            "scraped_at": self.scraped_at,
        }


ProductItem = UniversalProduct
