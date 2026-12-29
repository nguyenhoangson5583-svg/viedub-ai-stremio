#!/usr/bin/env bash
set -euo pipefail

# VieDub AI v7.0 — 1-Command Installer for Oracle Cloud Always Free (ARM64 4 OCPU / 24 GB RAM)
REPO_URL="https://github.com/nguyenhoangson5583-svg/viedub-ai-stremio.git"
APP_DIR="/opt/viedub-ai"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "[!] Hay chay bang sudo: curl -fsSL https://raw.githubusercontent.com/nguyenhoangson5583-svg/viedub-ai-stremio/main/deploy_oracle.sh | sudo bash"
  exit 1
fi

ARCH="$(uname -m)"
echo "=================================================================="
echo "  VieDub AI v7.0 — Oracle Cloud Always Free Installer ($ARCH)"
echo "=================================================================="

# 1. Open HTTP/HTTPS in Ubuntu iptables (Oracle Cloud Ubuntu blocks 80/443 by default!)
echo "[1/6] Mo cong 80 & 443 trong tuong lua may chu..."
iptables -C INPUT -p tcp --dport 80 -j ACCEPT 2>/dev/null || iptables -I INPUT 6 -p tcp --dport 80 -j ACCEPT || iptables -A INPUT -p tcp --dport 80 -j ACCEPT
iptables -C INPUT -p tcp --dport 443 -j ACCEPT 2>/dev/null || iptables -I INPUT 6 -p tcp --dport 443 -j ACCEPT || iptables -A INPUT -p tcp --dport 443 -j ACCEPT
if command -v netfilter-persistent >/dev/null 2>&1; then
  netfilter-persistent save || true
elif command -v apt-get >/dev/null 2>&1; then
  DEBIAN_FRONTEND=noninteractive apt-get update -y
  DEBIAN_FRONTEND=noninteractive apt-get install -y iptables-persistent curl git ca-certificates || true
  netfilter-persistent save || true
fi

# 2. Install Docker + Compose plugin if missing
if ! command -v docker >/dev/null 2>&1; then
  echo "[2/6] Cai dat Docker Engine..."
  curl -fsSL https://get.docker.com | sh
  systemctl enable --now docker
else
  echo "[2/6] Docker da san sang."
fi

# 3. Detect public IPv4 -> free automatic HTTPS domain via sslip.io
PUBLIC_IP="$(curl -4 -fsSL --max-time 8 https://api.ipify.org || curl -4 -fsSL --max-time 8 https://ifconfig.me || echo "")"
if [[ -z "$PUBLIC_IP" ]]; then
  echo "[!] Khong tu lay duoc IP public. Hay truyen bien moi truong PUBLIC_IP=x.x.x.x"
  exit 1
fi
DOMAIN="${CUSTOM_DOMAIN:-${PUBLIC_IP}.sslip.io}"
echo "[3/6] IP Public: $PUBLIC_IP -> Ten mien HTTPS mien phi: https://$DOMAIN"

# 4. Clone or update repository
if [[ -d "$APP_DIR/.git" ]]; then
  echo "[4/6] Cap nhat ma nguon VieDub AI tai $APP_DIR..."
  git -C "$APP_DIR" fetch --all
  git -C "$APP_DIR" reset --hard origin/main
else
  echo "[4/6] Tai ma nguon VieDub AI vao $APP_DIR..."
  mkdir -p "$APP_DIR"
  git clone --depth 1 "$REPO_URL" "$APP_DIR"
fi

cd "$APP_DIR"

# 5. Create/preserve .env, Caddyfile, and docker-compose.oracle.yml
if [[ ! -f "$APP_DIR/.env" ]]; then
  cat > "$APP_DIR/.env" <<EOF
PUBLIC_URL=https://${DOMAIN}
ALLOW_TV720=1
USE_RANGE_ACCEL=1
MAX_HLS_SESSIONS=4
HLS_SEGMENT_SECONDS=6
DEFAULT_VOICE=vi-VN-HoaiMyNeural
DEFAULT_DUCK_VOLUME=0.20
DEFAULT_VOICE_VOLUME=1.40
DEFAULT_SPEECH_SPEED=1.18
# Tuy chon key phong thu mien phi (bo dau # va dan key):
# AZURE_SPEECH_KEY=
# AZURE_SPEECH_REGION=southeastasia
# FPT_API_KEY=
# GEMINI_API_KEY=
EOF
else
  sed -i "s|^PUBLIC_URL=.*|PUBLIC_URL=https://${DOMAIN}|" "$APP_DIR/.env" || true
fi

cat > "$APP_DIR/Caddyfile" <<EOF
${DOMAIN} {
  reverse_proxy viedub:10000 {
    flush_interval -1
  }
}
EOF

cat > "$APP_DIR/docker-compose.oracle.yml" <<EOF
services:
  viedub:
    build: .
    container_name: viedub-ai
    restart: unless-stopped
    env_file: .env
    environment:
      - PORT=10000
      - ALLOW_TV720=1
      - USE_RANGE_ACCEL=1
      - MAX_HLS_SESSIONS=4
      - PUBLIC_URL=https://${DOMAIN}
    volumes:
      - ./cache:/app/cache
    ports:
      - "127.0.0.1:10000:10000"

  caddy:
    image: caddy:2-alpine
    container_name: viedub-caddy
    restart: unless-stopped
    depends_on:
      - viedub
    ports:
      - "80:80"
      - "443:443"
    volumes:
      - ./Caddyfile:/etc/caddy/Caddyfile:ro
      - caddy_data:/data
      - caddy_config:/config

volumes:
  caddy_data:
  caddy_config:
EOF

cat > "$APP_DIR/update.sh" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
cd /opt/viedub-ai
git pull origin main
docker compose -f docker-compose.oracle.yml up -d --build
echo "[OK] Da cap nhat VieDub AI len ban moi nhat!"
EOF
chmod +x "$APP_DIR/update.sh"

# 6. Build and launch!
echo "[5/6] Dang build & khoi chay Docker (lan dau ARM64 mat ~2-4 phut)..."
docker compose -f docker-compose.oracle.yml up -d --build

echo "[6/6] Cho server san sang..."
for i in $(seq 1 30); do
  if curl -fsS http://127.0.0.1:10000/api/status >/dev/null 2>&1; then
    break
  fi
  sleep 2
done

echo ""
echo "=================================================================="
echo "  THANH CONG! VieDub AI v7.0 da chay tren Oracle Cloud!"
echo "=================================================================="
echo "  - Mo tren trinh duyet TV LG / dien thoai:"
echo "      https://${DOMAIN}/tv"
echo "  - Trang cau hinh & cai vao Stremio:"
echo "      https://${DOMAIN}/configure"
echo "  - Kiem tra suc khoe server:"
echo "      https://${DOMAIN}/api/status"
echo ""
echo "  * Them key Azure Speech Free / FPT.AI Free: sudo nano ${APP_DIR}/.env"
echo "  * Cap nhat code ve sau:                    sudo bash ${APP_DIR}/update.sh"
echo "=================================================================="
