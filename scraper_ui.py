#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
scraper_ui.py  —  Majdi Data Scraper (Advanced GUI)
============================================================
Steps:
  1) Link / keyword daalo  (+ Range: Auto / Poora catalog)
  2) Output chuno: file name, format (JSON / Excel .xlsx / Dono),
     aur save kahan karna hai (📁 Browse se folder choose karo)
  3) SCAN  -> POORA pagination (2,03,000+ tak) scan + har field khud pehchanta
  4) Fields chuno (name, description, price, sku...) -> EXPORT JSON / EXCEL

Features:
  * LIGHTNING FAST: Storefront GraphQL bulk — 250 products EK request me
    (per-product wait khatam). Search pages 16x parallel.
  * 0 rate-limit: token-based Storefront API + keep-alive + auto-backoff
  * SQLite cache -> dobara scrape INSTANT (0.0x second)
  * Field auto-detect: "Product Name", "Description", "Price", "SKU"...
  * Presets: Naam / Naam+Price / Recommended / Sab

Chalane ke liye:   python scraper_ui.py
"""

import os
import re
import json
import queue
import threading
from datetime import datetime
from urllib.parse import urlparse, parse_qs
from io import BytesIO

try:
    import tkinter as tk                  # GUI sirf desktop ke liye — headless
    from tkinter import ttk, messagebox, filedialog   # server pe tk ho to bhi
    TK_OK = True                           # web (gunicorn) bina tk ke chal sakta hai
except Exception:
    TK_OK = False

try:
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter
    from openpyxl.styles import Font, PatternFill
    EXCEL_OK = True
except Exception:                        # Excel feature optional hai
    EXCEL_OK = False

import smart_scraper as eng
import proxy_manager as pm

OUT_DIR = eng.OUT_DIR   # absolute — script ke folder me scraped_data/

# ----------------------------------------------------------------------
#  UI THEME — "Aurora" premium palette (indigo → violet → fuchsia)
#  (ek hi jagah colors; clean + consistent + advanced look)
# ----------------------------------------------------------------------
UI_BG        = "#f1f4fb"   # window background
UI_CARD      = "#ffffff"   # card / panel
UI_BORDER    = "#e4e9f2"   # card border
UI_TEXT      = "#0f172a"   # main text
UI_MUTED     = "#64748b"   # hint text
UI_ACCENT    = "#4f46e5"   # primary (indigo)
UI_ACCENT2   = "#4338ca"   # primary hover
UI_ACCENT_SOFT = "#eef2ff"  # soft accent tint
UI_VIOLET    = "#7c3aed"
UI_FUCHSIA   = "#c026d3"
UI_GREEN     = "#059669"   # success
UI_GREEN2    = "#10b981"
UI_RED       = "#e11d48"   # stop / error
UI_AMBER     = "#d97706"   # warning / in-progress
UI_CYAN      = "#06b6d4"
UI_SEL       = "#eef2ff"   # selected row
UI_HEAD      = "#1e1b4b"   # dark (fallback)
UI_HERO      = ("#1e1b4b", "#4338ca", "#7c3aed", "#c026d3")  # hero gradient


# ---- tiny color utilities (gradient / rounded shapes ke liye) ----
def _hex2rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def _rgb2hex(rgb):
    return "#%02x%02x%02x" % tuple(max(0, min(255, int(round(c))))
                                   for c in rgb)


def _mix(h1, h2, t):
    a, b = _hex2rgb(h1), _hex2rgb(h2)
    return _rgb2hex(tuple(a[i] + (b[i] - a[i]) * t for i in range(3)))


def _grad_color(stops, t):
    """Multi-stop gradient ka color at position t (0..1)."""
    t = 0.0 if t < 0 else (1.0 if t > 1 else t)
    if len(stops) == 1:
        return stops[0]
    seg = t * (len(stops) - 1)
    i = int(seg)
    if i >= len(stops) - 1:
        return stops[-1]
    return _mix(stops[i], stops[i + 1], seg - i)


def _round_rect(canvas, x0, y0, x1, y1, r, **kw):
    """Rounded rectangle (smooth polygon) canvas par draw karo."""
    pts = [x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y1 - r, x1, y1,
           x1 - r, y1, x0 + r, y1, x0, y1, x0, y1 - r, x0, y0 + r, x0, y0]
    return canvas.create_polygon(pts, smooth=True, **kw)


if TK_OK:
    class GradientButton(tk.Canvas):
        """Rounded, gradient-filled modern button (ttk se zyada premium)."""

        def __init__(self, parent, text="", command=None,
                     stops=(UI_ACCENT, UI_VIOLET), bg=UI_BG,
                     width=230, height=52, radius=15,
                     font=("Segoe UI", 12, "bold"), fg="#ffffff"):
            super().__init__(parent, width=width, height=height,
                             highlightthickness=0, bd=0, bg=bg)
            self._text, self._cmd, self._stops = text, command, tuple(stops)
            self._cw, self._ch, self._r = width, height, radius
            self._font, self._fg = font, fg
            self._state, self._hover = "normal", False
            self.configure(cursor="hand2")
            self.bind("<Configure>", lambda e: self._redraw())
            self.bind("<Button-1>", self._on_click)
            self.bind("<Enter>", lambda e: self._sethover(True))
            self.bind("<Leave>", lambda e: self._sethover(False))
            self.after(1, self._redraw)

        def configure(self, cnf=None, **kw):
            if cnf:
                super().configure(cnf, **kw)
                return
            redraw = False
            if "text" in kw:
                self._text = kw.pop("text")
                redraw = True
            if "command" in kw:
                self._cmd = kw.pop("command")
            if "state" in kw:
                self._state = kw.pop("state")
                super().configure(
                    cursor="hand2" if self._state != "disabled" else "")
                redraw = True
            if kw:
                super().configure(**kw)
            if redraw:
                self._redraw()

        config = configure

        def _sethover(self, on):
            if self._state == "disabled":
                return
            self._hover = on
            self._redraw()

        def _on_click(self, _e):
            if self._state != "disabled" and self._cmd:
                self._cmd()

        def _redraw(self):
            self.delete("all")
            w = self.winfo_width()
            w = w if w > 1 else self._cw
            h = self.winfo_height()
            h = h if h > 1 else self._ch
            r = self._r
            stops = self._stops
            if self._state == "disabled":
                stops = ("#c9d1e2", "#bcc5da")
            elif self._hover:
                stops = tuple(_mix(c, "#ffffff", 0.18) for c in stops)
            for y in range(h):
                col = _grad_color(stops, y / max(1, h - 1))
                if y < r:
                    dy = r - y
                    dx = r - (r * r - dy * dy) ** 0.5
                elif y > h - r:
                    dy = y - (h - r)
                    dx = r - (r * r - dy * dy) ** 0.5
                else:
                    dx = 0
                self.create_line(dx, y, w - dx, y, fill=col)
            # top highlight line
            self.create_line(r, 1, w - r, 1, fill=_mix(stops[0], "#ffffff", .35))
            fg = self._fg if self._state != "disabled" else "#eef1f7"
            self.create_text(w / 2, h / 2, text=self._text, fill=fg,
                             font=self._font)

    class GlowProgress(tk.Canvas):
        """Rounded gradient progress bar (ttk.Progressbar-compatible API)."""

        def __init__(self, parent, bg=UI_BG, height=24):
            super().__init__(parent, height=height, highlightthickness=0,
                             bd=0, bg=bg)
            self._val, self._max, self._mode = 0.0, 100.0, "determinate"
            self._ph = height
            self.bind("<Configure>", lambda e: self._redraw())

        def stop(self):
            pass

        def configure(self, cnf=None, **kw):
            if cnf:
                super().configure(cnf, **kw)
                return
            for k in ("maximum", "value", "mode", "style", "background",
                      "bg"):
                if k in kw:
                    v = kw.pop(k)
                    if k == "value":
                        self._val = float(v or 0)
                    elif k == "maximum":
                        self._max = float(v or 100)
                    elif k == "mode":
                        self._mode = v
                    elif k in ("background", "bg"):
                        super().configure(bg=v)
            if kw:
                super().configure(**kw)
            self._redraw()

        config = configure

        def __setitem__(self, k, v):
            if k == "value":
                self._val = float(v or 0)
                self._redraw()
            elif k == "maximum":
                self._max = float(v or 100)
                self._redraw()
            else:
                super().__setitem__(k, v)

        def _redraw(self):
            self.delete("all")
            w = self.winfo_width()
            w = w if w > 1 else 400
            h = self.winfo_height()
            h = h if h > 1 else self._ph
            r = h / 2
            _round_rect(self, 0, 0, w, h, r, fill="#dde5f3", outline="")
            frac = 0.0 if self._max <= 0 else max(
                0.0, min(1.0, self._val / self._max))
            fw = int(w * frac)
            if fw >= 4:
                for x in range(fw):
                    col = _grad_color((UI_CYAN, UI_GREEN2, UI_GREEN),
                                      x / max(1, fw - 1))
                    if x < r:
                        dx = r - x
                        dy = r - (r * r - dx * dx) ** 0.5
                    elif x > fw - r:
                        dx = x - (fw - r)
                        dy = r - (r * r - dx * dx) ** 0.5
                    else:
                        dy = 0
                    self.create_line(x, dy, x, h - dy, fill=col)



# ----------------------------------------------------------------------
#  FIELD KNOWLEDGE BASE (auto-detect)
# ----------------------------------------------------------------------
FIELD_META = {
    "sno":                  ("Serial Number (S.No)","number"),
    "title":                ("Product Name",        "text"),
    "description":          ("Description",         "text"),
    "price_min":            ("Price (lowest)",      "price"),
    "price_max":            ("Price (highest)",     "price"),
    "sku":                  ("SKU",                 "text"),
    "available":            ("In Stock",            "yes/no"),
    "vendor":               ("Brand / Vendor",      "text"),
    "product_type":         ("Category / Type",     "text"),
    "url":                  ("Product URL",         "url"),
    "image_urls":           ("Image URLs",          "list"),
    "images":               ("Images (full info)",  "list"),
    "tags":                 ("Tags",                "list"),
    "variant_titles":       ("Variant Names",       "list"),
    "variant_prices":       ("Variant Prices",      "list"),
    "variant_availability": ("Variant Stock",       "list"),
    "options":              ("Options",             "list"),
    "handle":               ("URL Handle",          "text"),
    "id":                   ("Product ID",          "number"),
    "published_at":         ("Published Date",      "date"),
    "created_at":           ("Created Date",        "date"),
    "updated_at":           ("Updated Date",        "date"),
    "source_link":          ("Source Link",         "url"),
    "specs":                ("Specs (All Fields)",  "list"),
}
FIELD_ORDER = list(FIELD_META.keys())
IMPORTANT = ["sno", "title", "description", "price_min", "price_max", "sku",
             "available", "vendor", "product_type", "url", "image_urls",
             "images", "tags", "variant_titles", "variant_prices",
             "variant_availability", "options", "handle", "id",
             "published_at", "created_at", "updated_at", "source_link",
             "specs"]
RECOMMENDED = {"sno", "title", "description", "price_min", "price_max", "sku",
               "available", "vendor", "product_type", "url", "image_urls",
               "specs"}

# easy presets
PRESETS = {
    "👤 Sirf Naam": {"title", "url"},
    "🏷️ Naam + Price + SKU": {"title", "price_min", "price_max", "sku", "url"},
    "⭐ Recommended": RECOMMENDED,
    "📦 Sab kuch": set(FIELD_ORDER),
}

# live scan steps — progress bar ke neeche checklist (○ pending · ▶ chal raha
# · ✓ ho gaya). Engine ke phase naam isi order me aate hain.
SCAN_STEPS = [
    ("detect", "🔎 Pehchan"),
    ("pagination", "📄 Pages"),
    ("sitemap", "🗺 Sitemap"),
    ("products", "⚡ Products"),
    ("parse", "🧩 Parse"),
    ("enrich", "✨ Details"),
    ("done", "Done"),
]
_STEP_ORDER = [k for k, _ in SCAN_STEPS]


# ----------------------------------------------------------------------
#  helpers
# ----------------------------------------------------------------------
def slugify(text, maxlen=40):
    s = re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")
    return s[:maxlen] or "item"


# saaf-safai: invisible Unicode + Excel-illegal control chars + extra spaces
_INVISIBLE_RE = re.compile(r"[\u00a0\u1680\u2000-\u200f\u2028\u2029\u202f"
                           r"\u205f\u2060\ufeff]")
_ILLEGAL_XLSX_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MULTISPACE_RE = re.compile(r"[ \t\f\v]+")


def clean_value(v):
    """Value ko saaf karo — NBSP/zero-width/control chars hatao, extra
    spaces/newlines collapse karo. List/dict recursively clean hote hain.
    Har field ka data apne field me sahi rehta hai (koi shift/junk nahi)."""
    if v is None or isinstance(v, (int, float, bool)):
        return v
    if isinstance(v, (list, tuple, set)):
        return [clean_value(x) for x in v if is_filled(x)]
    if isinstance(v, dict):
        return {str(k): clean_value(x) for k, x in v.items() if is_filled(x)}
    s = str(v)
    s = _INVISIBLE_RE.sub(" ", s)
    s = _ILLEGAL_XLSX_RE.sub("", s)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = _MULTISPACE_RE.sub(" ", s)
    s = re.sub(r"\n{2,}", "\n", s)
    s = re.sub(r" *\n *", "\n", s)
    return s.strip()


def classify(raw):
    s = raw.strip()
    if not s:
        return None
    if s.startswith("http://") or s.startswith("https://"):
        u = urlparse(s)
        path = u.path
        domain = f"{u.scheme}://{u.netloc}".rstrip("/")
        q = parse_qs(u.query).get("q", [""])[0].strip()
        if "/products/" in path:
            return {"type": "product", "raw": s, "domain": domain,
                    "key": path.split("/products/")[-1].strip("/")}
        if "/search" in path and q:
            return {"type": "search", "raw": s, "domain": domain, "key": q}
        if q:                      # kisi bhi page pe ?q=... = search (Google links)
            return {"type": "search", "raw": s, "domain": domain, "key": q}
        if "/collections/" in path:
            col = path.split("/collections/")[-1].strip("/")
            return {"type": "collection", "raw": s, "domain": domain,
                    "key": col or "all"}
        # koi bhi aur website/product page -> generic web scrape
        return {"type": "web", "raw": s, "domain": domain, "url": s,
                "key": slugify(u.netloc + path)}
    return {"type": "search", "raw": s, "key": s}


def flat_variant(p, key):
    vals = [v.get(key) if key != "sku" else v.get("sku")
            for v in (p.get("variants") or [])]
    vals = [x for x in vals if x not in (None, "")]
    if not vals:
        return None
    return vals[0] if len(vals) == 1 else vals


def get_field(p, f):
    if f == "description":
        return eng.clean_text(p.get("description") or p.get("body_html"))
    if f == "sku":
        return flat_variant(p, "sku")
    if f == "variant_titles":
        return flat_variant(p, "title")
    if f == "variant_prices":
        return flat_variant(p, "price")
    if f == "variant_availability":
        return flat_variant(p, "available")
    if f == "image_urls":
        return [i.get("src") for i in (p.get("images") or [])
                if isinstance(i, dict)] or None
    return p.get(f)


def is_filled(v):
    return not (v is None or v == "" or v == [] or v == {})


def sample_str(v):
    if not is_filled(v):
        return "—"
    if isinstance(v, list):
        head = ", ".join(str(x)[:26] for x in v[:3])
        return f"[{head}{' …' if len(v) > 3 else ''}]  ({len(v)})"
    s = str(clean_value(v)).replace("\n", " ")
    return s[:78] + ("…" if len(s) > 78 else "")


def profile_fields(products):
    sample = products.sample(2000) if hasattr(products, "sample") else list(products[:2000])
    total = max(1, len(sample))
    rows = []
    for f in FIELD_ORDER:
        label, dtype = FIELD_META[f]
        if f == "sno":          # synthetic — har product ko 1,2,3… number
            rows.append({"field": "sno", "label": label, "type": dtype,
                         "fill": 100, "sample": "1, 2, 3, 4 …"})
            continue
        filled, first_val = 0, None
        for p in sample:
            v = get_field(p, f)
            if is_filled(v):
                filled += 1
                if first_val is None:
                    first_val = v
        if filled == 0:
            continue
        rows.append({
            "field": f, "label": label, "type": dtype,
            "fill": round(100 * filled / total), "sample": sample_str(first_val),
        })
    rows.sort(key=lambda r: (IMPORTANT.index(r["field"])
                             if r["field"] in IMPORTANT else 999, -r["fill"]))
    return rows


# ----------------------------------------------------------------------
#  scraping
# ----------------------------------------------------------------------
def scrape_item(item, log, search_cache,
                page_mode: str = "all", page_start: int = 1,
                page_end: int | None = None):
    t = item["type"]
    d = item.get("domain")
    # generic site ka product/collection/search link — domain ka platform dekho
    if t in ("product", "collection", "search") and d and \
            eng.detect_platform(d) != "shopify":
        res = eng.scrape_web(
            item.get("url") or item["raw"], log=log,
            page_mode=page_mode, page_start=page_start, page_end=page_end,
        )
        n = len(res) if res is not None and hasattr(res, "__len__") else 0
        log(f"  ✓ {t} (web-store): {n} products")
        return res if res is not None else []
    if t == "product":
        log(f"  product: {item['key']}")
        return [eng.norm_js(eng.fetch(f"{eng.SITE}/products/{item['key']}.js"))]
    if t == "collection":
        scope_txt = "POORA pagination" if page_mode == "all" else (f"page {page_start}" if page_mode == "one" else f"pages {page_start}..{page_end}")
        log(f"  collection '{item['key']}' — {scope_txt}…")
        key = "ui_collection_" + slugify(item["key"])
        cache, n = eng.download_json_pages(
            f"{eng.SITE}/collections/{item['key']}/products.json",
            key, f"collection/{item['key']}",
            page_mode=page_mode, page_start=page_start, page_end=page_end,
        )
        items = eng.load_cache(cache)
        items, total = eng.fill_gap_from_html(
            items, url=f"{eng.SITE}/collections/{item['key']}",
            label=f"collection/{item['key']}")
        log(f"  ✓ collection '{item['key']}': {len(items)} products")
        return items
    if t == "search":
        kw = item["key"]
        ckey = (kw, page_mode, page_start, page_end)
        if ckey in search_cache:
            log(f"  ✓ search '{kw}': cache ({len(search_cache[ckey])})")
            return search_cache[ckey]
        out = eng.search_via_sitemap(
            kw, log=log, page_mode=page_mode, page_start=page_start, page_end=page_end
        )
        search_cache[ckey] = out
        return out
    if t == "web":
        log(f"  web: {item['url']}")
        res = eng.scrape_web(
            item["url"], log=log,
            page_mode=page_mode, page_start=page_start, page_end=page_end,
        )
        if res is None:
            log("  ⚠ Ye Shopify store hai — yahan '/search', "
                "'/collections/..' ya product URL use karo.")
            return []
        log(f"  ✓ web: {len(res)} products")
        return res
    log(f"  ⚠ unsupported link: {item['raw']}")
    return []


def write_json(path, products, fields, meta, on_progress=None):
    return eng.export_json_stream(
        path, products, fields, meta, get_field, clean_value, on_progress=on_progress
    )


def write_jsonl(path, products, fields, on_progress=None):
    return eng.export_jsonl_stream(
        path, products, fields, get_field, clean_value, on_progress=on_progress
    )


def write_csv(path, products, fields, on_progress=None):
    labels = [FIELD_META.get(f, (f, "text"))[0] for f in fields]
    return eng.export_csv_stream(
        path, products, fields, labels, get_field, clean_value, on_progress=on_progress
    )


def _flat_cell(v):
    """Excel cell ke liye value ko flat + saaf karo (lists -> comma string)."""
    v = clean_value(v)
    if v is None or v == "" or v == [] or v == {}:
        return None
    if isinstance(v, list):
        return ", ".join(str(x) for x in v[:50]) if v else None
    if isinstance(v, dict):
        return json.dumps(v, ensure_ascii=False)[:2000]
    return v


def excel_bytes(products, fields, meta):
    """Streaming write_only openpyxl bytes (handles large catalogs safely)."""
    sample = products.sample(2000) if hasattr(products, "sample") else list(products[:2000])
    spec_freq = {}
    for p in sample:
        sp = p.get("specs") if isinstance(p.get("specs"), dict) else {}
        for k, v in sp.items():
            if v not in (None, "", "-"):
                spec_freq[k] = spec_freq.get(k, 0) + 1
    spec_keys = [k for k, _ in sorted(spec_freq.items(),
                                      key=lambda kv: (-kv[1], kv[0]))][:25]
    headers = [FIELD_META.get(f, (f, "text"))[0] for f in fields]
    headers += [f"Spec: {k}" for k in spec_keys]

    wb = Workbook(write_only=True)
    ws = wb.create_sheet(title="Products")
    ws.append(headers)
    rows_in_sheet = 1
    sheet_num = 1
    idx = 0
    batches = products.iter_batches(5000) if hasattr(products, "iter_batches") else [products]
    for batch in batches:
        for p in batch:
            idx += 1
            if rows_in_sheet >= eng.EXCEL_MAX_ROWS:
                sheet_num += 1
                ws = wb.create_sheet(title=f"Products_{sheet_num}")
                ws.append(headers)
                rows_in_sheet = 1
            row = []
            for f in fields:
                row.append(idx if f == "sno" else _flat_cell(get_field(p, f)))
            spec = p.get("specs") if isinstance(p.get("specs"), dict) else {}
            row.extend(_flat_cell(spec.get(k)) for k in spec_keys)
            ws.append(row)
            rows_in_sheet += 1
    if meta:
        sh = wb.create_sheet("Info")
        for k, v in meta.items():
            if isinstance(v, list):
                v = "; ".join(str(x) for x in v)
            sh.append([str(k), str(v)])
    bio = BytesIO()
    wb.save(bio)
    return bio.getvalue()


def write_excel(path, products, fields, meta, on_progress=None):
    """Products ko streaming .xlsx me save karo (constant ~30MB RAM)."""
    labels = [FIELD_META.get(f, (f, "text"))[0] for f in fields]
    return eng.export_excel_stream(
        path, products, fields, labels, meta, get_field, clean_value, _flat_cell,
        on_progress=on_progress
    )


def time_now():
    return datetime.now().timestamp()


# ----------------------------------------------------------------------
#  GUI
# ----------------------------------------------------------------------
class App:
    def _style(self, root):
        """Premium \"aurora\" theme — clam par custom colors."""
        style = ttk.Style(root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(".", font=("Segoe UI", 10), background=UI_BG,
                        foreground=UI_TEXT)
        style.configure("BG.TFrame", background=UI_BG)
        style.configure("Card.TFrame", background=UI_CARD)
        # ---- labels ----
        style.configure("TLabel", background=UI_BG, foreground=UI_TEXT)
        style.configure("Card.TLabel", background=UI_CARD, foreground=UI_TEXT)
        style.configure("CardBold.TLabel", background=UI_CARD,
                        foreground=UI_TEXT, font=("Segoe UI", 10, "bold"))
        style.configure("Muted.TLabel", background=UI_CARD, foreground=UI_MUTED,
                        font=("Segoe UI", 9))
        style.configure("MutedBG.TLabel", background=UI_BG, foreground=UI_MUTED,
                        font=("Segoe UI", 9))
        style.configure("Store.TLabel", background=UI_CARD, foreground=UI_ACCENT,
                        font=("Segoe UI", 9, "bold"))
        style.configure("Blue.TLabel", background=UI_BG, foreground=UI_ACCENT)
        style.configure("BlueCard.TLabel", background=UI_CARD,
                        foreground=UI_ACCENT, font=("Segoe UI", 9, "bold"))
        style.configure("Green.TLabel", background=UI_BG, foreground=UI_GREEN,
                        font=("Segoe UI", 9, "bold"))
        style.configure("Amber.TLabel", background=UI_BG, foreground=UI_AMBER,
                        font=("Segoe UI", 9))
        style.configure("BigPct.TLabel", background=UI_BG, foreground=UI_GREEN,
                        font=("Segoe UI", 17, "bold"))
        # ---- buttons ----
        style.configure("TButton", padding=(10, 6), font=("Segoe UI", 10))
        style.configure("Ghost.TButton", background="#ffffff",
                        foreground=UI_TEXT, padding=(12, 6), borderwidth=1,
                        bordercolor=UI_BORDER, relief="solid")
        style.map("Ghost.TButton",
                  background=[("active", UI_ACCENT_SOFT),
                              ("pressed", "#e2e6f7")])
        style.configure("Stop.TButton", background="#fee2e2",
                        foreground=UI_RED, padding=(12, 6))
        style.map("Stop.TButton",
                  background=[("active", "#fecaca"), ("disabled", "#f1f5f9")],
                  foreground=[("disabled", "#9aa3af")])
        style.configure("Card.TRadiobutton", background=UI_CARD,
                        foreground=UI_TEXT, focuscolor=UI_CARD)
        style.map("Card.TRadiobutton", background=[("active", UI_CARD)])
        # ---- inputs / table / progress ----
        style.configure("TEntry", fieldbackground="#ffffff",
                        bordercolor=UI_BORDER, padding=5)
        style.configure("Treeview", rowheight=27, font=("Segoe UI", 9),
                        background="#ffffff", fieldbackground="#ffffff")
        style.configure("Treeview.Heading", font=("Segoe UI", 9, "bold"),
                        background="#eef2f7", foreground="#334155")
        style.map("Treeview", background=[("selected", UI_SEL)],
                  foreground=[("selected", UI_TEXT)])
        style.configure("HP.Horizontal.TProgressbar", troughcolor="#dde5f3",
                        background=UI_GREEN, bordercolor="#dde5f3",
                        lightcolor=UI_GREEN, darkcolor=UI_GREEN, thickness=18)

    def __init__(self, root):
        self.root = root
        self.q = queue.Queue()
        self.worker = None
        self.search_cache = {}
        self.data, self.groups, self.profile = [], [], []
        self.include = {}
        self.scan_sig = None
        self.scanned = False
        self._total_items = 1
        self._cur_item = 1
        self._stopping = False
        self._step_idx = -1          # live step checklist: -1 = idle
        self._scanning = False       # elapsed timer sirf scan ke dauraan
        self._scan_t0 = None
        self._phase_text = "Ready"   # activity line ka base text

        root.title("Majdi Data Scraper")
        root.geometry("1220x860")
        root.minsize(1024, 700)
        root.configure(bg=UI_BG)

        # GraphQL connection + token ko background me pre-warm — pehla scan
        # bhi turant (cold-start chhupa hua).
        try:
            import threading as _th
            _th.Thread(target=eng.gql_token,
                       kwargs={"log": lambda *a: None}, daemon=True).start()
        except Exception:
            pass

        self._style(root)

        # ================= HEADER (slim gradient bar) =================
        self.hero = tk.Canvas(root, height=60, highlightthickness=0, bd=0,
                              bg=UI_HEAD)
        self.hero.pack(fill="x")

        def _draw_hero(event=None):
            c = self.hero
            w = c.winfo_width()
            w = w if w > 1 else 1180
            h = c.winfo_height()
            h = h if h > 1 else 60
            c.delete("all")
            for x in range(w):
                c.create_line(x, 0, x, h,
                              fill=_grad_color(UI_HERO, x / max(1, w - 1)))
            c.create_oval(w - 210, h - 26, w + 60, h + 90,
                          fill="#ffffff", outline="", stipple="gray12")
            c.create_text(24, h / 2, anchor="w", text="🗂  Majdi Data Scraper",
                          fill="#ffffff", font=("Segoe UI", 15, "bold"))
            c.create_text(244, h / 2 + 1, anchor="w",
                          text="kisi bhi website ka product data — seconds me",
                          fill="#ddd6fe", font=("Segoe UI", 9))
            chips = ["⚡ Lightning", "♻️ Resume", "🤖 Smart bypass"]
            cx = w - 18
            for t in reversed(chips):
                cw = len(t) * 7 + 22
                x0, y0, x1, y1 = cx - cw, h / 2 - 13, cx, h / 2 + 13
                _round_rect(c, x0, y0, x1, y1, 13, fill="#ffffff", outline="",
                            stipple="gray25")
                c.create_text((x0 + x1) / 2, (y0 + y1) / 2, text=t,
                              fill="#ffffff", font=("Segoe UI", 8, "bold"))
                cx = x0 - 8

        self.hero.bind("<Configure>", _draw_hero)
        root.after(60, _draw_hero)

        # ================= body — 2 smart columns =================
        # Left  = link + settings + SCAN (ek nazar me, upar-neeche).
        # Right = Fields chooser (HAMESHA poora dikhta hai) + EXPORT + Log.
        # Aisa layout kabhi squeeze/scroll nahi karta — field chooser kabhi
        # chhupta nahi.
        body = tk.Frame(root, bg=UI_BG)
        body.pack(fill="both", expand=True, padx=14, pady=12)
        body.columnconfigure(0, weight=0, minsize=440)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)
        left = tk.Frame(body, bg=UI_BG)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        right = tk.Frame(body, bg=UI_BG)
        right.grid(row=0, column=1, sticky="nsew")

        def _card(parent, step, title, sub=None, expand=False):
            """White card with a colored left stripe + numbered badge."""
            outer = tk.Frame(parent, bg=UI_CARD, highlightbackground=UI_BORDER,
                             highlightthickness=1, bd=0)
            outer.pack(fill=("both" if expand else "x"), expand=expand,
                       pady=(0, 10))
            tk.Frame(outer, bg=UI_ACCENT, width=4).pack(side="left", fill="y")
            inner = tk.Frame(outer, bg=UI_CARD)
            inner.pack(side="left", fill="both", expand=True, padx=14, pady=12)
            hdr = tk.Frame(inner, bg=UI_CARD)
            hdr.pack(fill="x", pady=(0, 10))
            if step is not None:
                tk.Label(hdr, text=f" {step} ", bg=UI_ACCENT, fg="#ffffff",
                         font=("Segoe UI", 10, "bold")).pack(side="left")
            tk.Label(hdr, text=title, bg=UI_CARD, fg=UI_TEXT,
                     font=("Segoe UI", 12, "bold")).pack(side="left",
                                                         padx=(10, 0))
            if sub:
                tk.Label(hdr, text=sub, bg=UI_CARD, fg=UI_MUTED,
                         font=("Segoe UI", 9)).pack(side="left", padx=(10, 0))
            return inner

        # ---------- LEFT · STEP 1 — link / keyword ----------
        s1 = _card(left, "1", "Link / keyword daalo",
                   "— paste karo aur 1-click me scrape")
        qbar = tk.Frame(s1, bg=UI_CARD)
        qbar.pack(fill="x", pady=(0, 6))
        ttk.Button(qbar, text="📋 Paste URL", style="Ghost.TButton",
                   command=self._paste_url).pack(side="left", padx=(0, 6))
        ttk.Button(qbar, text="⚡ Quick Page-1", style="Ghost.TButton",
                   command=self._quick_page1_scan).pack(side="left", padx=(0, 6))
        ttk.Button(qbar, text="🧹 Clear", style="Ghost.TButton",
                   command=lambda: self.txt.delete("1.0", "end")).pack(side="left")
        self.hybrid_btn = ttk.Button(
            qbar, text="⚙ AI / API (Free Mode)", style="Ghost.TButton",
            command=self.configure_hybrid)
        self.hybrid_btn.pack(side="right")

        self.txt = tk.Text(s1, height=3, wrap="word", font=("Consolas", 10),
                           relief="flat", bd=0, highlightthickness=1,
                           highlightbackground=UI_BORDER,
                           highlightcolor=UI_ACCENT, bg="#fbfcff", fg=UI_TEXT,
                           insertbackground=UI_ACCENT, padx=8, pady=6)
        self.txt.pack(fill="x", pady=(0, 10))

        opts = tk.Frame(s1, bg=UI_CARD)
        opts.pack(fill="x")

        def _opt(parent, label, var, options):
            g = tk.Frame(parent, bg=UI_CARD)
            tk.Label(g, text=label, bg=UI_CARD, fg=UI_TEXT,
                     font=("Segoe UI", 10, "bold")).pack(side="left")
            for txt, val in options:
                ttk.Radiobutton(g, text=txt, variable=var, value=val,
                                style="Card.TRadiobutton").pack(
                    side="left", padx=(8, 0))
            return g

        rowA = tk.Frame(opts, bg=UI_CARD)
        rowA.pack(fill="x", pady=(0, 6))
        self.linkmode = tk.StringVar(value="multiple")
        _opt(rowA, "Links:", self.linkmode,
             [("Single", "single"), ("Multiple", "multiple")]).pack(
            side="left", padx=(0, 16))
        self.returnmode = tk.StringVar(value="both")
        _opt(rowA, "Products:", self.returnmode,
             [("All", "both"), ("Stock only", "stock")]).pack(side="left")

        rowB = tk.Frame(opts, bg=UI_CARD)
        rowB.pack(fill="x", pady=(0, 6))
        self.rangevar = tk.StringVar(value="auto")
        _opt(rowB, "Range:", self.rangevar,
             [("Auto", "auto"), ("🌐 Poora catalog", "all")]).pack(side="left")

        rowB2 = tk.Frame(opts, bg=UI_CARD)
        rowB2.pack(fill="x", pady=(0, 6))
        self.page_mode = tk.StringVar(value="all")
        _opt(rowB2, "Pages:", self.page_mode,
             [("All", "all"), ("One page", "one"), ("Range", "range")]).pack(side="left")
        tk.Label(rowB2, text="From:", bg=UI_CARD, fg=UI_MUTED,
                 font=("Segoe UI", 9)).pack(side="left", padx=(8, 2))
        self.page_start_var = tk.StringVar(value="1")
        self.page_start_spin = ttk.Spinbox(rowB2, from_=1, to=10000, width=4,
                                           textvariable=self.page_start_var)
        self.page_start_spin.pack(side="left")
        tk.Label(rowB2, text="To:", bg=UI_CARD, fg=UI_MUTED,
                 font=("Segoe UI", 9)).pack(side="left", padx=(6, 2))
        self.page_end_var = tk.StringVar(value="5")
        self.page_end_spin = ttk.Spinbox(rowB2, from_=1, to=10000, width=4,
                                         textvariable=self.page_end_var)
        self.page_end_spin.pack(side="left")

        def _sync_page_spins(*_):
            m = self.page_mode.get()
            self.page_start_spin.configure(state="normal" if m in ("one", "range") else "disabled")
            self.page_end_spin.configure(state="normal" if m == "range" else "disabled")

        self.page_mode.trace_add("write", _sync_page_spins)
        _sync_page_spins()

        rowC = tk.Frame(opts, bg=UI_CARD)
        rowC.pack(fill="x")
        self.speedvar = tk.StringVar(value="128")
        _opt(rowC, "Workers:", self.speedvar,
             [("64", "64"), ("128", "128"), ("200", "200"), ("250", "250")]).pack(side="left")
        self.workers_spin = ttk.Spinbox(rowC, from_=1, to=300, width=4,
                                        textvariable=self.speedvar)
        self.workers_spin.pack(side="left", padx=(6, 0))
        self.proxy_btn = ttk.Button(
            rowC, text=f"🔌 Proxies ({eng.PROXIES.count()})",
            style="Ghost.TButton", command=self.configure_proxies)
        self.proxy_btn.pack(side="right")

        rowC2 = tk.Frame(opts, bg=UI_CARD)
        rowC2.pack(fill="x", pady=(6, 0))
        self.shieldvar = tk.StringVar(value="balanced")
        _opt(rowC2, "🛡 Rate Shield:", self.shieldvar,
             [("Safe (No Ban)", "safe"), ("Balanced", "balanced"), ("Turbo", "turbo")]).pack(side="left")

        tk.Label(s1, text="ℹ  Safe = human delay (no 429)  ·  Zero-AI free engine default  ·  100M+ streaming",
                 bg=UI_CARD, fg=UI_MUTED, font=("Segoe UI", 9),
                 wraplength=396, justify="left").pack(anchor="w", pady=(8, 0))
        self.store_lbl = ttk.Label(s1, text=f"🗂 Store: {eng.current_site()}",
                                   style="Store.TLabel")
        self.store_lbl.pack(anchor="w", pady=(6, 0))

        # ---------- LEFT · STEP 2 — output ----------
        s2 = _card(left, "2", "Output", "— file · format · save kahan")
        r1 = tk.Frame(s2, bg=UI_CARD)
        r1.pack(fill="x")
        tk.Label(r1, text="Save as:", bg=UI_CARD, fg=UI_TEXT,
                 font=("Segoe UI", 10, "bold")).pack(side="left")
        self.outmode = tk.StringVar(value="single_file")
        ttk.Radiobutton(r1, text="Sabka ek file", variable=self.outmode,
                        value="single_file", style="Card.TRadiobutton").pack(
            side="left", padx=(8, 0))
        ttk.Radiobutton(r1, text="Har link alag", variable=self.outmode,
                        value="separate", style="Card.TRadiobutton").pack(
            side="left", padx=(8, 0))
        tk.Label(r1, text="Naam:", bg=UI_CARD, fg=UI_TEXT,
                 font=("Segoe UI", 10, "bold")).pack(side="left", padx=(12, 0))
        self.namevar = tk.StringVar(value="output")
        ttk.Entry(r1, textvariable=self.namevar, width=10).pack(
            side="left", padx=(6, 0))

        r1b = tk.Frame(s2, bg=UI_CARD)
        r1b.pack(fill="x", pady=(8, 0))
        tk.Label(r1b, text="Format:", bg=UI_CARD, fg=UI_TEXT,
                 font=("Segoe UI", 10, "bold")).pack(side="left")
        self.exportfmt = tk.StringVar(value="json")
        for flbl, fval in [("JSON", "json"), ("JSONL", "jsonl"),
                           ("CSV", "csv"), ("Excel", "excel"),
                           ("Parquet", "parquet"), ("Dono", "dono")]:
            ttk.Radiobutton(r1b, text=flbl, variable=self.exportfmt,
                            value=fval, style="Card.TRadiobutton").pack(
                side="left", padx=(5, 0))

        r2 = tk.Frame(s2, bg=UI_CARD)
        r2.pack(fill="x", pady=(8, 0))
        r2.columnconfigure(1, weight=1)
        tk.Label(r2, text="Save kahan:", bg=UI_CARD, fg=UI_TEXT,
                 font=("Segoe UI", 10, "bold")).grid(row=0, column=0,
                                                     sticky="w")
        self.outdir = tk.StringVar(value=OUT_DIR)
        ttk.Entry(r2, textvariable=self.outdir).grid(
            row=0, column=1, sticky="ew", padx=(8, 6))
        ttk.Button(r2, text="📁 Browse…", style="Ghost.TButton",
                   command=self.choose_dir).grid(row=0, column=2, sticky="w")

        r3 = tk.Frame(s2, bg=UI_CARD)
        r3.pack(fill="x", pady=(8, 0))
        self.auto_save_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            r3, text="💾 Auto-save live to file as each page finishes",
            variable=self.auto_save_var, bg=UI_CARD, fg=UI_TEXT,
            activebackground=UI_CARD, selectcolor="#ffffff",
            font=("Segoe UI", 9, "bold"),
        ).pack(side="left")
        self.live_file_lbl = ttk.Label(r3, text="", style="Muted.TLabel")
        self.live_file_lbl.pack(side="right")

        # ---------- LEFT · SCAN + progress ----------
        act = tk.Frame(left, bg=UI_BG)
        act.pack(fill="x", pady=(2, 8))
        act.columnconfigure(0, weight=1)
        act.columnconfigure(1, weight=1)
        self.scan_btn = GradientButton(
            act, text="🔍   SCAN  (poora pagination)", command=self.scan,
            bg=UI_BG, width=412, height=46, stops=(UI_ACCENT, UI_VIOLET))
        self.scan_btn.grid(row=0, column=0, columnspan=3, sticky="ew")
        self.stop_btn = ttk.Button(act, text="⏹ Stop", style="Stop.TButton",
                                   command=self.stop_scan, state="disabled")
        self.stop_btn.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        self.resume_btn = ttk.Button(act, text="🔁 Resume (cache)",
                                     style="Ghost.TButton", command=self.scan,
                                     state="disabled")
        self.resume_btn.grid(row=1, column=1, sticky="ew", padx=6, pady=(8, 0))
        self.summary = ttk.Label(act, text="Abhi scan nahi hua",
                                 style="Amber.TLabel", wraplength=140,
                                 justify="center")
        self.summary.grid(row=1, column=2, sticky="e", pady=(8, 0))

        pframe = tk.Frame(left, bg=UI_BG)
        pframe.pack(fill="x")
        pframe.columnconfigure(0, weight=1)
        self.pbar = GlowProgress(pframe, bg=UI_BG, height=20)
        self.pbar.grid(row=0, column=0, sticky="ew")
        self.pct_lbl = ttk.Label(pframe, text="0%", width=5, anchor="e",
                                 style="BigPct.TLabel")
        self.pct_lbl.grid(row=0, column=1, sticky="e", padx=(10, 0))
        self.steps_lbl = ttk.Label(pframe, text="", style="MutedBG.TLabel",
                                   font=("Segoe UI", 8), wraplength=420,
                                   justify="left")
        self.steps_lbl.grid(row=1, column=0, columnspan=2, sticky="w",
                            pady=(5, 0))
        self.phase_lbl = ttk.Label(pframe, text="Ready",
                                   style="MutedBG.TLabel",
                                   font=("Segoe UI", 9, "bold"),
                                   wraplength=420, justify="left")
        self.phase_lbl.grid(row=2, column=0, columnspan=2, sticky="w",
                            pady=(2, 0))
        self.pages_lbl = ttk.Label(pframe, text="📄 Pages: 0  ·  📦 Products: 0",
                                   style="MutedBG.TLabel",
                                   font=("Segoe UI", 9, "bold"),
                                   wraplength=420, justify="left")
        self.pages_lbl.grid(row=3, column=0, columnspan=2, sticky="w",
                            pady=(2, 0))
        self._render_steps()               # idle checklist (sab ○) turant dikhe

        # ---------- RIGHT · STEP 3 — fields (hamesha poora dikhta hai) ----------
        s3 = _card(right, "3", "Fields chuno",
                   "— kya kya extract karna hai  ·  ✓ column par click",
                   expand=True)
        top2 = tk.Frame(s3, bg=UI_CARD)
        top2.pack(fill="x")
        tk.Label(top2, text="Filter:", bg=UI_CARD, fg=UI_TEXT,
                 font=("Segoe UI", 10, "bold")).pack(side="left")
        self.filter_var = tk.StringVar()
        self.filter_var.trace_add("write", lambda *_: self.render_table())
        ttk.Entry(top2, textvariable=self.filter_var, width=18).pack(
            side="left", padx=(6, 10))
        self.selcount = ttk.Label(top2, text="0 field selected",
                                  style="BlueCard.TLabel")
        self.selcount.pack(side="right")

        btns = tk.Frame(s3, bg=UI_CARD)
        btns.pack(fill="x", pady=(8, 4))
        for name in PRESETS:
            ttk.Button(btns, text=name, style="Ghost.TButton",
                       command=lambda n=name: self.apply_preset(n)).pack(
                side="left", padx=3)
        ttk.Button(btns, text="✓ Sab", style="Ghost.TButton",
                   command=lambda: self.set_all(True)).pack(side="left", padx=3)
        ttk.Button(btns, text="✗ Koi nahi", style="Ghost.TButton",
                   command=lambda: self.set_all(False)).pack(side="left",
                                                             padx=3)

        tk.Label(s3, text="Tip: row ke ✓ column par click karke field on/off "
                          "karo.  “Product Name”, “Price”, “SKU” khud pehchane "
                          "jaate hain.  Data % = kitne products me field bhara "
                          "hai.",
                 bg=UI_CARD, fg=UI_MUTED, font=("Segoe UI", 9),
                 wraplength=660, justify="left").pack(anchor="w", pady=(0, 6))

        table_wrap = tk.Frame(s3, bg=UI_CARD)
        table_wrap.pack(fill="both", expand=True)
        table_wrap.columnconfigure(0, weight=1)
        table_wrap.rowconfigure(0, weight=1)
        cols = ("use", "label", "field", "type", "fill", "sample")
        self.tv = ttk.Treeview(table_wrap, columns=cols, show="headings",
                               height=8, selectmode="browse")
        for c, txt, w, anchor in [
                ("use", "✓", 34, "center"),
                ("label", "Kya hai (auto-detect)", 150, "w"),
                ("field", "Field key", 104, "w"),
                ("type", "Type", 58, "center"),
                ("fill", "Data %", 55, "center"),
                ("sample", "Sample value (pehla product)", 300, "w")]:
            self.tv.heading(c, text=txt)
            self.tv.column(c, width=w, anchor=anchor,
                           stretch=(c == "sample"))
        self.tv.grid(row=0, column=0, sticky="nsew")
        vsb = ttk.Scrollbar(table_wrap, orient="vertical",
                            command=self.tv.yview)
        vsb.grid(row=0, column=1, sticky="ns")
        self.tv.configure(yscrollcommand=vsb.set)
        self.tv.tag_configure("on", background=UI_SEL)
        self.tv.bind("<Button-1>", self.on_row_click)
        self.tv.bind("<space>", self.on_row_click)

        # ---------- RIGHT · STEP 4 — export ----------
        s4 = tk.Frame(right, bg=UI_BG)
        s4.pack(fill="x", pady=(0, 8))
        s4.columnconfigure(0, weight=1)
        self.export_btn = GradientButton(
            s4, text="💾   EXPORT (JSON / Excel)", command=self.export,
            bg=UI_BG, width=412, height=46, stops=(UI_GREEN2, UI_GREEN))
        self.export_btn.grid(row=0, column=0, sticky="ew")
        self.export_btn.configure(state="disabled")
        srow = tk.Frame(s4, bg=UI_BG)
        srow.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        ttk.Button(srow, text="📂 Folder kholo", style="Ghost.TButton",
                   command=self.open_folder).pack(side="left")
        ttk.Button(srow, text="🧹 Clear log", style="Ghost.TButton",
                   command=self.clear).pack(side="left", padx=6)
        ttk.Button(srow, text="🆕 New scan", style="Ghost.TButton",
                   command=self.new_scan).pack(side="left")
        self.status = ttk.Label(srow, text="Ready", style="Blue.TLabel")
        self.status.pack(side="right")
        self.result_lbl = ttk.Label(s4, text="", style="Green.TLabel")
        self.result_lbl.grid(row=2, column=0, sticky="w", pady=(4, 0))

        # ---------- RIGHT · log (dark terminal) ----------
        log_outer = tk.Frame(right, bg=UI_CARD, highlightbackground=UI_BORDER,
                             highlightthickness=1, bd=0)
        log_outer.pack(fill="x")
        tk.Frame(log_outer, bg=UI_ACCENT2, width=4).pack(side="left", fill="y")
        log_inner = tk.Frame(log_outer, bg=UI_CARD)
        log_inner.pack(side="left", fill="both", expand=True, padx=14, pady=10)
        tk.Label(log_inner, text="Log", bg=UI_CARD, fg=UI_TEXT,
                 font=("Segoe UI", 12, "bold")).pack(anchor="w", pady=(0, 6))
        log_wrap = tk.Frame(log_inner, bg=UI_CARD)
        log_wrap.pack(fill="both", expand=True)
        log_wrap.columnconfigure(0, weight=1)
        log_wrap.rowconfigure(0, weight=1)
        self.logbox = tk.Text(log_wrap, height=5, state="disabled",
                              wrap="word", font=("Consolas", 9), relief="flat",
                              bd=0, highlightthickness=1,
                              highlightbackground="#0f172a",
                              highlightcolor=UI_ACCENT, background="#0f172a",
                              foreground="#cbd5e1", insertbackground="#cbd5e1",
                              padx=8, pady=6)
        self.logbox.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(log_wrap, command=self.logbox.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.logbox.configure(yscrollcommand=sb.set)
        try:                       # browser-engine (JS/Cloudflare) — status batao
            if eng.browser_status():
                self.log("🌐 Browser-engine: READY — JS-rendered / Cloudflare "
                         "sites bhi scrape hongi (Playwright/Chromium)")
            else:
                self.log("🌐 Browser-engine: off — JS/Cloudflare sites ke "
                         "liye install karo:")
                self.log("     python -m pip install playwright")
                self.log("     python -m playwright install chromium")
        except Exception:
            pass
        self.root.after(150, self.poll)

    # ---------------- queue ----------------
    def log(self, msg):
        self.q.put(("log", msg))

    def poll(self):
        logs_batch = []
        latest_progress = None
        try:
            for _ in range(250):
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    logs_batch.append(str(payload))
                elif kind == "status":
                    self.status.configure(text=str(payload))
                elif kind == "progress":
                    latest_progress = payload
                elif kind == "scan_ok":
                    self._scanning = False
                    self._step_idx = len(_STEP_ORDER) - 1
                    self._render_steps()
                    self.on_scan_done(payload)
                elif kind == "enrich_ok":
                    self.profile = payload["profile"]
                    self.include = {r["field"]: (r["field"] in RECOMMENDED)
                                    for r in self.profile}
                    self.render_table()
                    self.export_btn.configure(
                        state="normal" if self.profile else "disabled")
                    n = payload["count"]
                    self.stop_btn.configure(state="disabled")
                    self.set_progress(100, "✅ mukammal — details bhi bhar diye")
                    self.status.configure(
                        text=f"Scan done — {n:,} products (full details)")
                    self.summary.configure(
                        text=f"✓ {n:,} products · {len(self.profile)} fields — "
                             f"details bhi bhar diye",
                        foreground="#227722")
                elif kind == "scan_fail":
                    self._scanning = False
                    self.scan_btn.configure(
                        state="normal", text="🔍  SCAN  (poora pagination)")
                    self.stop_btn.configure(state="disabled")
                    self.resume_btn.configure(state="normal")
                    self.status.configure(
                        text="⚠ Scan fail — 'Restart (cache se resume)' dabao")
                    self._phase_text = "⚠ Fail — cache me jo tha wo safe hai"
                    self.phase_lbl.configure(text=self._phase_text)
                elif kind == "export_progress":
                    written, total = payload
                    pct = 100.0 * written / max(1, total)
                    self.set_progress(pct, f"💾 Exporting {written:,}/{total:,}…")
                elif kind == "export_ok":
                    self._on_export_done(payload)
                elif kind == "export_err":
                    kind_err, msg_err = payload
                    self.export_btn.configure(state="normal")
                    self.finish(f"ERROR: {msg_err}")
                    if kind_err == "perm":
                        messagebox.showerror(
                            "File save nahi hui",
                            "Shayad yehi file kisi editor/Excel me khuli hai.\n"
                            "Use band karke dobara EXPORT dabao.")
                    else:
                        messagebox.showerror("Export fail", msg_err)
                elif kind == "done":
                    self.finish(str(payload))
                elif kind == "error":
                    self.finish("ERROR: " + str(payload))
        except queue.Empty:
            pass
        if logs_batch:
            self.logbox.configure(state="normal")
            self.logbox.insert("end", "\n".join(logs_batch) + "\n")
            line_cnt = int(self.logbox.index("end-1c").split(".")[0])
            if line_cnt > 800:
                self.logbox.delete("1.0", f"{line_cnt - 600}.0")
            self.logbox.see("end")
            self.logbox.configure(state="disabled")
        if latest_progress is not None:
            self.on_progress(latest_progress)
        self._tick_clock()
        self.root.after(150, self.poll)

    def finish(self, msg):
        try:
            self.pbar.stop()
        except Exception:
            pass
        if "DONE" in msg or msg.startswith("✅"):
            self.set_progress(100, msg)
        self.stop_btn.configure(state="disabled")
        self.export_btn.configure(state="normal")
        self.status.configure(text=msg)
        self.log(msg)

    # ---------------- progress helpers ----------------
    def _render_steps(self):
        """Step checklist: ○ pending · ▶ chal raha · ✓/✅ ho gaya."""
        last = len(SCAN_STEPS) - 1
        parts = []
        for i, (_key, lbl) in enumerate(SCAN_STEPS):
            if i < self._step_idx or (i == last and self._step_idx >= last):
                mark = "✅" if i == last else "✓"
            elif i == self._step_idx:
                mark = "▶"
            else:
                mark = "○"
            parts.append(f"{mark} {lbl}")
        try:
            self.steps_lbl.configure(text="   ".join(parts))
        except Exception:
            pass

    def _tick_clock(self):
        """Har poll tick me elapsed time activity line me jodo (live feel)."""
        if not self._scanning or not self._scan_t0:
            return
        try:
            el = time_now() - self._scan_t0
            self.phase_lbl.configure(
                text=f"{self._phase_text}  ·  ⏱ {el:.0f}s")
        except Exception:
            pass

    def set_progress(self, pct, text=None):
        try:
            self.pbar.stop()
        except Exception:
            pass
        try:
            self.pbar.configure(mode="determinate")
            self.pbar["value"] = max(0.0, min(100.0, float(pct)))
        except Exception:
            pass
        try:
            self.pct_lbl.configure(text=f"{int(round(float(pct)))}%")
        except Exception:
            pass
        if text is not None:
            self._phase_text = text
            try:
                self.phase_lbl.configure(text=text)
            except Exception:
                pass

    def reset_progress(self):
        self._step_idx = -1
        self._scanning = False
        self._scan_t0 = None
        self._phase_text = "Ready"
        self._render_steps()
        self.set_progress(0, "Ready")
        try:
            self.pages_lbl.configure(text="📄 Pages: 0  ·  📦 Products: 0")
            self.live_file_lbl.configure(text="")
        except Exception:
            pass

    def on_progress(self, d):
        """Engine se aane wala live progress event UI me dikhao."""
        phase = d.get("phase", "")
        sub = float(d.get("pct", 0) or 0)
        msg = d.get("msg", "")
        n = max(1, self._total_items)
        i = max(1, self._cur_item)
        if phase in ("done", "cache"):
            overall = 100.0
            self._step_idx = len(_STEP_ORDER) - 1
        elif phase == "enrich":
            overall = 85.0 + sub * 0.15         # aakhri 15% = details
            self._step_idx = _STEP_ORDER.index("enrich")
        elif phase == "stopped":
            overall = max(0.0, min(100.0, sub))
        else:
            overall = ((i - 1) + sub / 100.0) * 85.0 / n
            if phase in _STEP_ORDER:
                self._step_idx = max(self._step_idx,
                                     _STEP_ORDER.index(phase))
        self._render_steps()
        labels = {
            "detect": "🔎 website samajh raha hoon",
            "pagination": "📄 pagination dhoondh raha hoon",
            "sitemap": "🗺 sitemap se catalog",
            "products": "⚡ products fetch ho rahe hain",
            "parse": "🧩 har field nikaal raha hoon",
            "enrich": "✨ details bhar raha hoon",
            "cache": "♻️ cache se (instant)",
            "done": "✅ mukammal",
            "stopped": "⏹ ruka hua",
        }
        lbl = labels.get(phase, phase or "kaam")
        link_bit = f"  ·  🔗 link {i}/{n}" if n > 1 else ""
        tel = d.get("telemetry")
        tel_bit = ""
        pd, pt = 0, 0
        if isinstance(tel, dict):
            aw = tel.get("active_workers", 0)
            rps = tel.get("req_per_sec", 0)
            pd = tel.get("pages_done", 0)
            pt = tel.get("pages_total", 0)
            pg_bit = f"  ·  📄 {pd}/{pt} pg" if pt else (f"  ·  📄 {pd} pg" if pd else "")
            tel_bit = f"{pg_bit}  ·  ⚡{aw}w {rps}req/s"
        live_store = eng.get_active_store()
        cnt_live = live_store.count() if live_store is not None else 0
        lw = eng.get_live_writer()
        saved_live = lw.count() if lw is not None else 0
        pg_txt = f"{pd}/{pt}" if pt else str(pd)
        save_txt = f"  ·  💾 Saved: {saved_live:,}" if saved_live else ""
        try:
            self.pages_lbl.configure(
                text=f"📄 Pages: {pg_txt}  ·  📦 Live: {cnt_live:,}{save_txt}  ·  🛡 429s: {eng.GUARD.events}"
            )
        except Exception:
            pass
        if live_store is not None and self._scanning and cnt_live > 0:
            self.export_btn.configure(
                state="normal", text=f"💾   EXPORT NOW ({cnt_live:,} live)")
            self.summary.configure(
                text=f"⚡ Live: {cnt_live:,} products ({pg_txt} pg)", foreground="#059669")
        self.set_progress(overall, f"{lbl}{link_bit}  ·  {msg}{tel_bit}")

    def stop_scan(self):
        try:
            eng.request_stop()
        except Exception:
            pass
        self.status.configure(text="⏹ Ruk raha hoon… jo mil chuka wo safe rahega")
        self._phase_text = "⏹ stop bheji — thoda ruko"
        self.phase_lbl.configure(text=self._phase_text)
        self.stop_btn.configure(state="disabled")

    def new_scan(self):
        """Naya scan — sirf UI reset. CACHE ko chhedte NAHI (resume fast)."""
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno(
                    "Busy", "Scan chal raha hai. Rok kar naya shuru karun?"):
                return
            try:
                eng.request_stop()
            except Exception:
                pass
            try:
                self.worker.join(timeout=3)
            except Exception:
                pass
        if self._stopping:
            return
        self._stopping = True
        try:
            self.txt.delete("1.0", "end")
            self.namevar.set("output")
            self.exportfmt.set("json")
            self.outmode.set("single_file")
            self.rangevar.set("auto")
            self.speedvar.set("128")
            self.returnmode.set("both")
            self.linkmode.set("multiple")
            try:
                self.filter_var.set("")
            except Exception:
                pass
            self.data, self.groups, self.profile, self.include = [], [], [], {}
            self.scan_sig = None
            self.scanned = False
            self._total_items = 1
            self._cur_item = 1
            try:
                self.tv.delete(*self.tv.get_children())
            except Exception:
                pass
            self.selcount.configure(text="0 field selected")
            self.export_btn.configure(state="disabled")
            self.scan_btn.configure(state="normal",
                                    text="🔍  SCAN  (poora pagination)")
            self.stop_btn.configure(state="disabled")
            self.resume_btn.configure(state="disabled")
            self.summary.configure(text="Abhi scan nahi hua",
                                   foreground="#aa6600")
            self.status.configure(text="Ready")
            self.result_lbl.configure(text="")
            self.reset_progress()
            self.clear()
            self.log("🆕 Naya scan taiyar — link daalo (comma se multiple: "
                     "link1, link2)")
            self.log("♻️ Cache safe hai — wahi link dobara daalo to instant "
                     "result milega.")
        finally:
            self._stopping = False

    def clear(self):
        self.logbox.configure(state="normal")
        self.logbox.delete("1.0", "end")
        self.logbox.configure(state="disabled")

    def open_folder(self):
        try:
            d = self.outdir.get().strip() or OUT_DIR
            os.makedirs(d, exist_ok=True)
            os.startfile(d)
        except Exception as e:
            messagebox.showinfo("Folder", f"{d}\n\n({e})")

    def configure_proxies(self):
        """Layer 9 Proxy Management Dashboard (CRUD, CSV import, strategies, health, logs)."""
        pool = pm.GLOBAL_PROXY_POOL
        checker = pm.GLOBAL_HEALTH_CHECKER

        win = tk.Toplevel(self.root)
        win.title("Layer 9 — Proxy & Network Management Dashboard")
        win.geometry("920x620")
        win.configure(bg=UI_BG)
        win.transient(self.root)
        win.grab_set()

        # ---- Top Config & Stats Bar ----
        cfg_card = tk.Frame(win, bg=UI_CARD, highlightbackground=UI_BORDER, highlightthickness=1)
        cfg_card.pack(fill="x", padx=12, pady=(10, 6))

        top_row = tk.Frame(cfg_card, bg=UI_CARD)
        top_row.pack(fill="x", padx=10, pady=8)

        en_var = tk.BooleanVar(value=pool.config.enable_proxy)
        hc_var = tk.BooleanVar(value=pool.config.health_check)
        fo_var = tk.BooleanVar(value=pool.config.auto_failover)
        strat_var = tk.StringVar(value=pool.config.strategy)
        reg_var = tk.StringVar(value=pool.config.preferred_region)

        def _apply_cfg(*_):
            pool.update_config({
                "enable_proxy": en_var.get(),
                "health_check": hc_var.get(),
                "auto_failover": fo_var.get(),
                "strategy": strat_var.get(),
                "preferred_region": reg_var.get().strip().upper(),
            })
            _refresh()

        ttk.Checkbutton(top_row, text="Enable Proxy", variable=en_var, command=_apply_cfg).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(top_row, text="Health Check", variable=hc_var, command=_apply_cfg).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(top_row, text="Auto Failover", variable=fo_var, command=_apply_cfg).pack(side="left", padx=(0, 14))

        tk.Label(top_row, text="Strategy:", bg=UI_CARD, fg=UI_TEXT, font=("Segoe UI", 9, "bold")).pack(side="left")
        strat_cb = ttk.Combobox(
            top_row, textvariable=strat_var, width=15, state="readonly",
            values=sorted(pm.VALID_STRATEGIES),
        )
        strat_cb.pack(side="left", padx=(4, 12))
        strat_cb.bind("<<ComboboxSelected>>", _apply_cfg)

        tk.Label(top_row, text="Region:", bg=UI_CARD, fg=UI_TEXT, font=("Segoe UI", 9, "bold")).pack(side="left")
        reg_ent = ttk.Entry(top_row, textvariable=reg_var, width=7)
        reg_ent.pack(side="left", padx=(4, 6))
        ttk.Button(top_row, text="Apply", style="Ghost.TButton", command=_apply_cfg).pack(side="left")

        stats_lbl = tk.Label(cfg_card, text="", bg=UI_CARD, fg=UI_ACCENT, font=("Segoe UI", 9, "bold"), justify="left")
        stats_lbl.pack(anchor="w", padx=10, pady=(0, 8))

        # ---- Proxy Table (never displays raw passwords) ----
        tbl_frame = tk.Frame(win, bg=UI_CARD, highlightbackground=UI_BORDER, highlightthickness=1)
        tbl_frame.pack(fill="both", expand=True, padx=12, pady=4)
        tbl_frame.columnconfigure(0, weight=1)
        tbl_frame.rowconfigure(0, weight=1)

        cols = ("id", "url", "auth", "type", "provider", "region", "health", "latency", "ok_fail", "enabled")
        tv = ttk.Treeview(tbl_frame, columns=cols, show="headings", height=11, selectmode="browse")
        for c, htxt, w in [
            ("id", "ID", 90),
            ("url", "Proxy URL (masked)", 180),
            ("auth", "Auth", 50),
            ("type", "Type", 80),
            ("provider", "Provider", 90),
            ("region", "Region", 60),
            ("health", "Health", 80),
            ("latency", "Latency", 75),
            ("ok_fail", "OK / Fail", 80),
            ("enabled", "Enabled", 60),
        ]:
            tv.heading(c, text=htxt)
            tv.column(c, width=w, anchor="center" if c in ("auth", "region", "health", "latency", "ok_fail", "enabled") else "w")
        tv.grid(row=0, column=0, sticky="nsew")
        vs = ttk.Scrollbar(tbl_frame, orient="vertical", command=tv.yview)
        vs.grid(row=0, column=1, sticky="ns")
        tv.configure(yscrollcommand=vs.set)

        def _refresh():
            tv.delete(*tv.get_children())
            for r in pool.list_proxies(include_unhealthy=True):
                tv.insert("", "end", iid=r["proxy_id"], values=(
                    r["proxy_id"],
                    r["proxy_url"],
                    "Yes" if r["has_auth"] else "No",
                    r["proxy_type"],
                    r["provider"],
                    r["region"] or "—",
                    r["health_status"],
                    f"{r['latency_ms']}ms" if r["latency_ms"] else "—",
                    f"{r['success_count']}/{r['failure_count']}",
                    "ON" if r["enabled"] else "OFF",
                ))
            st = pool.stats_summary()
            provs = ", ".join(f"{k}:{v['healthy']}/{v['total']}" for k, v in st["providers"].items()) or "none"
            stats_lbl.configure(
                text=f"Total: {st['total_proxies']}  ·  Active: {st['active_proxies']}  ·  "
                     f"Healthy: {st['healthy_proxies']}  ·  Unhealthy: {st['unhealthy_proxies']}  ·  "
                     f"Avg Latency: {st['avg_latency_ms']}ms  ·  OK/Fail: {st['total_success']}/{st['total_failures']}  ·  "
                     f"Providers: {provs}"
            )
            self.proxy_btn.configure(text=f"🔌 Proxies ({eng.PROXIES.count()})")

        def _open_proxy_editor(edit_id=None):
            rec = pool.get_record(edit_id) if edit_id else None
            dlg = tk.Toplevel(win)
            dlg.title("Edit Proxy" if rec else "Add Proxy")
            dlg.geometry("430x330")
            dlg.configure(bg=UI_BG)
            dlg.transient(win)
            dlg.grab_set()
            fields_vars = {
                "proxy_url": tk.StringVar(value=rec.server_url if rec else ""),
                "proxy_type": tk.StringVar(value=rec.proxy_type if rec else "http"),
                "provider": tk.StringVar(value=rec.provider if rec else "custom"),
                "region": tk.StringVar(value=rec.region if rec else ""),
                "username": tk.StringVar(value=rec.username if rec else ""),
                "password": tk.StringVar(value=""),
                "weight": tk.StringVar(value=str(rec.weight if rec else 1)),
            }
            rv_var = tk.BooleanVar(value=rec.region_verified if rec else False)
            for idx_r, (lbl, key) in enumerate([
                ("Proxy URL (http/https/socks5):", "proxy_url"),
                ("Type (http/https/socks5/residential):", "proxy_type"),
                ("Provider:", "provider"),
                ("Region (e.g. US, DE):", "region"),
                ("Username (optional):", "username"),
                ("Password (leave blank to keep):", "password"),
                ("Weight (1-100):", "weight"),
            ]):
                tk.Label(dlg, text=lbl, bg=UI_BG, fg=UI_TEXT, font=("Segoe UI", 9)).grid(row=idx_r, column=0, sticky="w", padx=12, pady=4)
                ent = ttk.Entry(dlg, textvariable=fields_vars[key], width=28, show="*" if key == "password" else "")
                ent.grid(row=idx_r, column=1, sticky="ew", padx=12, pady=4)
            ttk.Checkbutton(dlg, text="Region verified by provider", variable=rv_var).grid(row=7, column=1, sticky="w", padx=12, pady=4)

            def _save_item():
                try:
                    w = max(1, int(fields_vars["weight"].get() or 1))
                    if rec:
                        pool.update_proxy(
                            rec.proxy_id,
                            proxy_url=fields_vars["proxy_url"].get().strip(),
                            proxy_type=fields_vars["proxy_type"].get().strip(),
                            provider=fields_vars["provider"].get().strip(),
                            region=fields_vars["region"].get().strip(),
                            region_verified=rv_var.get(),
                            username=fields_vars["username"].get().strip(),
                            password=fields_vars["password"].get(),
                            weight=w,
                        )
                    else:
                        pool.add_proxy(
                            proxy_url=fields_vars["proxy_url"].get().strip(),
                            proxy_type=fields_vars["proxy_type"].get().strip(),
                            provider=fields_vars["provider"].get().strip(),
                            region=fields_vars["region"].get().strip(),
                            region_verified=rv_var.get(),
                            username=fields_vars["username"].get().strip(),
                            password=fields_vars["password"].get(),
                            weight=w,
                        )
                    dlg.destroy()
                    _refresh()
                except Exception as exc:
                    messagebox.showerror("Invalid Proxy", pm.redact_secrets(str(exc)), parent=dlg)

            ttk.Button(dlg, text="Save", style="Ghost.TButton", command=_save_item).grid(row=8, column=1, sticky="e", padx=12, pady=10)

        def _edit_sel():
            sel = tv.selection()
            if sel:
                _open_proxy_editor(sel[0])

        def _del_sel():
            sel = tv.selection()
            if sel:
                pool.delete_proxy(sel[0])
                _refresh()

        def _toggle_sel():
            sel = tv.selection()
            if sel:
                rec = pool.get_record(sel[0])
                if rec:
                    pool.set_enabled(rec.proxy_id, not rec.enabled)
                    _refresh()

        def _import_csv():
            p = filedialog.askopenfilename(
                parent=win,
                title="Import Proxies (CSV or TXT)",
                filetypes=[("CSV / Text", "*.csv;*.txt"), ("All files", "*.*")],
            )
            if not p:
                return
            with open(p, "r", encoding="utf-8", errors="ignore") as f:
                res = pool.import_csv(f.read())
            _refresh()
            msg = f"Imported {res['added']} proxies."
            if res["errors"]:
                msg += f"\nErrors ({len(res['errors'])}): " + "; ".join(res["errors"][:3])
            messagebox.showinfo("CSV Import", msg, parent=win)

        def _validate_all():
            val_btn.configure(state="disabled", text="⏳ Validating…")
            def _run():
                res = checker.validate_all()
                def _ui():
                    if not win.winfo_exists():
                        return
                    val_btn.configure(state="normal", text="🔍 Validate All")
                    _refresh()
                    ok_n = sum(1 for r in res if r["healthy"])
                    messagebox.showinfo("Health Check", f"Checked {len(res)} proxies: {ok_n} healthy, {len(res) - ok_n} unhealthy.", parent=win)
                self.root.after(0, _ui)
            threading.Thread(target=_run, daemon=True).start()

        def _view_logs():
            lg = tk.Toplevel(win)
            lg.title("Proxy Audit & Usage Logs (credentials redacted)")
            lg.geometry("760x420")
            txt = tk.Text(lg, font=("Consolas", 9), bg="#0f172a", fg="#cbd5e1")
            txt.pack(fill="both", expand=True)
            rows = pool.store.get_logs(200) if pool.store else []
            lines = [
                f"{r['ts']} | {r['proxy_id']} ({r['provider']}) | {r['domain']} | {r['event']} [{r['category']}] {r['latency_ms']}ms | {r['detail']}"
                for r in rows
            ]
            txt.insert("1.0", "\n".join(lines) or "No usage logs yet.")
            txt.configure(state="disabled")

        # ---- Bottom Action Bar ----
        bar = tk.Frame(win, bg=UI_BG)
        bar.pack(fill="x", padx=12, pady=(4, 10))
        ttk.Button(bar, text="+ Add", style="Ghost.TButton", command=lambda: _open_proxy_editor(None)).pack(side="left", padx=(0, 4))
        ttk.Button(bar, text="✎ Edit", style="Ghost.TButton", command=_edit_sel).pack(side="left", padx=4)
        ttk.Button(bar, text="⏯ Enable/Disable", style="Ghost.TButton", command=_toggle_sel).pack(side="left", padx=4)
        ttk.Button(bar, text="🗑 Delete", style="Ghost.TButton", command=_del_sel).pack(side="left", padx=4)
        ttk.Button(bar, text="📄 Import CSV/TXT", style="Ghost.TButton", command=_import_csv).pack(side="left", padx=4)
        val_btn = ttk.Button(bar, text="🔍 Validate All", style="Ghost.TButton", command=_validate_all)
        val_btn.pack(side="left", padx=4)
        ttk.Button(bar, text="🧾 Usage Logs", style="Ghost.TButton", command=_view_logs).pack(side="left", padx=4)
        ttk.Button(bar, text="Close", style="Ghost.TButton", command=win.destroy).pack(side="right")

        _refresh()

    def choose_dir(self):
        d = filedialog.askdirectory(
            initialdir=self.outdir.get().strip() or OUT_DIR,
            title="Save kahan karna hai — folder choose karo")
        if d:
            self.outdir.set(os.path.abspath(d))

    # ---------------- fields table ----------------
    def on_scan_done(self, payload):
        self.scanned = True
        self.profile = payload["profile"]
        self.scan_btn.configure(state="normal", text="🔍  Re-scan")
        self.stop_btn.configure(state="disabled")
        n = payload["count"]
        self.summary.configure(
            text=f"✓ {n} products scan hue · {len(self.profile)} fields",
            foreground="#227722")
        self.status.configure(text=f"Scan done — {n} products")
        self.include = {r["field"]: (r["field"] in RECOMMENDED)
                        for r in self.profile}
        self.render_table()
        # scan ke baad EXPORT button enable karo (warna wo disabled rehta hai)
        self.export_btn.configure(
            state="normal" if self.profile else "disabled",
            text="💾   EXPORT (JSON / Excel)")
        samp = self.data.sample(200) if hasattr(self.data, "sample") else self.data[:200]
        if any(p.get("_turbo") for p in samp):
            self.set_progress(85, "✅ scan mukammal — ab details bhar raha hoon")
        else:
            self.set_progress(100, "✅ scan mukammal")
        if not self.profile:
            messagebox.showwarning(
                "Kuch nahi mila",
                "Is link/store me koi product nahi mila.\n\n"
                "• Store domain sahi hai? (label me dikhta hai — aapka "
                "link kis store ka hai wahi use hoga)\n"
                "• Ek line me sirf ek link/keyword daaliye.\n"
                "• 'vendors' ka page collection nahi hai — us par ?q=keyword "
                "hona zaroori hai (jaise ?q=appleton).")

    def visible_profile(self):
        f = self.filter_var.get().strip().lower()
        if not f:
            return self.profile
        return [r for r in self.profile
                if f in r["label"].lower() or f in r["field"].lower()]

    def render_table(self):
        self.tv.delete(*self.tv.get_children())
        for r in self.visible_profile():
            on = self.include.get(r["field"], False)
            self.tv.insert("", "end", iid=r["field"], values=(
                "☑" if on else "☐", r["label"], r["field"], r["type"],
                f'{r["fill"]}%', r["sample"]), tags=("on",) if on else ())
        self.update_selcount()

    def _toggle(self, field):
        if field not in self.include:
            return
        self.include[field] = not self.include[field]
        r = next((x for x in self.profile if x["field"] == field), None)
        if r and self.tv.exists(field):
            on = self.include[field]
            self.tv.item(field, values=("☑" if on else "☐", r["label"],
                                        r["field"], r["type"],
                                        f'{r["fill"]}%', r["sample"]),
                         tags=("on",) if on else ())
        self.update_selcount()

    def on_row_click(self, event):
        if not self.profile:
            return
        if str(event.type) == "2":              # keyboard space
            field = self.tv.focus()
        else:
            field = self.tv.identify_row(event.y)
            if not field or self.tv.identify_column(event.x) != "#1":
                return
        self._toggle(field)

    def update_selcount(self):
        k = sum(1 for v in self.include.values() if v)
        self.selcount.configure(text=f"{k} field selected")

    def set_all(self, value):
        for f in self.include:
            self.include[f] = value
        self.render_table()

    def apply_preset(self, name):
        chosen = PRESETS[name]
        for f in self.include:
            self.include[f] = f in chosen
        self.render_table()

    def selected_fields(self):
        return [f for f in FIELD_ORDER if self.include.get(f)]

    # ---------------- parsing / signature ----------------
    def parse_items(self):
        raw = self.txt.get("1.0", "end")
        parts = [x.strip() for x in re.split(r"[\n,;]+", raw) if x.strip()]
        return parts, [i for i in (classify(p) for p in parts) if i]

    def _parse_page_scope(self):
        pmode = self.page_mode.get() if hasattr(self, "page_mode") else "all"
        try:
            p_start = max(1, int(self.page_start_var.get() or 1))
        except Exception:
            p_start = 1
        try:
            p_end = max(p_start, int(self.page_end_var.get() or p_start))
        except Exception:
            p_end = p_start
        return pmode, p_start, (p_end if pmode == "range" else (p_start if pmode == "one" else None))

    def current_signature(self):
        parts, items = self.parse_items()
        pmode, p_start, p_end = self._parse_page_scope()
        if self.rangevar.get() == "all":
            kw = next((i["key"] for i in items if i["type"] == "search"),
                      None)
            return ("ALL", kw, self.returnmode.get(), pmode, p_start, p_end)
        return tuple((i["type"], i["key"]) for i in items) + \
            (self.returnmode.get(), pmode, p_start, p_end)

    def _paste_url(self):
        try:
            clip = self.root.clipboard_get().strip()
        except Exception:
            clip = ""
        if clip:
            self.txt.delete("1.0", "end")
            self.txt.insert("1.0", clip)

    def _quick_page1_scan(self):
        if not self.txt.get("1.0", "end").strip():
            self._paste_url()
        self.page_mode.set("one")
        self.page_start_var.set("1")
        self.scan()

    def configure_hybrid(self):
        """Optional AI (Ollama/Gemini/OpenAI) + Stealth Browser + Paid API Settings."""
        from universal_scraper.config import get_config
        cfg = get_config()
        win = tk.Toplevel(self.root)
        win.title("⚙ Hybrid AI / Stealth Browser / Paid API Settings")
        win.geometry("500x430")
        win.configure(bg=UI_CARD)
        win.transient(self.root)

        v_ai = tk.BooleanVar(value=cfg.use_ai)
        v_prov = tk.StringVar(value=cfg.ai_provider)
        v_model = tk.StringVar(value=cfg.ai_model)
        v_key = tk.StringVar(value=cfg.gemini_api_key or cfg.openai_api_key or cfg.groq_api_key)
        v_browser = tk.BooleanVar(value=cfg.use_browser)
        v_paid = tk.BooleanVar(value=cfg.use_paid_api)
        v_pprov = tk.StringVar(value=cfg.paid_api_provider)
        v_pkey = tk.StringVar(value=cfg.zenrows_api_key or cfg.scrapingbee_api_key or cfg.firecrawl_api_key)

        frm = tk.Frame(win, bg=UI_CARD, padx=16, pady=12)
        frm.pack(fill="both", expand=True)
        tk.Label(frm, text="Default mode 100% Free & Zero-AI hai. Ye sirf optional fallback settings hain:",
                 bg=UI_CARD, fg=UI_MUTED, font=("Segoe UI", 9), wraplength=460, justify="left").pack(anchor="w", pady=(0, 8))

        tk.Checkbutton(frm, text="🤖 Enable Optional AI Fallback (Level 3)", variable=v_ai,
                       bg=UI_CARD, fg=UI_TEXT, font=("Segoe UI", 10, "bold")).pack(anchor="w")
        r1 = tk.Frame(frm, bg=UI_CARD)
        r1.pack(fill="x", pady=4)
        tk.Label(r1, text="Provider:", bg=UI_CARD, width=10, anchor="w").pack(side="left")
        ttk.Combobox(r1, textvariable=v_prov, values=["ollama", "gemini", "openai", "groq", "anthropic"],
                     state="readonly", width=14).pack(side="left", padx=(0, 8))
        tk.Label(r1, text="Model:", bg=UI_CARD).pack(side="left")
        ttk.Entry(r1, textvariable=v_model, width=18).pack(side="left", padx=4)

        r2 = tk.Frame(frm, bg=UI_CARD)
        r2.pack(fill="x", pady=4)
        tk.Label(r2, text="AI API Key:", bg=UI_CARD, width=10, anchor="w").pack(side="left")
        ttk.Entry(r2, textvariable=v_key, show="*", width=40).pack(side="left", fill="x", expand=True)

        tk.Checkbutton(frm, text="🌐 Enable Stealth Headless Browser Fallback (Camoufox / Playwright)",
                       variable=v_browser, bg=UI_CARD, fg=UI_TEXT, font=("Segoe UI", 9, "bold")).pack(anchor="w", pady=(10, 4))

        tk.Checkbutton(frm, text="🛡 Enable Optional Paid Scraping API (Level 3)", variable=v_paid,
                       bg=UI_CARD, fg=UI_TEXT, font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(8, 4))
        r3 = tk.Frame(frm, bg=UI_CARD)
        r3.pack(fill="x", pady=4)
        tk.Label(r3, text="API:", bg=UI_CARD, width=10, anchor="w").pack(side="left")
        ttk.Combobox(r3, textvariable=v_pprov, values=["zenrows", "scrapingbee", "firecrawl"],
                     state="readonly", width=14).pack(side="left", padx=(0, 8))
        ttk.Entry(r3, textvariable=v_pkey, show="*", width=26).pack(side="left", fill="x", expand=True)

        def _save():
            cfg.use_ai = v_ai.get()
            cfg.ai_provider = v_prov.get().strip().lower()
            cfg.ai_model = v_model.get().strip()
            k = v_key.get().strip()
            if cfg.ai_provider == "gemini":
                cfg.gemini_api_key = k
            elif cfg.ai_provider == "openai":
                cfg.openai_api_key = k
            elif cfg.ai_provider == "groq":
                cfg.groq_api_key = k
            elif cfg.ai_provider == "anthropic":
                cfg.anthropic_api_key = k
            cfg.use_browser = v_browser.get()
            cfg.use_paid_api = v_paid.get()
            cfg.paid_api_provider = v_pprov.get().strip().lower()
            pk = v_pkey.get().strip()
            if cfg.paid_api_provider == "zenrows":
                cfg.zenrows_api_key = pk
            elif cfg.paid_api_provider == "scrapingbee":
                cfg.scrapingbee_api_key = pk
            else:
                cfg.firecrawl_api_key = pk
            mode_txt = f"AI: {cfg.ai_provider}" if cfg.use_ai else "Free Mode"
            self.hybrid_btn.configure(text=f"⚙ AI / API ({mode_txt})")
            win.destroy()

        ttk.Button(frm, text="💾 Save Settings", style="Accent.TButton", command=_save).pack(anchor="e", pady=(16, 0))

    # ---------------- scan ----------------
    def scan(self):
        if self.worker and self.worker.is_alive():
            messagebox.showwarning("Busy", "Ek kaam chal raha hai.")
            return
        parts, items = self.parse_items()
        if not items and self.rangevar.get() != "all":
            messagebox.showwarning("Link chahiye",
                                   "Pehle link ya keyword daalo.")
            return
        # store domain auto-detect for ANY link (including generic 'web')
        domain = next((i.get("domain") for i in items if i.get("domain")), None)
        if domain:
            eng.set_site(domain)
            cur = eng.current_site()
            self.log(f"🗂 Store: {cur}")
            self.store_lbl.configure(text=f"🗂 Store: {cur}")
        if (self.linkmode.get() == "single" and len(parts) > 1
                and self.rangevar.get() != "all"):
            if not messagebox.askyesno(
                    "Multiple links",
                    f"Single link mode me {len(parts)} links mile.\n"
                    "Sabhi process karun?"):
                return
        try:
            w_val = int(self.speedvar.get())
        except Exception:
            w_val = 128
        w_val = max(1, min(eng.MAX_WORKERS, w_val))
        shield = self.shieldvar.get() if hasattr(self, "shieldvar") else "balanced"
        eng.GUARD.set_rate_profile(shield)
        try:
            from universal_scraper.config import get_config
            get_config().apply_rate_profile(shield)
        except Exception:
            pass
        if shield == "safe" and w_val > 32:
            w_val = 24
        self.speedvar.set(str(w_val))
        eng.WORKERS = w_val
        self.scanned = False
        self.data, self.groups, self.profile, self.include = [], [], [], {}
        self.scan_btn.configure(state="disabled", text="Scanning…")
        self.export_btn.configure(state="disabled")
        if self.rangevar.get() == "all":
            self.summary.configure(
                text=f"🌐 Poora catalog scan ({w_val} workers)…",
                foreground="#aa6600")
        else:
            self.summary.configure(
                text=f"⚡ Scanning ({w_val} workers)…",
                foreground="#aa6600")
        # ---- live progress + stop setup ----
        self._total_items = max(1, len(items))
        self._cur_item = 1
        try:
            eng.clear_stop()
        except Exception:
            pass
        try:
            eng.set_progress(lambda d: self.q.put(("progress", d)))
        except Exception:
            pass
        self.reset_progress()
        self._scanning = True              # elapsed timer + live steps on
        try:
            self._scan_t0 = time_now()
        except Exception:
            self._scan_t0 = None
        self.stop_btn.configure(state="normal")
        self.resume_btn.configure(state="disabled")
        self.log("=" * 52)
        self.scan_sig = self.current_signature()
        self.worker = threading.Thread(target=self._scan_worker,
                                       args=(items,), daemon=True)
        self.worker.start()

    def _scan_worker(self, items):
        live_writer = None
        try:
            # Layer 9 Health Check before launching 100+ workers (only when proxies enabled)
            if pm.GLOBAL_PROXY_POOL.config.enable_proxy and eng.PROXIES.count() > 0 and pm.GLOBAL_PROXY_POOL.config.health_check:
                self.log(f"🔌 Checking {eng.PROXIES.count()} proxies…")
                res_hc = pm.GLOBAL_HEALTH_CHECKER.validate_all()
                ok_n = sum(1 for r in res_hc if r.get("healthy"))
                self.q.put(("status", f"Proxies: {ok_n} healthy"))
                self.log(f"🔌 Proxies ready: {ok_n} healthy, {len(res_hc) - ok_n} unhealthy")
                if ok_n == 0:
                    self.log("⚠ Koi bhi proxy healthy nahi thi — direct connection fallback use hoga.")

            pmode, p_start, p_end = self._parse_page_scope()
            if self.auto_save_var.get():
                out_dir = self.outdir.get().strip() or OUT_DIR
                os.makedirs(out_dir, exist_ok=True)
                fmt = self.exportfmt.get()
                live_ext = "csv" if fmt == "csv" else "jsonl"
                raw_name = re.sub(r"\.(json|jsonl|csv|xlsx?)$", "",
                                  (self.namevar.get().strip() or "output"), flags=re.I)
                live_path = os.path.join(out_dir, f"{raw_name}_live.{live_ext}")
                fields = self.selected_fields() or [f for f in FIELD_ORDER if f in RECOMMENDED]
                live_writer = eng.LiveFileWriter(live_path, fmt=live_ext, fields=fields)
                eng.set_live_writer(live_writer)
                self.log(f"💾 Live auto-save ON → {live_path}")
                try:
                    self.root.after(0, lambda p=os.path.basename(live_path):
                                    self.live_file_lbl.configure(text=f"→ {p}"))
                except Exception:
                    pass

            stock_only = (self.returnmode.get() == "stock")
            if self.rangevar.get() == "all":
                target_url = next((i.get("domain") or i.get("raw") for i in items if i.get("domain")), None)
                kw = next((i["key"] for i in items if i["type"] == "search"), None)
                self.log(f"POORA catalog scan ({eng.WORKERS} workers) → {target_url or eng.current_site()}"
                         f"{' filter=' + kw if kw else ''} …")
                prods = eng.catalog_all(log=self.log, keyword=kw,
                                        workers=eng.WORKERS,
                                        site=target_url or eng.current_site(),
                                        page_mode=pmode, page_start=p_start, page_end=p_end)
                groups = [({"type": "catalog",
                            "raw": f"catalog:{kw or 'all'}",
                            "key": kw or "all"}, prods)]
                uniq = prods
            elif len(items) == 1:
                item = items[0]
                self._cur_item = 1
                self.log(f"[1/1] {item['type']}: {item['key']} ({eng.WORKERS} workers)")
                prods = scrape_item(
                    item, self.log, self.search_cache,
                    page_mode=pmode, page_start=p_start, page_end=p_end,
                )
                if stock_only:
                    mstore = eng.ScrapeStore(f"ui_stock_{int(time_now())}", reset=True)
                    mstore.merge_dataset(prods, source_link=item["raw"], stock_only=True)
                    prods = eng.ScrapeDataset(store=mstore)
                groups = [(item, prods)]
                uniq = prods
            else:
                # Multi-link: stream-merge into one disk-backed SQLite WAL store (0 RAM spike)
                merged_store = eng.ScrapeStore(f"ui_merged_{int(time_now())}", reset=True)
                eng.set_active_store(merged_store)
                groups = []
                for n, item in enumerate(items, 1):
                    if eng.is_stopped():
                        break
                    self._cur_item = n
                    self.log(f"[{n}/{len(items)}] {item['type']}: {item['key']}")
                    prods = scrape_item(
                        item, self.log, self.search_cache,
                        page_mode=pmode, page_start=p_start, page_end=p_end,
                    )
                    merged_store.merge_dataset(
                        prods, source_link=item["raw"], stock_only=stock_only
                    )
                    eng.set_active_store(merged_store)
                    groups.append((item, prods))
                eng.set_active_store(None)
                uniq = eng.ScrapeDataset(store=merged_store)

            self.data, self.groups = uniq, groups
            profile = profile_fields(uniq)
            total_cnt = len(uniq)
            lw_msg = f" · auto-saved {live_writer.count():,}" if live_writer else ""
            self.log(f"SCAN DONE: {total_cnt:,} products · {len(profile)} fields "
                     f"· rate-limit events: {eng.GUARD.events}{lw_msg}")
            self.q.put(("scan_ok", {"profile": profile, "count": total_cnt}))
            # ---- TURBO details ab background me bharo (generic sites, up to 5000) ----
            sample = uniq.sample(200) if hasattr(uniq, "sample") else uniq[:200]
            if any(p.get("_turbo") for p in sample) and total_cnt <= 5000 and not eng.is_stopped():
                self.log("⚡ Details ab background me bhar raha hoon "
                         "(description/images/sku)…")
                enriched = eng.enrich_products(uniq, log=self.log, workers=eng.WORKERS)
                self.data = enriched
                profile2 = profile_fields(enriched)
                self.q.put(("enrich_ok",
                            {"profile": profile2, "count": len(enriched)}))
        except Exception:
            import traceback
            self.log(traceback.format_exc(limit=4))
            self.q.put(("scan_fail", "failed"))
        finally:
            eng.set_live_writer(None)
            if live_writer is not None:
                live_writer.close()

    # ---------------- export (non-blocking background thread, supports LIVE mid-scan!) ----------------
    def export(self):
        is_live = bool(self.worker and self.worker.is_alive())
        live_store = eng.get_active_store() if is_live else None
        if is_live and live_store is not None and live_store.count() > 0:
            data_ref = eng.ScrapeDataset(store=live_store)
            fields = self.selected_fields() or [f for f in FIELD_ORDER if f in RECOMMENDED]
        else:
            if not self.data:
                messagebox.showwarning("Pehle scan karo", "Step 3 me SCAN dabao.")
                return
            if self.current_signature() != self.scan_sig:
                if messagebox.askyesno("Links badle", "Dobara scan karun?"):
                    self.scan()
                return
            data_ref = self.data
            fields = self.selected_fields()
            if not fields:
                messagebox.showwarning("Fields chuno",
                                       "Kam se kam ek field select karo.")
                return

        name = self.namevar.get().strip() or "output"
        name = re.sub(r"\.(json|jsonl|csv|xlsx?)$", "", name, flags=re.I)
        if is_live:
            name = f"{name}_live"
        fmt = self.exportfmt.get()
        need_excel = fmt in ("excel", "dono")
        if need_excel and not EXCEL_OK:
            messagebox.showerror(
                "Excel ke liye openpyxl chahiye",
                "pip install openpyxl karke dobara try karo\n"
                "(ya Format me JSON / JSONL / CSV chuno).")
            return
        out_dir = self.outdir.get().strip() or OUT_DIR
        try:
            os.makedirs(out_dir, exist_ok=True)
        except Exception as e:
            messagebox.showerror("Folder nahi bana", str(e))
            return

        ext_map = {
            "json": ["json"],
            "jsonl": ["jsonl"],
            "csv": ["csv"],
            "excel": ["xlsx"],
            "parquet": ["parquet"],
            "dono": ["json", "xlsx"],
        }
        exts = ext_map.get(fmt, ["json"])
        mode = "single_file" if is_live else self.outmode.get()
        t0 = time_now()
        self.export_btn.configure(state="disabled")
        if not is_live:
            self.set_progress(0, "💾 Background export chal raha hai…")
        self.status.configure(text="Exporting live snapshot…" if is_live else "Exporting (no UI freeze)…")
        self.log(f"{'⚡ LIVE' if is_live else '💾'} Export: {len(data_ref):,} products · format={fmt} · folder={out_dir}")

        groups_ref = list(self.groups)
        meta_all = self._meta([i for i, _ in groups_ref], t0)
        if is_live:
            meta_all["fields"] = fields
            meta_all["live_snapshot"] = True

        def _on_prog(written, total):
            if not is_live:
                self.q.put(("export_progress", (written, total)))

        def _export_worker():
            try:
                saved = []
                if mode == "separate":
                    for n, (item, prods) in enumerate(groups_ref, 1):
                        if not prods:
                            continue
                        key = slugify(item["key"])
                        imeta = self._meta([item], t0)
                        for ext in exts:
                            path = os.path.join(out_dir, f"{name}_{n}_{key}.{ext}")
                            self._write_one(path, ext, prods, fields, imeta, _on_prog)
                            saved.append((path, len(prods)))
                            self.log(f"    saved -> {os.path.basename(path)} ({len(prods):,} products)")
                else:
                    for ext in exts:
                        path = os.path.join(out_dir, f"{name}.{ext}")
                        self._write_one(path, ext, data_ref, fields, meta_all, _on_prog)
                        saved.append((path, len(data_ref)))
                        self.log(f"    saved -> {os.path.basename(path)} ({len(data_ref):,} products)")
                secs = round(time_now() - t0, 1)
                self.q.put(("export_ok", {
                    "saved": saved, "exts": exts, "out_dir": out_dir,
                    "secs": secs, "live": is_live,
                }))
            except PermissionError:
                import traceback
                self.log(traceback.format_exc(limit=3))
                self.q.put(("export_err", ("perm", "file write nahi hui (open hai?)")))
            except Exception as e:
                import traceback
                self.log(traceback.format_exc(limit=3))
                self.q.put(("export_err", ("other", str(e))))

        threading.Thread(target=_export_worker, daemon=True).start()

    def _write_one(self, path, ext, dataset, fields, meta, on_prog):
        if ext == "json":
            write_json(path, dataset, fields, meta, on_progress=on_prog)
        elif ext == "jsonl":
            write_jsonl(path, dataset, fields, on_progress=on_prog)
        elif ext == "csv":
            write_csv(path, dataset, fields, on_progress=on_prog)
        elif ext == "parquet":
            eng.export_parquet_stream(path, dataset, fields, get_field, clean_value)
        else:
            if len(dataset) > eng.EXCEL_MAX_ROWS:
                eng.export_excel_split_stream(path, dataset, fields, get_field, clean_value, on_progress=on_prog)
            else:
                write_excel(path, dataset, fields, meta, on_progress=on_prog)

    def _on_export_done(self, info):
        saved = info["saved"]
        exts = info["exts"]
        out_dir = info["out_dir"]
        secs = info["secs"]
        was_live = info.get("live", False)
        total = sum(c for _, c in saved)
        if was_live and self._scanning:
            self.export_btn.configure(state="normal")
            self.status.configure(text=f"⚡ Live snapshot saved ({total:,} products)")
        else:
            self.finish(f"✅ DONE — {total:,} products · {len(saved)} file(s) · {secs}s")
        if not saved:
            messagebox.showwarning("Kuch save nahi hua", "Is link me koi product nahi mila.")
            return
        names = "\n".join(f"• {os.path.basename(p)}  ({c:,} products)" for p, c in saved[:8])
        if len(saved) > 8:
            names += f"\n• … +{len(saved) - 8} aur files"
        shown = os.path.join(os.path.basename(out_dir), os.path.basename(saved[0][0]))
        self.result_lbl.configure(
            text=f"✓ Export ho gaya: {total:,} products → {shown}"
                 + (f"  (+{len(saved) - 1} aur file)" if len(saved) > 1 else ""))
        fmt_names = {"json": "JSON", "jsonl": "JSONL", "csv": "CSV", "xlsx": "Excel"}
        messagebox.showinfo(
            "✅ Export ho gaya",
            f"Format: {' + '.join(fmt_names.get(e, e) for e in exts)}\n"
            f"{total:,} products, {len(saved)} file(s) me save ho gaye "
            f"({secs}s)\n\n{names}\n\n📁 Folder: {out_dir}")

    def _meta(self, items, t0):
        srcs = []
        for item in items:
            cnt = next((len(p) for i, p in self.groups
                        if i["key"] == item["key"]), 0)
            srcs.append({"link": item["raw"], "type": item["type"],
                         "key": item["key"], "count": cnt})
        return {
            "source": eng.SITE,
            "scraped_at": datetime.now().isoformat(timespec="seconds"),
            "elapsed_seconds": round(time_now() - t0, 1),
            "sources": srcs,
            "fields": self.selected_fields(),
            "rate_limit_events": eng.GUARD.events,
        }


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    if not TK_OK:
        print("ERROR: Tkinter nahi mila. Desktop GUI ke liye:\n"
              "  Windows: python aapke saath tkinter deta hai\n"
              "  Linux:   sudo apt install python3-tk")
        raise SystemExit(1)
    main()
