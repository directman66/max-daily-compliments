# -*- coding: utf-8 -*-
"""Тесты категорий фраз (без сети): отдельные файлы + вкл/выкл у получателя."""

import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import importlib.util
import shutil
from pathlib import Path

spec = importlib.util.spec_from_file_location("sender", "sender.py")
sender = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sender)

FAILURES = []
TMP_DIR = Path("test_phrases_cat_tmp")
if TMP_DIR.exists():
    shutil.rmtree(TMP_DIR)
PHR = TMP_DIR / "phrases"
PHR.mkdir(parents=True)


def write_cat(name: str, text: str) -> None:
    (PHR / f"{name}.txt").write_text(text, encoding="utf-8")


def check(name: str, actual, expected) -> None:
    status = "OK " if actual == expected else "FAIL"
    if actual != expected:
        FAILURES.append(name)
    print(f"  [{status}] {name}: {actual!r}" + ("" if actual == expected else f" (ожидалось {expected!r})"))


# Категория = отдельный файл; внутри — просто фразы, без заголовков
write_cat("Утро", "# комментарий\nДоброе утро!\nС добрым утром!\n\n")
write_cat("Поддержка", "Ты справишься.\n")
write_cat("Юмор", "Ха-ха.\nОго!\n")

print("1) Каждая категория — отдельный файл:")
by_cat = sender.load_categories(PHR)
check("категории = имена файлов (по алфавиту)", list(by_cat), ["Поддержка", "Утро", "Юмор"])
check("Поддержка", by_cat.get("Поддержка"), ["Ты справишься."])
check("Утро (комментарии и пустые строки пропущены)", by_cat.get("Утро"), ["Доброе утро!", "С добрым утром!"])
check("Юмор", by_cat.get("Юмор"), ["Ха-ха.", "Ого!"])
check("файлы категорий найдены", len(sender.category_files(PHR)), 3)

print("\n2) Получатель без ограничений получает все категории:")
rec = {"name": "Тест"}
check("все 5 фраз", sender.phrases_for_recipient(rec, PHR),
      ["Ты справишься.", "Доброе утро!", "С добрым утром!", "Ха-ха.", "Ого!"])
check("включены все", sender.enabled_categories(rec, list(by_cat)), list(by_cat))

print("\n3) Отключение категорий у получателя (disabled_categories):")
rec_dis = {"name": "Тест", "disabled_categories": ["Юмор"]}
check("включены все, кроме Юмора", sender.enabled_categories(rec_dis, list(by_cat)), ["Поддержка", "Утро"])
check("фразы без Юмора", sender.phrases_for_recipient(rec_dis, PHR),
      ["Ты справишься.", "Доброе утро!", "С добрым утром!"])
rec_dis2 = {"name": "Тест", "disabled_categories": ["Юмор", "Поддержка"]}
check("включено только Утро", sender.phrases_for_recipient(rec_dis2, PHR),
      ["Доброе утро!", "С добрым утром!"])
rec_none = {"name": "Тест", "disabled_categories": ["Утро", "Поддержка", "Юмор"]}
check("отключены все — фраз нет", sender.phrases_for_recipient(rec_none, PHR), [])
check("пустой disabled_categories = все включены",
      sender.enabled_categories({"disabled_categories": []}, list(by_cat)), list(by_cat))
check("новая категория автоматически включена (не в disabled)",
      sender.enabled_categories({"disabled_categories": ["Юмор"]}, list(by_cat) + ["Новая"]),
      ["Поддержка", "Утро", "Новая"])

print("\n4) Старый формат categories (белый список) поддерживается:")
rec_old = {"name": "Тест", "categories": ["Утро", "Юмор"]}
check("только Утро+Юмор (порядок выбора)", sender.phrases_for_recipient(rec_old, PHR),
      ["Доброе утро!", "С добрым утром!", "Ха-ха.", "Ого!"])
rec_old["categories"] = ["Юмор", "Утро"]
check("порядок как у выбора", sender.phrases_for_recipient(rec_old, PHR),
      ["Ха-ха.", "Ого!", "Доброе утро!", "С добрым утром!"])
rec_old["categories"] = ["Утро", "Нет такой"]
check("неизвестная пропущена", sender.phrases_for_recipient(rec_old, PHR),
      ["Доброе утро!", "С добрым утром!"])
