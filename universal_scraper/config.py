"""
Configuration Management for Universal Hybrid Web Scraper.
Works 100% out-of-the-box with zero AI keys and zero paid APIs.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def load_env_file(env_path: str = ".env") -> dict[str, str]:
    """Load simple KEY=VALUE pairs from a .env file without external deps."""
    loaded: dict[str, str] = {}
    if not env_path or not os.path.exists(env_path):
        return loaded
    try:
        with open(env_path, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
                loaded[k] = v
    except OSError:
        pass
    return loaded


def _env_bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


@dataclass
class ScraperConfig:
    """Central runtime configuration (Free-first defaults)."""

    # Optional upgrades (strictly OFF by default)
    use_ai: bool = field(default_factory=lambda: _env_bool("USE_AI", False))
    ai_provider: str = field(default_factory=lambda: os.getenv("AI_PROVIDER", "ollama").lower())
    ai_model: str = field(default_factory=lambda: os.getenv("AI_MODEL", "llama3.2"))
    ollama_url: str = field(default_factory=lambda: os.getenv("OLLAMA_URL", "http://localhost:11434"))
    gemini_api_key: str = field(default_factory=lambda: os.getenv("GEMINI_API_KEY", ""))
    openai_api_key: str = field(default_factory=lambda: os.getenv("OPENAI_API_KEY", ""))
    groq_api_key: str = field(default_factory=lambda: os.getenv("GROQ_API_KEY", ""))
    anthropic_api_key: str = field(default_factory=lambda: os.getenv("ANTHROPIC_API_KEY", ""))

    use_paid_api: bool = field(default_factory=lambda: _env_bool("USE_PAID_API", False))
    paid_api_provider: str = field(default_factory=lambda: os.getenv("PAID_API_PROVIDER", "zenrows").lower())
    zenrows_api_key: str = field(default_factory=lambda: os.getenv("ZENROWS_API_KEY", ""))
    scrapingbee_api_key: str = field(default_factory=lambda: os.getenv("SCRAPINGBEE_API_KEY", ""))
    firecrawl_api_key: str = field(default_factory=lambda: os.getenv("FIRECRAWL_API_KEY", ""))

    # Fetching & Anti-Rate-Limit Protection
    use_browser: bool = field(default_factory=lambda: _env_bool("USE_BROWSER", True))
    use_structured_data: bool = field(default_factory=lambda: _env_bool("USE_STRUCTURED_DATA", True))
    use_heuristic: bool = field(default_factory=lambda: _env_bool("USE_HEURISTIC", True))
    respect_robots_txt: bool = field(default_factory=lambda: _env_bool("RESPECT_ROBOTS_TXT", True))

    rate_profile: str = field(default_factory=lambda: os.getenv("RATE_PROFILE", "balanced").lower())
    global_workers: int = field(default_factory=lambda: _env_int("GLOBAL_WORKERS", 128))
    per_domain_concurrency: int = field(default_factory=lambda: _env_int("PER_DOMAIN_CONCURRENCY", 6))
    min_delay: float = field(default_factory=lambda: _env_float("MIN_DELAY", 0.05))
    max_delay: float = field(default_factory=lambda: _env_float("MAX_DELAY", 0.35))
    request_timeout: float = field(default_factory=lambda: _env_float("REQUEST_TIMEOUT", 20.0))
    max_retries: int = field(default_factory=lambda: _env_int("MAX_RETRIES", 3))
    max_pages: int = field(default_factory=lambda: _env_int("MAX_PAGES", 1000))

    # 100M+ Storage & Streaming Export
    batch_size: int = field(default_factory=lambda: _env_int("BATCH_SIZE", 1000))
    export_chunk_size: int = field(default_factory=lambda: _env_int("EXPORT_CHUNK_SIZE", 100_000))
    excel_max_rows: int = field(default_factory=lambda: _env_int("EXCEL_MAX_ROWS", 1_000_000))
    data_dir: str = field(default_factory=lambda: os.getenv("SCRAPER_DATA_DIR", "scraped_data"))

    def apply_rate_profile(self, profile: str) -> None:
        """Apply preset anti-rate-limit profile: safe | balanced | turbo."""
        p = (profile or "balanced").strip().lower()
        self.rate_profile = p
        if p == "safe":
            self.per_domain_concurrency = 2
            self.min_delay = 1.0
            self.max_delay = 2.5
            self.global_workers = min(self.global_workers, 32)
        elif p == "turbo":
            self.per_domain_concurrency = 64
            self.min_delay = 0.0
            self.max_delay = 0.02
            self.global_workers = max(self.global_workers, 128)
        else:
            self.rate_profile = "balanced"
            self.per_domain_concurrency = 8
            self.min_delay = 0.05
            self.max_delay = 0.35


load_env_file()
_GLOBAL_CONFIG = ScraperConfig()


def get_config() -> ScraperConfig:
    """Return the active shared ScraperConfig instance."""
    return _GLOBAL_CONFIG
