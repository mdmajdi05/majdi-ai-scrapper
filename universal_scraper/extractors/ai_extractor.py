"""
Layer 3 Extractor (Optional): AI / LLM Structured Extraction via Ollama, Gemini, OpenAI, or Groq.
Only invoked when `USE_AI=True` AND deterministic Layers 1-2 return empty results.
Uses standard async REST via `httpx` so no provider-specific SDK is required.
"""
from __future__ import annotations

import json
import re

import httpx

from universal_scraper.config import ScraperConfig
from universal_scraper.models import UniversalProduct

_PROMPT_TEMPLATE = (
    "Extract ALL products listed on this webpage into valid JSON matching this schema:\n"
    '{"products":[{"title":"string","price":number_or_null,"currency":"USD|INR|EUR|null",'
    '"url":"string_or_empty","image_url":"string_or_null","sku":"string_or_null",'
    '"brand":"string_or_null","description":"string_or_null","availability":true}]}\n'
    "Rules: Never invent values not present in the source text. Return ONLY JSON.\n"
    "Page URL: {url}\n\nContent:\n{content}"
)


def _extract_json_block(text: str) -> dict:
    text = (text or "").strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return {}
    try:
        return json.loads(m.group(0))
    except Exception:
        return {}


async def extract_with_ai(markdown_text: str, page_url: str, cfg: ScraperConfig) -> list[dict]:
    """Call configured LLM provider and validate output against UniversalProduct schema."""
    if not cfg.use_ai or not markdown_text:
        return []
    prompt = _PROMPT_TEMPLATE.format(url=page_url, content=markdown_text[:12000])
    prov = cfg.ai_provider.lower()
    raw_text = ""

    async with httpx.AsyncClient(timeout=35.0) as client:
        if prov == "ollama":
            resp = await client.post(
                f"{cfg.ollama_url.rstrip('/')}/api/chat",
                json={
                    "model": cfg.ai_model or "llama3.2",
                    "messages": [{"role": "user", "content": prompt}],
                    "format": "json",
                    "stream": False,
                },
            )
            if resp.status_code == 200:
                raw_text = (resp.json().get("message") or {}).get("content", "")
        elif prov == "gemini" and cfg.gemini_api_key:
            model = cfg.ai_model if "gemini" in (cfg.ai_model or "") else "gemini-2.0-flash"
            resp = await client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                params={"key": cfg.gemini_api_key},
                json={
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {"responseMimeType": "application/json"},
                },
            )
            if resp.status_code == 200:
                cands = resp.json().get("candidates") or []
                if cands:
                    parts = (cands[0].get("content") or {}).get("parts") or []
                    raw_text = "".join(p.get("text", "") for p in parts)
        elif prov in ("openai", "groq"):
            api_key = cfg.openai_api_key if prov == "openai" else cfg.groq_api_key
            if not api_key:
                return []
            base_url = "https://api.openai.com/v1" if prov == "openai" else "https://api.groq.com/openai/v1"
            default_model = "gpt-4o-mini" if prov == "openai" else "llama-3.1-8b-instant"
            resp = await client.post(
                f"{base_url}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json={
                    "model": cfg.ai_model or default_model,
                    "messages": [{"role": "user", "content": prompt}],
                    "response_format": {"type": "json_object"},
                },
            )
            if resp.status_code == 200:
                choices = resp.json().get("choices") or []
                if choices:
                    raw_text = (choices[0].get("message") or {}).get("content", "")
        elif prov == "anthropic" and cfg.anthropic_api_key:
            resp = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": cfg.anthropic_api_key,
                    "anthropic-version": "2023-06-01",
                },
                json={
                    "model": cfg.ai_model or "claude-3-5-haiku-latest",
                    "max_tokens": 2048,
                    "messages": [{"role": "user", "content": prompt}],
                },
            )
            if resp.status_code == 200:
                content = resp.json().get("content") or []
                raw_text = "".join(b.get("text", "") for b in content if b.get("type") == "text")

    parsed = _extract_json_block(raw_text)
    out: list[dict] = []
    for item in parsed.get("products") or []:
        if not isinstance(item, dict) or not item.get("title"):
            continue
        try:
            rec = UniversalProduct(
                title=str(item.get("title")),
                price=float(item["price"]) if item.get("price") is not None else None,
                currency=item.get("currency"),
                url=item.get("url") or page_url,
                image_url=item.get("image_url"),
                sku=item.get("sku"),
                brand=item.get("brand"),
                description=item.get("description"),
                availability=item.get("availability", True),
                extraction_method=f"ai:{prov}",
                confidence_score=0.72,
            ).to_scraper_dict()
            out.append(rec)
        except Exception:
            continue
    return out
