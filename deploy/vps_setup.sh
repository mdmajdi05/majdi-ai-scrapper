#!/usr/bin/env bash
# ============================================================
#  Majdi Data Scraper — VPS setup script (Ubuntu/Debian)
# ------------------------------------------------------------
#  USE:
#    1) Apne VPS pe files upload karo (ye script APP_DIR me rakho):
#         web_app.py  scraper_ui.py  smart_scraper.py
#         requirements.txt  templates/  deploy/vps_setup.sh
#    2) sudo bash vps_setup.sh [domain]
#       (domain optional — sirf agar tumhare paas domain hai, warna
#        IP se chalega; baad me certbot se HTTPS bhi ho sakta hai)
# ============================================================
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DOMAIN="${1:-}"
APP_USER="majdi"
PY=python3

echo "=============================================="
echo "  MAJDI DATA SCRAPER — VPS SETUP"
echo "  App dir : $APP_DIR"
echo "  Domain  : ${DOMAIN:-<IP se chalega>}"
echo "=============================================="

if [ "$(id -u)" -ne 0 ]; then
  echo "ERROR: isko sudo se chalao:  sudo bash vps_setup.sh [domain]"
  exit 1
fi

# ---------- 1) system packages ----------
echo "==> [1/6] System packages..."
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip nginx

# ---------- 2) venv + dependencies ----------
echo "==> [2/6] Python venv + packages..."
if [ ! -d "$APP_DIR/venv" ]; then
  python3 -m venv "$APP_DIR/venv"
fi
"$APP_DIR/venv/bin/pip" install --upgrade pip -q
"$APP_DIR/venv/bin/pip" install -r "$APP_DIR/requirements.txt" -q

# ---------- 3) app user + permissions ----------
echo "==> [3/6] Permissions..."
if ! id "$APP_USER" >/dev/null 2>&1; then
  useradd -r -s /usr/sbin/nologin "$APP_USER"
fi
chown -R "$APP_USER":"$APP_USER" "$APP_DIR"
# Saara data (cache + scraped) code base me nahi — /var/lib me rakhte hain.
# Desktop pe to user ke system me jata hai (%LOCALAPPDATA% / ~/.local/share);
# server pe SCRAPER_DATA_DIR se pointed karo:
DATA_DIR=/var/lib/majdi-scraper
mkdir -p "$DATA_DIR"
chown "$APP_USER":"$APP_USER" "$DATA_DIR"

# ---------- 4) systemd service ----------
echo "==> [4/6] systemd service..."
cat > /etc/systemd/system/majdi-scraper.service <<EOF
[Unit]
Description=Majdi Data Scraper Web
After=network.target

[Service]
Type=simple
User=$APP_USER
Group=$APP_USER
WorkingDirectory=$APP_DIR
# workers=1 zaroori — app ke andar ek SCRAPE_LOCK hai (ek time ek scrape)
# threads=8 -> server pages fast serve karta hai; timeout badha rakha hai
ExecStart=$APP_DIR/venv/bin/gunicorn --workers 1 --threads 8 \
  --timeout 600 --graceful-timeout 60 \
  --bind 127.0.0.1:5000 web_app:app
Restart=always
RestartSec=3
Environment=PYTHONUNBUFFERED=1
Environment=SCRAPER_DATA_DIR=/var/lib/majdi-scraper

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable majdi-scraper >/dev/null 2>&1
systemctl restart majdi-scraper
echo "  ... service started."

# ---------- 5) nginx reverse proxy ----------
echo "==> [5/6] nginx..."
if [ -n "$DOMAIN" ]; then
  SERVER_NAME="$DOMAIN www.$DOMAIN"
else
  SERVER_NAME="_"
fi
cat > /etc/nginx/sites-available/majdi-scraper <<EOF
server {
    listen 80;
    server_name $SERVER_NAME;

    client_max_body_size 2m;
    proxy_read_timeout 600s;
    proxy_send_timeout 600s;

    location / {
        proxy_pass http://127.0.0.1:5000;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
    }
}
EOF
ln -sf /etc/nginx/sites-available/majdi-scraper /etc/nginx/sites-enabled/majdi-scraper
rm -f /etc/nginx/sites-enabled/default
nginx -t
systemctl enable nginx >/dev/null 2>&1
systemctl restart nginx

# ---------- 6) firewall + done ----------
echo "==> [6/6] Firewall..."
if command -v ufw >/dev/null 2>&1; then
  ufw allow 'Nginx Full' >/dev/null 2>&1 || true
  ufw allow OpenSSH >/dev/null 2>&1 || true
  ufw --force enable >/dev/null 2>&1 || true
fi

IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
echo ""
echo "=============================================="
echo "  ✅ DEPLOY HO GAYA!"
if [ -n "$DOMAIN" ]; then
  echo "  🌍 http://${DOMAIN}"
  echo "  (https certbanane ke liye niche attest:")
  echo "    sudo apt install -y certbot python3-certbot-nginx"
  echo "    sudo certbot --nginx -d ${DOMAIN} -d www.${DOMAIN}"
else
  echo "  🌍 http://${IP}"
  echo "  (domain hai? fir se chalao:  sudo bash $APP_DIR/deploy/vps_setup.sh tumhara.domain.com)"
fi
echo ""
echo "  Service check:  systemctl status majdi-scraper"
echo "  Logs dekho    :  journalctl -u majdi-scraper -f"
echo "=============================================="