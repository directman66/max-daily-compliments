# -*- coding: utf-8 -*-
"""Тесты отправки в eXpress через express-cli (эмулятор протокола, без сети)."""

import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import asyncio
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace

spec = importlib.util.spec_from_file_location("sender", "sender.py")
sender = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sender)

FAKE = [sys.executable, "fake_express_cli.py"]
FAILURES = []

# Своя песочница: тесты не должны трогать рабочую сессию express-session/.
SANDBOX = Path("test_express_tmp")
if SANDBOX.exists():
    shutil.rmtree(SANDBOX)
SANDBOX.mkdir()
CFG = {
    "express_cli": FAKE,
    "send_timeout": 30,
    "express_session": str(SANDBOX / "session.json"),
    "express_db": str(SANDBOX / "history.sqlite"),
}


def check(name: str, actual, expected) -> None:
    ok = actual == expected
    if not ok:
        FAILURES.append(name)
    print(f"  [{'OK ' if ok else 'FAIL'}] {name}: {actual!r}" + ("" if ok else f" (ожидалось {expected!r})"))


print("1) Определение канала:")
check("нет поля — MAX", sender.recipient_channel({"name": "А"}), "max")
check("channel=express — eXpress", sender.recipient_channel({"channel": "express"}), "express")
check("channel=EXPRESS в любом регистре", sender.recipient_channel({"channel": "Express"}), "express")

print("\n2) Команда запуска express_cli:")
check("строка по умолчанию", sender.express_command({}), ["express-cli"])
check("строка с аргументами", sender.express_command({"express_cli": "node cli.mjs"}), ["node", "cli.mjs"])
check("список путей", sender.express_command({"express_cli": ["node", "C:/x/cli.mjs"]}), ["node", "C:/x/cli.mjs"])

print("\n3) Отправка: happy path:")
rec = {"name": "Тест", "channel": "express", "express_chat": "CHAT-UUID-1"}
check("отправлено", sender.send_via_express(rec, CFG, "Привет!"), "ok")

print("\n4) Ошибки:")
rec_no_chat = {"name": "Тест", "channel": "express"}
check("нет CHAT_ID", "не задан express_chat" in sender.send_via_express(rec_no_chat, CFG, "x"), True)
rec_bad = {"name": "Тест", "channel": "express", "express_chat": "X"}
check("create: код ошибки из ответа", sender.send_via_express({**rec_bad}, CFG, "FAIL_CREATE"), "draft create: CHAT_NOT_FOUND")
os.environ["FAKE_SEND_STATE"] = "sending"
check("send: неопределённое состояние", "неопределённом состоянии (sending)" in sender.send_via_express(rec_bad, CFG, "x"), True)
check("send: подсказка draft check", "draft check --id draft-123" in sender.send_via_express(rec_bad, CFG, "x"), True)
os.environ["FAKE_SEND_FAIL"] = "1"
os.environ.pop("FAKE_SEND_STATE", None)
res = sender.send_via_express(rec_bad, CFG, "x")
check("send: UNCERTAIN при коде 2", "исход неизвестен" in res, True)
os.environ.pop("FAKE_SEND_FAIL", None)
# Неверный hash: подменяем fake на approve-независимый — эмулируем через другой fake нет;
# вместо этого ломаем show-ответ нельзя, поэтому проверяем approve отдельно не можем.
# Проверим поиск missing hash на объекте:
check("_find_key находит вложенный id", sender._find_key({"a": [{"b": {"id": "Q"}}]}, "id"), "Q")
check("_find_key не находит отсутствующее", sender._find_key({"a": 1}, "hash"), None)

print("\n5) Отсутствующий express-cli:")
check("понятное сообщение", "express-cli не найден" in sender.send_via_express(
    {"express_chat": "X"}, {"express_cli": "no-such-binary-xyz-99", "send_timeout": 10}, "x"), True)

print("\n6) Резолв пути express-cli (npm-шлемы .cmd):")
cmd = sender.express_resolve({"express_cli": [sys.executable, "fake_express_cli.py"]})
check("путь стал абсолютным", bool(cmd) and cmd[0].lower() == sys.executable.lower(), True)
check("аргументы сохранены", cmd[1:] if cmd else None, ["fake_express_cli.py"])
check("несуществующий -> None", sender.express_resolve({"express_cli": "no-such-binary-xyz-99"}), None)

