# Majdi Data Scraper — Deploy Guide

Kisi bhi website ka product scrape karo → JSON download. Do versions:

| Version | File | Kaise istemal |
|---|---|---|
| **Desktop (EXE)** | `dist\MajdiDataScraper.exe` | Kisi bhi Windows PC pe double-click |
| **Web (Browser)** | `web_app.py` + `templates\` | Server pe host karke kisi ko bhi link bhejo |

---

## 1) Desktop EXE — use karne ke liye

```
dist\MajdiDataScraper.exe
```
- Python install karne ki **zaroorat nahi** — single file, ~12 MB.
- Pehli baar chalane pe Windows SmartScreen "more info → Run anyway" kahega
  (kyunki exe signed nahi hai). Baad me normal chalega.
- Scraped data code base me nahi — **user ke system me** save hota hai:
  `%LOCALAPPDATA%\MajdiDataScraper\scraped_data` (Windows),
  `~/.local/share/MajdiDataScraper/scraped_data` (Linux).
  `SCRAPER_DATA_DIR` env se kahin bhi point kar sakte ho.

**Naya EXE banana (code badla to):**
```
python -m PyInstaller --noconfirm --onefile --noconsole --name MajdiDataScraper scraper_ui.py
```

---

## 2) Web version — local test

```
pip install -r requirements.txt
python web_app.py
```
Browser: `http://127.0.0.1:5000`

---

## 3) Web version — LIVE host (free options)

### Option A: PythonAnywhere (sabse aasaan, free)
1. Account banao → **Web → Add a new web app** → Manual config → Python 3.11.
2. Files tab → apne folder (e.g. `/home/<user>/majdi/`) me ye sab upload karo:
   `web_app.py`, `scraper_ui.py`, `smart_scraper.py`, `requirements.txt`, `templates\index.html`.
3. **Consoles** me: `pip install -r requirements.txt`
4. **Web tab → WSGI configuration file** me ye daalo:
   ```python
   import sys, os
   sys.path.insert(0, "/home/<user>/majdi")
   os.chdir("/home/<user>/majdi")
   from web_app import app as application
   ```
   (`<user>` apna username likho)
5. **Reload** button → aapko milta hai live URL jaisa `majdi.pythonanywhere.com`
   → kisi ko bhi wo link bhej do.

### Option B: Render (free)
1. GitHub pe ye 4 files upload karo: `web_app.py`, `smart_scraper.py`,
   `scraper_ui.py`, `requirements.txt`, `templates\` (yah folder).
2. Render → **New → Web Service** → repo link do.
3. Settings:
   - Build: `pip install -r requirements.txt`
   - Start: `gunicorn web_app:app`
4. Deploy → live URL milta hai.

### Option C: VPS (apna server — full control, domain + HTTPS) 🚀
Poora step-by-step: **`vps_deploy.md`** kholo.
Ek script se sab kuch (Python, nginx, systemd, firewall) auto-setup:
```bash
sudo bash deploy/vps_setup.sh majdi.yourdomain.com
```
Fir HTTPS: `sudo certbot --nginx -d majdi.yourdomain.com -d www.majdi.yourdomain.com`

---

## Dhyan rakhne wali baatein
- **Speed layered hai**: repeat = cache se instant (0.0x s); Shopify/WooCommerce =
  bulk API (seconds); generic sites = TURBO listing-cards (seconds) + sitemap.xml
  + aiohttp async (150-240 concurrent) full-detail crawl. `aiohttp` ab required
  dependency hai (`requirements.txt` me hai).
- **Export**: JSON aur **Excel (.xlsx)** dono milte hain (GUI me radio "Dono"
  bhi hai), aur `📁 Browse…` se **save folder choose** kar sakte ho.
- **Scraping server-side hoti hai** — server ke IP se websites hit hoti hain. Bade
  sites (Amazon, Flipkart) bot-protection lagate hain → wo server se bhi block
  ho sakti hain (free hosting IPs zyada flagged hote hain).
- **Poora catalog (2L+ products)** web pe bahut slow hoga — search/collection
  links use karo.
- Har dohraara scrape **instant** hai (page cache user ke system me save hota
  hai — repeat pe network call hi nahi).
- `web_app.py` ek time pe ek scrape karta hai (lock) — personal/small use ke liye
  perfect hai.

## Files
```
smart_scraper.py     → engine (platform detect, Shopify GQL, WooCommerce, generic crawl)
scraper_ui.py        → GUI + classify/scrape logic (web bhi isi ko use karta hai)
web_app.py           → Flask web version
templates\index.html → web page
dist\MajdiDataScraper.exe → desktop app
```