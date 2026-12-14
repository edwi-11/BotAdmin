#!/usr/bin/env bash
# Instalación en Ubuntu 22.04 / 24.04. Ejecutar como root (sudo) desde la raíz del proyecto.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "Ejecuta este script con sudo." >&2
  exit 1
fi

APP_DIR=/opt/musicbot
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

apt-get update
apt-get install -y python3 python3-venv python3-pip ffmpeg sqlite3

id -u musicbot >/dev/null 2>&1 || useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin musicbot

mkdir -p "$APP_DIR"
cp -r "$SRC_DIR/musicbot" "$SRC_DIR/requirements.txt" "$APP_DIR/"
mkdir -p "$APP_DIR/data" "$APP_DIR/tmp"
[[ -f "$APP_DIR/.env" ]] || cp "$SRC_DIR/.env.example" "$APP_DIR/.env"

python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install --upgrade pip
"$APP_DIR/venv/bin/pip" install -r "$APP_DIR/requirements.txt"

chown -R musicbot:musicbot "$APP_DIR"
chmod 600 "$APP_DIR/.env"

install -m 644 "$SRC_DIR/deploy/musicbot.service" /etc/systemd/system/musicbot.service
systemctl daemon-reload

cat <<EOF

Instalación completada.
1) Edita $APP_DIR/.env (token de Telegram, claves de Last.fm).
2) Arranca:  sudo systemctl enable --now musicbot
3) Logs:     journalctl -u musicbot -f
EOF
