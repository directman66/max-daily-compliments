# -*- coding: utf-8 -*-
"""
Ежедневная отправка сообщений от имени личного аккаунта.

Каналы доставки:
- MAX — через неофициальную библиотеку PyMax (pip install maxapi-python);
- eXpress (корпоративный) — через CLI-клиент winultra/express-cli
  (draft create → show → approve --hash → send).

Режимы запуска:
    python sender.py setup      — первичная настройка аккаунта MAX (SMS / 2FA)
    python sender.py config     — конфигуратор: получатели, фразы, время, задача
    python sender.py send       — рассылка всем получателям по их расписаниям
    python sender.py test [имя] — тестовая отправка выбранному получателю
    python sender.py list       — показать чаты MAX (id и названия)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import shutil
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from pymax import Client, ExtraConfig

VERSION = "v2.7"

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
RECIPIENTS_PATH = BASE_DIR / "recipients.json"
STATE_PATH = BASE_DIR / "state.json"
SESSION_DIR = BASE_DIR / "session"
LOG_PATH = BASE_DIR / "sender.log"

TEST_TEXT = "✅ Тестовое сообщение от ежедневного отправителя. Если вы это видите — всё работает!"

DEFAULT_CONFIG: dict[str, Any] = {
    "phone": "",            # номер телефона вашего аккаунта MAX, например "+79991234567"
    "default_cron": "0 9 * * *",  # cron получателя без личного расписания (каждый день в 09:00)
    "connect_timeout": 90,  # сек. на подключение и вход
    "send_timeout": 60,     # сек. на отправку одного сообщения
    "express_cli": "express-cli",  # команда запуска express-cli (можно список: ["node", "C:/express-cli/cli.mjs"])
}

logger = logging.getLogger("sender")


def hidden_kwargs() -> dict[str, Any]:
    """Аргументы subprocess, чтобы на Windows не мелькали консольные окна.

    Планировщик запускает sender.py через pythonw/pyw (без консоли), и тогда
    каждый дочерний консольный процесс (icacls, express-cli.cmd/node, npm,
    schtasks, powershell) создаёт собственное окно, которое сразу закрывается.
    CREATE_NO_WINDOW + скрытый STARTUPINFO убирают эти всплывающие окна.
    """
    if os.name != "nt":
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    return {"creationflags": subprocess.CREATE_NO_WINDOW, "startupinfo": startupinfo}


# ----------------------------- патч совместимости -----------------------------

def _apply_sticker_patch() -> str:
    """Совместимость с PyMax 2.5.0.

    MAX перестал присылать поле time у стикеров, из-за чего разбор ответа
    на вход падает с ValidationError (chats.N.lastMessage.attaches.0).
    Делаем поле необязательным — проверено на pydantic 2.14.
    """
    try:
        from pymax.types.domain.attachments.sticker import StickerAttachment

        info = StickerAttachment.model_fields.get("time")
        if info is None:
            return "не требуется (поле time исчезло из модели)"
        info.default = None
        info.default_factory = None
        info.annotation = int | None
        try:
            info.required = False  # pydantic >= 2.11
        except Exception:  # noqa: BLE001
            pass  # на старых pydantic достаточно default=None
        StickerAttachment.model_rebuild(force=True)
        return "OK"
    except Exception as exc:  # noqa: BLE001
        return f"ОШИБКА: {exc}"


try:
    PATCH_STATUS = _apply_sticker_patch()
except Exception as exc:  # noqa: BLE001
    PATCH_STATUS = f"ОШИБКА: {exc}"


# ----------------------------------- хранилища --------------------------------

DEFAULT_CONFIG_KEYS = list(DEFAULT_CONFIG)


def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            user_cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(user_cfg, dict):
                cfg.update(user_cfg)
        except (json.JSONDecodeError, OSError) as exc:
            print(f"Не удалось прочитать {CONFIG_PATH.name}: {exc}")
    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    payload = {k: cfg.get(k) for k in DEFAULT_CONFIG_KEYS}
    CONFIG_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def load_recipients() -> list[dict[str, Any]]:
    if not RECIPIENTS_PATH.exists():
        return []
    try:
        data = json.loads(RECIPIENTS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError) as exc:
        print(f"Не удалось прочитать {RECIPIENTS_PATH.name}: {exc}")
        return []


def save_recipients(recipients: list[dict[str, Any]]) -> None:
    RECIPIENTS_PATH.write_text(
        json.dumps(recipients, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def load_state() -> dict[str, Any]:
    if STATE_PATH.exists():
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def save_state(state: dict[str, Any]) -> None:
    STATE_PATH.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def state_for(state: dict[str, Any], key: str) -> dict[str, Any]:
    by = state.setdefault("by_recipient", {})
    item = by.setdefault(key, {})
    return item


def migrate_legacy_config(cfg: dict[str, Any]) -> None:
    """Старый одиночный config.json -> получатель в recipients.json."""
    phone = cfg.get("contact_phone") or ""
    chat_id = cfg.get("chat_id")
    if not phone and not chat_id:
        return
    recipients = load_recipients()
    if recipients:
        return  # уже есть — не мешаем
    recipients.append(
        {
            "name": "Получатель 1",
            "phone": phone,
            "chat_id": chat_id,
        }
    )
    save_recipients(recipients)
    logger.info("Старый конфиг перенесён в recipients.json (Получатель 1)")
    print("Обнаружен старый формат конфига — получатель перенесён в recipients.json")


# ------------------------------------- фразы ----------------------------------
# Каждая категория — отдельный файл в папке phrases/: имя файла без «.txt» —
# имя категории, внутри фразы по одной на строку (пустые строки и строки,
# начинающиеся с #, игнорируются). Файлы общие для всех получателей: у
# получателя хранится только список включённых/отключённых категорий, поэтому
# фразы нигде не дублируются и файлы переписывать не нужно.

PHRASES_DIR = BASE_DIR / "phrases"


def load_phrases_raw(path: Path) -> list[str]:
    if not path.exists():
        raise FileNotFoundError(f"Файл с фразами не найден: {path.name}")
    phrases = [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    return phrases


CATEGORY_RE = re.compile(r"^#\s*===\s*(.+?)\s*===")


def load_phrases_categorized(path: Path) -> dict[str, list[str]]:
    """Старый единый файл фраз -> «категория: фразы».

    Категория — строка вида «# === Имя категории ===». Используется только
    для автоматического переноса старого phrases.txt в папку phrases/.
    """
    if not path.exists():
        raise FileNotFoundError(f"Файл с фразами не найден: {path.name}")
    result: dict[str, list[str]] = {"Общие": []}
    current = "Общие"
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        marker = CATEGORY_RE.match(stripped)
        if marker:
            current = marker.group(1)
            result.setdefault(current, [])
            continue
        if stripped.startswith("#"):
            continue
        result[current].append(stripped)
    return {name: items for name, items in result.items() if items}


def safe_category_name(name: str) -> str:
    """Имя категории/файла без запрещённых в именах файлов символов."""
    clean = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", str(name)).strip(" .")
    return clean or "Категория"


def category_files(phrases_dir: Path | None = None) -> list[Path]:
    """Файлы категорий (*.txt) в папке phrases/, по алфавиту."""
    folder = Path(phrases_dir) if phrases_dir is not None else PHRASES_DIR
    if not folder.is_dir():
        return []
    return sorted(
        (p for p in folder.glob("*.txt") if p.is_file()),
        key=lambda p: p.stem.casefold(),
    )


def ensure_phrases_migrated(
    base_dir: Path | None = None, phrases_dir: Path | None = None
) -> bool:
    """Один раз переносит старый phrases.txt в phrases/<Категория>.txt.

    Старый единый файл после успешного переноса удаляется; точные копии
    стартового набора (phrases_<имя>.txt, созданные прежней версией) тоже
    удаляются — они дублировали общие фразы. Если в личном файле были свои
    фразы, они становятся отдельной категорией «Личное — <имя>».
    Возвращает True, если перенос выполнялся.
    """
    base = Path(base_dir) if base_dir is not None else BASE_DIR
    folder = Path(phrases_dir) if phrases_dir is not None else PHRASES_DIR
    if category_files(folder):
        return False
    legacy = base / "phrases.txt"
    if not legacy.is_file():
        return False
    try:
        by_cat = load_phrases_categorized(legacy)
    except (OSError, ValueError) as exc:
        logger.warning("Не удалось прочитать старый phrases.txt: %s", exc)
        return False
    if not by_cat:
        return False
    folder.mkdir(parents=True, exist_ok=True)
    shared: set[str] = set()
    for name, items in by_cat.items():
        title = safe_category_name(name)
        target = folder / f"{title}.txt"
        target.write_text(
            f"# Категория «{name}»: одна строка — одна фраза.\n"
            "# Пустые строки и строки, начинающиеся с #, игнорируются.\n\n"
            + "\n".join(items) + "\n",
            encoding="utf-8",
        )
        shared.update(items)
    # Личные файлы прежней версии: дубли удаляем, уникальные фразы сохраняем
    for extra in sorted(base.glob("phrases_*.txt")):
        if extra.name == "phrases.txt" or extra.stem.startswith("phrases_test"):
            continue
        try:
            items = load_phrases_raw(extra)
        except (OSError, ValueError):
            continue
        unique = [p for p in items if p not in shared]
        if not unique:
            try:
                extra.unlink()  # точная копия общего набора — дубль
            except OSError:
                pass
            continue
        tail = extra.stem[len("phrases_"):] if extra.stem.startswith("phrases_") else extra.stem
        label = safe_category_name(f"Личное — {tail}")
        target = folder / f"{label}.txt"
        if not target.exists():
            target.write_text(
                f"# Категория «{label}»: перенесено из {extra.name}.\n\n"
                + "\n".join(unique) + "\n",
                encoding="utf-8",
            )
            shared.update(unique)
    try:
        legacy.unlink()
    except OSError as exc:
        logger.warning("Старый phrases.txt не удалось удалить: %s", exc)
    logger.info("Фразы перенесены в отдельные файлы категорий: %s", folder)
    return True


def load_categories(phrases_dir: Path | None = None) -> dict[str, list[str]]:
    """Все категории: {имя категории (имя файла без .txt): [фразы]}."""
    if phrases_dir is None:
        ensure_phrases_migrated()
    result: dict[str, list[str]] = {}
    for path in category_files(phrases_dir):
        try:
            result[path.stem] = load_phrases_raw(path)
        except (OSError, ValueError) as exc:
            logger.warning("Категория %s не читается: %s", path.name, exc)
            result[path.stem] = []
    return result


def recipient_categories(rec: dict[str, Any]) -> list[str]:
    """Старый формат: явный список выбранных категорий (пусто — все)."""
    raw = rec.get("categories")
    if not isinstance(raw, list):
        return []
    return [str(item).strip() for item in raw if str(item).strip()]


def recipient_disabled(rec: dict[str, Any]) -> list[str]:
    raw = rec.get("disabled_categories")
    if not isinstance(raw, list):
        return []
    return [str(item).strip() for item in raw if str(item).strip()]


def enabled_categories(rec: dict[str, Any], available: list[str]) -> list[str]:
    """Включённые категории получателя среди доступных.

    Новый формат — disabled_categories: выключенные категории; всё остальное
    включено (новые категории автоматически доступны всем, у кого не выключены).
    Старый формат — categories (белый список); пусто/нет — все категории.
    """
    disabled = recipient_disabled(rec)
    if isinstance(rec.get("disabled_categories"), list):
        off = set(disabled)
        return [cat for cat in available if cat not in off]
    chosen = recipient_categories(rec)
    if not chosen:
        return list(available)
    return [cat for cat in chosen if cat in available]


def phrases_for_recipient(rec: dict[str, Any], phrases_dir: Path | None = None) -> list[str]:
    """Фразы получателя из общих файлов категорий по его включённым категориям."""
    by_cat = load_categories(phrases_dir)
    if not by_cat:
        raise FileNotFoundError(
            "Нет ни одной категории фраз: создайте файлы phrases/<Категория>.txt"
        )
    available = list(by_cat)
    if not isinstance(rec.get("disabled_categories"), list):
        chosen = recipient_categories(rec)
        missing = [cat for cat in chosen if cat not in by_cat]
        if missing:
            logger.warning(
                "«%s»: категорий нет в phrases/: %s", rec.get("name"), ", ".join(missing)
            )
    enabled = enabled_categories(rec, available)
    return [phrase for cat in enabled for phrase in by_cat.get(cat, [])]


def ask_categories(rec: dict[str, Any]) -> None:
    """Отключение/включение категорий фраз получателя (файлы не меняются)."""
    try:
        by_cat = load_categories()
    except (FileNotFoundError, ValueError) as exc:
        print(f"Категории фраз недоступны: {exc}")
        return
    names = list(by_cat)
    if not names:
        print("В папке phrases/ нет категорий — добавлять нечего.")
        return
    enabled = set(enabled_categories(rec, names))
    print("\nКатегории фраз (папка phrases/):")
    for i, cat in enumerate(names, 1):
        mark = "*" if cat in enabled else " "
        print(f"{mark} {i}. {cat} ({len(by_cat[cat])} шт.)")
    print("(*) — включены для этого получателя")
    raw = input(
        "Номера или названия ВКЛЮЧЁННЫХ категорий через запятую (Enter — все): "
    ).strip()
    if not raw:
        rec.pop("categories", None)
        rec.pop("disabled_categories", None)
        print("Включено: все категории.")
        return
    picked: list[str] = []
    for token in raw.replace(";", ",").split(","):
        token = token.strip()
        if token.isdigit() and 1 <= int(token) <= len(names):
            cat = names[int(token) - 1]
            if cat not in picked:
                picked.append(cat)
        elif token in names and token not in picked:
            picked.append(token)
    if not picked:
        print("Ничего не выбрано — категории не изменились.")
        return
    rec.pop("categories", None)
    disabled = [cat for cat in names if cat not in picked]
    if disabled:
        rec["disabled_categories"] = disabled
        print("Включено: " + ", ".join(picked))
        print("Отключено: " + ", ".join(disabled))
    else:
        rec.pop("disabled_categories", None)
        print("Включено: все категории.")


def pick_phrase(phrases: list[str], rstate: dict[str, Any]) -> str:
    """Следующая фраза по кругу, без повторов, пока список не кончится."""
    order = rstate.get("order")
    pos = rstate.get("pos", 0)
    valid = (
        isinstance(order, list)
        and len(order) == len(phrases)
        and all(isinstance(i, int) and 0 <= i < len(phrases) for i in order)
    )
    if not valid:
        order = list(range(len(phrases)))
        random.shuffle(order)
        pos = 0
    idx = order[pos % len(order)]
    rstate["order"] = order
    rstate["pos"] = (pos + 1) % len(order)
    return phrases[idx]


def slugify(name: str) -> str:
    slug = re.sub(r"[^\w\-]", "_", name.strip(), flags=re.UNICODE).strip("_")
    return slug or "recip"


# --------------------------------- расписания ---------------------------------

def parse_iso(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def effective_cron(rec: dict[str, Any], cfg: dict[str, Any]) -> str:
    """Cron получателя; если своего нет — cron по умолчанию из config.json."""
    return str(rec.get("cron") or cfg.get("default_cron") or "")


def cron_from_legacy(s: dict[str, Any]) -> str:
    """Преобразует старые расписания v1.x (daily/interval) в cron-выражение."""
    stype = str((s or {}).get("type") or "daily").lower()
    if stype == "interval":
        try:
            every = int((s or {}).get("every_minutes") or 60)
        except (TypeError, ValueError):
            every = 60
        if every == 60:
            return "0 * * * *"
        if 1 <= every <= 59 and 60 % every == 0:
            return f"*/{every} * * * *"
        return "0 9 * * *"
    time_str = str((s or {}).get("time") or "09:00")
    try:
        hh, mm = (int(part) for part in time_str.split(":"))
    except ValueError:
        hh, mm = 9, 0
    return f"{mm % 60} {hh % 24} * * *"


def migrate_to_cron(cfg: dict[str, Any]) -> None:
    """Получателям без cron назначает выражение из старого расписания v1.x."""
    legacy = cfg.get("schedule") or {}
    recipients = load_recipients()
    changed = False
    for rec in recipients:
        if not rec.get("cron"):
            rec["cron"] = cron_from_legacy(rec.get("schedule") or legacy)
            changed = True
            logger.info("«%s»: расписание перенесено в cron «%s»", rec.get("name"), rec["cron"])
    if changed:
        save_recipients(recipients)
    # Старые ключи расписаний v1.x больше нигде не используются — прибираем
    if "schedule" in cfg or "dedup" in cfg:
        cfg.pop("schedule", None)
        cfg.pop("dedup", None)
        save_config(cfg)


def due_for_recipient(
    rec: dict[str, Any],
    rstate: dict[str, Any],
    cfg: dict[str, Any],
    now: datetime,
) -> tuple[bool, str]:
    """Пора ли отправлять получателю по его cron-расписанию.

    Окно проверок ограничено последним запуском (last_checked), поэтому
    «догоняющий» запуск после выключенного ПК даёт одну отправку, а не залп.
    """
    expr = effective_cron(rec, cfg)
    if not expr:
        return False, "cron-расписание не задано"
    start = parse_iso(rstate.get("last_checked")) or (now - timedelta(minutes=2))
    try:
        from croniter import croniter

        it = croniter(expr, start)
        nxt = it.get_next(datetime)
    except ImportError:
        return False, "не установлена библиотека croniter — запустите 1_install.bat"
    except Exception as exc:  # noqa: BLE001
        return False, f"неверное cron-выражение: {exc}"
    return nxt <= now, f"следующее срабатывание {nxt:%d.%m %H:%M}"


# --------------------------------- подключение --------------------------------

def build_client(
    cfg: dict[str, Any],
    log_level: str = "WARNING",
    sms_code_provider: Any | None = None,
    password_provider: Any | None = None,
) -> Client:
    """Клиент MAX. Провайдеры кода/пароля нужны для неинтерактивного входа (UI)."""
    phone = cfg.get("phone")
    if not phone:
        raise ValueError(
            "В config.json не указан номер телефона (phone). Запустите: python sender.py setup"
        )
    SESSION_DIR.mkdir(exist_ok=True)
    return Client(
        phone=phone,
        work_dir=str(SESSION_DIR),
        session_name="account.db",
        extra_config=ExtraConfig(reconnect=False, log_level=log_level),
        sms_code_provider=sms_code_provider,
        password_provider=password_provider,
    )


def my_id(client: Client) -> int | None:
    me = getattr(client, "me", None)
    if me is None:
        return None
    contact = getattr(me, "contact", None)
    if contact is not None and getattr(contact, "id", None) is not None:
        return contact.id
    return getattr(me, "id", None)


async def close_client(client: Client) -> None:
    try:
        await client.close()
    except Exception:  # noqa: BLE001 - соединение могло не открыться
        pass


async def resolve_chat_id_for(client: Client, rec: dict[str, Any]) -> int | None:
    """chat_id из карточки получателя; иначе поиск по номеру телефона."""
    chat_id = rec.get("chat_id")
    if chat_id:
        return int(chat_id)
    phone = rec.get("phone")
    if not phone:
        return None
    try:
        user = await client.search_by_phone(phone)
    except Exception as exc:  # noqa: BLE001
        logger.warning("search_by_phone(%s) завершился ошибкой: %s", phone, exc)
        return None
    if user is None or getattr(user, "id", None) is None:
        return None
    me = my_id(client)
    if me is None:
        return None
    return client.get_chat_id(first_user_id=me, second_user_id=user.id)


# --------------------------------- ввод в консоль -----------------------------

def prompt(label: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    value = input(f"{label}{suffix}: ").strip()
    return value or default


def confirm(label: str, default: bool = True) -> bool:
    hint = "[Y/n]" if default else "[y/N]"
    raw = input(f"{label} {hint}: ").strip().lower()
    if not raw:
        return default
    return raw in ("y", "yes", "д", "да")


# --------------------------------- планировщик --------------------------------

def run_install_task() -> bool:
    script = BASE_DIR / "install_task.ps1"
    if not script.exists():
        print(f"Не найден {script.name}")
        return False
    result = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        **hidden_kwargs(),
    )
    return result.returncode == 0


def run_uninstall_task() -> bool:
    script = BASE_DIR / "uninstall_task.ps1"
    if not script.exists():
        print(f"Не найден {script.name}")
        return False
    result = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        **hidden_kwargs(),
    )
    return result.returncode == 0


# ----------------------------------- режимы -----------------------------------

async def cmd_setup() -> int:
    """Первичная настройка: только аккаунт, получателей добавляем в конфигураторе."""
    cfg = load_config()
    print("--- Настройка аккаунта MAX ---")
    print("Получатели настраиваются отдельно: python sender.py config\n")
    cfg["phone"] = prompt("Ваш номер телефона в MAX (например +79991234567)", cfg.get("phone", ""))
    save_config(cfg)

    print("\nПодключаюсь... При первом входе MAX пришлёт SMS-код — введите его здесь.")
    client = build_client(cfg, log_level="INFO")
    try:
        await asyncio.wait_for(client.connect(), timeout=float(cfg["connect_timeout"]))
    except Exception as exc:  # noqa: BLE001
        logger.error("Не удалось подключиться: %s", exc)
        print(f"Ошибка подключения: {exc}")
        return 1

    me = my_id(client)
    print(f"\nВход выполнен. Ваш ID: {me}")
    await close_client(client)

    recipients = load_recipients()
    print(
        f"\nГотово! Получателей: {len(recipients)}. "
        "Добавляйте их через конфигуратор: python sender.py config"
    )
    return 0


def max_user_display_name(user: Any) -> str:
    """Человекочитаемое имя пользователя MAX из user.names (Фамилия Имя и т.п.)."""
    if user is None:
        return ""
    candidates: list[str] = []
    for item in getattr(user, "names", None) or []:
        first = str(getattr(item, "first_name", None) or "").strip()
        last = str(getattr(item, "last_name", None) or "").strip()
        full = " ".join(part for part in (first, last) if part)
        if full:
            candidates.append(full)
        single = str(getattr(item, "name", None) or "").strip()
        if single:
            candidates.append(single)
    for cand in candidates:
        if " " in cand:
            return cand
    return candidates[0] if candidates else ""


async def max_chats_with_names(client: Client) -> list[dict[str, str]]:
    """Чаты MAX с именами: [{id, name}].

    У личных диалогов MAX обычно нет title — берём имя собеседника из
    участников чата (кэш пользователей и один запрос fetch_users на всех
    недостающих). Группы и каналы показываются по своим названиям.
    """
    try:
        chats = await client.fetch_chats()
    except Exception as exc:  # noqa: BLE001
        logger.warning("fetch_chats завершился ошибкой: %s", exc)
        chats = None
    if not chats:
        cached_chats = getattr(client, "chats", None) or []
        if isinstance(cached_chats, dict):
            cached_chats = list(cached_chats.values())
        chats = list(cached_chats)
    me = my_id(client)
    pending: list[dict[str, Any]] = []
    need_users: list[int] = []
    for chat in chats:
        cid = getattr(chat, "id", None)
        if cid is None:
            continue
        ctype = getattr(chat, "type", "")
        ctype = str(getattr(ctype, "value", ctype))
        title = str(getattr(chat, "title", None) or getattr(chat, "name", None) or "").strip()
        participants = getattr(chat, "participants", None) or {}
        peer: int | None = None
        if not title and isinstance(participants, dict):
            others = [int(p) for p in participants if me is None or int(p) != int(me)]
            if len(others) == 1:
                peer = others[0]
        if peer is not None and client.get_cached_user(peer) is None:
            need_users.append(peer)
        pending.append({"id": str(cid), "title": title, "type": ctype, "peer": peer})

    fetched: dict[int, str] = {}
    if need_users:
        unique_ids = list(dict.fromkeys(need_users))
        try:
            users = await client.fetch_users(unique_ids)
        except Exception as exc:  # noqa: BLE001
            logger.warning("fetch_users завершился ошибкой: %s", exc)
            users = []
        for user in users or []:
            uid = getattr(user, "id", None)
            name = max_user_display_name(user)
            if uid is not None and name:
                fetched[int(uid)] = name

    result: list[dict[str, str]] = []
    for row in pending:
        title = row["title"]
        peer = row["peer"]
        if peer is not None:
            cached_user = client.get_cached_user(peer)
            peer_name = fetched.get(peer) or max_user_display_name(cached_user)
            if peer_name:
                title = f"{peer_name} · личный чат"
            elif not title:
                title = f"Личный чат · {row['id']}"
        if not title:
            label = "Канал" if row["type"].upper() == "CHANNEL" else "Чат"
            title = f"{label} · {row['id']}"
        result.append({"id": row["id"], "name": title})
    result.sort(key=lambda r: (r["name"] or "").casefold())
    return result


async def cmd_list() -> int:
    cfg = load_config()
    client = build_client(cfg)
    try:
        await asyncio.wait_for(client.connect(), timeout=float(cfg["connect_timeout"]))
        rows = await max_chats_with_names(client)
    finally:
        await close_client(client)
    if not rows:
        print("Чаты MAX не найдены (список пуст).")
        return 1
    print("Ваши чаты MAX (значение для поля chat_id):")
    for row in rows:
        print(f"  chat_id={row['id']}  «{row['name']}»")
    return 0


def ask_max_chat(cfg: dict[str, Any]) -> str:
    """Консольный выбор chat_id MAX из списка чатов с именами (Enter — отмена)."""

    async def go() -> list[dict[str, str]]:
        client = build_client(cfg)
        try:
            await asyncio.wait_for(client.connect(), timeout=float(cfg["connect_timeout"]))
            return await max_chats_with_names(client)
        finally:
            await close_client(client)

    try:
        chats = asyncio.run(go())
    except Exception as exc:  # noqa: BLE001
        print(f"Не удалось получить список чатов MAX: {exc}")
        return ""
    if not chats:
        print("Чаты MAX не найдены.")
        return ""
    for i, chat in enumerate(chats, 1):
        print(f"{i}. {chat['name']} — {chat['id']}")
    idx = prompt("Номер чата (Enter — отмена)")
    if not idx.isdigit() or not 1 <= int(idx) <= len(chats):
        print("Отменено.")
        return ""
    return chats[int(idx) - 1]["id"]


async def send_text(client: Client, cfg: dict[str, Any], rec: dict[str, Any], text: str) -> str:
    """Отправка текста получателю. Возвращает 'ok' или текст ошибки."""
    chat_id = await resolve_chat_id_for(client, rec)
    if chat_id is None:
        return "не найден чат (нет chat_id и поиск по номеру не сработал)"
    await asyncio.wait_for(
        client.send_message(chat_id=int(chat_id), text=text),
        timeout=float(cfg["send_timeout"]),
    )
    if rec.get("chat_id") != chat_id:
        rec["chat_id"] = chat_id  # кэшируем найденный chat_id
    return "ok"


# ----------------------------------- eXpress ----------------------------------

def recipient_channel(rec: dict[str, Any]) -> str:
    """Канал доставки получателя: "max" (по умолчанию) или "express"."""
    return "express" if str(rec.get("channel") or "").strip().lower() == "express" else "max"


def express_command(cfg: dict[str, Any]) -> list[str]:
    """Команда запуска express-cli из config.json.

    Строка разбивается по пробелам (пути с пробелами задавайте списком,
    например: ["node", "C:/tools/express-cli/cli.mjs"]).
    """
    raw = cfg.get("express_cli") or "express-cli"
    if isinstance(raw, (list, tuple)):
        return [str(part) for part in raw]
    return str(raw).split()


def express_resolve(cfg: dict[str, Any]) -> list[str] | None:
    """Команда express-cli с абсолютным путём к исполняемому файлу.

    shutil.which понимает PATHEXT — находит и npm-шлемы express-cli.cmd,
    которые subprocess без расширения не запускает (WinError 2).
    """
    cmd = express_command(cfg)
    if not cmd:
        return None
    resolved = shutil.which(cmd[0])
    if resolved is None:
        return None
    return [resolved] + list(cmd[1:])


_express_patch_done: set[str] = set()


def ensure_express_cli_patched(cfg: dict[str, Any], command: list[str] | None = None) -> None:
    """На Windows патчит express-cli перед использованием (один раз на команду).

    Без патча CLI проверяет фиктивные POSIX-права (mode & 0o077) и падает с
    SESSION_DIRECTORY_NOT_PRIVATE на любой NTFS-папке. Раньше патч применялся
    только из 8_express_auth.bat; теперь веб-интерфейс и консоль делают это
    сами, в том числе если express-cli установлен отдельно (npm link / шим).
    """
    if os.name != "nt":
        return
    cmd = command or express_resolve(cfg) or express_command(cfg)
    key = " ".join(str(part) for part in cmd)
    if key in _express_patch_done:
        return
    _express_patch_done.add(key)
    try:
        import patch_express_cli as patcher
    except Exception as exc:  # noqa: BLE001
        logger.warning("patch_express_cli недоступен: %s", exc)
        return
    try:
        dirs: list[Path] = []
        seen: set[Path] = set()
        for cli_dir in patcher.candidate_dirs(cmd):
            try:
                resolved = cli_dir.resolve()
            except OSError:
                resolved = cli_dir
            if resolved in seen:
                continue
            seen.add(resolved)
            if (cli_dir / "net" / "session.mjs").is_file():
                dirs.append(cli_dir)
        if not dirs:
            logger.warning(
                "Клон express-cli не найден для автопатча (команда: %s) — "
                "если CLI ругается на SESSION_DIRECTORY_NOT_PRIVATE, проверьте путь установки",
                key,
            )
            return
        for cli_dir in dirs:
            for rel, status in patcher.patch_one(cli_dir):
                if status == "patched":
                    logger.info("express-cli пропатчен для Windows: %s", cli_dir / rel)
                elif status != "already":
                    logger.warning(
                        "express-cli: %s — формат изменился, патч не применён (%s)",
                        cli_dir / rel, status,
                    )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не удалось автоматически пропатчить express-cli: %s", exc)


EXPRESS_SESSION_DIR = BASE_DIR / "express-session"


def ensure_private_dir(path: Path) -> bool:
    """Создаёт папку, доступную только текущему пользователю.

    express-cli отказывается хранить сессию в папке, которую видят другие
    пользователи (SESSION_DIRECTORY_NOT_PRIVATE). Сессия теперь живёт внутри
    проекта, и права закрываются автоматически — вручную ничего делать не
    нужно (подход проекта chatstat: путь к сессии задаём CLI сами).
    """
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("Не удалось создать папку сессии %s: %s", path, exc)
        return False
    if os.name == "nt":
        user = os.environ.get("USERNAME") or "CurrentUser"
        try:
            result = subprocess.run(
                ["icacls", str(path), "/inheritance:r", "/grant:r",
                 f"{user}:(OI)(CI)F"],
                capture_output=True, text=True, timeout=30,
                **hidden_kwargs(),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("icacls не выполнен для %s: %s", path, exc)
            return False
        if result.returncode != 0:
            logger.warning(
                "icacls не закрыл права на %s: %s", path,
                ((result.stderr or "") + (result.stdout or "")).strip()[:200],
            )
            return False
    else:
        try:
            os.chmod(path, 0o700)
        except OSError as exc:
            logger.warning("chmod 700 не выполнен для %s: %s", path, exc)
            return False
    logger.info("Папка сессии eXpress приватна: %s", path)
    return True


def express_session_paths(cfg: dict[str, Any]) -> tuple[Path, Path]:
    """Пути сессии и базы express-cli (передаются CLI как --session/--db).

    По умолчанию — папка express-session внутри проекта. Свои пути можно
    задать в config.json ключами express_session и express_db.
    """
    session = str(cfg.get("express_session") or "").strip()
    db = str(cfg.get("express_db") or "").strip()
    session_path = Path(session).expanduser() if session \
        else EXPRESS_SESSION_DIR / "session.json"
    db_path = Path(db).expanduser() if db \
        else EXPRESS_SESSION_DIR / "history.sqlite"
    return session_path, db_path


# Так CLI старых версий ругается на незнакомые глобальные флаги
_EXPRESS_FLAG_HINTS = (
    "unknown option", "Unknown option", "UNKNOWN OPTION",
    "unknown argument", "Unexpected argument", "unexpected argument",
    "неизвестная опция", "неизвестный параметр",
)


def _express_exec(
    cmd: list[str], flags: list[str], args: list[str],
    env: dict[str, str], timeout: float,
) -> tuple[int, str, str]:
    """Один запуск express-cli с журналированием команды и ответа."""
    logger.info("express-cli → %s", " ".join([*cmd, *flags, *args]))
    try:
        completed = subprocess.run(
            cmd + flags + args,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **hidden_kwargs(),
        )
    except subprocess.TimeoutExpired:
        logger.warning("express-cli не ответил за %.0f сек: %s", timeout, args)
        raise
    out = completed.stdout or ""
    err = completed.stderr or ""
    logger.info(
        "express-cli ← код %s; stdout: %s; stderr: %s",
        completed.returncode,
        " ".join(out.split())[:400] or "(пусто)",
        " ".join(err.split())[:400] or "(пусто)",
    )
    return completed.returncode, out, err


def express_run(args: list[str], cfg: dict[str, Any], timeout: float) -> tuple[int, str, str]:
    """Запуск express-cli с перехватом вывода. Возвращает (код, stdout, stderr).

    Перед CLI ставятся глобальные флаги --session/--db (сессия в приватной
    папке приложения) и NODE_USE_SYSTEM_CA=1 (корпоративные сертификаты).
    Если CLI флаги не знает — повторяем без них, как раньше.
    Каждый вызов пишется в журнал: командная строка, код возврата, вывод —
    чтобы работу eXpress было видно в sender.log и на вкладке журнала в UI.
    """
    cmd = express_resolve(cfg)
    if cmd is None:
        logger.error("express-cli не найден в PATH (нужен Node 24+ и npm link)")
        return (
            127,
            "",
            "express-cli не найден в PATH (установите Node 24+ и npm link — "
            "см. README, раздел «Окружение»)",
        )
    ensure_express_cli_patched(cfg, cmd)
    session_path, db_path = express_session_paths(cfg)
    ensure_private_dir(session_path.parent)
    flags = ["--session", str(session_path), "--db", str(db_path)]
    env = os.environ.copy()
    # Node 22+ доверяет системному хранилищу сертификатов только с этой
    # переменной (корпоративные ЦС; подход chatstat).
    env.setdefault("NODE_USE_SYSTEM_CA", "1")
    code, out, err = _express_exec(cmd, flags, args, env, timeout)
    if code != 0 and any(hint in (out + err) for hint in _EXPRESS_FLAG_HINTS):
        logger.warning(
            "express-cli не принял --session/--db — повтор без них "
            "(сессия ляжет в путь по умолчанию)"
        )
        code, out, err = _express_exec(cmd, [], args, env, timeout)
    return code, out, err


def _json_result(stdout: str) -> dict[str, Any]:
    """Достаёт JSON-объект из вывода express-cli (прогресс идёт в stderr)."""
    start = stdout.find("{")
    if start < 0:
        return {}
    try:
        data = json.loads(stdout[start:])
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _find_key(obj: Any, key: str) -> Any:
    """Рекурсивно ищет ключ в JSON-ответе (формат ответа CLI может меняться)."""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for value in obj.values():
            found = _find_key(value, key)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_key(item, key)
            if found is not None:
                return found
    return None


def _express_error(data: dict[str, Any], err: str, code: int) -> str:
    reason = data.get("error") or data.get("code") or err.strip() or f"код выхода {code}"
    return str(reason)


def express_friendly_error(tail: str) -> str:
    """Понятная подсказка для типовых ошибок express-cli (или исходный текст)."""
    if "SESSION_DIRECTORY_NOT_PRIVATE" in tail:
        return (
            "Папка сессии доступна другим пользователям "
            "(SESSION_DIRECTORY_NOT_PRIVATE): express-cli не пропатчен под Windows. "
            "Приложение патчит его автоматически при каждом запуске; если ошибка "
            "осталась — перезапустите веб-интерфейс (7_webui.bat), при необходимости "
            "один раз выполните 8_express_auth.bat и посмотрите в sender.log, какой "
            "клон express-cli используется."
        )
    return tail


def _express_cli_error(out: str, err: str, code: int) -> str:
    """Понятная ошибка из ответа express-cli.

    CLI пишет результат (в т.ч. JSON с error/code/message) в stdout, а в stderr
    идёт прогресс в виде JSONL-событий (`{"event":"qr_ready",...}`). Раньше
    stderr имел приоритет, и вместо реальной ошибки (например, HTTP_408) в
    интерфейс попадало событие qr_ready. Теперь берём ошибку из stdout, а из
    stderr отбрасываем строки-события без error.
    """
    data = _json_result(out)
    reason = str(data.get("error") or data.get("code") or "").strip()
    if reason:
        message = str(data.get("message") or "").strip()
        if message and message.lower() not in reason.lower():
            reason += f": {message}"
        return reason
    lines: list[str] = []
    for line in err.splitlines():
        text = line.strip()
        if not text:
            continue
        if text.startswith("{"):
            try:
                event = json.loads(text)
            except ValueError:
                event = None
            if isinstance(event, dict) and "event" in event and "error" not in event:
                continue  # прогресс-событие (qr_ready и т.п.), не ошибка
        lines.append(text)
    tail = " ".join(lines).strip()
    return tail[:300] or f"код {code}"


def express_ensure_db(cfg: dict[str, Any]) -> str:
    """Создаёт history.sqlite, если её ещё нет (новая сессия/новый аккаунт).

    Без локальной базы draft create отвечает DATABASE_NOT_INITIALIZED,
    поэтому один раз синхронизируем каталог чатов. Возвращает "" или ошибку.
    """
    _, db_path = express_session_paths(cfg)
    if db_path.is_file():
        return ""
    code, out, err = express_run(["sync", "--catalog-only"], cfg, 180.0)
    if code not in (0, 3):  # 3 = операция завершилась частично, база создана
        reason = _express_error(_json_result(out), err, code)
        return f"инициализация каталога eXpress (sync --catalog-only): {reason}"
    return ""


def send_via_express(rec: dict[str, Any], cfg: dict[str, Any], text: str) -> str:
    """Отправка в eXpress по протоколу express-cli.

    Цепочка: draft create → draft show (hash) → draft approve --hash → draft send.
    Возвращает "ok" или текст ошибки. Неопределённые отправки не повторяются.
    """
    chat_id = str(rec.get("express_chat") or "").strip()
    if not chat_id:
        return "не задан express_chat — ID чата eXpress (см. «express-cli chats»)"
    timeout = float(cfg.get("send_timeout") or 60)

    fd, tmp_name = tempfile.mkstemp(prefix="express_msg_", suffix=".txt")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(text.encode("utf-8"))

        init_error = express_ensure_db(cfg)
        if init_error:
            return init_error

        # 1. Создание черновика (локально, без сети)
        code, out, err = express_run(
            ["draft", "create", "--chat", chat_id, "--body-file", str(tmp)], cfg, timeout
        )
        data = _json_result(out)
        if code != 0:
            return f"draft create: {_express_error(data, err, code)}"
        draft_id = _find_key(data.get("result") or data, "id")
        if not draft_id:
            return "draft create: не удалось определить ID черновика в ответе"

        # 2. Просмотр: берём hash показанной версии для подтверждения
        code, out, err = express_run(["draft", "show", "--id", str(draft_id)], cfg, timeout)
        data = _json_result(out)
        if code != 0:
            return f"draft show: {_express_error(data, err, code)}"
        review_hash = _find_key(data.get("result") or data, "hash")
        if not review_hash:
            return "draft show: в ответе нет hash для подтверждения"

        # 3. Подтверждение показанной версии
        code, out, err = express_run(
            ["draft", "approve", "--id", str(draft_id), "--hash", str(review_hash)],
            cfg, timeout,
        )
        if code != 0:
            data = _json_result(out)
            return f"draft approve: {_express_error(data, err, code)}"

        # 4. Отправка (серверу)
        code, out, err = express_run(["draft", "send", "--id", str(draft_id)], cfg, timeout)
        data = _json_result(out)
        state_value = str(_find_key(data.get("result") or data, "state") or "").lower()
        if code == 0:
            if state_value in ("uncertain", "sending"):
                return (
                    f"отправка в неопределённом состоянии ({state_value}) — "
                    f"проверьте вручную: draft check --id {draft_id}; "
                    "не создавайте дубликат"
                )
            return "ok"
        reason = _express_error(data, err, code)
        if state_value == "uncertain" or "UNCERTAIN" in reason.upper():
            return (
                f"draft send: {reason} — исход неизвестен, проверьте "
                f"draft check --id {draft_id}; не создавайте дубликат"
            )
        return f"draft send: {reason}"
    except FileNotFoundError:
        return (
            "express-cli не найден — установите winultra/express-cli (Node 24+), "
            "выполните npm link и проверьте, что «express-cli --version» работает, "
            "либо укажите команду в config.json (поле express_cli)"
        )
    except subprocess.TimeoutExpired:
        return "express-cli не ответил вовремя (увеличьте send_timeout)"
    finally:
        tmp.unlink(missing_ok=True)


def parse_express_chats(stdout: str) -> list[dict[str, str]]:
    """Достаёт [{id, name}] из JSON-вывода express-cli chats (формат может меняться)."""

    def collect(obj: Any, acc: list[dict[str, str]]) -> None:
        if isinstance(obj, list):
            for item in obj:
                collect(item, acc)
        elif isinstance(obj, dict):
            chat_id = obj.get("id") or obj.get("chat_id") or obj.get("chatId") \
                or obj.get("group_chat_id") or obj.get("uuid")
            if chat_id and not isinstance(obj.get("rows"), list):
                name = obj.get("name") or obj.get("title") or obj.get("display_name") \
                    or obj.get("label") or ""
                acc.append({"id": str(chat_id), "name": str(name)})
            for key in ("rows", "chats", "items", "chat_list", "result", "catalog"):
                if key in obj:
                    collect(obj[key], acc)

    acc: list[dict[str, str]] = []
    start = stdout.find("{")
    if start >= 0:
        try:
            collect(json.loads(stdout[start:]), acc)
        except ValueError:
            pass
    if not acc:  # запасной путь: JSONL — по объекту на строку
        for line in stdout.splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    collect(json.loads(line), acc)
                except ValueError:
                    continue
    seen: set[str] = set()
    unique: list[dict[str, str]] = []
    for chat in acc:
        if chat["id"] not in seen:
            seen.add(chat["id"])
            unique.append(chat)
    return unique[:500]


EXPRESS_PERSONAL_NAMES = {
    "personal chat", "personal chat ", "personal_chat", "personalchat",
    "personal", "личный чат", "личный",
}


def _express_is_personal_name(name: Any) -> bool:
    low = str(name or "").strip().lower()
    return low in EXPRESS_PERSONAL_NAMES or low.startswith("personal chat")


def _express_cli_config() -> dict[str, Any]:
    """Содержимое конфига express-cli (адреса, caFile, userAgent) или {}."""
    raw = os.environ.get("EXPRESS_CONFIG")
    if raw:
        path = Path(raw).expanduser()
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")
        path = Path(base) / "express-cli" / "config.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _express_db_chats(db_path: Path) -> dict[str, dict[str, Any]]:
    """chat_id -> данные чата из локальной базы express-cli (member_huids и т.п.)."""
    if not db_path.is_file():
        return {}
    result: dict[str, dict[str, Any]] = {}
    try:
        con = sqlite3.connect(str(db_path))
        try:
            for chat_id, raw in con.execute(
                "SELECT id, json FROM entities WHERE kind='chat'"
            ):
                try:
                    data = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if isinstance(data, dict):
                    result[str(chat_id)] = data
        finally:
            con.close()
    except Exception:  # noqa: BLE001 - база может быть занята/другого аккаунта
        return {}
    return result


def _express_query_peer_names(
    cfg: dict[str, Any], huids: list[str],
) -> dict[str, str]:
    """Имена сотрудников по huiid через CTS-справочник eXpress (как веб-клиент).

    Использует токен текущей сессии express-cli; запрос только на чтение.
    При любой сетевой ошибке возвращает то, что успело прийти ({}), чтобы
    список чатов всё равно открылся.
    """
    if not huids:
        return {}
    cli_cfg = _express_cli_config()
    session_path, _ = express_session_paths(cfg)
    session = _express_read_session(session_path)
    token = str(session.get("token") or "").strip()
    server = str(session.get("server") or "").strip().rstrip("/")
    if not token or not server:
        return {}
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": str(cli_cfg.get("userAgent") or "ExpressCLI/0.2.0"),
    }
    web_origin = str(cli_cfg.get("webOrigin") or "").strip().rstrip("/")
    if web_origin:
        headers["Origin"] = web_origin
        headers["Referer"] = web_origin + "/"
    ca_file = str(cli_cfg.get("caFile") or "").strip()
    try:
        context = ssl.create_default_context(cafile=ca_file) if ca_file else ssl.create_default_context()
    except Exception:  # noqa: BLE001
        context = ssl.create_default_context()
    names: dict[str, str] = {}
    url = server + "/api/v1/phonebook/cts_profiles/query"
    for start in range(0, len(huids), 100):
        batch = huids[start:start + 100]
        request = urllib.request.Request(
            url,
            data=json.dumps({"huids": batch}).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=20, context=context) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Справочник eXpress (CTS profiles): %s", exc)
            break
        blocks = data.get("result") if isinstance(data, dict) else data
        if isinstance(blocks, dict):
            blocks = [blocks]
        for block in blocks or []:
            if not isinstance(block, dict):
                continue
            profiles = block.get("cts_profiles")
            if not isinstance(profiles, list):
                continue
            for profile in profiles:
                if not isinstance(profile, dict):
                    continue
                huid = str(profile.get("user_huid") or "").strip()
                name = str(profile.get("name") or "").strip()
                if huid and name:
                    names[huid] = name
    return names


def _express_enrich_chat_names(
    cfg: dict[str, Any], rows: list[dict[str, str]],
) -> list[dict[str, str]]:
    """Заменяет безликие «Personal chat» на имена собеседников.

    В eXpress у личных чатов название — «Personal chat», а имя собеседника
    лежит только в участниках чата. Берём участников из локальной базы
    express-cli (chat_type=chat, 2 участника), второго участника ищем в
    справочнике CTS и показываем «Имя Фамилия · личный чат».
    """
    if not rows:
        return rows
    session_path, db_path = express_session_paths(cfg)
    session = _express_read_session(session_path)
    account = str(session.get("accountId") or "").strip()
    if not account or not str(session.get("token") or "").strip():
        return rows  # нет сессии (например, тестовый CLI) — оставляем как есть
    db_chats = _express_db_chats(db_path)
    db_account = express_db_account(db_path)
    if db_account and db_account != _express_account_key(session):
        db_chats = {}  # база от другого аккаунта
    if not db_chats:
        if not express_ensure_db(cfg):
            db_chats = _express_db_chats(db_path)

    cache_path = session_path.parent / "peer-names.json"
    cache: dict[str, str] = {}
    try:
        loaded = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            cache = {str(k): str(v) for k, v in loaded.items() if k and v}
    except (OSError, ValueError):
        cache = {}

    peers: dict[str, str] = {}  # chat_id -> huiid собеседника
    for row in rows:
        chat_id = row["id"]
        info = db_chats.get(chat_id) or {}
        members = [str(h) for h in (info.get("member_huids") or []) if h]
        is_personal = _express_is_personal_name(row.get("name"))
        chat_type = str(info.get("chat_type") or "").strip().lower()
        if chat_type == "chat" and len(members) == 2 and account in members:
            is_personal = True
        if not is_personal:
            continue
        others = [h for h in members if h != account]
        if len(others) == 1:
            peers[chat_id] = others[0]

    missing = sorted({h for h in peers.values() if h not in cache})
    if missing:
        found = _express_query_peer_names(cfg, missing)
        if found:
            cache.update(found)
            try:
                cache_path.write_text(
                    json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8"
                )
            except OSError:
                pass

    enriched: list[dict[str, str]] = []
    for row in rows:
        chat_id = row["id"]
        name = str(row.get("name") or "")
        peer = peers.get(chat_id)
        if peer and cache.get(peer):
            name = f"{cache[peer]} · личный чат"
        elif _express_is_personal_name(name) or peer:
            name = f"{name or 'Personal chat'} · {chat_id[:8]}"
        enriched.append({"id": chat_id, "name": name})
    enriched.sort(key=lambda r: (r["name"] or "").casefold())
    return enriched


def express_chats_list(cfg: dict[str, Any]) -> list[dict[str, str]]:
    """Каталог чатов eXpress. [{id, name}].

    Сначала live-chats (живой каталог с сервера, локальная база не нужна),
    затем запасной путь sync --catalog-only + chats для старых версий CLI.
    Личные чаты «Personal chat» подписываются именем собеседника.
    """
    rows: list[dict[str, str]] = []
    code, out, err = express_run(["live-chats"], cfg, 180.0)
    if code in (0, 3):
        rows = parse_express_chats(out)
    if not rows:
        code, out, err = express_run(["sync", "--catalog-only"], cfg, 180.0)
        if code not in (0, 3):  # 3 = неполная операция, каталог мог догрузиться частично
            reason = express_friendly_error(_express_cli_error(out, err, code))
            raise RuntimeError(f"live-chats/sync каталога: {reason}")
        code, out, err = express_run(["chats"], cfg, 60.0)
        if code != 0:
            reason = express_friendly_error(_express_cli_error(out, err, code))
            raise RuntimeError(f"chats: {reason}")
        rows = parse_express_chats(out)
    return _express_enrich_chat_names(cfg, rows)


EXPRESS_LOGIN_TIMEOUT = 330.0  # CLI сам завершится раньше; ждём с запасом


def _express_read_session(session_path: Path) -> dict[str, Any]:
    """Содержимое session.json или {} (секреты никуда не выводятся)."""
    try:
        data = json.loads(session_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _express_account_key(session: dict[str, Any]) -> str:
    """Ключ аккаунта в том же формате, что пишет express-cli в базу.

    CLI связывает history.sqlite с аккаунтом строкой
    JSON.stringify([server, accountId]); при другом аккаунте чтение/запись
    базы падают с ACCOUNT_MISMATCH.
    """
    server = str(session.get("server") or "").strip().rstrip("/")
    account_id = str(session.get("accountId") or "").strip()
    if not server or not account_id:
        return ""
    return json.dumps([server, account_id], ensure_ascii=False, separators=(",", ":"))


def express_db_account(db_path: Path) -> str:
    """Аккаунт, к которому привязана база history.sqlite ("" — нет/не читается)."""
    if not db_path.is_file():
        return ""
    try:
        con = sqlite3.connect(str(db_path))
        try:
            row = con.execute("SELECT value FROM metadata WHERE key='account'").fetchone()
        finally:
            con.close()
    except Exception:  # noqa: BLE001 - повреждённая/чужая база не должна ронять вход
        return ""
    return str(row[0]) if row else ""


def express_sync_db_with_session(cfg: dict[str, Any]) -> bool:
    """Сбрасывает историю eXpress, если она привязана к другому аккаунту.

    После нового QR-входа (или импорта из ONYX) аккаунт может отличаться от
    того, для которого создана history.sqlite. База старого аккаунта
    зашифрована и несовместима (ACCOUNT_MISMATCH), поэтому удаляется —
    каталог и история пересоздадутся при следующем sync/live-chats.
    Ключ архива archive.key остаётся: новая база привяжется к нему сама.
    Возвращает True, если база была сброшена.
    """
    session_path, db_path = express_session_paths(cfg)
    expected = _express_account_key(_express_read_session(session_path))
    actual = express_db_account(db_path)
    if not expected or not actual or actual == expected:
        return False
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            Path(str(db_path) + suffix).unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Не удалось удалить старую базу eXpress %s: %s", db_path, exc)
            return False
    logger.info(
        "База eXpress принадлежала другому аккаунту — сброшена под новую сессию"
    )
    return True


def express_login_flow(
    cfg: dict[str, Any], qr_path: Path, timeout: float = EXPRESS_LOGIN_TIMEOUT,
) -> str:
    """Новый QR-вход в eXpress: общий для веб-интерфейса и консоли.

    Всегда создаёт новую сессию: прежняя на время входа откладывается в
    сторону и возвращается, если вход не удался. После подтверждения QR
    дозавершает настройку через `auth resume` (на Windows CLI может упасть
    на синхронизации каталога уже после сохранения токена) и сбрасывает
    history.sqlite, если она была привязана к другому аккаунту.
    Пишет QR в qr_path. Возвращает "ok" или понятный текст ошибки.
    """
    session_path, _ = express_session_paths(cfg)
    ensure_private_dir(session_path.parent)
    backup = session_path.with_name(session_path.name + ".bak")
    backup.unlink(missing_ok=True)
    had_old = session_path.is_file()
    if had_old:
        try:
            session_path.replace(backup)
        except OSError as exc:
            return f"Не удалось отложить прежнюю сессию перед новым входом: {exc}"

    login_tail = ""
    resume_tail = ""
    success = False
    qr_path.unlink(missing_ok=True)
    try:
        try:
            code, out, err = express_run(
                ["auth", "login", "--qr-file", str(qr_path)], cfg, timeout,
            )
            login_tail = _express_cli_error(out, err, code)
            success = code == 0
        except subprocess.TimeoutExpired:
            login_tail = "TIMEOUT"
        finally:
            qr_path.unlink(missing_ok=True)  # QR одноразовый

        session = _express_read_session(session_path)
        # Токен уже мог сохраниться (phase=registered), а CLI упал на
        # завершении настройки — доводим вход штатной командой resume.
        if session and (not success or session.get("phase") != "ready"):
            try:
                rcode, rout, rerr = express_run(["auth", "resume"], cfg, 90.0)
                resume_tail = _express_cli_error(rout, rerr, rcode)
                if rcode == 0:
                    success = True
            except subprocess.TimeoutExpired:
                resume_tail = "auth resume не ответил вовремя"
            session = _express_read_session(session_path)
        if session.get("phase") == "ready":
            success = True

        if success:
            if had_old and not session_path.is_file():
                # Страховка: CLI отчитался об успехе, но новую сессию не записал —
                # возвращаем прежнюю, чтобы не остаться без входа.
                logger.warning(
                    "CLI сообщил об успехе, но файл сессии не создан — возвращаю прежнюю"
                )
                if backup.exists():
                    backup.replace(session_path)
                return "ok"
            backup.unlink(missing_ok=True)
            express_sync_db_with_session(cfg)
            logger.info("Новая сессия eXpress создана по QR: %s", session_path)
            return "ok"

        # Не удалось — возвращаем прежнюю сессию, чтобы не остаться без входа.
        if session_path.exists():
            session_path.unlink(missing_ok=True)
        if had_old and backup.exists():
            try:
                backup.replace(session_path)
            except OSError as exc:
                logger.warning("Не удалось вернуть прежнюю сессию eXpress: %s", exc)
    finally:
        # бэкап не должен оставаться рядом с рабочей сессией
        if success:
            backup.unlink(missing_ok=True)

    if login_tail == "TIMEOUT":
        return "Время ожидания подтверждения вышло (5 минут) — запустите вход заново."
    tail = login_tail
    if "408" in tail:
        return "QR не подтвердили вовремя (HTTP 408) — код истёк, нажмите кнопку входа ещё раз."
    if "SESSION_DIRECTORY_NOT_PRIVATE" in tail:
        return express_friendly_error(tail)
    detail = tail[:300] or "неизвестная ошибка"
    if resume_tail:
        detail += f"; завершение входа: {resume_tail[:200]}"
    return f"Вход не удался: {detail}"


def express_import_flow(cfg: dict[str, Any]) -> str:
    """Импорт готовой сессии из установленного ONYX desktop (Windows).

    ONYX хранит токен, ключи и идентификаторы устройства в Windows Credential
    Manager. Собираем из них session.json express-cli (та же схема, что у
    «auth import-onyx» на macOS) и проверяем, что CLI её принимает.
    Общий движок для консоли и веб-интерфейса. Секреты не печатаются.
    """
    if os.name != "nt":
        return (
            "Импорт из ONYX доступен только на Windows (данные ONYX лежат в "
            "Credential Manager). Используйте вход по QR или скопируйте сессию."
        )
    session_path, _ = express_session_paths(cfg)
    try:
        ensure_private_dir(session_path.parent)
        import import_onyx_session as onyx  # модуль рядом с sender.py
        try:
            session, _info = onyx.build()
        except SystemExit as exc:
            return f"ONYX: {exc}"
        except Exception as exc:  # noqa: BLE001
            return f"ONYX: не удалось прочитать данные ({type(exc).__name__}: {exc})"
        tmp = session_path.with_suffix(session_path.suffix + ".tmp")
        tmp.write_text(json.dumps(session, ensure_ascii=False), encoding="utf-8")
        tmp.replace(session_path)
        logger.info("Сессия eXpress импортирована из ONYX desktop: %s", session_path)
    except OSError as exc:
        return f"ONYX: не удалось записать сессию: {exc}"
    try:
        code, out, err = express_run(["auth", "status"], cfg, 30.0)
    except subprocess.TimeoutExpired:
        return "ONYX: сессия записана, но CLI не ответил на проверку статуса"
    if code != 0:
        tail = (out or err or "").strip()[:300]
        return f"ONYX: сессия записана, но CLI её не принял: {tail or f'код {code}'}"
    express_sync_db_with_session(cfg)
    return "ok"


def cmd_express_import() -> int:
    """Консольный импорт сессии из ONYX desktop (Windows)."""
    cfg = load_config()
    if express_resolve(cfg) is None:
        print("express-cli не найден — установите Node 24+ и express-cli")
        return 1
    print("Импортирую сессию из установленного ONYX desktop (Windows)...")
    result = express_import_flow(cfg)
    if result != "ok":
        print(result)
        return 1
    session_path, _ = express_session_paths(cfg)
    print(f"Готово: сессия ONYX сохранена в {session_path}")
    print("Далее: python sender.py express_chats — получить список чатов и CHAT_ID.")
    return 0


def _open_qr_file(qr_path: Path) -> None:
    """Открывает PNG с QR штатным просмотрщиком (консольный вход)."""
    try:
        if os.name == "nt":
            os.startfile(qr_path)  # noqa: S606 - штатное открытие картинки
        else:
            subprocess.Popen(["xdg-open", str(qr_path)])  # noqa: S603
    except Exception:  # noqa: BLE001 - нет GUI/просмотрщика: QR останется файлом
        pass


def cmd_express_login() -> int:
    """Консольный QR-вход (та же логика, что кнопка в веб-интерфейсе)."""
    cfg = load_config()
    if express_resolve(cfg) is None:
        print("express-cli не найден — установите Node 24+ и express-cli")
        print("(README, раздел «Окружение»), затем повторите.")
        return 1
    qr = BASE_DIR / "express-login.png"
    qr.unlink(missing_ok=True)
    print("Запускаю вход по QR. Код откроется автоматически, как только")
    print("будет готов. Подтвердите вход в мобильном приложении eXpress.")
    print("Ожидание до 5 минут...\n")
    box: dict[str, str] = {}
    worker = threading.Thread(
        target=lambda: box.update(result=express_login_flow(cfg, qr)), daemon=True,
    )
    worker.start()
    opened = False
    while worker.is_alive():
        if not opened and qr.exists():
            _open_qr_file(qr)
            opened = True
            print(f"QR готов и открыт: {qr}")
        worker.join(timeout=1.0)
    result = box.get("result") or "Вход не завершился — подробности в sender.log"
    print(result)
    if result == "ok":
        session_path, _ = express_session_paths(cfg)
        print(f"\nСессия сохранена: {session_path}")
        print("Далее: python sender.py express_chats — получить CHAT_ID получателей.")
        return 0
    return 1


def cmd_express_status() -> int:
    """Статус сессии eXpress (человекочитаемый)."""
    code, out, err = express_run(["auth", "status"], load_config(), 30.0)
    text = (out or err or "").strip()
    print(text[:2000] or "(пустой ответ)")
    return 0 if code == 0 else 1


def cmd_express_chats() -> int:
    """Синхронизирует каталог и печатает чаты с их CHAT_ID."""
    try:
        rows = express_chats_list(load_config())
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"Не удалось получить чаты: {exc}")
        return 1
    if not rows:
        print("Список чатов пуст — каталог ещё не синхронизирован или сессии нет.")
        return 1
    print("Ваши чаты eXpress (значение для поля CHAT_ID):")
    for row in rows:
        print(f"  {row['id']}  {row['name'] or '(без названия)'}")
    return 0


def ask_express_chat(cfg: dict[str, Any]) -> str:
    """Консольный выбор CHAT_ID: вручную или из списка чатов (Enter — список)."""
    raw = prompt("CHAT_ID чата eXpress (Enter — показать список чатов)")
    if raw:
        return raw
    try:
        chats = express_chats_list(cfg)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"Не удалось получить список чатов: {exc}")
        return ""
    if not chats:
        print("Список чатов пуст — сначала выполните вход в express-cli.")
        return ""
    for i, chat in enumerate(chats, 1):
        print(f"{i}. {chat['name'] or '(без названия)'} — {chat['id']}")
    idx = prompt("Номер чата (Enter — отмена)")
    if not idx.isdigit() or not 1 <= int(idx) <= len(chats):
        print("Отменено.")
        return ""
    return chats[int(idx) - 1]["id"]


# --------------------------- задача планировщика (статус) ----------------------

TASK_NAME = "MaxDailyCompliment"  # как в install_task.ps1 / uninstall_task.ps1
TIMER_NAME = "max-daily-compliment"  # systemd user timer (Linux)
IS_WINDOWS = sys.platform == "win32"


def task_status() -> dict[str, Any]:
    """Установлена ли задача планировщика и когда её следующий запуск."""
    if not IS_WINDOWS:
        return _task_status_linux()
    query = subprocess.run(
        ["schtasks", "/Query", "/TN", TASK_NAME], capture_output=True, **hidden_kwargs()
    )
    installed = query.returncode == 0
    next_run = None
    if installed:
        try:
            info = subprocess.run(
                [
                    "powershell", "-NoProfile", "-Command",
                    f"$t=(Get-ScheduledTaskInfo -TaskName '{TASK_NAME}').NextRunTime;"
                    "if ($t) { $t.ToString('dd.MM HH:mm') }",
                ],
                capture_output=True, text=True, timeout=20,
                **hidden_kwargs(),
            )
            value = (info.stdout or "").strip()
            if info.returncode == 0 and value:
                next_run = value
        except Exception:  # noqa: BLE001
            pass
    return {"installed": installed, "next_run": next_run}


def _task_status_linux() -> dict[str, Any]:
    enabled = subprocess.run(
        ["systemctl", "--user", "is-enabled", f"{TIMER_NAME}.timer"],
        capture_output=True, text=True,
    )
    installed = enabled.returncode == 0 and (enabled.stdout or "").strip() == "enabled"
    next_run = None
    if installed:
        try:
            info = subprocess.run(
                [
                    "systemctl", "--user", "show", f"{TIMER_NAME}.timer",
                    "-p", "NextElapseUSecRealtime", "--value",
                ],
                capture_output=True, text=True, timeout=20,
            )
            match = re.search(r"(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}):\d{2}", info.stdout or "")
            if info.returncode == 0 and match:
                next_run = f"{match.group(1)[8:10]}.{match.group(1)[5:7]} {match.group(2)}"
        except Exception:  # noqa: BLE001
            pass
    return {"installed": installed, "next_run": next_run}


def _systemd_dir() -> Path:
    return Path(
        os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    ) / "systemd" / "user"


def _write_systemd_units() -> None:
    units_dir = _systemd_dir()
    units_dir.mkdir(parents=True, exist_ok=True)
    py = sys.executable
    service = (
        "[Unit]\n"
        "Description=MAX daily compliments: sender tick\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"WorkingDirectory={BASE_DIR}\n"
        f"ExecStart={py} {BASE_DIR / 'sender.py'} send\n"
    )
    timer = (
        "[Unit]\n"
        "Description=MAX daily compliments: wake every minute\n"
        "\n"
        "[Timer]\n"
        "OnCalendar=minutely\n"
        "Persistent=true\n"
        "AccuracySec=5s\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    (units_dir / f"{TIMER_NAME}.service").write_text(service, encoding="utf-8")
    (units_dir / f"{TIMER_NAME}.timer").write_text(timer, encoding="utf-8")


def install_task_linux() -> bool:
    """systemd user timer: тик каждую минуту, Persistent догоняет после простоя."""
    try:
        _write_systemd_units()
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True, timeout=30)
        subprocess.run(
            ["systemctl", "--user", "enable", "--now", f"{TIMER_NAME}.timer"],
            check=True, timeout=30,
        )
        return True
    except (OSError, subprocess.SubprocessError) as exc:
        logger.error("Не удалось установить systemd-таймер: %s", exc)
        return False


def uninstall_task_linux() -> bool:
    try:
        subprocess.run(
            ["systemctl", "--user", "disable", "--now", f"{TIMER_NAME}.timer"],
            check=False, timeout=30, capture_output=True,
        )
        units = _systemd_dir()
        for ext in (".timer", ".service"):
            (units / f"{TIMER_NAME}{ext}").unlink(missing_ok=True)
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False, timeout=30)
        return True
    except OSError as exc:
        logger.error("Не удалось удалить systemd-таймер: %s", exc)
        return False


def run_install_task() -> bool:
    if not IS_WINDOWS:
        return install_task_linux()
    script = BASE_DIR / "install_task.ps1"
    if not script.exists():
        print(f"Не найден {script.name}")
        return False
    result = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        **hidden_kwargs(),
    )
    return result.returncode == 0


def run_uninstall_task() -> bool:
    if not IS_WINDOWS:
        return uninstall_task_linux()
    script = BASE_DIR / "uninstall_task.ps1"
    if not script.exists():
        print(f"Не найден {script.name}")
        return False
    result = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        **hidden_kwargs(),
    )
    return result.returncode == 0


async def cmd_test(name: str = "") -> int:
    cfg = load_config()
    migrate_legacy_config(cfg)
    migrate_to_cron(cfg)
    recipients = load_recipients()
    if not recipients:
        print("Получателей пока нет. Добавьте: python sender.py config")
        return 1

    rec = None
    if name:
        rec = next((r for r in recipients if r.get("name", "").lower() == name.lower()), None)
    elif len(recipients) == 1:
        rec = recipients[0]
    else:
        print("Кому отправить тест?")
        rec = select_recipient(recipients, load_config())
    if rec is None:
        print("Получатель не выбран.")
        return 1

    print(f"Отправляю тестовое сообщение «{rec['name']}»...")
    if recipient_channel(rec) == "express":
        result = await asyncio.to_thread(send_via_express, rec, cfg, TEST_TEXT)
    else:
        client = build_client(cfg)
        try:
            await asyncio.wait_for(client.connect(), timeout=float(cfg["connect_timeout"]))
            result = await send_text(client, cfg, rec, TEST_TEXT)
        finally:
            await close_client(client)

    if result == "ok":
        save_recipients(recipients)
        logger.info("Тестовое сообщение отправлено «%s»", rec["name"])
        print("✔ Тестовое сообщение отправлено!")
        return 0
    print(f"✖ Ошибка: {result}")
    return 1


async def cmd_send() -> int:
    """Режим планировщика: запускается часто и сам решает, кому пора по расписанию.

    Сначала (без сети) определяется, кому пора; подключение к MAX создаётся,
    только если есть MAX-получатели в очереди. Получатели eXpress отправляются
    через express-cli и в подключении к MAX не нуждаются.
    """
    cfg = load_config()
    migrate_legacy_config(cfg)
    migrate_to_cron(cfg)
    recipients = load_recipients()
    if not recipients:
        logger.info("Получателей нет — отправлять некому. Запустите: python sender.py config")
        return 0

    state = load_state()
    now = datetime.now()
    today = now.date().isoformat()
    sent, skipped, failed = 0, 0, 0

    # Этап 1 (без сети): кому пора, фиксируем last_checked
    plan: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for rec in recipients:
        name = str(rec.get("name") or "?")
        rstate = state_for(state, name)
        due, why = due_for_recipient(rec, rstate, cfg, now)
        rstate["last_checked"] = now.isoformat(timespec="seconds")
        if not due:
            skipped += 1
            logger.info("«%s» — вне расписания (%s)", name, why)
            continue
        plan.append((rec, rstate))
    save_state(state)

    if not plan:
        logger.info("Итог: отправлено 0, вне расписания %d, с ошибками 0 (всего %d)", skipped, len(recipients))
        return 0

    def prepare(rec: dict[str, Any], rstate: dict[str, Any]) -> tuple[str, str] | None:
        """Подбирает фразу. (канал, фраза) или None (ошибка учтена в failed)."""
        nonlocal failed
        name = str(rec.get("name") or "?")
        try:
            phrases = phrases_for_recipient(rec)
        except (FileNotFoundError, ValueError) as exc:
            failed += 1
            logger.error("«%s»: %s", name, exc)
            return None
        if not phrases:
            failed += 1
            logger.error("«%s»: по выбранным категориям фраз не нашлось", name)
            return None
        return recipient_channel(rec), pick_phrase(phrases, rstate)

    def finish(rec: dict[str, Any], rstate: dict[str, Any], result: str, phrase: str) -> None:
        nonlocal sent, failed
        name = str(rec.get("name") or "?")
        if result == "ok":
            rstate["last_sent_date"] = today
            rstate["last_sent_at"] = datetime.now().isoformat(timespec="seconds")
            sent += 1
            logger.info("Отправлено «%s»: %s", name, phrase)
        else:
            failed += 1
            logger.error("«%s»: %s", name, result)

    # Этап 2а: получатели eXpress — без подключения к MAX
    for rec, rstate in plan:
        if recipient_channel(rec) != "express":
            continue
        prepared = prepare(rec, rstate)
        if prepared is None:
            continue
        _, phrase = prepared
        try:
            result = await asyncio.to_thread(send_via_express, rec, cfg, phrase)
        except Exception as exc:  # noqa: BLE001
            result = f"ошибка отправки: {exc}"
        finish(rec, rstate, result, phrase)
        save_state(state)

    # Этап 2б: получатели MAX — подключение только при наличии очереди
    max_plan = [(rec, rstate) for rec, rstate in plan if recipient_channel(rec) != "express"]
    if max_plan:
        client = build_client(cfg)
        connected = True
        try:
            try:
                await asyncio.wait_for(client.connect(), timeout=float(cfg["connect_timeout"]))
            except Exception as exc:  # noqa: BLE001
                connected = False
                logger.error("Не удалось подключиться к MAX: %s", exc)
            if not connected:
                for rec, rstate in max_plan:
                    failed += 1
                    logger.error("«%s»: нет подключения к MAX", str(rec.get("name") or "?"))
            else:
                for rec, rstate in max_plan:
                    prepared = prepare(rec, rstate)
                    if prepared is None:
                        continue
                    _, phrase = prepared
                    try:
                        result = await send_text(client, cfg, rec, phrase)
                    except Exception as exc:  # noqa: BLE001
                        result = f"ошибка отправки: {exc}"
                    finish(rec, rstate, result, phrase)
                    save_state(state)
        finally:
            await close_client(client)

    save_recipients(recipients)
    save_state(state)
    logger.info(
        "Итог: отправлено %d, вне расписания %d, с ошибками %d (всего %d)",
        sent, skipped, failed, len(recipients),
    )
    return 0 if failed == 0 else 1


# -------------------------------- конфигуратор --------------------------------

def show_recipients(recipients: list[dict[str, Any]], cfg: dict[str, Any]) -> None:
    if not recipients:
        print("\nПолучателей пока нет — добавьте первого (пункт 2).\n")
        return
    print()
    by_cat = load_categories()
    names = list(by_cat)
    total = sum(len(items) for items in by_cat.values())
    for i, rec in enumerate(recipients, 1):
        enabled = enabled_categories(rec, names)
        if not names:
            cats_text = "нет категорий в phrases/"
        elif len(enabled) == len(names):
            cats_text = f"все категории ({total} шт.)"
        else:
            count = sum(len(by_cat.get(c, [])) for c in enabled)
            off = [c for c in names if c not in enabled]
            cats_text = f"включено: {', '.join(enabled) or '—'} ({count} шт.)"
            if off:
                cats_text += f"; отключено: {', '.join(off)}"
        phone = rec.get("phone") or "—"
        chat_id = rec.get("chat_id") or "найдём сами"
        channel = "eXpress" if recipient_channel(rec) == "express" else "MAX"
        if channel == "eXpress":
            target = f"chat {rec.get('express_chat') or '?!'}"
        else:
            target = f"тел: {phone} | chat_id: {chat_id}"
        print(f"{i}. {rec.get('name')} [{channel}] | {target} | "
              f"{cats_text} | cron: «{effective_cron(rec, cfg)}»")
    print()


def select_recipient(
    recipients: list[dict[str, Any]], cfg: dict[str, Any]
) -> dict[str, Any] | None:
    show_recipients(recipients, cfg)
    if not recipients:
        return None
    raw = input("Номер получателя (Enter — отмена): ").strip()
    if not raw.isdigit() or not (1 <= int(raw) <= len(recipients)):
        return None
    return recipients[int(raw) - 1]


def select_category_for_edit() -> Path | None:
    """Выбор файла категории из phrases/ для редактирования в Блокноте."""
    files = category_files()
    if not files:
        print("В папке phrases/ нет категорий — добавьте файл phrases/<Категория>.txt.")
        return None
    print("\nКатегории фраз (файлы в phrases/):")
    for i, path in enumerate(files, 1):
        try:
            count = len(load_phrases_raw(path))
        except Exception:  # noqa: BLE001
            count = 0
        print(f"  {i}. {path.stem} ({count} шт.) — {path.name}")
    raw = input("Номер категории (Enter — отмена): ").strip()
    if not raw.isdigit() or not 1 <= int(raw) <= len(files):
        print("Отменено.")
        return None
    return files[int(raw) - 1]


def edit_phrases_file(_rec: dict[str, Any] | None = None) -> None:
    """Открывает файл выбранной категории в Блокноте (файлы общие для всех)."""
    path = select_category_for_edit()
    if path is None:
        return
    if os.name == "nt":
        print(f"Открываю {path.name} в Блокноте. Закройте его, когда закончите.")
        subprocess.run(["notepad.exe", str(path)])
    else:
        print(f"Открываю {path}...")
        subprocess.run(["xdg-open", str(path)])
    try:
        count = len(load_phrases_raw(path))
    except Exception as exc:  # noqa: BLE001
        print(f"Файл не читается: {exc}")
        return
    print(f"Готово. Фраз в категории «{path.stem}»: {count}")


def prompt_cron(default: str = "0 9 * * *") -> str | None:
    """Спрашивает cron-выражение с проверкой. None — пользователь отказался."""
    while True:
        raw = prompt("Cron-расписание (0 9 * * * = каждый день в 09:00)", default)
        try:
            from croniter import croniter

            croniter(raw, datetime.now())
            return raw
        except ImportError:
            print("croniter не установлен — сохраняю как есть (запустите 1_install.bat).")
            return raw
        except Exception as exc:  # noqa: BLE001
            print(f"Неверное выражение: {exc}")
            print("Примеры: 0 9 * * * | */5 * * * * | 0 * * * * | 30 9,18 * * *")
            if not confirm("Попробовать ещё раз?"):
                return None


def add_recipient() -> None:
    cfg = load_config()
    recipients = load_recipients()
    name = prompt("Имя/метка получателя (например «Аня»)")
    if not name:
        print("Имя не может быть пустым.")
        return
    if any(r.get("name") == name for r in recipients):
        print("Получатель с таким именем уже есть.")
        return
    channel = prompt("Канал: Enter — MAX, e — eXpress (корпоративный)").strip().lower()
    is_express = channel in ("e", "express", "э", "экспресс")
    express_chat = ""
    if is_express:
        express_chat = ask_express_chat(cfg)
        if not express_chat:
            print("Для eXpress обязателен CHAT_ID.")
            return
    phone = prompt("Номер телефона получателя (Enter, если вписан chat_id)")
    chat_id = prompt("chat_id MAX (Enter — выбрать из списка чатов, если телефон не указан)")
    if not is_express and not phone and not chat_id:
        chat_id = ask_max_chat(cfg)
    if not is_express and not phone and not chat_id:
        print("Нужен хотя бы номер телефона или chat_id.")
        return
    cron_expr = prompt_cron(str(cfg.get("default_cron") or "0 9 * * *"))
    if cron_expr is None:
        print("Добавление отменено — без cron-расписания получателя создать нельзя.")
        return

    rec: dict[str, Any] = {
        "name": name,
        "phone": phone,
        "chat_id": int(chat_id) if chat_id.isdigit() else None,
        "cron": cron_expr,
    }
    if is_express:
        rec["channel"] = "express"
        rec["express_chat"] = express_chat

    ask_categories(rec)

    recipients.append(rec)
    save_recipients(recipients)
    print(f"Сохранено. Получателей теперь: {len(recipients)}")


def edit_recipient() -> None:
    cfg = load_config()
    recipients = load_recipients()
    if not recipients:
        print("Получателей нет.")
        return
    rec = select_recipient(recipients, cfg)
    if rec is None:
        return
    print("Что изменить: 1-имя, 2-телефон, 3-chat_id, 4-cron, 5-категории, 6-канал")
    what = input("Выбор: ").strip()
    if what == "1":
        new_name = prompt("Новое имя", rec.get("name", ""))
        if new_name:
            rec["name"] = new_name
    elif what == "2":
        rec["phone"] = prompt("Новый номер телефона (пусто — очистить)")
    elif what == "3":
        raw = prompt("Новый chat_id (число; «?» — выбрать из списка чатов; пусто — очистить)")
        if raw == "?":
            raw = ask_max_chat(cfg)
        rec["chat_id"] = int(raw) if raw.isdigit() else None
    elif what == "4":
        new_cron = prompt_cron(effective_cron(rec, cfg))
        if new_cron:
            rec["cron"] = new_cron
    elif what == "5":
        ask_categories(rec)
    elif what == "6":
        if recipient_channel(rec) == "express":
            if confirm("Перевести получателя на канал MAX?"):
                rec["channel"] = "max"
                print("Канал: MAX. Проверьте, что заполнен телефон или chat_id.")
        else:
            raw = ask_express_chat(cfg)
            if raw:
                rec["channel"] = "express"
                rec["express_chat"] = raw
                print("Канал: eXpress.")
            else:
                print("Без CHAT_ID канал не меняется.")
    else:
        print("Не понял выбор.")
        return
    save_recipients(recipients)
    print("Сохранено.")


def delete_recipient() -> None:
    cfg = load_config()
    recipients = load_recipients()
    if not recipients:
        print("Получателей нет.")
        return
    rec = select_recipient(recipients, cfg)
    if rec is None:
        return
    if confirm(f"Удалить «{rec['name']}»? (файлы фраз общие и остаются на диске)"):
        recipients.remove(rec)
        save_recipients(recipients)
        print("Удалено.")


def show_categories() -> None:
    """Список категорий (файлов в phrases/) с количеством фраз."""
    try:
        by_cat = load_categories()
    except (FileNotFoundError, ValueError) as exc:
        print(f"Категории фраз недоступны: {exc}")
        return
    total = sum(len(items) for items in by_cat.values())
    print(f"\nКатегории фраз в папке phrases/ (всего {total} фраз):")
    for cat, items in by_cat.items():
        print(f"  - {cat}: {len(items)} шт.  (файл phrases/{cat}.txt)")
    print("Файлы общие для всех получателей — фразы в них не дублируются.")
    print("Включить/отключить категории получателю: пункт 3 (Редактировать) -> 5.")
    print()


def config_menu() -> int:
    cfg = load_config()
    migrate_legacy_config(cfg)
    migrate_to_cron(cfg)
    print(f"--- Конфигуратор ежедневного отправителя MAX ({VERSION}) ---\n")
    while True:
        cfg = load_config()
        recipients = load_recipients()
        print("=" * 46)
        print(f"Получателей: {len(recipients)} | Будильник: каждую минуту, cron фильтрует")
        print("=" * 46)
        print("1 — Показать получателей")
        print("2 — Добавить получателя")
        print("3 — Редактировать получателя (в т.ч. категории фраз)")
        print("4 — Удалить получателя")
        print("5 — Редактировать фразы категории (Блокнот)")
        print("6 — Категории фраз (список)")
        print("7 — Тестовая отправка получателю")
        print("8 — Установить / обновить задачу (будильник каждую минуту)")
        print("9 — Удалить задачу")
        print("10 — Статус задачи планировщика")
        print("0 — Выход")
        try:
            choice = input("Выбор: ").strip()
        except EOFError:
            break
        if choice == "1":
            show_recipients(recipients, cfg)
        elif choice == "2":
            add_recipient()
        elif choice == "3":
            edit_recipient()
        elif choice == "4":
            delete_recipient()
        elif choice == "5":
            edit_phrases_file()
        elif choice == "6":
            show_categories()
        elif choice == "7":
            asyncio.run(cmd_test(""))
        elif choice == "8":
            if run_install_task():
                print("Задача установлена/обновлена.")
            else:
                print("Не удалось выполнить — см. сообщение выше.")
        elif choice == "9":
            run_uninstall_task()
        elif choice == "10":
            status = task_status()
            if status["installed"]:
                print(
                    "Задача установлена. Следующий запуск: "
                    f"{status['next_run'] or 'не показан'}"
                )
            else:
                print("Задача не установлена — автоматические отправки не работают (пункт 8).")
        elif choice == "0":
            break
        elif choice == "":
            continue
        else:
            print("Не понял выбор.")
    print("Выход из конфигуратора.")
    return 0


MODES_HELP = {
    "setup": "первичная настройка аккаунта",
    "config": "конфигуратор получателей и расписания",
    "send": "рассылка всем получателям (для планировщика)",
    "test": "тестовая отправка: test [имя получателя]",
    "list": "список чатов MAX с именами и chat_id",
    "max_chats": "список чатов MAX с именами и chat_id (то же, что list)",
    "express_login": "вход в eXpress по QR (общий движок с веб-интерфейсом)",
    "express_import": "импорт сессии eXpress из ONYX desktop (Windows)",
    "express_status": "статус сессии eXpress",
    "express_chats": "список чатов eXpress с их CHAT_ID",
}


def ensure_console_streams() -> None:
    """Под pythonw.exe (запуск из планировщика без окна) sys.stdout/sys.stderr
    равны None, а PyMax требует рабочий поток логов
    («No logging stream is available»). Подключаем файл вместо консоли."""
    for name in ("stdout", "stderr"):
        if getattr(sys, name, None) is None:
            try:
                stream = open(
                    LOG_PATH.with_name("sender_console.log"),
                    "a",
                    buffering=1,
                    encoding="utf-8",
                    errors="replace",
                )
            except OSError:
                continue
            setattr(sys, name, stream)


def main() -> int:
    ensure_console_streams()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

    print(f"sender.py {VERSION} | патч стикеров: {PATCH_STATUS}\n")

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(LOG_PATH, encoding="utf-8")],
    )

    args = sys.argv[1:]
    mode = args[0].lower() if args else ""
    extra = args[1] if len(args) > 1 else ""
    try:
        if mode == "setup":
            return asyncio.run(cmd_setup())
        if mode == "config":
            return config_menu()
        if mode == "send":
            return asyncio.run(cmd_send())
        if mode == "test":
            return asyncio.run(cmd_test(extra))
        if mode in ("list", "max_chats"):
            return asyncio.run(cmd_list())
        if mode == "express_login":
            return cmd_express_login()
        if mode == "express_import":
            return cmd_express_import()
        if mode == "express_status":
            return cmd_express_status()
        if mode == "express_chats":
            return cmd_express_chats()
    except KeyboardInterrupt:
        print("\nПрервано пользователем")
        return 130
    except Exception as exc:  # noqa: BLE001
        logger.exception("Критическая ошибка: %s", exc)
        print(f"Ошибка: {exc}")
        return 1

    print(__doc__)
    print("Доступные режимы:")
    for key, desc in MODES_HELP.items():
        print(f"  python sender.py {key:<7} — {desc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