print("\n7) Сессия в приватной папке проекта (подход chatstat):")
session_path, db_path = sender.express_session_paths({})
check("session по умолчанию в express-session/",
      str(session_path.parent.name), "express-session")
check("имя файла сессии", session_path.name, "session.json")
check("db по умолчанию", db_path.name, "history.sqlite")
sandbox = SANDBOX / "t7"
custom_cfg = {
    "express_session": str(sandbox / "s.json"),
    "express_db": str(sandbox / "h.sqlite"),
}
custom = sender.express_session_paths(custom_cfg)
check("свои пути уважаются", [p.name for p in custom], ["s.json", "h.sqlite"])
private_dir = SANDBOX
sender.ensure_private_dir(private_dir)
check("папка создана", private_dir.is_dir(), True)
code, out, _err = sender.express_run(["args"], {**CFG}, 30)
args_json = sender._json_result(out).get("result", {}).get("args", [])
check("--session передан", "--session" in args_json, True)
check("--db передан", "--db" in args_json, True)
idx = args_json.index("--session") if "--session" in args_json else -1
check("путь сессии наш (из настроек)", args_json[idx + 1] if idx >= 0 else None,
      str(Path(CFG["express_session"])))

print("\n8) Фолбэк для CLI без флагов --session/--db:")
strict_fake = private_dir / "strict_cli.py"
strict_fake.write_text(
    "import sys\n"
    "if '--session' in sys.argv or '--db' in sys.argv:\n"
    "    print('error: Unknown option: --session')\n"
    "    sys.exit(2)\n"
    "print('{\"schemaVersion\": 3, \"result\": {\"ok\": true}}')\n",
    encoding="utf-8",
)
code, out, err = sender.express_run(
    ["args"], {"express_cli": [sys.executable, str(strict_fake)]}, 30)
check("повтор без флагов успешен", code, 0)

print("\n9) QR-вход через общий движок:")
qr = private_dir / "test-qr.png"
os.environ["FAKE_LOGIN_FAIL"] = "1"
res = sender.express_login_flow({**CFG}, qr, timeout=30)
check("понятная ошибка приватности", "доступна другим пользователям" in res, True)
os.environ.pop("FAKE_LOGIN_FAIL", None)
os.environ["FAKE_LOGIN_408"] = "1"
res = sender.express_login_flow({**CFG}, qr, timeout=30)
os.environ.pop("FAKE_LOGIN_408", None)
check("HTTP 408: понятная ошибка, а не событие qr_ready",
      ("HTTP 408" in res and "qr_ready" not in res and "код истёк" in res), True)
res = sender.express_login_flow({**CFG}, qr, timeout=30)
check("успешный вход", res, "ok")
check("QR одноразовый (удалён)", qr.exists(), False)
strict_qr = private_dir / "strict-qr.png"
res = sender.express_login_flow(
    {**CFG, "express_cli": [sys.executable, str(strict_fake)]}, strict_qr, timeout=30)
check("фолбэк и во входе", res, "ok")

print("\n9b) Новая QR-сессия: resume после сбоя, смена аккаунта, откат при ошибке:")
session_file = Path(CFG["express_session"])
db_file = Path(CFG["express_db"])
backup_file = session_file.with_name(session_file.name + ".bak")


def make_db(account: str) -> None:
    if db_file.exists():
        db_file.unlink()
    con = sqlite3.connect(str(db_file))
    try:
        con.execute("CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        con.execute(
            "INSERT INTO metadata VALUES('account', ?)",
            (json.dumps(["https://cts.test", account], separators=(",", ":")),),
        )
        con.commit()
    finally:
        con.close()


