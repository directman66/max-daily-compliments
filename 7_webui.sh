#!/usr/bin/env bash
# Веб-интерфейс в браузере (адрес с токеном печатается в консоль)
set -e
cd "$(dirname "$0")"
PY=".venv/bin/python"
if [ ! -x "$PY" ]; then
    echo "[X] Нет окружения .venv — сначала: bash 1_install.sh"
    exit 1
fi
exec "$PY" webui.py
