# Majdi Data Scraper — VPS Deploy (full guide)

Ye tab kaam aata hai jab passionate websites ka live scraper chahiye:
server 24/7 chalta rahe, apna domain + HTTPS ho, aur kisi ko bhi link bhej ke
scrape karwa sakte ho.

> Desktop EXE, PythonAnywhere, Render aur VPS me se **VPS sabse powerful** hai —
> full control, no limits, apna IP/domain.

---

## 0) Need kya hai

| Cheez | Detail |
|---|---|
| **VPS** | Ubuntu 22.04/24.04 LTS, minimum 1 GB RAM, 1 core. (DigitalOcean, Hetzner, Contabo ₹300–600/mo tak. Hetzner/Contabo sasta.) |
| **Domain (optional)** | Kharedo (Namecheap, GoDaddy, Hostinger). Bina domain bhi IP se chalega. |
| **SSH** | Windows me: PowerShell / CMD chalao → `ssh root@SERVER_IP` |

---

## 1) Files upload karo (Windows se server tak)

Sabse aasaan tareeka: **WinSCP** (free) ya **FileZilla** → SFTP, port 22.

Upload karne wali **sirf ye 5 cheezein** (aur `deploy\` folder):

```
web_app.py
smart_scraper.py
scraper_ui.py
requirements.txt
templates\
deploy\vps_setup.sh
```

Server pe /opt/majdi/ me daalo (ya koi bhi jagah — setup script khud
location samajh leta hai).

> `_cache\` ya `scraped_data\` mat upload karo — data server pe
> `/var/lib/majdi-scraper/` me banta hai (desktop pe user ke system me:
> `%LOCALAPPDATA%\MajdiDataScraper` / `~/.local/share/MajdiDataScraper`).
> `SCRAPER_DATA_DIR` env se kahin bhi point kar sakte ho.

**Git wala tareeka (optional):** GitHub repo banao → `git clone` server pe.

---

## 2) Setup — ek script sab kuch kar deta hai

```bash
cd /opt/majdi
sudo bash deploy/vps_setup.sh
```

Script automatically karega:

1. Python + venv + nginx install
2. `pip install -r requirements.txt`
3. `majdi` naam ka system user bana kar folder ke permissions dega
4. **systemd service** bana ke app **start karega** (boot pe bhi auto-start)
5. **nginx** reverse proxy (port 80 → app 5000)
6. UFW firewall (SSH + HTTP/HTTPS)

Agar domain hai to bata do — nginx pehle hi usse jod dega:

```bash
sudo bash deploy/vps_setup.sh majdi.yourdomain.com
```

---

## 3) Test karo

```bash
systemctl status majdi-scraper        # running dikhna chahiye
journalctl -u majdi-scraper -f        # live logs
```

Browser me kholo:
- Domain ke saath  → `http://majdi.yourdomain.com`
- Sirf IP wale     → `http://SERVER_IP` (nginx default config `_` match karta hai)

`/health` hit karke bhi check kar sakte ho → should return `OK`.

---

## 4) Domain + HTTPS (Certificate) — 60 second me free

Domain ka **A record** apne VPS IP pe point karo (Namecheap/Hostinger ka DNS
panel — A record, naam `@` aur `www`, value = server IP).

Fir server pe:

```bash
sudo apt install -y certbot python3-certbot-nginx
sudo certbot --nginx -d majdi.yourdomain.com -d www.majdi.yourdomain.com
```

Certbot nginx config khud bhar dega aur auto-renew scheduled kar dega.
Ab `https://majdi.yourdomain.com` 🔒

---

## 5) Roz ka kaam — cheat sheet

```bash
systemctl restart majdi-scraper        # app restart
journalctl -u majdi-scraper -f         # live logs dekho
systemctl stop majdi-scraper           # band karo
```

**Code update karne ke liye:**
```bash
# files overwrite karo (WinSCP ya git pull), phir:
sudo chown -R majdi:majdi /opt/majdi
systemctl restart majdi-scraper
```

---

## ⚠️ Dhyan rakhne wali baatein (VPS specific)

- **Scraping server ke IP se hoti hai.** Datacenter IPs kabhi-kabhi websites ke
  bot-protection me flagged hote hain (Amazon/Flipkart jaise bade sites kabhi
  to 403 denge). Normal stores (Shopify/WooCommerce/Generic) mostly theek
  chalte hain. Search/collection/product links use karo — poora catalog web pe
  bahut slow hoga.
- **Data + Cache** `/var/lib/majdi-scraper/` me banti hai (code base me nahi)
  → dohraara scrape instant. Purana kabhi bhi saaf kar sakte ho:
  `sudo rm -rf /var/lib/majdi-scraper/cache`.
- **1 worker** deliberately rakha hai (app ke andar `SCRAPE_LOCK` global hai) —
  isliye 1 worker + 8 threads: pages fast open hote hain, scan ek time ek.
- **RAM:** bade scrape (50k+ products) memory le sakte hain. 1 GB VPS pe
  search/collection links (500–2000 products) aaram se chalenge.
- Timeout 600s set hai — bade scans ko kill nahi hoga.

---

## Files (is folder me)

| File | Kya hai |
|---|---|
| `vps_setup.sh` | Sab kuch auto-setup (sudo bash se chalao) |
| `majdi-scraper.service` | systemd service (setup script khud banata hai — reference ke liye) |
| `majdi-nginx.conf` | nginx config (setup script khud banata hai — reference ke liye) |