#!/usr/bin/env bash
# Установка окружения: виртуальное окружение + библиотеки
set -e
cd "$(dirname "$0")"

echo "=== Установка окружения (max-daily-compliments) ==="

if ! command -v python3 >/dev/null 2>&1; then
    echo "[X] python3 не найден. Установите:"
    echo "    sudo apt update && sudo apt install -y python3 python3-venv python3-pip"
    exit 1
fi

if [ ! -d .venv ]; then
    echo "Создаю виртуальное окружение .venv..."
    python3 -m venv .venv || {
        echo "[X] Не удалось создать venv. Нужен пакет python3-venv:"
        echo "    sudo apt install -y python3-venv"
        exit 1
    }
fi

echo "Устанавливаю библиотеки (maxapi-python, croniter)..."
.venv/bin/pip install --upgrade pip -q
.venv/bin/pip install -U maxapi-python croniter

echo ""
echo "[OK] Окружение готово."
echo "Дальше:  bash 2_setup.sh   — вход по SMS (аккаунт MAX)"
echo "         bash 6_configure.sh — получатели и расписания"