check("пустой список categories = все", sender.enabled_categories({"categories": []}, list(by_cat)), list(by_cat))

print("\n5) Несколько получателей — разные категории, файлы не меняются:")
before = {p.name: p.read_text(encoding="utf-8") for p in PHR.glob("*.txt")}
r1 = {"name": "А", "disabled_categories": ["Юмор"]}
r2 = {"name": "Б", "disabled_categories": ["Утро", "Поддержка"]}
check("А получает без Юмора", len(sender.phrases_for_recipient(r1, PHR)), 3)
check("Б получает только Юмор", sender.phrases_for_recipient(r2, PHR), ["Ха-ха.", "Ого!"])
after = {p.name: p.read_text(encoding="utf-8") for p in PHR.glob("*.txt")}
check("файлы категорий не изменились", after, before)

print("\n6) Ротация пересобирается при смене категорий:")
rstate = {"order": None, "pos": 0}
rec3 = {"name": "Тест"}
seen = set()
for _ in range(10):
    seen.add(sender.pick_phrase(sender.phrases_for_recipient(rec3, PHR), rstate))
check("до смены категорий — 5 фраз в ротации", len(seen), 5)
rec3["disabled_categories"] = ["Поддержка", "Утро"]
seen.clear()
for _ in range(10):
    seen.add(sender.pick_phrase(sender.phrases_for_recipient(rec3, PHR), rstate))
check("после смены — только Юмор", sorted(seen), ["Ого!", "Ха-ха."])

print("\n7) Нет категорий:")
empty = TMP_DIR / "empty"
empty.mkdir()
try:
    sender.phrases_for_recipient({"name": "Тест"}, empty)
    check("исключение FileNotFoundError", False, True)
except FileNotFoundError:
    check("исключение FileNotFoundError", True, True)

print("\n8) Автоперенос старого phrases.txt в отдельные файлы:")
MIG = TMP_DIR / "migrate"
(MIG).mkdir()
(MIG / "phrases.txt").write_text(
    "# старый формат\n# === Утро === (2 шт.)\nДоброе утро!\nС добрым утром!\n\n"
    "# === Юмор === (2 шт.)\nХа-ха.\nОго!\n",
    encoding="utf-8",
)
# точная копия стартового набора — дубль, должен исчезнуть
(MIG / "phrases_anya.txt").write_text((MIG / "phrases.txt").read_text(encoding="utf-8"), encoding="utf-8")
# личный файл с уникальной фразой — становится отдельной категорией
(MIG / "phrases_borya.txt").write_text("Доброе утро!\nСвоя фраза.\n", encoding="utf-8")
migrated = sender.ensure_phrases_migrated(MIG, MIG / "phrases")
check("перенос выполнен", migrated, True)
mig_cats = sender.load_categories(MIG / "phrases")
check("старые категории стали файлами", sorted(mig_cats), ["Личное — borya", "Утро", "Юмор"])
check("содержимое Утра", mig_cats.get("Утро"), ["Доброе утро!", "С добрым утром!"])
check("личная фраза сохранена", mig_cats.get("Личное — borya"), ["Своя фраза."])
check("старый phrases.txt удалён", (MIG / "phrases.txt").exists(), False)
check("дубль-копия удалена", (MIG / "phrases_anya.txt").exists(), False)
check("личный файл с уникальной фразой не удалён", (MIG / "phrases_borya.txt").exists(), True)
check("повторный вызов ничего не делает", sender.ensure_phrases_migrated(MIG, MIG / "phrases"), False)
# получатель со старой ссылкой на phrases.txt работает без изменений
check("старый получатель phrases_file=phrases.txt", sender.phrases_for_recipient(
    {"name": "Старый", "phrases_file": "phrases.txt"}, MIG / "phrases"),
    ["Своя фраза.", "Доброе утро!", "С добрым утром!", "Ха-ха.", "Ого!"])

shutil.rmtree(TMP_DIR, ignore_errors=True)
print()
if FAILURES:
    print(f"ПРОВАЛЕНО: {len(FAILURES)} -> {FAILURES}")
    sys.exit(1)
print("ВСЕ ТЕСТЫ ПРОЙДЕНЫ ✅")
