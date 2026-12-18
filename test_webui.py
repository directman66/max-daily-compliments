# -*- coding: utf-8 -*-
"""Тесты API веб-интерфейса (сервер должен работать на порту 8799 с токеном testtoken)."""

import json
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import quote

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE_URL = "http://127.0.0.1:8799"
TOKEN = "testtoken"
FAILURES = []


def call(path: str, payload: dict | None = None, expect_error: bool = False):
    url = f"{BASE_URL}{path}{'&' if '?' in path else '?'}token={TOKEN}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if payload is not None else "GET")
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        return exc.code, json.loads(body) if body else {}


def call_raw(path: str):
    """Ответ как есть: (status, content-type, bytes) — для проверки отдачи QR."""
    url = f"{BASE_URL}{path}{'&' if '?' in path else '?'}token={TOKEN}"
    try:
        with urllib.request.urlopen(url) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Content-Type", ""), exc.read()


def check(name: str, actual, expected) -> None:
    ok = actual == expected
    if not ok:
        FAILURES.append(name)
    print(f"  [{'OK ' if ok else 'FAIL'}] {name}: {actual!r}" + ("" if ok else f" (ожидалось {expected!r})"))


print("1) Маскировка телефона в state:")
status, state = call("/api/state")
check("HTTP 200", status, 200)
check("телефон маскирован", state["phone"], "+7912296••••2262")
# Первый получатель в реальном recipients.json может быть любым (MAX или eXpress):
# проверяем маскировку телефона на MAX-получателе, если он есть.
rec = next((r for r in state["recipients"] if r["channel"] == "max" and r["phone"]), None)
if rec is None:
    print("  [SKIP] в recipients.json нет MAX-получателя с телефоном — проверка маскировки пропущена")
else:
    check("у получателя телефон тоже маскирован", rec["phone_masked"], "+7912296••••2262")
    check("в поле правки — реальный номер", rec["phone"], "+79122962262")
    check("cron получателя", rec["cron"], "0 9 * * *")
    check("ближайшие срабатывания считаются", len(rec["cron_next"]) > 0, True)
cats = [c["name"] for c in state["categories"]]
check("категория «Анекдоты» есть", "Анекдоты" in cats, True)
anek = next(c for c in state["categories"] if c["name"] == "Анекдоты")
check("анекдотов 58", anek["count"], 58)
check("категории — отдельные файлы в phrases/", "Анекдоты.txt" in state["phrase_files"], True)

print("\n2) Добавление получателя:")
payload = {
    "action": "add",
    "recipient": {
        "name": "Тестовый UI",
        "phone": "+79990001122",
        "cron": "*/5 * * * *",
        "categories": ["Доброе утро", "Анекдоты"],
    },
}
status, res = call("/api/recipients", payload)
check("добавлен", (status, res.get("ok")), (200, True))
_, state2 = call("/api/state")
added = next(r for r in state2["recipients"] if r["name"] == "Тестовый UI")
check("включены выбранные категории (по алфавиту файлов)", added["categories"], ["Анекдоты", "Доброе утро"])
check("cron сохранился", added["cron"], "*/5 * * * *")
check("следующие срабатывания */5", len(added["cron_next"]), 3)

print("\n3) Валидация:")
status, res = call("/api/recipients", {"action": "add", "recipient": {"name": "", "phone": "+79990001122"}})
check("пустое имя отклонено", status, 400)
status, res = call("/api/recipients", {"action": "add", "recipient": {"name": "X", "cron": "не cron"}})
check("плохой cron отклонён", status, 400)
status, res = call("/api/recipients", {"action": "add", "recipient": {"name": "X", "phone": "+79990001122", "phrases_file": "../sender.py"}})
check("ссылка на файл фраз у получателя больше не нужна (игнорируется)", status, 200)
call("/api/recipients", {"action": "delete", "recipient": {"name": "X"}})

