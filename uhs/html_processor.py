"""Layer 3: HTML Cleaning & Content Normalization Engine."""

from __future__ import annotations

import html as htmllib
import re
from urllib.parse import urljoin

try:
    from lxml import html as _lhtml
    LXML_OK = True
except Exception:
    _lhtml = None
    LXML_OK = False

_STRIP_TAGS = ("script", "style", "noscript", "svg", "nav", "footer", "iframe", "aside")
_AD_CLASS_PAT = re.compile(r"(cookie-banner|cookie-consent|advert|promo-popup|newsletter-modal|social-share)", re.I)
_WS_RE = re.compile(r"[ \t\f\v]+")
_INVISIBLE_RE = re.compile(r"[\u00a0\u1680\u2000-\u200f\u2028\u2029\u202f\u205f\u2060\ufeff]")


class HTMLProcessor:
    """
    Cleans raw HTML by stripping non-content boilerplate while preserving
    structured product metadata, headings, tables, images, and links.
    """

    @staticmethod
    def normalize_text(raw: str | None) -> str:
        if not raw:
            return ""
        s = htmllib.unescape(str(raw))
        s = _INVISIBLE_RE.sub(" ", s)
        s = s.replace("\r\n", "\n").replace("\r", "\n")
        s = _WS_RE.sub(" ", s)
        s = re.sub(r"\n{3,}", "\n\n", s)
        return s.strip()

    def clean(self, raw_html: str, base_url: str = "") -> dict:
        """
        Return normalized clean representation:
          - cleaned_html: stripped DOM string
          - text: clean readable text
          - tables: list of extracted key-value / row tables
          - images: absolute image URLs
          - links: absolute anchor URLs
        """
        if not raw_html:
            return {"cleaned_html": "", "text": "", "tables": [], "images": [], "links": []}

        if not LXML_OK:
            stripped = re.sub(r"<(script|style|noscript|svg|nav|footer)\b[^>]*>.*?</\1>",
                              " ", raw_html, flags=re.I | re.S)
            txt = self.normalize_text(re.sub(r"<[^>]+>", " ", stripped))
            return {"cleaned_html": stripped, "text": txt, "tables": [], "images": [], "links": []}

        try:
            doc = _lhtml.fromstring(raw_html)
        except Exception:
            txt = self.normalize_text(re.sub(r"<[^>]+>", " ", raw_html))
            return {"cleaned_html": "", "text": txt, "tables": [], "images": [], "links": []}

        # Extract images and links before stripping nav/etc. if inside main body,
        # but remove script/style/svg/nav/footer/hidden boilerplate first
        for tag in _STRIP_TAGS:
            for el in doc.xpath(f"//{tag}"):
                parent = el.getparent()
                if parent is not None:
                    parent.remove(el)

        for el in doc.xpath("//*[@aria-hidden='true' or @hidden or contains(@style,'display:none') or contains(@style,'display: none')]"):
            parent = el.getparent()
            if parent is not None:
                parent.remove(el)

        for el in doc.xpath("//*[@class or @id]"):
            cls_id = f"{el.get('class', '')} {el.get('id', '')}"
            if _AD_CLASS_PAT.search(cls_id):
                parent = el.getparent()
                if parent is not None:
                    parent.remove(el)

        tables = []
        for tbl in doc.xpath("//table")[:30]:
            rows = []
            for tr in tbl.xpath(".//tr")[:100]:
                cells = [self.normalize_text(c.text_content()) for c in tr.xpath("./th|./td")]
                cells = [c for c in cells if c]
                if cells:
                    rows.append(cells)
            if rows:
                tables.append(rows)

        images = []
        seen_img = set()
        for im in doc.xpath("//img")[:50]:
            src = (im.get("data-src") or im.get("src") or "").strip()
            if src and not src.startswith("data:"):
                ab = urljoin(base_url, src) if base_url else src
                if ab not in seen_img:
                    seen_img.add(ab)
                    images.append(ab)

        links = []
        seen_lnk = set()
        for a in doc.xpath("//a[@href]")[:250]:
            href = (a.get("href") or "").strip()
            if href and not href.startswith(("#", "javascript:", "mailto:", "tel:")):
                ab = urljoin(base_url, href) if base_url else href
                if ab not in seen_lnk:
                    seen_lnk.add(ab)
                    links.append(ab)

        cleaned_html = _lhtml.tostring(doc, encoding="unicode")
        text = self.normalize_text(" ".join(doc.itertext()))
        return {
            "cleaned_html": cleaned_html,
            "text": text,
            "tables": tables,
            "images": images,
            "links": links,
        }