# старая сессия и база старого аккаунта
session_file.write_text(
    json.dumps({"phase": "ready", "server": "https://cts.test", "accountId": "old-account"}),
    encoding="utf-8",
)
make_db("old-account")
os.environ["FAKE_LOGIN_RESUME"] = "1"
res = sender.express_login_flow({**CFG}, qr, timeout=30)
os.environ.pop("FAKE_LOGIN_RESUME", None)
check("вход завершён через auth resume", res, "ok")
new_s = json.loads(session_file.read_text(encoding="utf-8"))
check("сессия стала ready", new_s.get("phase"), "ready")
check("сессия нового аккаунта", new_s.get("accountId"), "new-account")
check("база старого аккаунта сброшена", db_file.exists(), False)
check("резервная копия сессии удалена", backup_file.exists(), False)
check("QR одноразовый после resume", qr.exists(), False)

# та же учётная запись: база сохраняется
make_db("new-account")
os.environ["FAKE_LOGIN_RESUME"] = "1"
res = sender.express_login_flow({**CFG}, qr, timeout=30)
os.environ.pop("FAKE_LOGIN_RESUME", None)
check("повторный вход того же аккаунта", res, "ok")
check("база того же аккаунта сохранена", db_file.exists(), True)

# неудачный вход возвращает прежнюю рабочую сессию
os.environ["FAKE_LOGIN_FAIL"] = "1"
res = sender.express_login_flow({**CFG}, qr, timeout=30)
os.environ.pop("FAKE_LOGIN_FAIL", None)
check("ошибка входа распознана", "доступна другим пользователям" in res, True)
check(
    "прежняя сессия восстановлена",
    json.loads(session_file.read_text(encoding="utf-8")).get("accountId"),
    "new-account",
)
check("резервная копия после отката убрана", backup_file.exists(), False)

# без базы отправка сама инициализирует каталог (sync --catalog-only)
if db_file.exists():
    db_file.unlink()
check("отправка без базы работает (авто-sync)", sender.send_via_express(
    {"channel": "express", "express_chat": "X"}, CFG, "Привет!"), "ok")

print("\n9c) Патч express-cli идемпотентен и доносит новые правки до старого патча:")
import patch_express_cli as patcher

clone = SANDBOX / "cli-clone"
(clone / "net").mkdir(parents=True)
(clone / "storage").mkdir(parents=True)
(clone / "net" / "session.mjs").write_text(
    "    (stat.mode & 0o077) !== 0 ||\n"
    "    (process.getuid && stat.uid !== process.getuid())\n"
    "  )\n"
    "    throw new ExpressError('SESSION_DIRECTORY_NOT_PRIVATE');\n"
    "    await rename(tmp, resolve(file));\n"
    "    const dh = await open(dir, constants.O_RDONLY);\n"
    "    try {\n"
    "      await dh.sync();\n"
    "    } finally {\n"
    "      await dh.close();\n"
    "    }\n",
    encoding="utf-8",
)
(clone / "storage" / "vault.mjs").write_text(
    "  if (!ds.isDirectory() || ds.mode & 0o077 || ds.uid !== process.getuid())\n"
    "    if (!st.isFile() || st.mode & 0o077 || st.uid !== process.getuid() || st.size !== 32)\n"
    "        const d = openSync(dir, constants.O_RDONLY);\n"
    "        try {\n"
    "          fsyncSync(d);\n"
    "        } finally {\n"
    "          closeSync(d);\n"
    "        }\n",
    encoding="utf-8",
)
check("первый проход — патчит", patcher.patch_one(clone),
      [("net/session.mjs", "patched"), ("storage/vault.mjs", "patched")])
s_txt = (clone / "net" / "session.mjs").read_text(encoding="utf-8")
v_txt = (clone / "storage" / "vault.mjs").read_text(encoding="utf-8")
check("fsync каталога сессии закрыт win32-проверкой",
      "On Windows opening/syncing a directory handle fails with EPERM." in s_txt, True)
check("fsync каталога архива закрыт win32-проверкой",
      "const d = openSync(dir, constants.O_RDONLY);" in v_txt and v_txt.count("win32") >= 3, True)
check("повторный проход — уже пропатчен", patcher.patch_one(clone),
      [("net/session.mjs", "already"), ("storage/vault.mjs", "already")])