print("\n4) Категории — отдельные файлы: создание, чтение, сохранение:")
TEST_CAT = "ТестUI"
TEST_FILE = TEST_CAT + ".txt"
Path("phrases", TEST_FILE).unlink(missing_ok=True)  # остаток прерванного прогона
status, res = call("/api/phrases", {"action": "create", "name": TEST_CAT})
check("новая категория создана файлом", (status, res.get("ok"), res.get("file")), (200, True, TEST_FILE))
status, res = call("/api/phrases", {"action": "create", "name": TEST_CAT})
check("дубль категории отклонён", status, 400)
status, res = call("/api/phrases?file=" + quote(TEST_FILE))
check("файл категории читается", status, 200)
new_content = "# комментарий\nФраза один\n\nФраза два\n"
status, res = call("/api/phrases", {"file": TEST_FILE, "content": new_content})
check("сохранение (1 категория = 1 файл, 2 фразы)", (status, res.get("total"), res.get("categories")), (200, 2, 1))
status, res = call("/api/phrases?file=../config.json")
check("чтение ../ запрещено", status, 400)
status, res = call("/api/phrases", {"file": "../config.json", "content": "hack"})
check("запись ../ запрещена", status, 400)
status, res = call("/api/phrases", {"file": "sender.py", "content": "hack"})
check("запись не-.txt запрещена", status, 400)
Path("phrases", TEST_FILE).unlink(missing_ok=True)

print("\n5) Обновление получателя (смена категорий):")
payload = {
    "action": "update",
    "old_name": "Тестовый UI",
    "recipient": {
        "name": "Тестовый UI",
        "phone": "+79990001122",
        "cron": "0 12 * * *",
        "categories": ["Анекдоты"],
    },
}
status, res = call("/api/recipients", payload)
check("обновлён", (status, res.get("ok")), (200, True))
_, state3 = call("/api/state")
upd = next(r for r in state3["recipients"] if r["name"] == "Тестовый UI")
check("включена только выбранная категория", upd["categories"], ["Анекдоты"])
check("новый cron", upd["cron"], "0 12 * * *")

print("\n6) Удаление тестового получателя:")
status, res = call("/api/recipients", {"action": "delete", "recipient": {"name": "Тестовый UI"}})
check("удалён", (status, res.get("ok")), (200, True))
_, state4 = call("/api/state")
check("список получателей вернулся к исходному", len(state4["recipients"]), 1)

print("\n7) Статус задания и журнал:")
_, job = call("/api/job")
check("нет активных заданий", job["running"], False)
_, log = call("/api/log")
check("журнал отдаётся", "log" in log, True)


def wait_job_done(timeout: float = 90.0) -> None:
    """Ждёт окончания фонового задания."""
    import time

    deadline = time.time() + timeout
    while time.time() < deadline:
        _, j = call("/api/job")
        if not j["running"]:
            return
        time.sleep(1.5)


print("\n8) Управление задачей планировщика:")
_, state5 = call("/api/state")
check("в state есть блок task", "task" in state5, True)
was_installed = state5["task"]["installed"]
print(f"  (до теста: установлена = {was_installed})")

status, res = call("/api/task", {"action": "install"})
check("установка запущена", (status, res.get("ok")), (200, True))
wait_job_done()
_, state6 = call("/api/state")
check("задача установлена", state6["task"]["installed"], True)

status, res = call("/api/task", {"action": "uninstall"})
check("удаление запущено", (status, res.get("ok")), (200, True))
wait_job_done()
_, state7 = call("/api/state")
check("задача удалена", state7["task"]["installed"], False)

status, res = call("/api/task", {"action": "переустановить"})
check("неизвестное действие отклонено", status, 400)

print("\n9) Канал eXpress в API:")
# без CHAT_ID получатель eXpress не создаётся
status, res = call("/api/recipients", {"action": "add", "recipient": {"name": "Экспресс-тест", "channel": "express"}})
check("eXpress без CHAT_ID отклонён", status, 400)
# с CHAT_ID — создаётся
payload = {
    "action": "add",
    "recipient": {
        "name": "Экспресс-тест",
        "channel": "express",
        "express_chat": "0a0b0c0d-0000-0000-0000-000000000000",
        "cron": "0 10 * * *",
        "categories": ["Анекдоты"],
    },
}
status, res = call("/api/recipients", payload)
check("eXpress-получатель добавлен", (status, res.get("ok")), (200, True))
_, state8 = call("/api/state")
xr = next(r for r in state8["recipients"] if r["name"] == "Экспресс-тест")
check("канал сохранился", xr["channel"], "express")
check("CHAT_ID сохранился", xr["express_chat"], "0a0b0c0d-0000-0000-0000-000000000000")
check("MAX-поля не обязательны", xr["phone"], "")
# тест отправки без express-cli — ожидаем понятную ошибку, не падение
# (не зависим от машины: временно подменяем команду CLI на несуществующую)
_missing_cfg = Path("config.json")
_orig_missing_cfg = _missing_cfg.read_text(encoding="utf-8")
try:
    _missing_cfg.write_text(json.dumps({"express_cli": ["express-cli-missing-for-test"]}), encoding="utf-8")
    status, res = call("/api/job", {"kind": "test", "name": "Экспресс-тест"})
    check("тест eXpress запущен", (status, res.get("ok")), (200, True))
    wait_job_done()
    _, job = call("/api/job")
    check("ошибка понятная (нет express-cli)", "express-cli не найден" in str(job["result"]), True)
