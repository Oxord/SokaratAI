"""Offline import and verified SQLite backup/restore for the web pilot."""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from .config import SESSIONS_DIR
from .storage import SQLiteStore, _new_file
from .users import USERS_PATH

_SESSION_ID = re.compile(r"[0-9a-fA-F-]{8,64}")
_HEX = re.compile(r"[0-9a-fA-F]+")


def _read_object(path: Path) -> tuple[bytes, dict]:
    raw = path.read_bytes()
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"Повреждённый JSON: {path.name}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"Ожидался объект JSON: {path.name}")
    return raw, value


def _valid_account(name: str, record: object) -> bool:
    if not name or name != name.strip().lower() or not isinstance(record, dict):
        return False
    for key, size in (("salt", 32), ("hash", 64)):
        value = record.get(key)
        if not isinstance(value, str) or len(value) != size or not _HEX.fullmatch(value):
            return False
    return True


def migrate(
    users_path: Path,
    sessions_dir: Path,
    database: Path,
    *,
    backup: Path | None = None,
) -> dict[str, int]:
    """Validate without writes by default. Import only into a new database."""
    accounts = {}
    reports = {}
    originals = {}
    if users_path.exists():
        originals["users.json"], accounts = _read_object(users_path)
        for index, (name, record) in enumerate(accounts.items(), 1):
            if not _valid_account(name, record):
                raise ValueError(f"Запись пользователя №{index} не содержит корректный хеш PBKDF2")
    if sessions_dir.exists() and not sessions_dir.is_dir():
        raise ValueError("Путь к старым отчётам должен быть каталогом")
    for path in sorted(sessions_dir.glob("*.json")):
        if not _SESSION_ID.fullmatch(path.stem):
            raise ValueError(f"Некорректное имя отчёта: {path.name}")
        raw, report = _read_object(path)
        if not isinstance(report.get("summary"), dict):
            raise ValueError(f"В отчёте нет итогов: {path.name}")
        if report.get("session_id") not in (None, "", path.stem):
            raise ValueError(f"Номер сессии расходится с именем файла: {path.name}")
        owner = report.get("user_id")
        if owner not in (None, "") and (not isinstance(owner, str) or owner not in accounts):
            raise ValueError(f"Нет учётной записи владельца отчёта: {path.name}")
        json.dumps(report, allow_nan=False)
        reports[path.stem] = {**report, "session_id": path.stem}
        originals[f"sessions/{path.name}"] = raw

    if database.exists():
        raise FileExistsError("Импорт допускается только в новый файл базы")
    if backup is not None:
        if backup.resolve() == database.resolve():
            raise ValueError("Для архива и базы нужны разные пути")
        _new_file(backup)
        try:
            with ZipFile(backup, "w", compression=ZIP_DEFLATED) as archive:
                for name, source in originals.items():
                    archive.writestr(name, source)
        except BaseException:
            backup.unlink(missing_ok=True)
            raise
        database.parent.mkdir(parents=True, exist_ok=True)
        _new_file(database)
        try:
            SQLiteStore(database).import_legacy(accounts, reports)
        except BaseException:
            for suffix in ("-wal", "-shm", ""):
                Path(str(database) + suffix).unlink(missing_ok=True)
            raise
    return {"accounts": len(accounts), "reports": len(reports)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    migration = commands.add_parser("migrate")
    migration.add_argument("database", type=Path)
    migration.add_argument("--users", type=Path, default=USERS_PATH)
    migration.add_argument("--sessions", type=Path, default=SESSIONS_DIR)
    migration.add_argument("--backup", type=Path, help="Создать архив исходников и применить импорт")
    for name in ("backup", "restore"):
        operation = commands.add_parser(name)
        operation.add_argument("source", type=Path)
        operation.add_argument("target", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "migrate":
            counts = migrate(args.users, args.sessions, args.database, backup=args.backup)
            print(json.dumps({"mode": "apply" if args.backup else "dry-run", **counts}))
        elif args.command == "backup":
            if not args.source.is_file():
                raise FileNotFoundError("Исходная база не найдена")
            SQLiteStore.backup_file(args.source, args.target)
        else:
            SQLiteStore.restore(args.source, args.target)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
