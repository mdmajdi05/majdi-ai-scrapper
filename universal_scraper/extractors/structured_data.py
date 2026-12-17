"""
Layer 1 Extractor: Structured Metadata (JSON-LD, Microdata, OpenGraph).
Uses `extruct` when installed and always supports fast zero-dep `lxml` parsing.
"""
from __future__ import annotations

import json
import re
from urllib.parse import urljoin, urlparse

from lxml import html as _lhtml

from universal_scraper.models import UniversalProduct

try:
    import extruct
    EXTRUCT_OK = True
except ImportError:
    extruct = None
    EXTRUCT_OK = False

_CUR_SYM = {"$": "USD", "₹": "INR", "€": "EUR", "£": "GBP", "¥": "JPY"}


def _parse_num(val) -> tuple[float | None, str | None]:
    if val is None:
        return None, None
    if isinstance(val, (int, float)):
        return float(val), None
    s = str(val).strip()
    cur = None
    for sym, code in _CUR_SYM.items():
        if sym in s:
            cur = code
            break
    if not cur:
        mcur = re.search(r"\b(USD|INR|EUR|GBP|CAD|AUD)\b", s, re.I)
        if mcur:
            cur = mcur.group(1).upper()
    m = re.search(r"(\d[\d,]*(?:\.\d+)?)", s)
    if not m:
        return None, cur
    try:
        return float(m.group(1).replace(",", "")), cur
    except ValueError:
        return None, cur


def _from_ld_product(obj: dict, base_url: str) -> dict | None:
    name = obj.get("name") or obj.get("headline")
    if not name:
        return None
    u = obj.get("url") or base_url
    if isinstance(u, str):
        u = urljoin(base_url, u)
    else:
        u = base_url

    offers = obj.get("offers")
    if isinstance(offers, list) and offers:
        offers = offers[0]
    price, currency, avail = None, None, True
    if isinstance(offers, dict):
        price, currency = _parse_num(offers.get("price") or offers.get("lowPrice"))
        currency = offers.get("priceCurrency") or currency
        av_raw = str(offers.get("availability") or "")
        if "OutOfStock" in av_raw or "SoldOut" in av_raw:
            avail = False

    imgs_raw = obj.get("image")
    imgs: list[str] = []
    if isinstance(imgs_raw, str):
        imgs.append(urljoin(base_url, imgs_raw))
    elif isinstance(imgs_raw, list):
        for im in imgs_raw:
            if isinstance(im, str):
                imgs.append(urljoin(base_url, im))
            elif isinstance(im, dict) and im.get("url"):
                imgs.append(urljoin(base_url, im["url"]))

    brand = obj.get("brand")
    if isinstance(brand, dict):
        brand = brand.get("name")

    return UniversalProduct(
        title=str(name),
        price=price,
        currency=currency,
        url=u,
        image_urls=imgs,
        sku=str(obj.get("sku") or obj.get("mpn") or "") or None,
        brand=str(brand) if brand else None,
        category=str(obj.get("category") or "") or None,
        description=str(obj.get("description") or "") or None,
        availability=avail,
        source_domain=urlparse(base_url).netloc.lower(),
        extraction_method="structured_jsonld",
        confidence_score=0.98,
    ).to_scraper_dict()


def extract_structured_products(html_text: str, base_url: str) -> list[dict]:
    """Extract products from JSON-LD, ItemList, Microdata, and OpenGraph."""
    results: list[dict] = []
    seen: set[str] = set()

    def _add(rec: dict | None):
        if not rec or not rec.get("title"):
            return
        k = rec["product_id"]
        if k not in seen:
            seen.add(k)
            results.append(rec)

    def _walk_jsonld(node):
        if isinstance(node, list):
            for x in node:
                _walk_jsonld(x)
        elif isinstance(node, dict):
            typ = node.get("@type")
            tlist = typ if isinstance(typ, list) else [typ]
            if any(str(t).lower() == "product" for t in tlist if t):
                _add(_from_ld_product(node, base_url))
            elif any(str(t).lower() == "itemlist" for t in tlist if t):
                for el in node.get("itemListElement") or []:
                    if isinstance(el, dict):
                        item = el.get("item") if isinstance(el.get("item"), dict) else el
                        if item.get("name") or item.get("@type") == "Product":
                            _add(_from_ld_product(item, base_url))
            if "@graph" in node:
                _walk_jsonld(node["@graph"])

    if EXTRUCT_OK:
        try:
            data = extruct.extract(html_text, base_url=base_url, syntaxes=["json-ld", "microdata", "opengraph"])
            for block in data.get("json-ld") or []:
                _walk_jsonld(block)
            for md in data.get("microdata") or []:
                props = md.get("properties") if isinstance(md, dict) else None
                if isinstance(props, dict) and props.get("name"):
                    _add(_from_ld_product(props, base_url))
        except Exception:
            pass

    if not results:
        try:
            doc = _lhtml.fromstring(html_text)
            for sc in doc.xpath('//script[@type="application/ld+json"]'):
                txt = (sc.text or "").strip()
                if not txt:
                    continue
                try:
                    _walk_jsonld(json.loads(txt))
                except Exception:
                    continue
            if not results:
                og_title = doc.xpath('string(//meta[@property="og:title"]/@content)').strip()
                og_price = doc.xpath('string(//meta[@property="product:price:amount"]/@content)').strip()
                if og_title and og_price:
                    pr, cur = _parse_num(og_price)
                    og_cur = doc.xpath('string(//meta[@property="product:price:currency"]/@content)').strip() or cur
                    og_img = doc.xpath('string(//meta[@property="og:image"]/@content)').strip()
                    og_desc = doc.xpath('string(//meta[@property="og:description"]/@content)').strip()
                    _add(UniversalProduct(
                        title=og_title,
                        price=pr,
                        currency=og_cur,
                        url=base_url,
                        image_urls=[urljoin(base_url, og_img)] if og_img else [],
                        description=og_desc or None,
                        extraction_method="structured_opengraph",
                        confidence_score=0.85,
                    ).to_scraper_dict())
        except Exception:
            pass

    return results
