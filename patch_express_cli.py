# -*- coding: utf-8 -*-
"""Патч express-cli для Windows: POSIX-права и fsync каталога в session.mjs и vault.mjs.

express-cli 0.2.0 проверяет приватность папки/файлов по POSIX-битам
(stat.mode & 0o077) и владельцу (stat.uid === process.getuid()), но Node на
Windows для любой NTFS-папки возвращает mode rwx-rw-rw (биты групп всегда
«включены»), а process.getuid отсутствует. Поэтому проверки
SESSION_DIRECTORY_NOT_PRIVATE / SESSION_FILE_NOT_PRIVATE /
ARCHIVE_DIRECTORY_NOT_PRIVATE / ARCHIVE_KEY_NOT_PRIVATE не проходят никогда.
Реальная приватность на NTFS обеспечивается ACL — приложение закрывает
папку express-session через icacls (только текущий пользователь).

Кроме того, CLI после сохранения сессии или ключа архива открывает каталог
и делает fsync — на Windows это EPERM (у нового QR-входа уже после
сохранения токена). Патч пропускает синхронизацию каталога на win32.

Скрипт находит установленный express-cli и меняет проверки так, чтобы на
Windows они не смотрели на фиктивные POSIX-биты и getuid (на Linux/macOS всё
остаётся как было). Запуск идемпотентен: повторный запуск ничего не меняет
и доносит новые правки до ранее пропатченного клона.
"""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# (файл, было, стало, признак что замена уже сделана) — пары для клона CLI.
# 1–4: фиктивные POSIX-права и getuid на Windows.
# 5–6: синхронизация каталога через fsync/open(dir) — на Windows это EPERM
#      (проявляется после подтверждения QR: токен уже сохранён, а CLI падает).
PATCHES = [
    (
        "net/session.mjs",
        """    (stat.mode & 0o077) !== 0 ||
    (process.getuid && stat.uid !== process.getuid())
  )
    throw new ExpressError('SESSION_DIRECTORY_NOT_PRIVATE');""",
        """    (process.platform !== 'win32' && (stat.mode & 0o077) !== 0) ||
    (process.getuid && stat.uid !== process.getuid())
  )
    throw new ExpressError('SESSION_DIRECTORY_NOT_PRIVATE');""",
        "process.platform !== 'win32' && (stat.mode & 0o077)",
    ),
    (
        "net/session.mjs",
        """      (stat.mode & 0o077) !== 0 ||
      (process.getuid && stat.uid !== process.getuid()) ||""",
        """      (process.platform !== 'win32' && (stat.mode & 0o077) !== 0) ||
      (process.getuid && stat.uid !== process.getuid()) ||""",
        "process.platform !== 'win32' && (stat.mode & 0o077)",
    ),
    (
        "storage/vault.mjs",
        "  if (!ds.isDirectory() || ds.mode & 0o077 || ds.uid !== process.getuid())",
        "  if (!ds.isDirectory() || (process.platform !== 'win32' && ds.mode & 0o077) "
        "|| (process.getuid && ds.uid !== process.getuid()))",
        "process.platform !== 'win32' && ds.mode & 0o077",
    ),
    (
        "storage/vault.mjs",
        "    if (!st.isFile() || st.mode & 0o077 || st.uid !== process.getuid() || st.size !== 32)",
        "    if (!st.isFile() || (process.platform !== 'win32' && st.mode & 0o077) "
        "|| (process.getuid && st.uid !== process.getuid()) || st.size !== 32)",
        "process.platform !== 'win32' && st.mode & 0o077",
    ),
    (
        "net/session.mjs",
        """    await rename(tmp, resolve(file));
    const dh = await open(dir, constants.O_RDONLY);
    try {
      await dh.sync();
    } finally {
      await dh.close();
    }""",
        """    await rename(tmp, resolve(file));
    // On Windows opening/syncing a directory handle fails with EPERM.
    if (process.platform !== 'win32') {
      const dh = await open(dir, constants.O_RDONLY);
      try {
        await dh.sync();
      } finally {
        await dh.close();
      }
    }""",
        "On Windows opening/syncing a directory handle fails with EPERM.",
    ),
    (
        "storage/vault.mjs",
        """        const d = openSync(dir, constants.O_RDONLY);
        try {
          fsyncSync(d);
        } finally {
          closeSync(d);
        }""",
        """        if (process.platform !== 'win32') {
          const d = openSync(dir, constants.O_RDONLY);
          try {
            fsyncSync(d);
          } finally {
            closeSync(d);
          }
        }""",
        """if (process.platform !== 'win32') {
          const d = openSync(dir, constants.O_RDONLY);""",
    ),
]
# Файлы, которые патчим (порядок важен только для вывода)
PATCH_FILES = ["net/session.mjs", "storage/vault.mjs"]