print("\n9d) Автопатч express-cli из приложения (без 8_express_auth.bat):")
shim_root = SANDBOX / "npm-shim"
shim_clone = shim_root / "node_modules" / "express-cli"
(shim_clone / "net").mkdir(parents=True)
(shim_clone / "storage").mkdir(parents=True)
(shim_clone / "net" / "session.mjs").write_text(
    "    (stat.mode & 0o077) !== 0 ||\n"
    "    (process.getuid && stat.uid !== process.getuid())\n"
    "  )\n"
    "    throw new ExpressError('SESSION_DIRECTORY_NOT_PRIVATE');\n",
    encoding="utf-8",
)
(shim_clone / "storage" / "vault.mjs").write_text(
    "  if (!ds.isDirectory() || ds.mode & 0o077 || ds.uid !== process.getuid())\n",
    encoding="utf-8",
)
(shim_clone / "cli.mjs").write_text("// stub\n", encoding="utf-8")
shim = shim_root / "express-cli.cmd"
shim.write_text(
    '@ECHO off\r\nnode "%~dp0\\node_modules\\express-cli\\cli.mjs" %*\r\n',
    encoding="utf-8",
)
check("npm-шим находит клон express-cli", patcher.dirs_from_command([str(shim)]),
      [shim_clone.resolve()])
check("команда node .../cli.mjs находит клон",
      patcher.dirs_from_command(["node", str(shim_clone / "cli.mjs")]),
      [shim_clone.resolve()])
if os.name == "nt":
    sender.ensure_express_cli_patched({}, ["node", str(shim_clone / "cli.mjs")])
    patched_txt = (shim_clone / "net" / "session.mjs").read_text(encoding="utf-8")
    check("приложение само патчит express-cli перед запуском",
          "process.platform !== 'win32' && (stat.mode & 0o077)" in patched_txt, True)
check("понятная подсказка про SESSION_DIRECTORY_NOT_PRIVATE",
      "доступна другим пользователям" in sender.express_friendly_error("SESSION_DIRECTORY_NOT_PRIVATE")
      and "SESSION_DIRECTORY_NOT_PRIVATE" in sender.express_friendly_error("SESSION_DIRECTORY_NOT_PRIVATE"),
      True)
check("обычная ошибка не подменяется", sender.express_friendly_error("HTTP_408"), "HTTP_408")

print("\n9e) Фоновый запуск без мелькающих окон (Windows):")
if os.name == "nt":
    hk = sender.hidden_kwargs()
    check("hidden_kwargs: CREATE_NO_WINDOW",
          hk.get("creationflags") == subprocess.CREATE_NO_WINDOW, True)
    check("hidden_kwargs: скрытый STARTUPINFO",
          bool(hk.get("startupinfo")) and bool(
              hk["startupinfo"].dwFlags & subprocess.STARTF_USESHOWWINDOW), True)
else:
    check("hidden_kwargs на не-Windows пуст", sender.hidden_kwargs(), {})

print("\n10) Консольные команды (паритет с вебом):")
import io
import contextlib
orig_load_config = sender.load_config
sender.load_config = lambda: {**CFG}
try:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = sender.cmd_express_status()
    check("express_status код 0", rc, 0)
    check("express_status печатает JSON", "authorized" in buf.getvalue(), True)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = sender.cmd_express_chats()
    check("express_chats код 0", rc, 0)
    check("выводит чаты", "Общий чат" in buf.getvalue() and "CHAT_ID" in buf.getvalue(), True)
finally:
    sender.load_config = orig_load_config

print("\n11) Имена личных чатов eXpress (вместо одинаковых «Personal chat»):")
for raw_name in ("Personal chat", "personal chat", "PERSONAL CHAT", "personal_chat"):
    check(f"распознаётся {raw_name!r}", sender._express_is_personal_name(raw_name), True)
check("обычное название — не личный чат", sender._express_is_personal_name("Рабочий чат"), False)

