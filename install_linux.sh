#!/usr/bin/env bash
# Всё сразу: окружение + библиотеки + задача планировщика (systemd user timer)
set -e
cd "$(dirname "$0")"

bash 1_install.sh
bash 4_install_task.sh

echo ""
echo "=== Готово! Осталось вручную: ==="
echo "  bash 2_setup.sh      — вход по SMS (аккаунт MAX)"
echo "  bash 6_configure.sh  — получатели и расписания"
echo "  sudo loginctl enable-linger \$USER  — работа без входа в систему"
echo "  bash 7_webui.sh      — веб-интерфейс (по желанию)"
