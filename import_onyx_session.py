# -*- coding: utf-8 -*-
"""Собирает сессию express-cli (session.json) из установленного рядом ONYX desktop
для Windows: читает секреты из Windows Credential Manager (их пишет node-keytar
от имени текущего пользователя) и раскладывает в формат net/session.mjs.

Секреты не печатаются. Запуск: python import_onyx_session.py <session.json>
"""

import ctypes
import json
import sys
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path

PREFIX = "Onyx desktop/"

TARGETS = [
    "auth.user",
    "auth.encryptionKeys",
]
# ONYX пишет и целые JSON-объекты, и отдельные поля — читаем оба варианта.
SCALAR_FIELDS = [
    "auth.user.huid",
    "auth.user.udid",
    "auth.user.rtsHost",
    "auth.user.ctsServer",
    "auth.user.rtsServerId",
    "auth.user.ctsServerId",
    "auth.user.keyId",
    "auth.user.authStatus",
    "auth.user.isGuest",
    "auth.user.active",
    "auth.user.ctsAuthToken",
    "auth.user.registrationIdKeys",
]
ENC_USER_FIELDS = ["auth.encryptionKeys.user"]
ENC_SERVER_FIELDS = ["auth.encryptionKeys.server"]


class CREDENTIAL(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


def cred_read(target: str):
    advapi32 = ctypes.WinDLL("advapi32")
    cred = ctypes.pointer(CREDENTIAL())
    if not advapi32.CredReadW(target, 1, 0, ctypes.byref(cred)):
        return None
    blob = b""
    size = cred.contents.CredentialBlobSize
    if size and cred.contents.CredentialBlob:
        blob = ctypes.string_at(cred.contents.CredentialBlob, size)
    advapi32.CredFree(cred)
    return blob


def decode(blob):
    if not blob:
        return ""
    if len(blob) >= 2 and blob[1] == 0 and blob[0] != 0:
        try:
            return blob.decode("utf-16-le")
        except UnicodeDecodeError:
            pass
    return blob.decode("utf-8", errors="replace")


def read_value(field: str):
    """Возвращает строку/JSON-значение поля из Credential Manager."""
    blob = cred_read(PREFIX + field)
    if blob is None:
        # ONYX (electron-store/keytar) может хранить все auth-поля одним JSON.
        return None
    text = decode(blob).rstrip("\x00")
    if not text:
        return None
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return text


def origin(value: str) -> str:
    value = str(value).strip()
    if "://" not in value:
        value = "https://" + value
    return value.rstrip("/")


def b64len(value):
    import base64

    try:
        return len(base64.b64decode(value, validate=True))
    except Exception:
        return -1


def build():
    scalars = {f: read_value(f) for f in SCALAR_FIELDS}
    user_json = read_value("auth.user") if not scalars.get("auth.user.ctsAuthToken") else None

    def pick(name):
        value = scalars.get("auth.user." + name)
        if value is None and isinstance(user_json, dict):
            value = user_json.get(name)
        return value

    # encryptionKeys: либо один JSON {user, server}, либо отдельные поля.
    enc = read_value("auth.encryptionKeys")
    enc_user = read_value("auth.encryptionKeys.user")
    enc_user = enc_user if enc_user is not None else (enc if isinstance(enc, dict) and "signKeys" in enc else None)
    if isinstance(enc_user, dict) and "user" in enc_user and "signKeys" not in enc_user:
        enc_user = enc_user["user"]

    if not isinstance(enc_user, dict):
        raise SystemExit("ONYX_KEYS_REQUIRED: не найдены ключи шифрования ONYX в Credential Manager")
    if pick("authStatus") != "registered" or pick("isGuest") or pick("active") is False:
        raise SystemExit("ONYX_SESSION_NOT_READY: ONYX не авторизован (authStatus=%r)" % pick("authStatus"))

    keys = enc_user
    sign_keys = keys.get("signKeys") or {}
    private_cts = (keys.get("privateKeys") or {}).get("cts") or {}
    public_cts = (keys.get("publicKeys") or {}).get("cts") or {}
    sign_public = sign_keys.get("public") or {}
    sign_private = sign_keys.get("private") or {}

    if sign_keys.get("keyType") != "ed25519":
        raise SystemExit("ONYX_KEYS_REQUIRED: signKeys.keyType=%r" % sign_keys.get("keyType"))
    if not private_cts.get("body") or not public_cts.get("body") or not sign_private.get("body"):
        raise SystemExit("ONYX_KEYS_REQUIRED: неполные ключи ONYX")
    if private_cts.get("publicKeyId") != public_cts.get("id"):
        raise SystemExit("ONYX_KEY_PAIR_MISMATCH: e2e keyId")

    rts_host = pick("rtsHost") or ""
    cts_host = pick("ctsServer") or ""
    token = pick("ctsAuthToken")
    huid = pick("huid")
    udid = pick("udid")
    if not token or not huid or not udid or not cts_host:
        raise SystemExit("ONYX_SESSION_NOT_READY: не хватает токена/huid/udid/ctsServer")

    session = {
        "version": 1,
        "phase": "ready",
        "server": origin(cts_host),
        "token": token,
        "accountId": huid,
        "deviceId": udid,
        "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "e2e": {
            "keyId": public_cts.get("id"),
            "privateKey": private_cts.get("body"),
        },
        "signing": {
            "id": sign_public.get("id"),
            "publicKey": sign_public.get("body"),
            "privateKey": sign_private.get("body"),
        },
        "importedFrom": "onyx-windows",
        "sharedDevice": True,
    }

    checks = {
        "e2e.privateKey": b64len(session["e2e"]["privateKey"]),
        "signing.privateKey": b64len(session["signing"]["privateKey"]),
        "signing.publicKey": b64len(session["signing"]["publicKey"]),
        "token len": len(str(token)),
    }
    return session, {"rtsHost": rts_host, "ctsServer": cts_host, "checks": checks}


def main():
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("session.json")
    session, info = build()
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".tmp")
    tmp.write_text(json.dumps(session, ensure_ascii=False), encoding="utf-8")
    tmp.replace(out)
    print("Сессия ONYX собрана:", out)
    print("  server (RTS/CTS из ONYX):", info["ctsServer"])
    print("  rtsHost:", info["rtsHost"])
    print("  проверки размеров ключей:", info["checks"])


if __name__ == "__main__":
    main()
