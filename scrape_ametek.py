import urllib.request, urllib.error, re, json, html as htmllib, time, random, os

BASE = ("https://aeliyamarinetech.com/search?type=product"
        "&options%5Bunavailable_products%5D=show&options%5Bprefix%5D=last&q=AMETEK&page=")
TOTAL_PAGES = 63
OUT = "ametek_products.json"
STATE = "ametek_state.json"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

DELAY = (8, 12)        # random sleep between requests
BACKOFF = 90           # wait after a 429

def fetch(page, retries=6):
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(BASE + str(page), headers={
                "User-Agent": UA,
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en-US,en;q=0.9",
            })
            with urllib.request.urlopen(req, timeout=90) as r:
                raw = r.read()
                charset = r.headers.get_content_charset() or "utf-8"
            try:
                return raw.decode(charset, "replace")
            except LookupError:
                return raw.decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 429:
                wait = BACKOFF * (attempt + 1) + random.uniform(0, 10)
                print(f"  page {page}: 429 -> waiting {wait:.0f}s "
                      f"(attempt {attempt + 1}/{retries})", flush=True)
                time.sleep(wait)
                continue
            if e.code in (500, 502, 503, 504):
                time.sleep(15 * (attempt + 1))
                continue
            raise
        except Exception as e:
            last_err = e
            time.sleep(10 * (attempt + 1))
    raise RuntimeError(f"page {page} failed after {retries} attempts: {last_err}")

def clean(s):
    s = htmllib.unescape(s)
    s = s.replace("\u00a0", " ").replace("\u200b", "")
    return re.sub(r"\s+", " ", s).strip()

def parse_page(html_text, page):
    products = []
    for m in re.finditer(r"<product-card\b(.*?)</product-card>", html_text, re.S):
        block = m.group(0)
        attrs = m.group(1)

        def attr(name):
            a = re.search(rf'{name}="([^"]*)"', attrs)
            return clean(a.group(1)) if a else None

        title_m = re.search(
            r'<h3 class="product-card_title">\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
            block, re.S)
        if not title_m:
            continue
        href = title_m.group(1)
        title = clean(re.sub(r"<[^>]+>", "", title_m.group(2)))
        url = "https://aeliyamarinetech.com" + href.split("?")[0]

        pos_m = re.search(r"[?&]_pos=(\d+)", href)
        idx_m = re.search(r"[?&]_pos=(\d+)", href)
        index_in_page = len(products) + 1

        sku_m = re.search(r'product-card_sku">\s*SKU:\s*([^<]+)</div>', block)
        sku = clean(sku_m.group(1)) if sku_m else None
        if sku in ("N/A", "-"):
            sku = None

        products.append({
            "page": page,
            "index_in_page": index_in_page,
            "search_position": int(pos_m.group(1)) if pos_m else None,
            "title": title,
            "url": url,
            "handle": href.split("?")[0].rsplit("/", 1)[-1],
            "sku": sku,
            "brand": attr("data-amt-brand-label") or attr("data-amt-brand"),
            "price_usd": attr("data-amt-price"),
            "availability": attr("data-amt-availability"),
            "condition": attr("data-amt-condition-label") or attr("data-amt-condition"),
        })
    return products

def load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return default

def save(state, products):
    ordered = sorted(products, key=lambda p: ((p.get("page") or 0),
                                              (p.get("index_in_page") or 0)))
    for i, p in enumerate(ordered, 1):
        p["position"] = i
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    result = {
        "source": ("https://aeliyamarinetech.com/search?type=product"
                   "&options[unavailable_products]=show&options[prefix]=last&q=AMETEK"),
        "query": "AMETEK",
        "site_reported_total": 1000,
        "total_products": len(ordered),
        "pages_done": sorted(state["pages_done"]),
        "failed_pages": sorted(state["failed_pages"]),
        "products": ordered,
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    return ordered

def backfill_page_info(products, pages_done):
    """Old records (saved without page info) came from pages done in ascending
    order, 16 cards each."""
    if all(p.get("page") for p in products):
        return products
    idx = 0
    for page in sorted(pages_done):
        chunk = 16
        for k in range(chunk):
            if idx >= len(products):
                return products
            if not products[idx].get("page"):
                products[idx]["page"] = page
                products[idx]["index_in_page"] = k + 1
            idx += 1
    return products

def main():
    state = load_json(STATE, {"pages_done": [], "failed_pages": []})
    existing = load_json(OUT, {}).get("products", [])

    seen, uniq = set(), []
    for p in existing:
        if p["url"] not in seen:
            seen.add(p["url"])
            uniq.append(p)
    products = backfill_page_info(uniq, state.get("pages_done", []))

    done = set(state["pages_done"])
    failed = set(state["failed_pages"])

    for page in range(1, TOTAL_PAGES + 1):
        if page in done:
            continue
        try:
            html_text = fetch(page)
        except Exception as e:
            print(f"page {page} FAILED permanently: {e}", flush=True)
            failed.add(page)
            state["failed_pages"] = sorted(failed)
            save(state, products)
            continue

        items = parse_page(html_text, page)
        new = 0
        for it in items:
            if it["url"] in seen:
                continue
            seen.add(it["url"])
            products.append(it)
            new += 1
        done.add(page)
        failed.discard(page)
        state["pages_done"] = sorted(done)
        state["failed_pages"] = sorted(failed)
        save(state, products)
        print(f"page {page:>2}: {len(items):>2} cards, {new:>2} new, "
              f"total {len(products)}", flush=True)

        if not items:
            print("Empty page — stopping.", flush=True)
            break
        time.sleep(random.uniform(*DELAY))

    # retry previously failed pages
    for page in sorted(set(state["failed_pages"]) - done):
        print(f"Retrying page {page} ...", flush=True)
        try:
            items = parse_page(fetch(page), page)
            for it in items:
                if it["url"] not in seen:
                    seen.add(it["url"])
                    products.append(it)
            done.add(page)
            failed.discard(page)
            state["pages_done"] = sorted(done)
            state["failed_pages"] = sorted(failed)
            save(state, products)
            print(f"page {page}: OK ({len(items)} cards)", flush=True)
        except Exception as e:
            print(f"page {page} still failed: {e}", flush=True)
        time.sleep(random.uniform(*DELAY))

    ordered = save(state, products)
    print(f"\nDone: {len(ordered)} products -> {OUT}", flush=True)
    print(f"Pages done: {len(done)}/{TOTAL_PAGES}, failed: {sorted(failed)}", flush=True)

if __name__ == "__main__":
    main()
