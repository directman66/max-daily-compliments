#!/usr/bin/env bash
# Настройка аккаунта eXpress: проверка окружения, адреса серверов, вход по QR
cd "$(dirname "$0")"

echo "=== Настройка аккаунта eXpress (express-cli) ==="
echo

CFG="${XDG_CONFIG_HOME:-$HOME/.config}/express-cli/config.json"

# 1. Node.js
if ! command -v node >/dev/null 2>&1; then
    echo "[X] Node.js не найден. Установите Node.js 24+ (https://nodejs.org/)"
    echo "    или пакетным менеджером, например:"
    echo "    curl -fsSL https://deb.nodesource.com/setup_24.x | sudo -E bash - && sudo apt install -y nodejs"
    exit 1
fi
echo "[OK] Node.js $(node --version) найден."

# 2. express-cli
if ! command -v express-cli >/dev/null 2>&1; then
    echo "[X] express-cli не найден в PATH. Установите один раз:"
    echo
    echo "    git clone https://github.com/winultra/express-cli.git"
    echo "    cd express-cli"
    echo "    npm ci --ignore-scripts"
    echo "    npm link"
    echo
    echo "    Либо укажите команду в config.json проекта:"
    echo '      "express_cli": ["node", "/путь/к/express-cli/cli.mjs"]'
    exit 1
fi
echo "[OK] express-cli найден."
# Windows-only patch of POSIX permission checks; no-op on Linux/macOS
PY0=python3
command -v python3 >/dev/null 2>&1 || PY0=python
"$PY0" patch_express_cli.py || true

# 3. Адреса серверов
if [ -f "$CFG" ]; then
    echo "[OK] Конфиг уже есть, оставляю его: $CFG"
    cat "$CFG"
else
    echo
    echo "Создаю конфиг серверов. Адреса уточните у администратора eXpress —"
    echo "это те же хосты, что использует ваш веб-клиент."
    echo
    read -r -p "RTS URL    (например https://rts.example.com): " RTS
    read -r -p "CTS URL    (например https://cts.example.com): " CTS
    read -r -p "Web origin (например https://express.example.com): " WEB
    if [ -z "$RTS" ] || [ -z "$CTS" ]; then
        echo "[X] RTS и CTS обязательны."
        exit 1
    fi
    mkdir -p "$(dirname "$CFG")"
    {
        printf '{\n  "rts": "%s",\n  "cts": "%s"' "$RTS" "$CTS"
        if [ -n "$WEB" ]; then
            printf ',\n  "webOrigin": "%s"' "$WEB"
        fi
        printf '\n}\n'
    } > "$CFG"
    echo "[OK] Записан: $CFG"
    echo "     Если у компании свой центр сертификации, добавьте вручную:"
    echo '       "caFile": "/путь/к/ca.pem"'
    echo "     Если сервер отклоняет CLI до входа — добавьте \"userAgent\" и"
    echo "     \"appVersion\" (какие принимает ваш сервер, скажет администратор)."
fi
echo

# 4. Вход по QR — через общий движок sender.py (как в веб-интерфейсе).
# Сессия кладётся в express-session/ проекта, права закрываются автоматически.
echo "Запускаю вход через sender.py (общий движок с веб-интерфейсом)."
echo "QR откроется автоматически; подтвердите вход в мобильном eXpress."
echo
PY=python3
command -v python3 >/dev/null 2>&1 || PY=python
if ! "$PY" sender.py express_login; then
    echo
    echo "[X] Вход не удался — смотрите сообщения выше, исправьте и повторите."
    exit 1
fi

# 5. Проверка и список чатов
echo
echo "=== Статус входа ==="
"$PY" sender.py express_status || true
echo
echo "=== Ваши чаты (отсюда берём CHAT_ID) ==="
"$PY" sender.py express_chats || true
echo
echo "Сессия хранится в: <папка проекта>/express-session/session.json"
echo "Папку создаёт приложение с закрытым доступом. Никому не передавайте её."
echo
echo "Дальше: добавьте получателя с каналом eXpress и его CHAT_ID:"
echo "  - консоль:  bash 6_configure.sh  (на вопрос CHAT_ID нажмите Enter — покажет чаты)"
echo "  - веб:      bash 7_webui.sh      (выпадающий список «Выбрать чат»)"
