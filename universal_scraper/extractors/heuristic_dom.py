"""
Layer 2 Extractor: Heuristic Repeating DOM Pattern Detector + Clean Markdown Stripper.
Uses `selectolax` when available and built-in `lxml` fallback so Zero-AI works everywhere.
"""
from __future__ import annotations

import re
from collections import Counter
from urllib.parse import urljoin, urlparse

from lxml import html as _lhtml

from universal_scraper.models import UniversalProduct

try:
    from selectolax.parser import HTMLParser as SelectolaxParser
    SELECTOLAX_OK = True
except ImportError:
    SelectolaxParser = None
    SELECTOLAX_OK = False

try:
    import markdownify
    MARKDOWNIFY_OK = True
except ImportError:
    markdownify = None
    MARKDOWNIFY_OK = False

_PRICE_RE = re.compile(
    r"(?:([$₹€£¥])\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?))|"
    r"(?:(USD|INR|EUR|GBP|CAD|AUD)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?))",
    re.I,
)
_SYM_MAP = {"$": "USD", "₹": "INR", "€": "EUR", "£": "GBP", "¥": "JPY"}


def _extract_price(txt: str) -> tuple[float | None, str | None]:
    if not txt:
        return None, None
    m = _PRICE_RE.search(txt)
    if not m:
        return None, None
    sym = m.group(1) or m.group(3) or ""
    num = m.group(2) or m.group(4) or ""
    cur = _SYM_MAP.get(sym, sym.upper() if sym else None)
    try:
        return float(num.replace(",", "")), cur
    except ValueError:
        return None, cur


def clean_html_to_markdown(html_text: str, max_chars: int = 18000) -> str:
    """Remove boilerplate tags (<script>, <style>, <svg>, <nav>, <footer>) for AI token efficiency."""
    if not html_text:
        return ""
    if SELECTOLAX_OK:
        tree = SelectolaxParser(html_text)
        for tag in ("script", "style", "svg", "noscript", "nav", "footer", "header"):
            for node in tree.css(tag):
                node.decompose()
        cleaned = tree.html or ""
    else:
        try:
            doc = _lhtml.fromstring(html_text)
            for node in doc.xpath("//script|//style|//svg|//noscript|//nav|//footer|//header"):
                par = node.getparent()
                if par is not None:
                    par.remove(node)
            cleaned = _lhtml.tostring(doc, encoding="unicode")
        except Exception:
            cleaned = re.sub(r"<(script|style|svg)[^>]*>.*?</\1>", " ", html_text, flags=re.S | re.I)

    if MARKDOWNIFY_OK:
        md = markdownify.markdownify(cleaned, strip=["script", "style"])
    else:
        try:
            doc = _lhtml.fromstring(cleaned)
            md = "\n".join(" ".join(line.split()) for line in doc.itertext() if line and line.strip())
        except Exception:
            md = re.sub(r"<[^>]+>", " ", cleaned)
    return " ".join(md.split())[:max_chars] if len(md) > max_chars else md


def _node_to_product(node, base_url: str) -> dict | None:
    """Extract product card attributes from an lxml or selectolax container."""
    is_sel = SELECTOLAX_OK and hasattr(node, "css_first")
    if is_sel:
        txt = node.text(separator=" ", strip=True)
        a = node.css_first("a[href]")
        href = a.attributes.get("href") if a else None
        h_tag = node.css_first("h1,h2,h3,h4,[class*='title'],[class*='name']")
        title = h_tag.text(strip=True) if h_tag else (a.text(strip=True) if a else "")
        img = node.css_first("img")
        img_src = None
        if img:
            img_src = img.attributes.get("src") or img.attributes.get("data-src")
        data_price = node.attributes.get("data-price")
        data_sku = node.attributes.get("data-sku")
    else:
        txt = " ".join(node.itertext())
        a_list = node.xpath(".//a[@href]")
        a = a_list[0] if a_list else None
        href = a.get("href") if a is not None else None
        h_list = node.xpath(".//h1|.//h2|.//h3|.//h4|.//*[contains(@class,'title') or contains(@class,'name')]")
        title = " ".join(h_list[0].itertext()).strip() if h_list else (" ".join(a.itertext()).strip() if a is not None else "")
        imgs = node.xpath(".//img")
        img_src = (imgs[0].get("src") or imgs[0].get("data-src")) if imgs else None
        data_price = node.get("data-price")
        data_sku = node.get("data-sku")

    title = " ".join((title or "").split())
    if title.lower().startswith("new listing"):
        title = title[11:].strip()
    if not title or len(title) < 2 or not href or title.lower() == "shop on ebay":
        return None
    full_url = urljoin(base_url, href)
    if urlparse(full_url).scheme not in ("http", "https"):
        return None

    price, cur = _extract_price(txt)
    if price is None and data_price:
        try:
            price = float(str(data_price).replace(",", ""))
        except ValueError:
            price = None
    if price is None:
        return None

    return UniversalProduct(
        title=title[:300],
        price=price,
        currency=cur,
        url=full_url,
        image_url=urljoin(base_url, img_src) if img_src else None,
        sku=data_sku or None,
        extraction_method="heuristic_dom",
        confidence_score=0.78,
    ).to_scraper_dict()


