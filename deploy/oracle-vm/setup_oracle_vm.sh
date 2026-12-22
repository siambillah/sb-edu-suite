#!/usr/bin/env bash
set -euo pipefail

# Oracle Cloud VM (Ubuntu/Debian) - Live Production Setup for SB Result App
# Keeps persistent DB & uploads outside the git repo (/opt/sb-result-app-data)
# Binds gunicorn to 127.0.0.1:5000 for Cloudflare Tunnel (cloudflared)

APP_DIR="${APP_DIR:-/opt/sb-result-app}"
DATA_DIR="${DATA_DIR:-/opt/sb-result-app-data}"
SERVICE_NAME="sb-result-app"
RUN_USER="${SUDO_USER:-$USER}"

echo "=== [1/5] Installing Python venv & dependencies ==="
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip git

echo "=== [2/5] Preparing data directory: $DATA_DIR ==="
sudo mkdir -p "$DATA_DIR/uploads"
sudo chown -R "$RUN_USER":"$RUN_USER" "$DATA_DIR"

echo "=== [3/5] Setting up Python virtualenv & requirements ==="
cd "$APP_DIR"
if [ ! -d ".venv" ]; then
    python3 -m venv .venv
fi
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

SECRET_FILE="$DATA_DIR/.secret_key"
if [ ! -f "$SECRET_FILE" ]; then
    .venv/bin/python -c "import secrets; print(secrets.token_hex(32))" > "$SECRET_FILE"
    chmod 600 "$SECRET_FILE"
fi
SB_SECRET_KEY="$(cat "$SECRET_FILE")"

echo "=== [4/5] Creating systemd service: $SERVICE_NAME ==="
sudo tee "/etc/systemd/system/${SERVICE_NAME}.service" > /dev/null <<EOF
[Unit]
Description=SB Result App (Gunicorn for Cloudflare Tunnel)
After=network.target

[Service]
User=${RUN_USER}
WorkingDirectory=${APP_DIR}
Environment="SB_DATA_DIR=${DATA_DIR}"
Environment="SB_SECRET_KEY=${SB_SECRET_KEY}"
ExecStart=${APP_DIR}/.venv/bin/gunicorn -w 2 --threads 4 -b 127.0.0.1:5000 --timeout 120 run:app
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

echo "=== [5/5] Starting $SERVICE_NAME ==="
sudo systemctl daemon-reload
sudo systemctl enable "$SERVICE_NAME"
sudo systemctl restart "$SERVICE_NAME"
sudo systemctl status "$SERVICE_NAME" --no-pager

echo ""
echo "✅ App is running on http://127.0.0.1:5000 (Data dir: $DATA_DIR)"
echo "👉 Next: Point Cloudflare Tunnel (cloudflared) to http://localhost:5000"
