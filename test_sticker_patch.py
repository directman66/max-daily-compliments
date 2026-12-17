# -*- coding: utf-8 -*-
"""Проверка патча: падает ли разбор стикера без поля time до и после патча."""

import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import pydantic
from pydantic import TypeAdapter

print("Версия pydantic:", pydantic.VERSION)

from pymax.types.domain.attachments.sticker import StickerAttachment
from pymax.types.domain.message import Attachment

# Минимальный payload стикера БЕЗ поля time (как теперь шлёт MAX)
payload = {
    "_type": "STICKER",
    "stickerId": 12345,
    "url": "https://example.com/sticker.json",
    "width": 100,
    "height": 100,
    "stickerType": "primary",
    "audio": False,
    "authorType": "USER",
}

print("\n[1] До патча (ожидаем ошибку):")
try:
    StickerAttachment.model_validate(payload)
    print("    Разобралось без патча (значит, баг уже не воспроизводится)")
except Exception as exc:  # noqa: BLE001
    print(f"    Падает, как и у пользователя: {type(exc).__name__}")

print("\n[2] Применяю патч...")
info = StickerAttachment.model_fields["time"]
info.default = None
info.default_factory = None
info.annotation = int | None
required_set = True
try:
    info.required = False
    required_set = True
except Exception:  # noqa: BLE001
    required_set = False
StickerAttachment.model_rebuild(force=True)
print(f"    required установлен напрямую: {required_set}")
print(f"    поле time обязательное? {info.is_required()}")
print(f"    default: {info.default!r}")

print("\n[3] После патча — класс напрямую (ожидаем успех):")
result = StickerAttachment.model_validate(payload)
print(f"    OK! sticker_id={result.sticker_id}, time={result.time}")

print("\n[4] После патча — через юнион вложений (как в реальном коде):")
adapter = TypeAdapter(Attachment)
result2 = adapter.validate_python(payload)
print(f"    OK! Разобралось как {type(result2).__name__}")