def extract_heuristic_products(html_text: str, base_url: str) -> list[dict]:
    """
    Find repeating sibling product containers (<div/li/article/tr>) and known
    e-commerce card patterns (eBay s-item / brwrvr__item-card, Shopify, Amazon)
    containing a price, link, and title without hardcoded single-site selectors.
    """
    results: list[dict] = []
    seen: set[str] = set()

    def _add(rec: dict | None):
        if rec and rec["product_id"] not in seen:
            seen.add(rec["product_id"])
            results.append(rec)

    candidate_selectors = [
        "li.s-item",
        "li.brwrvr__item-card",
        "[data-testid='item-card']",
        "[data-component-type='s-search-result']",
        "div[class*='product-card']",
        "div[class*='product-item']",
        "li[class*='product']",
    ]

    if SELECTOLAX_OK:
        tree = SelectolaxParser(html_text)
        for sel in candidate_selectors:
            found = tree.css(sel)
            if len(found) >= 2:
                for node in found:
                    _add(_node_to_product(node, base_url))
                if results:
                    return results
        class_counts: Counter[str] = Counter()
        for el in tree.css("div[class], li[class], article[class]"):
            cls = (el.attributes.get("class") or "").strip()
            if cls and len(cls) < 90:
                class_counts[(el.tag, cls)] += 1
        for (tag, cls), cnt in class_counts.most_common(12):
            if cnt < 2:
                continue
            sel = f"{tag}." + ".".join(c for c in cls.split() if re.match(r"^[A-Za-z0-9_-]+$", c))
            for node in tree.css(sel):
                _add(_node_to_product(node, base_url))
            if results:
                return results
    else:
        try:
            doc = _lhtml.fromstring(html_text)
        except Exception:
            return results
        for xp in (
            "//li[contains(@class,'s-item')]",
            "//li[contains(@class,'brwrvr__item-card')]",
            "//*[@data-testid='item-card' or @data-component-type='s-search-result']",
            "//*[contains(@class,'product-card') or contains(@class,'product-item')]",
        ):
            found = doc.xpath(xp)
            if len(found) >= 2:
                for node in found:
                    _add(_node_to_product(node, base_url))
                if results:
                    return results
        class_counts: Counter[tuple[str, str]] = Counter()
        nodes_by_sig: dict[tuple[str, str], list] = {}
        for el in doc.xpath("//div[@class]|//li[@class]|//article[@class]"):
            cls = " ".join((el.get("class") or "").split())
            if cls and len(cls) < 100:
                sig = (el.tag, cls)
                class_counts[sig] += 1
                nodes_by_sig.setdefault(sig, []).append(el)
        for sig, cnt in class_counts.most_common(15):
            if cnt < 2:
                continue
            for node in nodes_by_sig[sig]:
                _add(_node_to_product(node, base_url))
            if results:
                return results

    # Fallback: single product page heuristic (H1 + obvious price element)
    try:
        doc = _lhtml.fromstring(html_text)
        h1 = " ".join(doc.xpath("string(//h1)").split())
        if h1:
            body_head = " ".join(doc.itertext())[:4000]
            price, cur = _extract_price(body_head)
            if price is not None:
                img = doc.xpath("string(//img[contains(@src,'http') or contains(@src,'/')]/@src)").strip()
                _add(UniversalProduct(
                    title=h1[:300],
                    price=price,
                    currency=cur,
                    url=base_url,
                    image_url=urljoin(base_url, img) if img else None,
                    extraction_method="heuristic_single_page",
                    confidence_score=0.68,
                ).to_scraper_dict())
    except Exception:
        pass

    return results
