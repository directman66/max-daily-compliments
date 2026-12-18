# -*- coding: utf-8 -*-
"""Локальный веб-интерфейс для max-daily-compliments.

Запуск: python webui.py  (или 7_webui.bat)
Открывает страницу http://127.0.0.1:8765/?token=... только на этом компьютере.
Доступ защищён токеном в адресе; наружу (в интернет) сервер не выходит.

Возможности:
- список получателей: телефон, chat_id, cron (+ ближайшие срабатывания), категории;
- добавление / редактирование / удаление получателей;
- выбор категорий фраз (в том числе нескольких);
- редактирование файлов фраз прямо в браузере;
- тестовая отправка и полный цикл отправки «Отправить сейчас»;
- просмотр хвоста журнала sender.log.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BASE = Path(__file__).resolve().parent

_spec = importlib.util.spec_from_file_location("sender", BASE / "sender.py")
sender = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sender)

HOST = "127.0.0.1"
PORT = int(os.environ.get("WEBUI_PORT", "8765"))
TOKEN = os.environ.get("WEBUI_TOKEN") or secrets.token_urlsafe(16)

# Имя файла категории внутри папки phrases/: без путей и запрещённых символов
PHRASE_FILE_RE = re.compile(r'^[^/\\:*?"<>|\x00-\x1f]+\.txt$', re.IGNORECASE)
LOG_LINES = 120


# ------------------------------- работа с данными ------------------------------

def mask_phone(phone: str) -> str:
    phone = str(phone or "")
    if len(phone) < 7:
        return phone
    return phone[: len(phone) - 4] + "••••" + phone[-4:]


def cron_next_runs(expr: str, n: int = 3) -> list[str]:
    """Ближайшие срабатывания cron-выражения (для подсказки в интерфейсе)."""
    try:
        from croniter import croniter

        it = croniter(expr, datetime.now())
        return [it.get_next(datetime).strftime("%d.%m %H:%M") for _ in range(n)]
    except Exception:  # noqa: BLE001
        return []


def state_payload() -> dict:
    cfg = sender.load_config()
    recipients = sender.load_recipients()
    try:
        by_cat = sender.load_categories()
    except Exception:  # noqa: BLE001
        by_cat = {}
    cat_names = list(by_cat)
    view = []
    for rec in recipients:
        cron_expr = sender.effective_cron(rec, cfg)
        view.append(
            {
                "name": rec.get("name") or "",
                "channel": sender.recipient_channel(rec),
                "phone": str(rec.get("phone") or ""),
                "phone_masked": mask_phone(rec.get("phone")),
                "chat_id": rec.get("chat_id"),
                "express_chat": rec.get("express_chat") or "",
                "cron": cron_expr,
                "cron_next": cron_next_runs(cron_expr),
                # фактические включённые категории (для галочек в UI)
                "categories": sender.enabled_categories(rec, cat_names),
                "own_cron": bool(rec.get("cron")),
            }
        )
    with _max_chats_lock:
        max_chats = list(_max_chats)
    return {
        "version": sender.VERSION,
        "phone": mask_phone(cfg.get("phone")),
        "max_chats": max_chats,
        "default_cron": cfg.get("default_cron") or "",
        "default_cron_next": cron_next_runs(cfg.get("default_cron") or ""),
        "categories": [
            {"name": name, "count": len(items), "file": f"{name}.txt"}
            for name, items in by_cat.items()
        ],
        "recipients": view,
        "phrase_files": [p.name for p in sender.category_files()],
        "task": sender.task_status(),
        "max_session": (sender.SESSION_DIR / "account.db").exists(),
        "express": express_state(),
    }


def clean_recipient(data: dict) -> tuple[dict | None, str]:
    """Проверяет данные получателя из браузера. (None, причина) при ошибке."""
    name = str(data.get("name") or "").strip()
    channel = "express" if str(data.get("channel") or "").strip().lower() == "express" else "max"
    phone = str(data.get("phone") or "").strip()
    try:
        chat_id = int(data.get("chat_id")) if str(data.get("chat_id") or "").strip().isdigit() else None
    except (TypeError, ValueError):
        chat_id = None
    express_chat = str(data.get("express_chat") or "").strip()
    cron_expr = str(data.get("cron") or "").strip()
    categories = data.get("categories")

    if not name or len(name) > 80:
        return None, "Имя обязательно (до 80 символов)."
    if channel == "express":
        if not express_chat:
            return None, "Для eXpress обязателен CHAT_ID чата (см. «express-cli chats»)."
    elif not phone and chat_id is None:
        return None, "Для MAX нужен телефон или chat_id."
    if cron_expr:
        try:
            from croniter import croniter

            croniter(cron_expr, datetime.now())
        except ImportError:
            pass  # проверка на сервере с croniter; без него сохраняем как есть
        except Exception as exc:  # noqa: BLE001
            return None, f"Неверное cron-выражение: {exc}"

    rec = {
        "name": name,
        "channel": channel,
        "phone": phone,
        "chat_id": chat_id,
        "express_chat": express_chat,
        "cron": cron_expr,
    }
    if channel == "max":
        rec.pop("express_chat")
    # Категории: в интерфейсе — список включённых; в recipients.json храним
    # только отключённые (disabled_categories), чтобы новые категории
    # автоматически включались всем, у кого нет явного запрета.
    if isinstance(categories, list):
        available = list(sender.load_categories())
        enabled = {str(c).strip() for c in categories if str(c).strip()}
        disabled = [c for c in available if c not in enabled]
        if disabled:
            rec["disabled_categories"] = disabled
    return rec, ""


# ------------------------------ фоновые задания --------------------------------

_job: dict = {
    "running": False, "kind": None, "name": None, "result": None, "started": "",
    "need": None, "prompt": "",
}
_job_lock = threading.Lock()


# --------------------------- аккаунт eXpress (express-cli) ----------------------

EXPRESS_CFG_PATH = Path.home() / ".config" / "express-cli" / "config.json"
EXPRESS_QR_PATH = BASE / "express-login.png"  # рядом с проектом, открываем из UI

_express_chats: list[dict] = []
_express_lock = threading.Lock()


def express_cli_found() -> bool:
    return sender.express_resolve(sender.load_config()) is not None


def node_version() -> str:
    try:
        result = subprocess.run(
            ["node", "--version"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=10,
            **sender.hidden_kwargs(),
        )
        return (result.stdout or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def express_state() -> dict:
    """Что видит UI: окружение, конфиг, сессия, загруженные чаты."""
    cfg: dict = {}
    if EXPRESS_CFG_PATH.exists():
        try:
            loaded = json.loads(EXPRESS_CFG_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg = loaded
        except (json.JSONDecodeError, OSError):
            cfg = {}
    with _express_lock:
        chats = list(_express_chats)
    cli_cmd = sender.express_command(sender.load_config())
    session_path, _db_path = sender.express_session_paths(sender.load_config())
    return {
        "node": shutil.which("node") is not None,
        "node_version": node_version(),
        "cli": express_cli_found(),
        "cli_path": (sender.express_resolve(sender.load_config()) or [""])[0],
        "cli_cmd": " ".join(cli_cmd),
        "config_exists": EXPRESS_CFG_PATH.exists(),
        "rts": cfg.get("rts") or "",
        "cts": cfg.get("cts") or "",
        "web_origin": cfg.get("webOrigin") or "",
        "ca_file": cfg.get("caFile") or "",
        "user_agent": cfg.get("userAgent") or "",
        "session": session_path.exists(),
        "session_path": str(session_path),
        "chats": chats,
    }


def save_express_config(data: dict) -> str:
    """Пишет ~/.config/express-cli/config.json. Возвращает "" или текст ошибки.

    Правка адресов не затирает прочие поля конфига CLI (appVersion,
    authDevice, platformPackageId и т.п.) — они сохраняются как были.
    Очищенное поле (webOrigin/caFile/userAgent) убирается из файла.
    """
    rts = str(data.get("rts") or "").strip()
    cts = str(data.get("cts") or "").strip()
    web = str(data.get("web_origin") or "").strip()
    ca_file = str(data.get("ca_file") or "").strip()
    user_agent = str(data.get("user_agent") or "").strip()
    if not rts or not rts.startswith(("http://", "https://")):
        return "RTS URL обязателен и должен начинаться с http(s)://"
    if not cts or not cts.startswith(("http://", "https://")):
        return "CTS URL обязателен и должен начинаться с http(s)://"
    if web and not web.startswith(("http://", "https://")):
        return "webOrigin должен начинаться с http(s)://"
    payload: dict = {}
    if EXPRESS_CFG_PATH.exists():
        try:
            loaded = json.loads(EXPRESS_CFG_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                payload = loaded
        except (json.JSONDecodeError, OSError):
            payload = {}
    payload["rts"] = rts
    payload["cts"] = cts
    for key, value in (
        ("webOrigin", web), ("caFile", ca_file), ("userAgent", user_agent),
    ):
        if value:
            payload[key] = value
        else:
            payload.pop(key, None)
    EXPRESS_CFG_PATH.parent.mkdir(parents=True, exist_ok=True)
    EXPRESS_CFG_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return ""


def express_status_text() -> str:
    code, out, err = sender.express_run(["auth", "status"], sender.load_config(), 30.0)
    text = (out or err or "").strip()
    if code != 0:
        return f"Ошибка (код {code}): {text[:500] or 'без подробностей'}"
    return text[:2000] or "(пустой ответ)"


def express_login_job() -> str:
    """Фоновый вход по QR через общий движок (как python sender.py express_login)."""
    if not express_cli_found():
        return (
            "express-cli не найден — установите (Node 24+, npm link), см. 8_express_auth.bat"
        )
    if not EXPRESS_CFG_PATH.exists():
        return "Сначала сохраните адреса серверов (RTS/CTS) выше на странице."
    return sender.express_login_flow(sender.load_config(), EXPRESS_QR_PATH)


def express_import_job() -> str:
    """Импорт сессии из ONYX desktop (Windows) через общий движок sender.py."""
    if not express_cli_found():
        return (
            "express-cli не найден — установите (Node 24+, npm link), см. 8_express_auth.bat"
        )
    if not EXPRESS_CFG_PATH.exists():
        return "Сначала сохраните адреса серверов (RTS/CTS) выше на странице."
    return sender.express_import_flow(sender.load_config())


def express_chats_job() -> str:
    """Синхронизирует каталог чатов и запоминает список для выбора CHAT_ID."""
    if not express_cli_found():
        return "express-cli не найден — установите (Node 24+, npm link)."
    session_path, _ = sender.express_session_paths(sender.load_config())
    if not session_path.exists():
        return "Сессии нет — сначала выполните вход по QR на этой странице."
    try:
        rows = sender.express_chats_list(sender.load_config())
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        return f"Не удалось получить чаты: {exc}"
    if not rows:
        return "Список чатов пуст — похоже, каталог ещё не синхронизирован."
    with _express_lock:
        _express_chats.clear()
        _express_chats.extend(rows)
    return "ok"


# --------------------------- аккаунт MAX (вход по SMS/2FA) ----------------------

MAX_CODE_WAIT = 300.0  # сколько ждём SMS-код / пароль 2FA в UI

_max_chats: list[dict] = []
_max_chats_lock = threading.Lock()


def max_chats_job() -> str:
    """Загружает список чатов MAX с именами (для выбора chat_id в UI)."""
    cfg = sender.load_config()
    if not (sender.SESSION_DIR / "account.db").exists():
        return "Сессии MAX нет — сначала выполните вход в MAX на этой странице."
    if not cfg.get("phone"):
        return "Не указан телефон аккаунта MAX — выполните вход в MAX."

    async def go() -> list[dict[str, str]]:
        client = sender.build_client(cfg)
        try:
            await asyncio.wait_for(client.connect(), timeout=float(cfg["connect_timeout"]))
            return await sender.max_chats_with_names(client)
        finally:
            await sender.close_client(client)

    try:
        rows = asyncio.run(go())
    except Exception as exc:  # noqa: BLE001
        return f"Не удалось получить чаты MAX: {exc}"
    if not rows:
        return "Список чатов MAX пуст."
    with _max_chats_lock:
        _max_chats.clear()
        _max_chats.extend(rows)
    return "ok"

_ui_input: dict = {}
_ui_event = threading.Event()


class _UISmsProvider:
    """Спрашивает SMS-код не в консоли, а на странице веб-интерфейса."""

    async def get_code(self, phone: str) -> str:
        return await _ui_answer("code", f"Введите SMS-код, отправленный на {phone}")


class _UIPasswordProvider:
    """Спрашивает пароль 2FA на странице веб-интерфейса."""

    async def get_password(self, hint: str | None = None) -> str:
        tail = f" (подсказка: {hint})" if hint else ""
        return await _ui_answer("password", f"Введите пароль 2FA{tail}")


async def _ui_answer(kind: str, label: str) -> str:
    """Ждёт ответ пользователя из браузера. Кидает CancelledError при отмене."""
    loop = asyncio.get_running_loop()
    while True:
        _ui_event.clear()
        with _job_lock:
            _job["need"] = kind
            _job["prompt"] = label
        await loop.run_in_executor(None, _ui_event.wait, MAX_CODE_WAIT)
        with _job_lock:
            _ui_event.clear()
            if _ui_input.pop("cancelled", False):
                _job["need"] = None
                raise asyncio.CancelledError()
            value = _ui_input.pop("value", None)
        if value is not None:
            return str(value)
        # таймаут ожидания: спросим ещё раз; общий таймаут задания прервёт


def submit_ui_input(value: str = "", cancel: bool = False) -> str | None:
    """Ответ из браузера на запрос кода/пароля. None — принято, иначе ошибка."""
    with _job_lock:
        if not _job["running"] or not _job.get("need"):
            return "Сейчас ничего не запрашивается."
        if cancel:
            _ui_input["cancelled"] = True
        else:
            if not str(value).strip():
                return "Пустой ответ."
            _ui_input["value"] = str(value).strip()
        _job["need"] = None
        _job["prompt"] = "Проверяю…"
    _ui_event.set()
    return None


def max_login_job(phone: str) -> str:
    """Вход в MAX: телефон -> SMS-код -> (2FA) через провайдеров-вопросы в UI."""
    phone = phone.strip()
    if not re.match(r"^\+\d{7,15}$", phone):
        return "Неверный номер — нужен формат +79991234567."
    cfg = sender.load_config()
    cfg["phone"] = phone
    sender.save_config(cfg)

    async def go() -> str:
        client = sender.build_client(
            cfg, log_level="INFO",
            sms_code_provider=_UISmsProvider(), password_provider=_UIPasswordProvider(),
        )
        try:
            total = float(cfg.get("connect_timeout") or 90) + 2 * MAX_CODE_WAIT + 60
            await asyncio.wait_for(client.connect(), timeout=total)
            return "ok"
        finally:
            await sender.close_client(client)

    try:
        return asyncio.run(go())
    except asyncio.CancelledError:
        return "Вход отменён."
    except Exception as exc:  # noqa: BLE001
        return f"Не удалось войти: {exc}"


def test_send(name: str) -> str:
    cfg = sender.load_config()
    recipients = sender.load_recipients()
    rec = next(
        (r for r in recipients if str(r.get("name") or "").lower() == name.lower()), None
    )
    if rec is None:
        return "Получатель не найден."

    if sender.recipient_channel(rec) == "express":
        result = sender.send_via_express(rec, cfg, sender.TEST_TEXT)
        return "ok" if result == "ok" else f"Ошибка: {result}"

    async def go():
        client = sender.build_client(cfg)
        try:
            await asyncio.wait_for(client.connect(), timeout=float(cfg["connect_timeout"]))
            return await sender.send_text(client, cfg, rec, sender.TEST_TEXT)
        finally:
            await sender.close_client(client)

    result = asyncio.run(go())
    return "ok" if result == "ok" else f"Ошибка: {result}"


def start_job(kind: str, name: str | None = None) -> str | None:
    """Запускает фоновое задание. Возвращает текст ошибки или None."""
    with _job_lock:
        if _job["running"]:
            return "Задание уже выполняется — подождите."
        _job.update(running=True, kind=kind, name=name, result=None, need=None, prompt="",
                    started=datetime.now().strftime("%H:%M:%S"))

    def work() -> None:
        try:
            if kind == "test":
                result = test_send(name or "")
            elif kind == "send":
                code = asyncio.run(sender.cmd_send())
                result = "ok" if code == 0 else "Готово с ошибками — смотрите журнал."
            elif kind == "max_login":
                result = max_login_job(name or "")
            elif kind == "max_chats":
                result = max_chats_job()
            elif kind == "task_install":
                result = "ok" if sender.run_install_task() else (
                    "Не удалось установить задачу — попробуйте 4_install_task.bat "
                    "и посмотрите текст ошибки там."
                )
            elif kind == "task_uninstall":
                result = "ok" if sender.run_uninstall_task() else (
                    "Не удалось удалить задачу — попробуйте 5_uninstall_task.bat."
                )
            elif kind == "express_login":
                result = express_login_job()
            elif kind == "express_import":
                result = express_import_job()
            elif kind == "express_chats":
                result = express_chats_job()
            else:
                result = f"Неизвестное задание: {kind}"
        except Exception as exc:  # noqa: BLE001
            result = f"Ошибка: {exc}"
        finally:
            with _job_lock:
                _job.update(running=False, result=result)

    threading.Thread(target=work, daemon=True).start()
    return None


# --------------------------------- HTTP-сервер ---------------------------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:  # тишина в консоли
        pass

    def _reply(self, code: int, body, ctype: str = "application/json; charset=utf-8") -> None:
        raw = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _auth(self, qs: dict) -> bool:
        if qs.get("token", [""])[0] == TOKEN:
            return True
        self._reply(403, {"error": "Нет доступа: неверный токен. Откройте адрес из консоли запуска."})
        return False

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            return data if isinstance(data, dict) else {}
        except (ValueError, UnicodeDecodeError):
            return {}

    def do_GET(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        qs = parse_qs(url.query)
        if url.path == "/" and self._auth(qs):
            self._reply(200, (BASE / "webui.html").read_bytes(), "text/html; charset=utf-8")
            return
        if not url.path.startswith("/api/"):
            self._reply(404, {"error": "not found"})
            return
        if not self._auth(qs):
            return
        if url.path == "/api/state":
            self._reply(200, state_payload())
        elif url.path == "/api/express":
            self._reply(200, express_state())
        elif url.path == "/api/express/qr":
            if EXPRESS_QR_PATH.exists():
                self._reply(200, EXPRESS_QR_PATH.read_bytes(), "image/png")
            else:
                self._reply(404, {"error": "QR ещё не готов (или уже удалён)."})
        elif url.path == "/api/job":
            with _job_lock:
                self._reply(200, dict(_job))
        elif url.path == "/api/log":
            log_path = BASE / "sender.log"
            text = ""
            if log_path.exists():
                lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                text = "\n".join(lines[-LOG_LINES:])
            self._reply(200, {"log": text})
        elif url.path == "/api/phrases":
            fname = qs.get("file", [""])[0]
            path = self._phrases_file(fname)
            if path is None or not path.is_file():
                self._reply(400, {"error": "Такой категории фраз нет."})
                return
            self._reply(200, {"file": fname, "content": path.read_text(encoding="utf-8")})
        else:
            self._reply(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        qs = parse_qs(url.query)
        if not url.path.startswith("/api/") or not self._auth(qs):
            self._reply(403, {"error": "Нет доступа."})
            return
        data = self._body()

        if url.path == "/api/recipients":
            self._route_recipients(data)
        elif url.path == "/api/phrases":
            self._save_phrases(data)
        elif url.path == "/api/task":
            action = str(data.get("action") or "")
            if action not in ("install", "uninstall"):
                self._reply(400, {"error": "Действие должно быть install или uninstall."})
                return
            err = start_job("task_" + action)
            self._reply(200, {"error": err} if err else {"ok": True})
        elif url.path == "/api/max_setup":
            action = str(data.get("action") or "")
            if action == "start":
                phone = str(data.get("phone") or "")
                if not re.match(r"^\+\d{7,15}$", phone.strip()):
                    self._reply(400, {"error": "Нужен телефон в формате +79991234567."})
                    return
                err = start_job("max_login", phone.strip())
                self._reply(200, {"error": err} if err else {"ok": True})
            elif action == "input":
                err = submit_ui_input(
                    str(data.get("value") or ""), bool(data.get("cancel"))
                )
                if err:
                    self._reply(400, {"error": err})
                    return
                self._reply(200, {"ok": True})
            elif action == "chats":
                err = start_job("max_chats")
                self._reply(200, {"error": err} if err else {"ok": True})
            else:
                self._reply(400, {"error": "Действие должно быть start, input или chats."})
        elif url.path == "/api/express":
            action = str(data.get("action") or "")
            if action == "config":
                err = save_express_config(data)
                if err:
                    self._reply(400, {"error": err})
                else:
                    self._reply(200, {"ok": True})
            elif action == "status":
                if not express_cli_found():
                    self._reply(400, {"error": "express-cli не найден (Node 24+, npm link)."})
                    return
                self._reply(200, {"ok": True, "output": express_status_text()})
            elif action == "import":
                if not express_cli_found():
                    self._reply(400, {"error": "express-cli не найден (Node 24+, npm link)."})
                    return
                err = start_job("express_import")
                self._reply(200, {"error": err} if err else {"ok": True})
            elif action == "chats":
                err = start_job("express_chats")
                self._reply(200, {"error": err} if err else {"ok": True})
            else:
                self._reply(400, {"error": "Действие должно быть config, status, import или chats."})
        elif url.path == "/api/job":
            err = start_job(str(data.get("kind") or ""), str(data.get("name") or ""))
            self._reply(200, {"error": err} if err else {"ok": True})
        else:
            self._reply(404, {"error": "not found"})

    def _route_recipients(self, data: dict) -> None:
        action = str(data.get("action") or "")
        recipients = sender.load_recipients()

        if action == "delete":
            name = str((data.get("recipient") or {}).get("name") or "").strip()
            if not name:
                self._reply(400, {"error": "Нужно имя получателя."})
                return
            recipients = [r for r in recipients if str(r.get("name") or "") != name]
            sender.save_recipients(recipients)
            self._reply(200, {"ok": True})
            return

        rec, err = clean_recipient(data.get("recipient") or {})
        if err:
            self._reply(400, {"error": err})
            return
        old_name = str(data.get("old_name") or "").strip()

        if action == "add":
            if any(str(r.get("name") or "") == rec["name"] for r in recipients):
                self._reply(400, {"error": "Получатель с таким именем уже есть."})
                return
            recipients.append(rec)
        elif action == "update":
            target = next(
                (r for r in recipients if str(r.get("name") or "") == old_name), None
            )
            if target is None:
                self._reply(404, {"error": "Получатель не найден."})
                return
            if rec["name"] != old_name and any(
                str(r.get("name") or "") == rec["name"] for r in recipients
            ):
                self._reply(400, {"error": "Имя уже занято другим получателем."})
                return
            recipients[recipients.index(target)] = rec
        else:
            self._reply(400, {"error": "Неизвестное действие."})
            return

        sender.save_recipients(recipients)
        self._reply(200, {"ok": True})

    @staticmethod
    def _phrases_file(fname: str) -> Path | None:
        """Путь к файлу категории в phrases/ или None, если имя недопустимо."""
        if not PHRASE_FILE_RE.match(fname) or fname.startswith("."):
            return None
        return sender.PHRASES_DIR / fname

    def _save_phrases(self, data: dict) -> None:
        action = str(data.get("action") or "save")
        sender.PHRASES_DIR.mkdir(parents=True, exist_ok=True)
        if action == "create":
            name = sender.safe_category_name(str(data.get("name") or "").strip())
            if not str(data.get("name") or "").strip():
                self._reply(400, {"error": "Название категории не может быть пустым."})
                return
            if len(name) > 80:
                self._reply(400, {"error": "Название категории слишком длинное (до 80)."})
                return
            fname = name + ".txt"
            path = self._phrases_file(fname)
            if path is None:
                self._reply(400, {"error": "Недопустимое название категории."})
                return
            if path.exists():
                self._reply(400, {"error": "Категория с таким названием уже есть."})
                return
            path.write_text(
                f"# Категория «{name}»: одна строка — одна фраза.\n"
                "# Пустые строки и строки, начинающиеся с #, игнорируются.\n\n",
                encoding="utf-8",
            )
            self._reply(200, {"ok": True, "file": fname, "category": name})
            return
        fname = str(data.get("file") or "")
        path = self._phrases_file(fname)
        if path is None:
            self._reply(400, {"error": "Имя файла категории: <Название>.txt без путей."})
            return
        content = data.get("content")
        if not isinstance(content, str):
            self._reply(400, {"error": "Нужен текст."})
            return
        path.write_text(content.replace("\r\n", "\n"), encoding="utf-8")
        try:
            total = len(sender.load_phrases_raw(path))
        except Exception as exc:  # noqa: BLE001
            self._reply(400, {"error": f"Файл сохранён, но не читается: {exc}"})
            return
        self._reply(200, {"ok": True, "total": total, "categories": 1})


def main() -> int:
    sender.ensure_console_streams()
    # Журнал — тот же sender.log, что пишет sender.py: вызовы express-cli,
    # отправки и ошибки видны и на вкладке журнала в веб-интерфейсе.
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.FileHandler(sender.LOG_PATH, encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )
    print(f"sender.py {sender.VERSION} | веб-интерфейс")
    url = f"http://{HOST}:{PORT}/?token={TOKEN}"
    print(f"Открываю {url}")
    print("Останов: Ctrl+C (окно можно закрыть)")
    if os.environ.get("WEBUI_NO_BROWSER") != "1":
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
    except KeyboardInterrupt:
        print("\nОстановлено.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
