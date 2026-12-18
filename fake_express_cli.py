#!/usr/bin/env python3
"""Фальшивый express-cli для тестов send_via_express (эмулирует протокол draft)."""

import json
import os
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

args = sys.argv[1:]

# Глобальные флаги до подкоманды: --session <path>, --db <path> — принимаем
# и запоминаем (FAKE_ECHO_ARGS=1 позволяет тестам проверить, что они дошли).
GLOBAL_FLAGS: list[str] = []
while len(args) >= 2 and args[0] in ("--session", "--db"):
    GLOBAL_FLAGS += args[:2]
    args = args[2:]

SESSION_PATH = ""
for _i in range(0, len(GLOBAL_FLAGS) - 1, 2):
    if GLOBAL_FLAGS[_i] == "--session":
        SESSION_PATH = GLOBAL_FLAGS[_i + 1]

# Подкоманда args: эхо полученной командной строки (для тестов флагов).
if args[:1] == ["args"]:
    print(json.dumps({"schemaVersion": 3, "result": {"args": GLOBAL_FLAGS + args}}))
    sys.exit(0)

# draft create --chat X --body-file F
if args[:2] == ["draft", "create"]:
    body_file = args[args.index("--body-file") + 1] if "--body-file" in args else ""
    try:
        body = open(body_file, encoding="utf-8").read()
    except OSError:
        body = ""
    if "FAIL_CREATE" in body:
        print(json.dumps({"schemaVersion": 3, "error": "CHAT_NOT_FOUND"}))
        sys.exit(2)
    print(json.dumps({"schemaVersion": 3, "result": {"id": "draft-123", "hash": "abc123", "state": "draft"}}))
    sys.exit(0)

# draft show --id ID
if args[:2] == ["draft", "show"]:
    print(json.dumps({"schemaVersion": 3, "result": {"id": "draft-123", "hash": "abc123", "state": "draft"}}))
    sys.exit(0)

# draft approve --id ID --hash H
if args[:2] == ["draft", "approve"]:
    idx = args.index("--hash")
    if args[idx + 1] != "abc123":
        print(json.dumps({"schemaVersion": 3, "error": "HASH_MISMATCH"}))
        sys.exit(2)
    print(json.dumps({"schemaVersion": 3, "result": {"id": "draft-123", "state": "approved"}}))
    sys.exit(0)

# draft send --id ID
if args[:2] == ["draft", "send"]:
    import os

    if os.environ.get("FAKE_SEND_FAIL") == "1":
        print(json.dumps({"schemaVersion": 3, "error": "OUTBOX_DELIVERY_UNCERTAIN"}))
        sys.exit(2)
    state = os.environ.get("FAKE_SEND_STATE", "sent")
    print(json.dumps({"schemaVersion": 3, "result": {"id": "draft-123", "state": state}}))
    sys.exit(0)

# sync --catalog-only --mode incremental
if args[:1] == ["sync"]:
    print(json.dumps({"schemaVersion": 3, "result": {"scope": "catalog", "complete": True}}))
    sys.exit(0)

# chats
if args[:1] == ["chats"]:
    print(json.dumps({
        "schemaVersion": 3,
        "result": {
            "rows": [
                {"id": "11111111-1111-1111-1111-111111111111", "name": "Общий чат"},
                {"id": "22222222-2222-2222-2222-222222222222", "name": "Иван Петров"},
                {"id": "33333333-3333-3333-3333-333333333333", "title": "Без name"},
            ]
        },
    }))
    sys.exit(0)

# auth status
if args[:2] == ["auth", "status"]:
    print(json.dumps({"schemaVersion": 3, "result": {"authorized": True}}))
    sys.exit(0)

# auth login --qr-file F
if args[:2] == ["auth", "login"]:
    qr = args[args.index("--qr-file") + 1] if "--qr-file" in args else ""
    if qr:
        try:
            with open(qr, "wb") as f:
                f.write(b"\x89PNG\r\n\x1a\nfake-qr")
        except OSError:
            pass
    # Как настоящий CLI: прогресс-событие идёт в stderr, ошибка — в stdout.
    print(json.dumps({"event": "qr_ready", "expires": "server-controlled; scan now"}),
          file=sys.stderr)
    if os.environ.get("FAKE_LOGIN_408") == "1":
        print(json.dumps({"schemaVersion": 3, "error": "HTTP_408", "code": "HTTP_408",
                          "message": "http 408"}))
        sys.exit(2)
    if os.environ.get("FAKE_LOGIN_RESUME") == "1":
        # Эмуляция Windows-сбоя после подтверждения QR: токен уже сохранён
        # (phase=registered), но CLI упал на завершении настройки.
        if SESSION_PATH:
            with open(SESSION_PATH, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "phase": "registered",
                           "server": "https://cts.test", "accountId": "new-account",
                           "deviceId": "dev"}, f)
        print(json.dumps({"schemaVersion": 3, "error": "FILESYSTEM_ERROR"}))
        sys.exit(1)
    if os.environ.get("FAKE_LOGIN_FAIL") == "1":
        print(json.dumps({"schemaVersion": 3, "error": "SESSION_DIRECTORY_NOT_PRIVATE"}))
        sys.exit(3)
    print(json.dumps({"schemaVersion": 3, "result": {"authorized": True}}))
    sys.exit(0)

# auth resume — доводит сохранённую зарегистрированную сессию до ready
if args[:2] == ["auth", "resume"]:
    if SESSION_PATH and os.path.exists(SESSION_PATH):
        with open(SESSION_PATH, encoding="utf-8") as f:
            data = json.load(f)
        data["phase"] = "ready"
        with open(SESSION_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f)
        print(json.dumps({"schemaVersion": 3, "result": {"authenticated": True, "phase": "ready"}}))
        sys.exit(0)
    print(json.dumps({"schemaVersion": 3, "error": "LOGIN_REQUIRED"}))
    sys.exit(2)

print(json.dumps({"error": "UNKNOWN_COMMAND"}))
sys.exit(2)
