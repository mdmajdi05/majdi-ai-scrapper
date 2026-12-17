"""
Universal Hybrid Web Scraper Package (`universal_scraper`)
===========================================================
Zero-AI & Zero-Paid-API default extraction architecture with optional LLM,
Stealth Browser, Paid Scraping API, Layer 9 Proxy Management, and 100M+ streaming
DuckDB / SQLite WAL storage + multi-format chunked exporter.
"""

from universal_scraper.config import ScraperConfig, get_config, load_env_file
from universal_scraper.models import ProductItem, UniversalProduct
from universal_scraper.storage import DuckDBStorage, StreamingStorage
from universal_scraper.exporter import DataExporter, StreamingExporter
from universal_scraper.fetcher import SmartFetcher
from universal_scraper.extractors import UniversalExtractor
from universal_scraper.pagination import UniversalPagination

__all__ = [
    "ScraperConfig",
    "get_config",
    "load_env_file",
    "UniversalProduct",
    "ProductItem",
    "StreamingStorage",
    "DuckDBStorage",
    "StreamingExporter",
    "DataExporter",
    "SmartFetcher",
    "UniversalExtractor",
    "UniversalPagination",
]
