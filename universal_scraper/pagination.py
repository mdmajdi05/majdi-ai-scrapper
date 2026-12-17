"""
Universal Pagination Handler:
  1) Static link detection (rel="next", aria-label, Next / Load More links)
  2) Numeric URL pattern auto-increment (?page=N, &_pgn=N, /page/N/) + range control
  3) Browser infinite scroll & "Load More" clicker when Playwright/Camoufox is active
  4) Loop prevention via visited URLs + max_pages guard
"""
from __future__ import annotations

import asyncio
import re
from urllib.parse import urljoin, urlparse

from lxml import html as _lhtml

_NEXT_TEXT_RE = re.compile(r"^(?:next|next\s+page|load\s*more|[›»→>])$", re.I)
_PAGE_PARAM_RE = re.compile(r"([?&])(page|p|_pgn|pg)=(\d+)", re.I)
_PATH_PAGE_RE = re.compile(r"/page/(\d+)/?", re.I)


def normalize_scope(page_mode: str = "all", page_start: int = 1,
                    page_end: int | None = None) -> tuple[str, int, int | None]:
    mode = (page_mode or "all").strip().lower()
    if mode not in ("one", "range", "all"):
        mode = "all"
    s = max(1, int(page_start or 1))
    if mode == "one":
        return "one", s, s
    if mode == "range":
        e = max(s, int(page_end or s))
        return "range", s, e
    return "all", 1, None


def _replace_page_num(template_url: str, param_name: str, pg: int) -> str:
    if param_name == "__path__":
        return re.sub(r"/page/\d+/?", f"/page/{pg}/", template_url, count=1)
    return re.sub(
        rf"([?&]{re.escape(param_name)}=)\d+",
        rf"\g<1>{pg}",
        template_url,
        count=1,
        flags=re.I,
    )


def discover_pagination_urls(
    html_text: str,
    base_url: str,
    page_mode: str = "all",
    page_start: int = 1,
    page_end: int | None = None,
    max_pages: int = 500,
) -> list[str]:
    """
    Discover candidate next/numbered pagination URLs from HTML, expanding gaps when
    both low and high page numbers appear, while honoring page_mode ('one'|'range'|'all').
    """
    mode, p_start, p_end = normalize_scope(page_mode, page_start, page_end)
    if not html_text:
        return []

    base_host = urlparse(base_url).netloc.lower()
    discovered: list[str] = []
    seen: set[str] = {base_url}

    try:
        doc = _lhtml.fromstring(html_text)
    except Exception:
        return []

    for a in doc.xpath("//a[@href]"):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            continue
        full = urljoin(base_url, href)
        if urlparse(full).netloc.lower() != base_host:
            continue
        rel = (a.get("rel") or "").lower()
        aria = (a.get("aria-label") or "").lower()
        cls = (a.get("class") or "").lower()
        txt = " ".join(a.itertext()).strip()
        is_next = (
            "next" in rel
            or "next" in aria
            or "pagination" in cls
            or bool(_NEXT_TEXT_RE.match(txt))
            or bool(_PAGE_PARAM_RE.search(full))
            or bool(_PATH_PAGE_RE.search(full))
        )
        if is_next and full not in seen:
            seen.add(full)
            discovered.append(full)

    # Detect numeric template
    template_url = None
    param_name = None
    max_discovered_pg = 1
    for u in discovered:
        m = _PAGE_PARAM_RE.search(u)
        if m:
            param_name = m.group(2)
            template_url = u
            max_discovered_pg = max(max_discovered_pg, int(m.group(3)))
            continue
        m2 = _PATH_PAGE_RE.search(u)
        if m2:
            param_name = "__path__"
            template_url = u
            max_discovered_pg = max(max_discovered_pg, int(m2.group(1)))

    if mode == "one":
        if p_start == 1:
            return []
        if not template_url:
            sep = "&" if "?" in base_url else "?"
            default_p = "_pgn" if "ebay." in base_host else "page"
            template_url = f"{base_url}{sep}{default_p}=1"
            param_name = default_p
        return [_replace_page_num(template_url, param_name, p_start)]

    if mode == "range":
        s_pg = 2 if p_start == 1 else p_start
        e_pg = min(p_end or p_start, p_start + max_pages)
        if e_pg < s_pg:
            return []
        if not template_url:
            sep = "&" if "?" in base_url else "?"
            default_p = "_pgn" if "ebay." in base_host else "page"
            template_url = f"{base_url}{sep}{default_p}=1"
            param_name = default_p
        return [_replace_page_num(template_url, param_name, pg) for pg in range(s_pg, e_pg + 1)]

    # mode == "all": expand contiguous numeric range if template detected
    if template_url and max_discovered_pg > 1:
        cap = min(max_discovered_pg, max_pages)
        expanded = [_replace_page_num(template_url, param_name, pg) for pg in range(2, cap + 1)]
        return [u for u in expanded if u != base_url]
    return discovered[:max_pages]


async def scroll_and_load_more(page, max_scrolls: int = 8) -> str:
    """Browser helper for infinite scroll / Load More buttons (Playwright/Camoufox Page)."""
    last_height = 0
    for _ in range(max_scrolls):
        try:
            btn = page.locator(
                "button:has-text('Load More'), button:has-text('Show More'), a:has-text('Load More')"
            ).first
            if await btn.count() > 0 and await btn.is_visible():
                await btn.click()
                await asyncio.sleep(1.0)
        except Exception:
            pass
        height = await page.evaluate("document.body.scrollHeight")
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        await asyncio.sleep(0.9)
        new_height = await page.evaluate("document.body.scrollHeight")
        if new_height == last_height == height:
            break
        last_height = new_height
    return await page.content()


class UniversalPagination:
    """Single-step Next-Page + multi-page URL discovery compatibility interface."""

    def find_next_url(self, html_text: str, current_url: str) -> str | None:
        if not html_text:
            return None
        base_host = urlparse(current_url).netloc.lower()
        try:
            doc = _lhtml.fromstring(html_text)
        except Exception:
            doc = None

        if doc is not None:
            xpaths = [
                "//a[@rel='next']",
                "//a[contains(@class,'pagination__next')]",
                "//a[contains(translate(@aria-label,'NEXT','next'),'next')]",
                "//li[contains(@class,'next')]//a[@href]",
                "//a[contains(@class,'next')][@href]",
            ]
            for xp in xpaths:
                nodes = doc.xpath(xp)
                if nodes:
                    href = (nodes[0].get("href") or "").strip()
                    if href and not href.startswith(("#", "javascript:")):
                        nu = urljoin(current_url, href)
                        if nu != current_url and urlparse(nu).netloc.lower() == base_host:
                            return nu
            for a in doc.xpath("//a[@href]"):
                txt = " ".join(a.itertext()).strip().lower()
                if txt in ("next", "next page", "›", "»", "next >"):
                    href = (a.get("href") or "").strip()
                    if href and not href.startswith(("#", "javascript:")):
                        nu = urljoin(current_url, href)
                        if nu != current_url and urlparse(nu).netloc.lower() == base_host:
                            return nu

        from urllib.parse import parse_qs, urlencode, urlunparse
        parsed = urlparse(current_url)
        qs = parse_qs(parsed.query)
        for param in ("_pgn", "page", "p", "pg"):
            if param in qs and qs[param][0].isdigit():
                qs[param] = [str(int(qs[param][0]) + 1)]
                return urlunparse(parsed._replace(query=urlencode(qs, doseq=True)))
        return None
