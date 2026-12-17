#!/usr/bin/env bash
# Установка ежедневного отправителя MAX на Debian/Ubuntu (systemd user timer).
# Запуск:  bash install_linux.sh
set -e
cd "$(dirname "$0")"
APP_DIR="$(pwd)"
SERVICE_NAME="max-daily-compliment"
UNIT_DIR="$HOME/.config/systemd/user"

echo "=== Установка MaxDailyCompliments (Linux, systemd user timer) ==="

# 1. Виртуальное окружение и библиотеки
if [ ! -d ".venv" ]; then
    echo "Создаю виртуальное окружение .venv ..."
    python3 -m venv .venv
fi
echo "Устанавливаю библиотеки (maxapi-python, croniter) ..."
.venv/bin/pip install --upgrade pip -q
.venv/bin/pip install -r requirements.txt -q

# 2. systemd user units: таймер тикает каждую минуту,
#    а sender.py сам решает, кому пора по его расписанию
mkdir -p "$UNIT_DIR"
cat > "$UNIT_DIR/$SERVICE_NAME.service" <<EOF
[Unit]
Description=Max daily compliments - sender

[Service]
Type=oneshot
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/.venv/bin/python $APP_DIR/sender.py send
EOF

cat > "$UNIT_DIR/$SERVICE_NAME.timer" <<EOF
[Unit]
Description=Wake max-daily-compliment sender (schedule filtered inside)

[Timer]
OnCalendar=*-*-* *:*:00
Persistent=true

[Install]
WantedBy=timers.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now "$SERVICE_NAME.timer"

echo ""
echo "=== Готово! ==="
echo "Таймер установлен и запущен (каждую минуту; расписание фильтрует sender.py)."
echo ""
echo "Следующие шаги:"
echo "  .venv/bin/python sender.py setup     # вход по SMS (один раз)"
echo "  .venv/bin/python sender.py config    # получатели, фразы, расписания"
echo ""
echo "Статус:  systemctl --user status $SERVICE_NAME.timer"
echo "Журнал:  journalctl --user -u $SERVICE_NAME.service -f"
echo "Чтобы работало без входа в систему:"
echo "  sudo loginctl enable-linger \$USER"
