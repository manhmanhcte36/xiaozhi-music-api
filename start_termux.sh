#!/usr/bin/env bash
set -u

RENDER_HUB="${RENDER_HUB:-https://xiaozhi-music-api-lo29.onrender.com}"
PORT="${PORT:-7860}"
LOG_FILE="${TMPDIR:-/tmp}/cf_tunnel.log"

echo "=== Khoi dong Xiaozhi Media Node tren Termux ==="
pkill -f "python.*app\.py" 2>/dev/null || true
pkill -f "cloudflared tunnel" 2>/dev/null || true
sleep 1

command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock || true

cd "$(dirname "$0")"
PORT="$PORT" python app.py &
APP_PID=$!

rm -f "$LOG_FILE"
cloudflared tunnel --protocol http2 --url "http://127.0.0.1:${PORT}" >"$LOG_FILE" 2>&1 &
CF_PID=$!

cleanup() {
  kill "$APP_PID" "$CF_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

echo "Dang tao Cloudflare Tunnel (HTTP/2)..."
TUNNEL_URL=""
for _ in $(seq 1 40); do
  TUNNEL_URL=$(grep -oE 'https://[a-zA-Z0-9-]+\.trycloudflare\.com' "$LOG_FILE" | head -n 1 || true)
  if [ -n "$TUNNEL_URL" ]; then
    break
  fi
  sleep 1
done

if [ -z "$TUNNEL_URL" ]; then
  echo "Khong lay duoc link trycloudflare.com. Log:"
  tail -n 25 "$LOG_FILE"
  exit 1
fi

echo "Link tam thoi: $TUNNEL_URL"
echo "Link CO DINH:  ${RENDER_HUB}/"
echo "Link mo thang: ${RENDER_HUB}/video"

sync_url() {
  RESP=$(curl -fsS --max-time 30 -G "${RENDER_HUB}/api/video/register" --data-urlencode "url=${TUNNEL_URL}" 2>&1 || true)
  echo "[$(date +%H:%M:%S)] Dong bo Render: $RESP"
}

sync_url

# Tu dong dong bo lai moi 4 phut (giu Render thuc & khoi phuc ngay neu Render khoi dong lai)
while kill -0 "$CF_PID" 2>/dev/null && kill -0 "$APP_PID" 2>/dev/null; do
  sleep 240
  sync_url
done
