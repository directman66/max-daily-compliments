#!/usr/bin/env bash
# Первичная настройка аккаунта MAX: телефон -> SMS-код -> (пароль 2FA)
set -e
cd "$(dirname "$0")"
PY=".venv/bin/python"
if [ ! -x "$PY" ]; then
    echo "[X] Нет окружения .venv — сначала: bash 1_install.sh"
    exit 1
fi
exec "$PY" sender.py setup
