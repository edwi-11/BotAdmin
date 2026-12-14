#!/usr/bin/env bash
# Copia consistente de la base de datos SQLite (segura con el bot en marcha).
set -euo pipefail
DB=${1:-/opt/musicbot/data/musicbot.sqlite3}
OUT=${2:-/opt/musicbot/data/backup-$(date +%F).sqlite3}
sqlite3 "$DB" ".backup '$OUT'"
echo "Copia creada en $OUT"
