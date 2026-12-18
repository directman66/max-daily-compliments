#!/usr/bin/env bash
# Удаление systemd user timer (автоматические отправки выключаются)
set -e
cd "$(dirname "$0")"

echo "=== Удаление задачи планировщика (systemd user timer) ==="

PY=".venv/bin/python"
if [ -x "$PY" ]; then
    if "$PY" - <<'EOF'
import sender
raise SystemExit(0 if sender.uninstall_task_linux() else 1)
EOF
    then
        echo "[OK] Таймер удалён. Запустить снова: bash 4_install_task.sh"
        exit 0
    fi
fi

# окружения нет или python-путь не сработал — убираем юниты руками
SYSTEMD_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
systemctl --user disable --now max-daily-compliment.timer 2>/dev/null || true
rm -f "$SYSTEMD_DIR/max-daily-compliment.timer" "$SYSTEMD_DIR/max-daily-compliment.service"
systemctl --user daemon-reload 2>/dev/null || true
echo "[OK] Таймер удалён. Запустить снова: bash 4_install_task.sh"
