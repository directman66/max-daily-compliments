# -*- coding: utf-8 -*-
"""
Ежедневная отправка сообщений в MAX от имени личного аккаунта.

Использует неофициальную библиотеку PyMax (pip install maxapi-python).

Режимы запуска:
    python sender.py setup      — первичная настройка аккаунта (SMS / 2FA)
    python sender.py config     — конфигуратор: получатели, фразы, время, задача
    python sender.py send       — ежедневная рассылка всем получателям
    python sender.py test [имя] — тестовая отправка выбранному получателю
    python sender.py list       — показать чаты (id и названия)
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from pymax import Client, ExtraConfig

VERSION = "v1.4"

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
RECIPIENTS_PATH = BASE_DIR / "recipients.json"
STATE_PATH = BASE_DIR / "state.json"
SESSION_DIR = BASE_DIR / "session"
LOG_PATH = BASE_DIR / "sender.log"

TEST_TEXT = "✅ Тестовое сообщение от ежедневного отправителя. Если вы это видите — всё работает!"

DEFAULT_CONFIG: dict[str, Any] = {
    "phone": "",            # номер телефона вашего аккаунта MAX, например "+79991234567"
    "schedule": {           # расписание отправки
        "type": "daily",        # daily | interval | cron
        "time": "09:00",        # для daily: время отправки ЧЧ:ММ
        "every_minutes": 60,    # для interval: интервал в минутах
        "cron": "",             # для cron: выражение, например "*/5 * * * *"
    },
    "dedup": "daily",       # защита от повторов: daily = раз в день, none = каждый запуск
    "connect_timeout": 90,  # сек. на подключение и вход
    "send_timeout": 60,     # сек. на отправку одного сообщения
}

logger = logging.getLogger("sender")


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
            "phrases_file": "phrases.txt",
        }
    )
    save_recipients(recipients)
    logger.info("Старый конфиг перенесён в recipients.json (Получатель 1)")
    print("Обнаружен старый формат конфига — получатель перенесён в recipients.json")


# ------------------------------------- фразы ----------------------------------

def phrases_path(rec: dict[str, Any]) -> Path:
    name = str(rec.get("phrases_file") or "phrases.txt")
    return BASE_DIR / name


def load_phrases_raw(path: Path) -> list[str]:
    if not path.exists():
        raise FileNotFoundError(f"Файл с фразами не найден: {path.name}")
    phrases = [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    return phrases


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


# --------------------------------- расписание ---------------------------------

def schedule_type(cfg: dict[str, Any]) -> str:
    return str((cfg.get("schedule") or {}).get("type") or "daily").lower()


def dedup_mode(cfg: dict[str, Any]) -> str:
    """daily = не чаще раза в день; none = отправлять на каждом запуске задачи."""
    value = cfg.get("dedup")
    if value in ("daily", "none"):
        return str(value)
    # Не задано явно — безопасное поведение по типу расписания
    return "daily" if schedule_type(cfg) == "daily" else "none"


def schedule_description(cfg: dict[str, Any]) -> str:
    stype = schedule_type(cfg)
    s = cfg.get("schedule") or {}
    if stype == "interval":
        return f"каждые {s.get('every_minutes', 60)} мин"
    if stype == "cron":
        return f"cron: {s.get('cron', '')}"
    return f"ежедневно в {s.get('time', '09:00')}"


def cron_due_now(expr: str) -> tuple[bool, str]:
    """Проверяет, совпадает ли текущая минута с cron-выражением."""
    if not expr.strip():
        return False, "cron-выражение не задано"
    try:
        from croniter import croniter
    except ImportError:
        return False, "не установлена библиотека croniter — запустите 1_install.bat"
    floor = datetime.now().replace(second=0, microsecond=0)
    try:
        it = croniter(expr, floor + timedelta(seconds=1))
        last = it.get_prev(datetime)
    except Exception as exc:  # noqa: BLE001
        return False, f"неверное cron-выражение: {exc}"
    due = last == floor
    return due, f"последнее срабатывание {last:%d.%m %H:%M}"


# --------------------------------- подключение --------------------------------

def build_client(cfg: dict[str, Any], log_level: str = "WARNING") -> Client:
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
    )
    return result.returncode == 0


def run_uninstall_task() -> bool:
    script = BASE_DIR / "uninstall_task.ps1"
    if not script.exists():
        print(f"Не найден {script.name}")
        return False
    result = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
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


async def cmd_list() -> int:
    cfg = load_config()
    client = build_client(cfg)
    try:
        await asyncio.wait_for(client.connect(), timeout=float(cfg["connect_timeout"]))
        try:
            chats = await client.fetch_chats()
        except Exception:  # noqa: BLE001
            chats = None
        for chat in chats or getattr(client, "chats", None) or []:
            cid = getattr(chat, "id", "?")
            title = getattr(chat, "title", None) or getattr(chat, "name", None) or "?"
            print(f"chat_id={cid}  «{title}»")
    finally:
        await close_client(client)
    return 0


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


async def cmd_test(name: str = "") -> int:
    cfg = load_config()
    migrate_legacy_config(cfg)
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
        rec = select_recipient(recipients)
    if rec is None:
        print("Получатель не выбран.")
        return 1

    print(f"Отправляю тестовое сообщение «{rec['name']}»...")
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
    """Режим планировщика: рассылка по расписанию, одна фаза каждому получателю."""
    cfg = load_config()
    migrate_legacy_config(cfg)

    stype = schedule_type(cfg)
    if stype == "cron":
        due, why = cron_due_now(str((cfg.get("schedule") or {}).get("cron") or ""))
        if not due:
            logger.info("Cron: сейчас не время отправки (%s)", why)
            return 0
        logger.info("Cron: время отправки (%s)", why)

    recipients = load_recipients()
    if not recipients:
        logger.info("Получателей нет — отправлять некому. Запустите: python sender.py config")
        return 0

    state = load_state()
    today = date.today().isoformat()
    dedup = dedup_mode(cfg)
    sent, skipped, failed = 0, 0, 0

    client = build_client(cfg)
    try:
        await asyncio.wait_for(client.connect(), timeout=float(cfg["connect_timeout"]))
    except Exception as exc:  # noqa: BLE001
        logger.error("Не удалось подключиться: %s", exc)
        return 1

    changed_recipients = False
    try:
        for rec in recipients:
            name = str(rec.get("name") or "?")
            rstate = state_for(state, name)
            if dedup == "daily" and (rstate.get("last_sent_date") or rstate.get("last_sent")) == today:
                skipped += 1
                logger.info("«%s» — сегодня уже отправлялось, пропускаю", name)
                continue

            try:
                phrases = load_phrases_raw(phrases_path(rec))
            except (FileNotFoundError, ValueError) as exc:
                failed += 1
                logger.error("«%s»: %s", name, exc)
                continue
            if not phrases:
                failed += 1
                logger.error("«%s»: в файле фраз нет ни одной фразы", name)
                continue

            phrase = pick_phrase(phrases, rstate)
            try:
                result = await send_text(client, cfg, rec, phrase)
            except Exception as exc:  # noqa: BLE001
                result = f"ошибка отправки: {exc}"

            if result == "ok":
                rstate["last_sent_date"] = today
                rstate["last_sent_at"] = datetime.now().isoformat(timespec="seconds")
                save_state(state)
                sent += 1
                logger.info("Отправлено «%s»: %s", name, phrase)
            else:
                failed += 1
                logger.error("«%s»: %s", name, result)

            if any(r.get("chat_id") for r in recipients):
                changed_recipients = True
    finally:
        await close_client(client)
        if changed_recipients:
            save_recipients(recipients)

    logger.info(
        "Итог: отправлено %d, уже было %d, с ошибками %d (всего %d)",
        sent, skipped, failed, len(recipients),
    )
    return 0 if failed == 0 else 1


# -------------------------------- конфигуратор --------------------------------

def show_recipients(recipients: list[dict[str, Any]]) -> None:
    if not recipients:
        print("\nПолучателей пока нет — добавьте первого (пункт 2).\n")
        return
    print()
    for i, rec in enumerate(recipients, 1):
        path = phrases_path(rec)
        try:
            count = len(load_phrases_raw(path))
        except Exception:  # noqa: BLE001
            count = 0
        phone = rec.get("phone") or "—"
        chat_id = rec.get("chat_id") or "найдём сами"
        print(f"{i}. {rec.get('name')} | тел: {phone} | chat_id: {chat_id} | "
              f"фразы: {path.name} ({count} шт.)")
    print()


def select_recipient(recipients: list[dict[str, Any]]) -> dict[str, Any] | None:
    show_recipients(recipients)
    if not recipients:
        return None
    raw = input("Номер получателя (Enter — отмена): ").strip()
    if not raw.isdigit() or not (1 <= int(raw) <= len(recipients)):
        return None
    return recipients[int(raw) - 1]


def edit_phrases_file(rec: dict[str, Any]) -> None:
    path = phrases_path(rec)
    if not path.exists():
        if confirm(f"Файла {path.name} нет. Создать пустым?"):
            path.write_text("# Одна строка — одна фраза\n", encoding="utf-8")
        else:
            return
    print(f"Открываю {path.name} в Блокноте. Закройте его, когда закончите.")
    subprocess.run(["notepad.exe", str(path)])
    try:
        count = len(load_phrases_raw(path))
    except Exception as exc:  # noqa: BLE001
        print(f"Файл не читается: {exc}")
        return
    print(f"Готово. Фраз в файле: {count}")


def add_recipient() -> None:
    recipients = load_recipients()
    name = prompt("Имя/метка получателя (например «Аня»)")
    if not name:
        print("Имя не может быть пустым.")
        return
    if any(r.get("name") == name for r in recipients):
        print("Получатель с таким именем уже есть.")
        return
    phone = prompt("Номер телефона получателя (Enter, если вписан chat_id)")
    chat_id = prompt("chat_id (Enter, если будет найден по номеру)")
    if not phone and not chat_id:
        print("Нужен хотя бы номер телефона или chat_id.")
        return
    default_file = f"phrases_{slugify(name)}.txt"
    phrases_file = prompt("Файл фраз для этого получателя", default_file)

    rec = {
        "name": name,
        "phone": phone,
        "chat_id": int(chat_id) if chat_id.isdigit() else None,
        "phrases_file": phrases_file,
    }
    recipients.append(rec)
    save_recipients(recipients)
    print(f"Сохранено. Получателей теперь: {len(recipients)}")

    path = phrases_path(rec)
    if not path.exists():
        default_path = BASE_DIR / "phrases.txt"
        if default_path.exists() and confirm(f"Скопировать стартовый набор из phrases.txt в {path.name}?"):
            path.write_text(default_path.read_text(encoding="utf-8"), encoding="utf-8")
            print(f"Файл {path.name} создан (копия phrases.txt).")
        elif confirm(f"Создать пустой {path.name} для ручного заполнения?"):
            path.write_text("# Одна строка — одна фраза\n", encoding="utf-8")


def edit_recipient() -> None:
    recipients = load_recipients()
    if not recipients:
        print("Получателей нет.")
        return
    rec = select_recipient(recipients)
    if rec is None:
        return
    print("Что изменить: 1-имя, 2-телефон, 3-chat_id, 4-файл фраз")
    what = input("Выбор: ").strip()
    if what == "1":
        new_name = prompt("Новое имя", rec.get("name", ""))
        if new_name:
            rec["name"] = new_name
    elif what == "2":
        rec["phone"] = prompt("Новый номер телефона (пусто — очистить)")
    elif what == "3":
        raw = prompt("Новый chat_id (пусто — найдём сами)")
        rec["chat_id"] = int(raw) if raw.isdigit() else None
    elif what == "4":
        rec["phrases_file"] = prompt("Имя файла фраз", rec.get("phrases_file", ""))
    else:
        print("Не понял выбор.")
        return
    save_recipients(recipients)
    print("Сохранено.")


def delete_recipient() -> None:
    recipients = load_recipients()
    if not recipients:
        print("Получателей нет.")
        return
    rec = select_recipient(recipients)
    if rec is None:
        return
    if confirm(f"Удалить «{rec['name']}»? (файл фраз останется на диске)"):
        recipients.remove(rec)
        save_recipients(recipients)
        print("Удалено.")


def change_schedule() -> None:
    cfg = load_config()
    print(f"\nТекущее расписание: {schedule_description(cfg)}")
    print("1 — Раз в день в определённое время")
    print("2 — Каждые N минут")
    print("3 — Cron-выражение (для продвинутых)")
    print("0 — Назад")
    choice = input("Выбор: ").strip()
    if choice == "0":
        return
    if choice == "1":
        raw = prompt(
            "Время отправки ЧЧ:ММ",
            str((cfg.get("schedule") or {}).get("time", "09:00")),
        )
        try:
            time_str = datetime.strptime(raw, "%H:%M").strftime("%H:%M")
        except ValueError:
            print("Неверный формат. Пример: 09:30")
            return
        cfg.setdefault("schedule", {})["type"] = "daily"
        cfg["schedule"]["time"] = time_str
        cfg["dedup"] = "daily"
        print(f"Расписание: ежедневно в {time_str}. Защита от повторов: раз в день.")
    elif choice == "2":
        raw = prompt(
            "Интервал в минутах (например 60)",
            str((cfg.get("schedule") or {}).get("every_minutes", 60)),
        )
        if not raw.isdigit() or int(raw) < 1:
            print("Нужно целое число минут, например 60.")
            return
        cfg.setdefault("schedule", {})["type"] = "interval"
        cfg["schedule"]["every_minutes"] = int(raw)
        cfg["dedup"] = "none"
        print(f"Расписание: каждые {raw} мин. Защита от повторов отключена "
              "(частота задаётся расписанием).")
    elif choice == "3":
        raw = prompt(
            "Cron-выражение (например */5 * * * *)",
            str((cfg.get("schedule") or {}).get("cron", "")),
        )
        try:
            from croniter import croniter

            croniter(raw, datetime.now())
        except ImportError:
            print("Не установлена библиотека croniter — запустите 1_install.bat.")
            return
        except Exception as exc:  # noqa: BLE001
            print(f"Неверное cron-выражение: {exc}")
            print("Примеры: */5 * * * * — каждые 5 минут; 0 * * * * — каждый час.")
            return
        cfg.setdefault("schedule", {})["type"] = "cron"
        cfg["schedule"]["cron"] = raw
        cfg["dedup"] = "none"
        print(f"Расписание: cron «{raw}». Защита от повторов отключена.")
    else:
        print("Не понял выбор.")
        return
    save_config(cfg)
    print(f"Сохранено. Текущее расписание: {schedule_description(cfg)}")
    if confirm("Переустановить задачу планировщика прямо сейчас?"):
        if run_install_task():
            print("Задача обновлена.")
        else:
            print("Не удалось — запустите 4_install_task.bat.")


def config_menu() -> int:
    migrate_legacy_config(load_config())
    print(f"--- Конфигуратор ежедневного отправителя MAX ({VERSION}) ---\n")
    while True:
        cfg = load_config()
        recipients = load_recipients()
        print("=" * 46)
        print(f"Расписание: {schedule_description(cfg)} | Получателей: {len(recipients)}")
        print("=" * 46)
        print("1 — Показать получателей")
        print("2 — Добавить получателя")
        print("3 — Редактировать получателя")
        print("4 — Удалить получателя")
        print("5 — Редактировать фразы получателя (Блокнот)")
        print("6 — Тестовая отправка получателю")
        print("7 — Настроить расписание (время / интервал / cron)")
        print("8 — Установить / обновить ежедневную задачу")
        print("9 — Удалить ежедневную задачу")
        print("0 — Выход")
        try:
            choice = input("Выбор: ").strip()
        except EOFError:
            break
        if choice == "1":
            show_recipients(recipients)
        elif choice == "2":
            add_recipient()
        elif choice == "3":
            edit_recipient()
        elif choice == "4":
            delete_recipient()
        elif choice == "5":
            if recipients:
                rec = select_recipient(recipients)
                if rec:
                    edit_phrases_file(rec)
            else:
                print("Сначала добавьте получателя.")
        elif choice == "6":
            asyncio.run(cmd_test(""))
        elif choice == "7":
            change_schedule()
        elif choice == "8":
            if run_install_task():
                print("Задача установлена/обновлена.")
            else:
                print("Не удалось выполнить — см. сообщение выше.")
        elif choice == "9":
            run_uninstall_task()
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
    "list": "список чатов",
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
        if mode == "list":
            return asyncio.run(cmd_list())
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