def dirs_from_command(command: list[str] | None) -> list[Path]:
    """Каталог клона express-cli по команде запуска (node .../cli.mjs, *.cmd-шим)."""
    out: list[Path] = []
    for part in command or []:
        raw = str(part).strip().strip('"')
        if not raw:
            continue
        low = raw.lower()
        path = Path(raw)
        if low.endswith((".mjs", ".js")) and path.is_file():
            if (path.resolve().parent / "net" / "session.mjs").is_file():
                out.append(path.resolve().parent)
        elif low.endswith((".cmd", ".bat", ".ps1")) and path.is_file():
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            # npm-шим обычно ссылается на node_modules\express-cli\cli.mjs
            for match in re.finditer(r'[^\s"\']*node_modules[\\/]express-cli', text):
                rel = match.group(0).replace("\\", "/")
                # Отбрасываем префикс шима (%~dp0, %dp0% и т.п.) — путь от папки шима.
                idx = rel.find("node_modules")
                if idx > 0:
                    rel = rel[idx:]
                cand = (path.parent / rel).resolve()
                if (cand / "net" / "session.mjs").is_file():
                    out.append(cand)
    return out


def candidate_dirs(command: list[str] | None = None) -> list[Path]:
    """Где может жить клон express-cli (локально или через npm link)."""
    here = Path(__file__).resolve().parent
    out = list(dirs_from_command(command)) + [
        here / ".express",                      # клон внутри проекта (как в chatstat)
        here.parent / "express-cli",            # рядом с проектом
        Path.home() / "Documents" / "express-cli",
        Path.home() / "express-cli",
        Path("C:/tools/express-cli"),
    ]
    npm = shutil.which("npm")  # на Windows это npm.cmd — без which не найти
    if npm:
        try:
            hidden: dict = {}
            if os.name == "nt":
                # не показывать окно cmd при каждом запуске (pythonw/планировщик)
                hidden["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            root = subprocess.run(
                [npm, "root", "-g"], capture_output=True, text=True,
                timeout=30, check=False, **hidden,
            ).stdout.strip()
            if root:
                global_dir = Path(root) / "express-cli"
                if global_dir.exists():  # npm link: это симлинк на настоящий клон
                    out.insert(0, global_dir.resolve())
        except (OSError, subprocess.SubprocessError):
            pass
    return out


def patch_file(cli_dir: Path, rel: str) -> str:
    """Патчит один файл. Возвращает: patched / already / changed-format / missing."""
    target = cli_dir / rel
    if not target.is_file():
        return "missing"
    src = io.open(target, encoding="utf-8").read()
    rel_patches = [p for p in PATCHES if p[0] == rel]
    changed = 0
    for _rel, old, new, _marker in rel_patches:
        if old in src:
            src = src.replace(old, new)
            changed += 1
    if changed:
        io.open(target, "w", encoding="utf-8", newline="").write(src)
        return "patched"
    # Ничего не заменили: либо все патчи уже на месте, либо формат изменился
    if all(marker in src for _rel, _old, _new, marker in rel_patches):
        return "already"
    return "changed-format"


def patch_one(cli_dir: Path) -> list[tuple[str, str]]:
    """Патчит все известные файлы CLI. Возвращает [(файл, статус)]."""
    results: list[tuple[str, str]] = []
    for rel in PATCH_FILES:
        if (cli_dir / rel).is_file():
            results.append((rel, patch_file(cli_dir, rel)))
    if not results:
        return [("net/session.mjs", "missing")]
    return results


def main() -> int:
    if os.name != "nt":
        print("Windows не требуется — проверка POSIX-прав в CLI корректна, пропускаю.")
        return 0
    seen: set[Path] = set()
    dirs: list[Path] = []
    for cli_dir in candidate_dirs(sys.argv[1:] or None):
        try:
            key = cli_dir.resolve()
        except OSError:
            key = cli_dir
        if key in seen:
            continue
        seen.add(key)
        if (cli_dir / "net" / "session.mjs").is_file():
            dirs.append(cli_dir)
    if not dirs:
        print("express-cli не найден (нужен клон с net/session.mjs) — патч не применён.")
        print("Искал:", ", ".join(str(p) for p in seen) or "(нигде)")
        return 1
    ok = False
    for cli_dir in dirs:
        for rel, status in patch_one(cli_dir):
            shown = str(cli_dir / rel.replace("/", os.sep))
            if status == "patched":
                print(f"[OK] Патч применён: {shown}")
                ok = True
            elif status == "already":
                print(f"[OK] Уже пропатчен: {shown}")
                ok = True
            else:
                print(f"[!] {cli_dir}: {rel} изменился в новой версии CLI —")
                print("    проверьте вручную проверки mode & 0o077 / getuid (см. README).")
    if not ok:
        return 1
    print("\nТеперь приватность на Windows обеспечивает NTFS-ACL (icacls),")
    print("которую выставляет приложение автоматически.")
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    sys.exit(main())
