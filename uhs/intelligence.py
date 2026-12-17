"""Layer 1: Website Intelligence Engine — technology, metadata, & strategy detection."""

from __future__ import annotations

import re
from urllib.parse import urljoin, urlparse

from uhs.models import WebsiteProfile


class WebsiteIntelligenceEngine:
    """Profiles any website from URL, headers, HTML, robots.txt, and public APIs."""

    def analyze_from_artifacts(
        self,
        url: str,
        headers: dict | None = None,
        html_text: str = "",
        robots_txt: str = "",
        has_shopify_json: bool = False,
        has_wc_api: bool = False,
    ) -> WebsiteProfile:
        u = urlparse(url)
        domain = u.netloc.lower()
        low_h = {str(k).lower(): str(v).lower() for k, v in (headers or {}).items()}
        low_b = (html_text or "")[:40000].lower()

        # 1) Detect CMS / platform (gracefully falls back to 'custom' or 'unknown')
        cms = "unknown"
        if has_shopify_json or "x-shopid" in low_h or "cdn.shopify.com" in low_b or "shopify.theme" in low_b:
            cms = "shopify"
        elif has_wc_api or "woocommerce" in low_b or "wp-content/plugins/woocommerce" in low_b:
            cms = "woocommerce"
        elif "magento" in low_b or "text/x-magento-init" in low_b:
            cms = "magento"
        elif "bigcommerce" in low_b or "cdn11.bigcommerce.com" in low_b:
            cms = "bigcommerce"
        elif "prestashop" in low_b:
            cms = "prestashop"
        elif html_text:
            cms = "custom"

        # 2) Detect structured metadata availability
        has_json_ld = 'application/ld+json' in low_b
        has_og = 'property="og:' in low_b or "property='og:" in low_b
        has_micro = 'itemprop="' in low_b or "itemtype=" in low_b

        # 3) Detect JS dependency heuristics
        js_dependent = False
        if html_text:
            stripped_len = len(re.sub(r"<[^>]+>", "", html_text).strip())
            if stripped_len < 200 and ('id="root"' in low_b or 'id="__next"' in low_b or 'id="app"' in low_b):
                js_dependent = True

        # 4) Detect pagination type
        pagination_type = "unknown"
        if re.search(r"[?&](page|p|_pgn|pg)=\d+|/page/\d+", low_b):
            pagination_type = "page_number"
        elif 'rel="next"' in low_b or "pagination__next" in low_b:
            pagination_type = "next_url"
        elif "cursor=" in low_b or "after=" in low_b:
            pagination_type = "cursor"
        elif has_shopify_json or has_wc_api:
            pagination_type = "api"

        # 5) Parse robots.txt for sitemaps & disallow hints
        sitemaps: list[str] = []
        restrictions: list[str] = []
        base = f"{u.scheme}://{u.netloc}"
        for line in (robots_txt or "").splitlines():
            ls = line.strip()
            if ls.lower().startswith("sitemap:"):
                sm = ls.split(":", 1)[1].strip()
                if sm:
                    sitemaps.append(urljoin(base + "/", sm))
            elif ls.lower().startswith("disallow:"):
                dis = ls.split(":", 1)[1].strip()
                if dis:
                    restrictions.append(dis)

        public_apis: list[str] = []
        if has_shopify_json:
            public_apis.append(f"{base}/products.json")
        if has_wc_api:
            public_apis.append(f"{base}/wp-json/wc/store/v1/products")

        fetch_strategy = "api" if public_apis else ("browser" if js_dependent else "http")
        extract_strategy = (
            "api" if public_apis else ("structured_data" if (has_json_ld or has_micro) else "heuristic")
        )
        wtype = "ecommerce" if cms in ("shopify", "woocommerce", "magento", "bigcommerce", "prestashop") else (
            "catalog" if ("product" in low_b or "sku" in low_b) else "unknown"
        )

        return WebsiteProfile(
            domain=domain,
            website_type=wtype,
            detected_cms=cms,
            fetch_strategy=fetch_strategy,
            extraction_strategy=extract_strategy,
            pagination_type=pagination_type,
            has_json_ld=has_json_ld,
            has_opengraph=has_og,
            has_microdata=has_micro,
            js_dependent=js_dependent,
            sitemaps=sitemaps,
            public_apis=public_apis,
            crawl_restrictions=restrictions[:50],
        )