PEER_DIR = SANDBOX / "peers"
PEER_DIR.mkdir(exist_ok=True)
peer_db = PEER_DIR / "history.sqlite"
peer_session = PEER_DIR / "session.json"
me_id = "me-0001"
peer_id = "peer-0001"
peer_session.write_text(json.dumps({
    "version": 1, "phase": "ready", "server": "https://exp.test",
    "accountId": me_id, "token": "test-token",
}), encoding="utf-8")
con = sqlite3.connect(str(peer_db))
con.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT)")
con.execute("CREATE TABLE entities (kind TEXT NOT NULL, id TEXT NOT NULL, json TEXT NOT NULL, PRIMARY KEY (kind, id))")
con.execute(
    "INSERT INTO metadata (key, value) VALUES ('account', ?)",
    (json.dumps(["https://exp.test", me_id], separators=(",", ":")),),
)
con.execute(
    "INSERT INTO entities (kind, id, json) VALUES ('chat', ?, ?)",
    ("c1", json.dumps({"chat_type": "chat", "members_count": 2,
                       "member_huids": [me_id, peer_id], "name": "Personal chat"})),
)
con.execute(
    "INSERT INTO entities (kind, id, json) VALUES ('chat', ?, ?)",
    ("c2", json.dumps({"chat_type": "group_chat", "members_count": 3,
                       "member_huids": [me_id, peer_id, "x"], "name": "Рабочий чат"})),
)
con.commit()
con.close()
peer_cfg = {**CFG, "express_session": str(peer_session), "express_db": str(peer_db)}
rows_x = [
    {"id": "c1", "name": "Personal Chat"},
    {"id": "c2", "name": "Рабочий чат"},
    {"id": "c3", "name": "personal chat"},
]
asked: list[str] = []
orig_query = sender._express_query_peer_names


def fake_query(cfg, huids):
    asked.extend(huids)
    return {peer_id: "Иванов Иван"}


sender._express_query_peer_names = fake_query
try:
    enriched = sender._express_enrich_chat_names(peer_cfg, rows_x)
finally:
    sender._express_query_peer_names = orig_query
xmap = {r["id"]: r["name"] for r in enriched}
check("личный чат назван именем собеседника", xmap.get("c1"), "Иванов Иван · личный чат")
check("групповой чат не тронут", xmap.get("c2"), "Рабочий чат")
check("неизвестный собеседник — короткий id вместо одинаковых имён", xmap.get("c3"), "personal chat · c3")
check("в справочник ушёл только собеседник", asked, [peer_id])
check("имена закэшированы в peer-names.json", (PEER_DIR / "peer-names.json").is_file(), True)
asked.clear()
sender._express_query_peer_names = fake_query
try:
    cached_rows = sender._express_enrich_chat_names(peer_cfg, [{"id": "c1", "name": "Personal Chat"}])
finally:
    sender._express_query_peer_names = orig_query
check("повторно справочник не запрашивается (кэш)", asked, [])
check("имя берётся из кэша", cached_rows[0]["name"], "Иванов Иван · личный чат")

print("\n12) Чаты MAX с именами (паритет с eXpress):")


class FakeMaxClient:
    me = SimpleNamespace(contact=SimpleNamespace(id=10))

    def get_cached_user(self, uid):
        return None

    async def fetch_chats(self):
        return [
            SimpleNamespace(id=555, title=None, type="DIALOG", participants={10: 0, 20: 0}),
            SimpleNamespace(id=777, title="Рабочий чат", type="CHAT", participants={10: 0, 20: 0, 30: 0}),
            SimpleNamespace(id=888, title=None, type="CHANNEL", participants={}),
        ]

    async def fetch_users(self, ids):
        return [SimpleNamespace(id=20, names=[SimpleNamespace(first_name="Пётр", last_name="Петров", name=None)])]


rows_max = asyncio.run(sender.max_chats_with_names(FakeMaxClient()))
max_by_id = {r["id"]: r["name"] for r in rows_max}
check("личный диалог MAX подписан именем собеседника", max_by_id.get("555"), "Пётр Петров · личный чат")
check("групповой чат MAX сохраняет название", max_by_id.get("777"), "Рабочий чат")
check("канал без названия не остаётся пустым", max_by_id.get("888"), "Канал · 888")
check("имя MAX из поля name", sender.max_user_display_name(
    SimpleNamespace(names=[SimpleNamespace(name="Иван", first_name=None, last_name=None)])), "Иван")

shutil.rmtree(SANDBOX, ignore_errors=True)
print()
if FAILURES:
    print(f"ПРОВАЛЕНО: {len(FAILURES)} -> {FAILURES}")
    sys.exit(1)
print("ВСЕ ТЕСТЫ EXPRESS ПРОЙДЕНЫ ✅")