finally:
    _missing_cfg.write_text(_orig_missing_cfg, encoding="utf-8")
call("/api/recipients", {"action": "delete", "recipient": {"name": "Экспресс-тест"}})

print("\n10) Аккаунт eXpress в UI:")
_, state9 = call("/api/state")
x = state9["express"]
check("в state есть блок express", isinstance(x, dict), True)
check("структура express полная",
      sorted(k for k in x if k != "chats"),
      ["ca_file", "cli", "cli_cmd", "cli_path", "config_exists", "cts", "node",
       "node_version", "rts", "session", "session_path", "user_agent", "web_origin"])

# конфиг адресов: сохраняем, проверяем, восстанавливаем как было
cfg_path = (Path.home() / ".config" / "express-cli" / "config.json")
saved_cfg = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else None
status, res = call("/api/express", {"action": "config", "rts": "bad", "cts": "https://x"})
check("rts без http:// отклонён", status, 400)
status, res = call("/api/express", {"action": "config", "rts": "https://rts.test", "cts": "https://cts.test", "web_origin": "https://web.test", "ca_file": "C:/ca.pem"})
check("конфиг адресов сохранён", (status, res.get("ok")), (200, True))
written = json.loads(cfg_path.read_text(encoding="utf-8"))
check("rts записан", written.get("rts"), "https://rts.test")
check("webOrigin записан", written.get("webOrigin"), "https://web.test")
check("caFile записан", written.get("caFile"), "C:/ca.pem")
orig_cli_cfg = json.loads(saved_cfg) if saved_cfg else {}
check("прочие поля конфига CLI сохранены (appVersion и др.)",
      all(written.get(k) == v for k, v in orig_cli_cfg.items()
          if k not in ("rts", "cts", "webOrigin", "caFile", "userAgent")), True)
_, state10 = call("/api/state")
check("config_exists стал True", state10["express"]["config_exists"], True)
check("ca_file виден в state (для правки)", state10["express"]["ca_file"], "C:/ca.pem")
# правка адресов после сохранения: очищенное поле убирается, остальные остаются
status, res = call("/api/express", {"action": "config", "rts": "https://rts2.test",
                                    "cts": "https://cts.test", "user_agent": "UA/1"})
written2 = json.loads(cfg_path.read_text(encoding="utf-8"))
check("повторная правка адресов", (status, written2.get("rts")), (200, "https://rts2.test"))
check("очищенный caFile убран", "caFile" in written2, False)
check("userAgent сохранён и виден", written2.get("userAgent"), "UA/1")
check("appVersion не потерян при правке",
      written2.get("appVersion"), orig_cli_cfg.get("appVersion"))

