"""
3-Level Universal Extraction Cascade:
  1) Structured Metadata (JSON-LD, Microdata, OpenGraph) — Free, Fastest
  2) Heuristic Repeating DOM Detector (Selectolax / lxml) — Free, Zero-AI
  3) Optional AI Extractor (Ollama / Gemini / OpenAI / Groq) — Fallback only
"""
from __future__ import annotations

from universal_scraper.config import ScraperConfig, get_config
from universal_scraper.extractors.structured_data import extract_structured_products
from universal_scraper.extractors.heuristic_dom import extract_heuristic_products, clean_html_to_markdown
from universal_scraper.extractors.ai_extractor import extract_with_ai


async def extract_products_cascade(
    html_text: str,
    url: str,
    cfg: ScraperConfig | None = None,
) -> tuple[list[dict], str]:
    """
    Run the 3-level extraction cascade and return (normalized_product_dicts, method_used).
    """
    c = cfg or get_config()
    if not html_text:
        return [], "empty"

    # Level 1: Structured Metadata (100% Free, Zero-AI)
    if c.use_structured_data:
        items = extract_structured_products(html_text, url)
        if items:
            return items, "structured_data"

    # Level 2: Heuristic DOM Pattern Detector (100% Free, Zero-AI)
    if c.use_heuristic:
        items = extract_heuristic_products(html_text, url)
        if items:
            return items, "heuristic_dom"

    # Level 3: Optional AI Extractor (only when configured & explicitly enabled)
    if c.use_ai:
        md = clean_html_to_markdown(html_text)
        if md:
            items = await extract_with_ai(md, url, c)
            if items:
                return items, f"ai:{c.ai_provider}"

    return [], "none"


class UniversalExtractor:
    """Compatibility wrapper matching the modular extractor interface."""

    def __init__(self, cfg: ScraperConfig | None = None):
        self.cfg = cfg or get_config()

    def extract_layer1_structured(self, html: str, page_url: str) -> list[dict]:
        return extract_structured_products(html, page_url)

    def extract_layer2_heuristic(self, html: str, page_url: str) -> list[dict]:
        return extract_heuristic_products(html, page_url)

    async def extract_layer3_ai(self, html: str, page_url: str) -> list[dict]:
        return await extract_with_ai(clean_html_to_markdown(html), page_url, self.cfg)

    async def extract_all(self, html: str, page_url: str) -> list[dict]:
        items, _ = await extract_products_cascade(html, page_url, self.cfg)
        return items


__all__ = [
    "UniversalExtractor",
    "extract_products_cascade",
    "extract_structured_products",
    "extract_heuristic_products",
    "clean_html_to_markdown",
    "extract_with_ai",
]
