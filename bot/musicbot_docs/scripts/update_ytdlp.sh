#!/usr/bin/env bash
# YouTube cambia con frecuencia: mantén yt-dlp actualizado (p. ej. con un cron semanal).
set -euo pipefail
/opt/musicbot/venv/bin/pip install --upgrade yt-dlp
systemctl restart musicbot