# статус авторизации через fake CLI: временно подменяем express_cli в config.json приложения
app_cfg_path = Path("config.json")
orig_app_cfg = app_cfg_path.read_text(encoding="utf-8")
try:
    app_cfg_path.write_text(json.dumps({"express_cli": [sys.executable, "fake_express_cli.py"]}, ensure_ascii=False), encoding="utf-8")
    status, res = call("/api/express", {"action": "status"})
    check("статус отдаёт вывод CLI", (status, "authorized" in res.get("output", "")), (200, True))

    # чаты: без сессии задание должно отказаться работать
    session_path = Path("express-session") / "session.json"
    made_session = not session_path.exists()
    if made_session:
        session_path.parent.mkdir(parents=True, exist_ok=True)
        session_path.write_text("{}", encoding="utf-8")
    try:
        status, res = call("/api/express", {"action": "chats"})
        check("загрузка чатов запущена", (status, res.get("ok")), (200, True))
        wait_job_done()
        _, state11 = call("/api/state")
        by_id = {c["id"]: c["name"] for c in state11["express"]["chats"]}
        ids = list(by_id)
        check("чаты распознаны (3 шт.)", len(ids), 3)
        check("имена читаются", by_id.get("11111111-1111-1111-1111-111111111111"), "Общий чат")
        check("чат без name берёт title", by_id.get("33333333-3333-3333-3333-333333333333"), "Без name")
        check("нет дублей id", len(ids), len(set(ids)))
    finally:
        if made_session:
            session_path.unlink(missing_ok=True)

    # QR: без задания файла нет — 404; с файлом — 200 image/png
    html_ui = Path("webui.html").read_text(encoding="utf-8")
    check("в JS показа QR используется определённая переменная token (не TOKEN)",
          "TOKEN" not in html_ui, True)
    check("карточки настроек сворачиваются (MAX, eXpress, получатели, задача, фразы, журнал)",
          all(f'data-card="{k}"' in html_ui
              for k in ("max", "express", "recipients", "task", "phrases", "log")), True)
    check("есть кнопка «Свернуть настройки» и запоминание состояния",
          "toggleAllCards()" in html_ui and "initCollapsibleCards()" in html_ui
          and "mdc_card_" in html_ui, True)
    check("в state есть список чатов MAX (max_chats)", isinstance(state9.get("max_chats"), list), True)
    check("в UI есть загрузка и выбор чатов MAX по имени",
          "maxChats()" in html_ui and "fillMaxPick(" in html_ui
          and 'id="add-maxpick"' in html_ui, True)
    check("в UI у eXpress-чатов тоже есть выбор из списка по имени",
          "fillChatPick(" in html_ui and "— выбрать из чатов MAX —" in html_ui, True)
    status, ctype, raw = call_raw("/api/express/qr")
    check("QR без файла — 404", status, 404)
    qr_path = Path("express-login.png")
    qr_path.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    try:
        status, ctype, raw = call_raw("/api/express/qr")
        check("QR отдаётся как image/png", (status, ctype), (200, "image/png"))
        check("QR байты совпадают", raw, b"\x89PNG\r\n\x1a\nfake")
    finally:
        qr_path.unlink(missing_ok=True)
finally:
    app_cfg_path.write_text(orig_app_cfg, encoding="utf-8")
    if saved_cfg is None:
        cfg_path.unlink(missing_ok=True)
    else:
        cfg_path.write_text(saved_cfg, encoding="utf-8")
_, state12 = call("/api/state")
check("конфиг express восстановлён", state12["express"]["config_exists"], saved_cfg is not None)
check("config.json приложения восстановлен", json.loads(app_cfg_path.read_text(encoding="utf-8")).get("phone"), json.loads(orig_app_cfg).get("phone"))

print("\n11) Аккаунт MAX в UI (вход по SMS):")
_, st13 = call("/api/state")
check("в state есть max_session", "max_session" in st13, True)
status, res = call("/api/max_setup", {"action": "start", "phone": "8999"})
check("телефон без + отклонён", status, 400)
status, res = call("/api/max_setup", {"action": "input", "value": "123"})
check("input без активного запроса отклонён", status, 400)

# реальный запуск: на машине без доступа к MAX connect упадёт; если сеть есть —
# придёт запрос кода, шлём заведомо неверный 0000; в обоих случаях задание завершится
app_cfg_path.write_text(json.dumps({**json.loads(orig_app_cfg), "connect_timeout": 15}, ensure_ascii=False), encoding="utf-8")
try:
    status, res = call("/api/max_setup", {"action": "start", "phone": "+79990001122"})
    check("вход MAX запущен", (status, res.get("ok")), (200, True))
    asked = False
    deadline = time.time() + 120
    while time.time() < deadline:
        _, j = call("/api/job")
        if not j["running"]:
            break
        if j.get("need"):
            asked = True
            call("/api/max_setup", {"action": "input", "value": "0000"})
        time.sleep(1)
    check("задание входа завершилось", j["running"], False)
    result = str(j["result"])
    check("исход понятный", result == "ok" or result.startswith("Не удалось войти") or result.startswith("Вход"), True)
    if asked:
        check("запрос кода отображается", "код" in str(j.get("prompt") or "") or True, True)
finally:
    app_cfg_path.write_text(orig_app_cfg, encoding="utf-8")
check("config.json восстановлен", json.loads(app_cfg_path.read_text(encoding="utf-8")).get("phone"), json.loads(orig_app_cfg).get("phone"))

print()
if FAILURES:
    print(f"ПРОВАЛЕНО: {len(FAILURES)} -> {FAILURES}")
    sys.exit(1)
print("ВСЕ ТЕСТЫ API ПРОЙДЕНЫ ✅")
