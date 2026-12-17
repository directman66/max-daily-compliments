# -*- coding: utf-8 -*-
"""Тесты движка расписаний (без сети)."""

import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import importlib.util
from datetime import datetime

spec = importlib.util.spec_from_file_location("sender", "sender.py")
sender = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sender)

CFG = {"schedule": {"type": "daily", "time": "09:00", "every_minutes": 60, "cron": ""}}
now = datetime(2026, 12, 17, 10, 5)

FAILURES = []


def check(name: str, actual: bool, expected: bool) -> None:
    status = "OK " if actual == expected else "FAIL"
    if actual != expected:
        FAILURES.append(name)
    print(f"  [{status}] {name}: {actual} (ожидалось {expected})")


print("1) Daily 09:00:")
rec = {"name": "Тест"}  # без личного расписания -> глобальное
rs = {}
print("  --- до 09:00:")
due, why = sender.due_for_recipient(rec, dict(rs), CFG, now.replace(hour=8, minute=59))
check("не отправляем до времени", due, False)
print("  --- в 09:01 (первый запуск):")
due, why = sender.due_for_recipient(rec, dict(rs), CFG, now.replace(hour=9, minute=1))
check("отправляем после времени", due, True)
rs_sent = {"last_sent_date": "2026-12-17"}
print("  --- в 10:05 (уже отправлено сегодня):")
due, _ = sender.due_for_recipient(rec, dict(rs_sent), CFG, now)
check("дубль заблокирован", due, False)
print("  --- на следующий день 09:01 (после отправки вчера):")
rs_yesterday = {"last_sent_date": "2026-12-16"}
due, _ = sender.due_for_recipient(rec, dict(rs_yesterday), CFG, now.replace(hour=9, minute=1))
check("новый день - отправляем", due, True)
print("  --- ПК был выключен в 09:00, включили в 11:30 (догоняем):")
due, _ = sender.due_for_recipient(rec, dict(rs_yesterday), CFG, now.replace(hour=11, minute=30))
check("догоняющая отправка", due, True)

print("\n2) Каждые 5 минут (личное расписание):")
rec5 = {"name": "Тест", "schedule": {"type": "interval", "every_minutes": 5, "time": "09:00", "cron": ""}}
rs10 = {"last_sent_at": "2026-12-17T10:00:00"}
print("  --- прошло 4 минуты:")
due, _ = sender.due_for_recipient(rec5, dict(rs10), CFG, now.replace(hour=10, minute=4))
check("рано - не отправляем", due, False)
print("  --- прошло 5 минут:")
due, _ = sender.due_for_recipient(rec5, dict(rs10), CFG, now)
check("пора - отправляем", due, True)
print("  --- прошло 3 часа (ПК был выключен):")
due, _ = sender.due_for_recipient(rec5, dict(rs10), CFG, now.replace(hour=13, minute=0))
check("догоняем одной отправкой", due, True)
print("  --- первая отправка вообще:")
due, _ = sender.due_for_recipient(rec5, {}, CFG, now)
check("сразу отправляем", due, True)

print("\n3) Cron */5 (личное расписание):")
rec_cron = {"name": "Тест", "schedule": {"type": "cron", "cron": "*/5 * * * *", "time": "09:00", "every_minutes": 1}}
rs_checked = {"last_checked": "2026-12-17T10:04:00"}
print("  --- последняя проверка 10:04, сейчас 10:05:")
due, _ = sender.due_for_recipient(rec_cron, dict(rs_checked), CFG, now)
check("минута 10:05 попадает в */5", due, True)
rs_checked2 = {"last_checked": "2026-12-17T10:05:00"}
print("  --- последняя проверка 10:05, сейчас 10:06:")
due, _ = sender.due_for_recipient(rec_cron, dict(rs_checked2), CFG, now.replace(hour=10, minute=6))
check("минута 10:06 не попадает", due, False)
print("  --- ПК выключался: последняя проверка 10:05, сейчас 10:27 (пропущено 4 срабатывания):")
rs_gap = {"last_checked": "2026-12-17T10:05:00"}
due, _ = sender.due_for_recipient(rec_cron, dict(rs_gap), CFG, now.replace(hour=10, minute=27))
check("одна отправка за пропуск (без залпа)", due, True)
rs_gap2 = {"last_checked": "2026-12-17T10:28:00"}
print("  --- сразу после той отправки (10:28):")
due, _ = sender.due_for_recipient(rec_cron, dict(rs_gap2), CFG, now.replace(hour=10, minute=28))
check("следующая только в 10:30", due, False)

print("\n4) Личное расписание перекрывает глобальное:")
due, _ = sender.due_for_recipient(rec5, dict(rs10), CFG, now.replace(hour=10, minute=4))
check("личный интервал важнее глобального daily", due, False)

print()
if FAILURES:
    print(f"ПРОВАЛЕНО: {len(FAILURES)} -> {FAILURES}")
    sys.exit(1)
print("ВСЕ ТЕСТЫ ПРОЙДЕНЫ ✅")
