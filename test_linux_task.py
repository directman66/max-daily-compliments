# -*- coding: utf-8 -*-
"""Тесты кроссплатформенной задачи планировщика (systemd user timer, Linux)."""

import sys
import tempfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import importlib.util

spec = importlib.util.spec_from_file_location("sender", "sender.py")
sender = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sender)

FAILURES = []


def check(name: str, actual, expected) -> None:
    ok = actual == expected
    if not ok:
        FAILURES.append(name)
    print(f"  [{'OK ' if ok else 'FAIL'}] {name}: {actual!r}" + ("" if ok else f" (ожидалось {expected!r})"))


print("1) Установка systemd-таймера (со стабом systemctl):")
calls = []


def fake_run(args, **kwargs):
    calls.append(list(args) if isinstance(args, (list, tuple)) else args)

    class R:
        returncode = 0
        stdout = "enabled\n"

    return R()


tmp = Path(tempfile.mkdtemp(prefix="systemd_test_"))
orig_dir_fn = sender._systemd_dir
orig_run = sender.subprocess.run
sender._systemd_dir = lambda: tmp
sender.subprocess.run = fake_run
try:
    check("install_task_linux -> True", sender.install_task_linux(), True)
    service = tmp / "max-daily-compliment.service"
    timer = tmp / "max-daily-compliment.timer"
    check("создан .service", service.exists(), True)
    check("создан .timer", timer.exists(), True)
    stext = service.read_text(encoding="utf-8")
    check("в сервисе WorkingDirectory", "WorkingDirectory=" in stext, True)
    check("в сервисе sender.py send", "sender.py send" in stext, True)
    ttext = timer.read_text(encoding="utf-8")
    check("тик каждую минуту", "OnCalendar=minutely" in ttext, True)
    check("Persistent=true (догонять после простоя)", "Persistent=true" in ttext, True)
    systemctl_calls = [c for c in calls if isinstance(c, list) and c[:1] == ["systemctl"]]
    check("daemon-reload вызван", any("daemon-reload" in c for c in systemctl_calls), True)
    check("enable --now вызван",
          any(c[2:4] == ["enable", "--now"] for c in systemctl_calls), True)

    print("\n2) Статус задачи на Linux:")
    status = sender.task_status()
    check("задача установлена", status["installed"], True)
    check("в статусе нет исключений", "next_run" in status, True)

    print("\n3) Удаление задачи:")
    check("uninstall_task_linux -> True", sender.uninstall_task_linux(), True)
    check(".service удалён", service.exists(), False)
    check(".timer удалён", timer.exists(), False)

    print("\n4) Общие run_install/run_uninstall переключаются по платформе:")
    sender.IS_WINDOWS = False
    check("run_install_task на Linux-ветке", sender.run_install_task(), True)
    check("run_uninstall_task на Linux-ветке", sender.run_uninstall_task(), True)
finally:
    sender._systemd_dir = orig_dir_fn
    sender.subprocess.run = orig_run

print()
if FAILURES:
    print(f"ПРОВАЛЕНО: {len(FAILURES)} -> {FAILURES}")
    sys.exit(1)
print("ВСЕ ТЕСТЫ LINUX-ЗАДАЧИ ПРОЙДЕНЫ ✅")
