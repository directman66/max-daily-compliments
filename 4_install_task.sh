#!/usr/bin/env bash
# Установка systemd user timer: будит sender.py send каждую минуту.
# Кому реально пора — решает сам sender.py по cron-планам получателей.
set -e
cd "$(dirname "$0")"

if [ ! -x .venv/bin/python ]; then
    echo "[X] Нет окружения .venv — сначала: bash 1_install.sh"
    exit 1
fi

echo "=== Установка задачи планировщика (systemd user timer) ==="

if ! command -v systemctl >/dev/null 2>&1; then
    echo "[X] systemctl не найден — нужен Linux с systemd."
    exit 1
fi

SYSTEMD_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$SYSTEMD_DIR"

# Юниты пишет сам sender.py (кроссплатформенная логика, те же пути что и в UI)
if .venv/bin/python - <<'EOF'
import sender
raise SystemExit(0 if sender.install_task_linux() else 1)
EOF
then
    echo ""
    echo "[OK] Таймер установлен и запущен (тик каждую минуту)."
    echo "Статус:    systemctl --user status max-daily-compliment.timer"
    echo "Журнал:    journalctl --user -u max-daily-compliment.service -f"
    echo ""
    echo "Чтобы отправки работали без вашего входа в систему:"
    echo "    sudo loginctl enable-linger \$USER"
else
    echo "[X] Не удалось установить таймер — смотрите сообщение выше."
    exit 1
fi
