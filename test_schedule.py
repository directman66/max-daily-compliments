# -*- coding: utf-8 -*-
"""Тесты cron-движка расписаний (без сети)."""

import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import importlib.util
from datetime import datetime

spec = importlib.util.spec_from_file_location("sender", "sender.py")
sender = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sender)

now = datetime(2026, 12, 17, 10, 5)
CFG = {"default_cron": "0 9 * * *"}
FAILURES = []


def check(name: str, actual: bool, expected: bool) -> None:
    status = "OK " if actual == expected else "FAIL"
    if actual != expected:
        FAILURES.append(name)
    print(f"  [{status}] {name}: {actual} (ожидалось {expected})")


print("1) Cron по умолчанию 0 9 * * * (получатель без своего cron):")
rec = {"name": "Тест"}  # cron возьмётся из default_cron
print("  --- сейчас 08:59:")
due, _ = sender.due_for_recipient(rec, {}, CFG, now.replace(hour=8, minute=59))
check("до 09:00 не отправляем", due, False)
print("  --- сейчас 09:01 (первый запуск):")
due, _ = sender.due_for_recipient(rec, {}, CFG, now.replace(hour=9, minute=1))
check("в 09:01 догоняем 09:00", due, True)
print("  --- сейчас 09:02 (первый запуск, слот 09:00 уже за окном):")
due, _ = sender.due_for_recipient(rec, {}, CFG, now.replace(hour=9, minute=2))
check("ждём завтрашнего слота", due, False)
print("  --- уже отправлено сегодня (проверка была 10:00):")
rs = {"last_checked": "2026-12-17T10:00:00", "last_sent_date": "2026-12-17"}
due, _ = sender.due_for_recipient(rec, rs, CFG, now)
check("повтора в тот же день нет", due, False)
print("  --- вчера отправляли в 09:05, сегодня 09:01:")
rs_y = {"last_checked": "2026-12-16T09:05:00"}
due, _ = sender.due_for_recipient(rec, rs_y, CFG, now.replace(hour=9, minute=1))
check("новый день - отправляем", due, True)
print("  --- ПК был выключен в 09:00, включили в 11:30:")
rs_y2 = {"last_checked": "2026-12-16T09:05:00"}
due, _ = sender.due_for_recipient(rec, rs_y2, CFG, now.replace(hour=11, minute=30))
check("догоняющая отправка", due, True)
print("  --- и сразу после неё (11:31):")
rs_c = {"last_checked": "2026-12-17T11:30:00"}
due, _ = sender.due_for_recipient(rec, rs_c, CFG, now.replace(hour=11, minute=31))
check("следующая только завтра", due, False)

print("\n2) Личный cron */5 * * * *:")
rec5 = {"name": "Тест", "cron": "*/5 * * * *"}
rs_104 = {"last_checked": "2026-12-17T10:04:00"}
print("  --- проверка была 10:04, сейчас 10:05:")
due, _ = sender.due_for_recipient(rec5, dict(rs_104), CFG, now)
check("минута 10:05 попадает", due, True)
rs_105 = {"last_checked": "2026-12-17T10:05:00"}
print("  --- проверка была 10:05, сейчас 10:06:")
due, _ = sender.due_for_recipient(rec5, dict(rs_105), CFG, now.replace(hour=10, minute=6))
check("минута 10:06 не попадает", due, False)
rs_gap = {"last_checked": "2026-12-17T10:05:00"}
print("  --- пауза до 10:27 (пропущено 4 срабатывания):")
due, _ = sender.due_for_recipient(rec5, dict(rs_gap), CFG, now.replace(hour=10, minute=27))
check("одна отправка за пропуск", due, True)
rs_28 = {"last_checked": "2026-12-17T10:28:00"}
print("  --- проверка была 10:28, сейчас 10:28:")
due, _ = sender.due_for_recipient(rec5, dict(rs_28), CFG, now.replace(hour=10, minute=28))
check("следующая в 10:30", due, False)

print("\n3) Миграция старых расписаний v1.x в cron:")
cases = [
    ({"type": "daily", "time": "09:00"}, "0 9 * * *"),
    ({"type": "daily", "time": "21:30"}, "30 21 * * *"),
    ({"type": "interval", "every_minutes": 5}, "*/5 * * * *"),
    ({"type": "interval", "every_minutes": 60}, "0 * * * *"),
    ({"type": "interval", "every_minutes": 7}, "0 9 * * *"),
    ({}, "0 9 * * *"),
]
for legacy, expected in cases:
    actual = sender.cron_from_legacy(legacy)
    check(f"{legacy} -> {expected}", actual == expected, True)

print("\n4) Некорректный cron:")
rec_bad = {"name": "Тест", "cron": "не cron"}
due, why = sender.due_for_recipient(rec_bad, {}, CFG, now)
check("не отправляем", due, False)
print(f"  причина: {why}")

print()
if FAILURES:
    print(f"ПРОВАЛЕНО: {len(FAILURES)} -> {FAILURES}")
    sys.exit(1)
print("ВСЕ ТЕСТЫ ПРОЙДЕНЫ ✅")
