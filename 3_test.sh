#!/usr/bin/env bash
# Тестовая отправка получателю (интерактивно выбирается, кому)
set -e
cd "$(dirname "$0")"
PY=".venv/bin/python"
if [ ! -x "$PY" ]; then
    echo "[X] Нет окружения .venv — сначала: bash 1_install.sh"
    exit 1
fi
exec "$PY" sender.py test
