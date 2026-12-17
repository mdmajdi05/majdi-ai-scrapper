"""Central Free-First Configuration for the Universal Hybrid Scraper."""

from __future__ import annotations

import os
from enum import Enum
from pydantic import BaseModel, Field


class CostMode(str, Enum):
    FREE = "free"
    AI = "ai"
    HYBRID = "hybrid"
    ENTERPRISE = "enterprise"


def _env_bool(k: str, default: bool) -> bool:
    v = os.environ.get(k)
    return default if v is None else v.strip().lower() in ("1", "true", "yes", "on")


def _env_int(k: str, default: int) -> int:
    try:
        return int(os.environ.get(k, default))
    except Exception:
        return default


class AppConfig(BaseModel):
    """Runtime & environment configuration; paid APIs and AI are disabled by default."""

    cost_mode: CostMode = Field(
        default_factory=lambda: CostMode(os.environ.get("UHS_COST_MODE", "free").lower())
        if os.environ.get("UHS_COST_MODE", "free").lower() in {m.value for m in CostMode}
        else CostMode.FREE
    )
    use_ai: bool = Field(default_factory=lambda: _env_bool("USE_AI", False))
    use_paid_api: bool = Field(default_factory=lambda: _env_bool("USE_PAID_API", False))
    use_browser: bool = Field(default_factory=lambda: _env_bool("USE_BROWSER", True))
    use_heuristic: bool = Field(default_factory=lambda: _env_bool("USE_HEURISTIC", True))
    use_structured_data: bool = Field(default_factory=lambda: _env_bool("USE_STRUCTURED_DATA", True))
    enable_deduplication: bool = Field(default_factory=lambda: _env_bool("ENABLE_DEDUPLICATION", True))
    enable_checkpoints: bool = Field(default_factory=lambda: _env_bool("ENABLE_CHECKPOINTS", True))
    respect_robots_txt: bool = Field(default_factory=lambda: _env_bool("RESPECT_ROBOTS_TXT", True))
    max_concurrent_domains: int = Field(default_factory=lambda: max(1, _env_int("MAX_CONCURRENT_DOMAINS", 10)))
    max_concurrent_requests_per_domain: int = Field(
        default_factory=lambda: max(1, _env_int("MAX_CONCURRENT_REQUESTS_PER_DOMAIN", 2))
    )
    export_chunk_size: int = Field(default_factory=lambda: max(1000, _env_int("EXPORT_CHUNK_SIZE", 100000)))
    max_download_bytes: int = Field(default_factory=lambda: max(1024, _env_int("MAX_DOWNLOAD_BYTES", 20_000_000)))
    ai_provider: str = Field(default_factory=lambda: os.environ.get("AI_PROVIDER", "none"))
    paid_provider: str = Field(default_factory=lambda: os.environ.get("PAID_PROVIDER", "none"))
