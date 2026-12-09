"""SQLite storage for a single-host web pilot."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Iterator

_SCHEMA_VERSION = 2
_APPLICATION_ID = 0x534F4B52  # SOKR
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS live (
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, touched REAL NOT NULL,
        step TEXT NOT NULL, revision INTEGER NOT NULL, payload TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS live_owner_step ON live (owner, step, touched DESC)",
    "CREATE INDEX IF NOT EXISTS live_touched ON live (touched)",
    """CREATE TABLE IF NOT EXISTS turns (
        interview_id TEXT NOT NULL REFERENCES live(id) ON DELETE CASCADE,
        revision INTEGER NOT NULL, fingerprint TEXT NOT NULL, response TEXT NOT NULL,
        PRIMARY KEY (interview_id, revision)
    )""",
    """CREATE TABLE IF NOT EXISTS reports (
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, payload TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS reports_owner ON reports (owner)",
    """CREATE TABLE IF NOT EXISTS accounts (
        name TEXT PRIMARY KEY, salt TEXT NOT NULL, hash TEXT NOT NULL
    )""",
)

_COHORT_SCHEMA = (
    """CREATE TABLE cohort_organizations (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, demo INTEGER NOT NULL CHECK(demo IN (0, 1))
    )""",
    """CREATE TABLE cohort_mentors (
        organization_id TEXT NOT NULL REFERENCES cohort_organizations(id) ON DELETE CASCADE,
        user TEXT NOT NULL REFERENCES accounts(name) ON DELETE CASCADE,
        PRIMARY KEY (organization_id, user)
    )""",
    """CREATE TABLE cohort_groups (
        id TEXT PRIMARY KEY,
        organization_id TEXT NOT NULL REFERENCES cohort_organizations(id) ON DELETE CASCADE,
        name TEXT NOT NULL
    )""",
    """CREATE TABLE cohort_members (
        group_id TEXT NOT NULL REFERENCES cohort_groups(id) ON DELETE CASCADE,
        user TEXT NOT NULL REFERENCES accounts(name) ON DELETE CASCADE,
        PRIMARY KEY (group_id, user)
    )""",
    """CREATE TABLE cohort_invites (
        group_id TEXT PRIMARY KEY REFERENCES cohort_groups(id) ON DELETE CASCADE,
        digest TEXT NOT NULL UNIQUE, expires_at INTEGER NOT NULL,
        remaining INTEGER NOT NULL CHECK (remaining >= 0)
    )""",
    """CREATE TABLE cohort_assignments (
        id TEXT PRIMARY KEY,
        group_id TEXT NOT NULL REFERENCES cohort_groups(id) ON DELETE CASCADE,
        title TEXT NOT NULL, plan TEXT NOT NULL
    )""",
    """CREATE TABLE cohort_runs (
        interview_id TEXT PRIMARY KEY,
        assignment_id TEXT NOT NULL REFERENCES cohort_assignments(id) ON DELETE CASCADE,
        user TEXT NOT NULL REFERENCES accounts(name) ON DELETE CASCADE
    )""",
    "CREATE INDEX cohort_groups_org ON cohort_groups(organization_id)",
    "CREATE INDEX cohort_members_user ON cohort_members(user)",
    "CREATE INDEX cohort_assignments_group ON cohort_assignments(group_id)",
    "CREATE INDEX cohort_runs_assigned_user ON cohort_runs(assignment_id, user)",
)


def _json(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _new_file(path: Path) -> None:
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)


def _integrity(connection: sqlite3.Connection) -> None:
    if connection.execute("PRAGMA quick_check").fetchone() != ("ok",):
        raise ValueError("SQLite: проверка целостности не прошла")


def _is_sokrat_database(connection: sqlite3.Connection) -> bool:
    application = connection.execute("PRAGMA application_id").fetchone()[0]
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    return application == _APPLICATION_ID and version in (1, _SCHEMA_VERSION)


def _copy_database(connection: sqlite3.Connection, target: Path) -> None:
    _new_file(target)
    try:
        with closing(sqlite3.connect(target)) as destination:
            connection.backup(destination)
            _integrity(destination)
    except BaseException:
        target.unlink(missing_ok=True)
        raise


class SQLiteStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            _new_file(self.path)
        except FileExistsError:
            pass
        with self.connection() as connection:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if not _is_sokrat_database(connection):
                    objects = connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' LIMIT 1"
                    ).fetchone()
                    application = connection.execute("PRAGMA application_id").fetchone()[0]
                    if version or objects or application:
                        raise ValueError("Файл не является поддерживаемой базой Сократа")
                    for statement in _SCHEMA:
                        connection.execute(statement)
                    connection.execute(f"PRAGMA application_id={_APPLICATION_ID}")
                if version < _SCHEMA_VERSION:
                    for statement in _COHORT_SCHEMA:
                        connection.execute(statement)
                    connection.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
            connection.execute("PRAGMA journal_mode=WAL")

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=10)) as connection:
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA secure_delete=ON")
            yield connection

    def create(self, snapshot: dict[str, Any], cutoff: float) -> bool:
        with self.connection() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            owner = snapshot["user_id"]
            if owner and connection.execute(
                "SELECT 1 FROM accounts WHERE name=?", (owner,)
            ).fetchone() is None:
                return False
            connection.execute("DELETE FROM live WHERE touched < ?", (cutoff,))
            connection.execute(
                "INSERT INTO live VALUES (?, ?, ?, ?, 1, ?)",
                (snapshot["id"], owner, snapshot["touched_at"], snapshot["step"], _json(snapshot)),
            )
        return True

    def load(self, interview_id: str, user: str, cutoff: float) -> tuple[int, dict] | None:
        with self.connection() as connection:
            row = connection.execute(
                """SELECT revision, payload FROM live
                   WHERE id=? AND (owner='' OR owner=?) AND touched>=?""",
                (interview_id, user, cutoff),
            ).fetchone()
        return (row[0], json.loads(row[1])) if row else None

    def active(self, user: str, cutoff: float) -> list[dict[str, Any]]:
        with self.connection() as connection:
            rows = connection.execute(
                """SELECT payload FROM live WHERE owner=? AND step='interview'
                   AND touched>=? ORDER BY touched DESC LIMIT 3""",
                (user, cutoff),
            ).fetchall()
        return [json.loads(row[0]) for row in rows]

    def reply(self, interview_id: str, user: str, revision: int) -> tuple[str, dict] | None:
        with self.connection() as connection:
            row = connection.execute(
                """SELECT fingerprint, response FROM turns JOIN live ON live.id=turns.interview_id
                   WHERE live.id=? AND (live.owner='' OR live.owner=?) AND turns.revision=?""",
                (interview_id, user, revision),
            ).fetchone()
        return (row[0], json.loads(row[1])) if row else None

    def save(
        self,
        snapshot: dict[str, Any],
        revision: int,
        *,
        reply: tuple[str, dict] | None = None,
        report: dict[str, Any] | None = None,
    ) -> bool:
        interview_id = snapshot["id"]
        with self.connection() as connection, connection:
            changed = connection.execute(
                """UPDATE live SET touched=?, step=?, revision=revision+1, payload=?
                   WHERE id=? AND revision=?""",
                (snapshot["touched_at"], snapshot["step"], _json(snapshot), interview_id, revision),
            ).rowcount
            if not changed:
                return False
            if reply is not None:
                fingerprint, response = reply
                connection.execute(
                    "INSERT INTO turns VALUES (?, ?, ?, ?)",
                    (interview_id, revision, fingerprint, _json(response)),
                )
            if report is not None:
                connection.execute(
                    "INSERT INTO reports VALUES (?, ?, ?)",
                    (interview_id, snapshot["user_id"], _json(report)),
                )
        return True

    def account(self, username: str) -> dict[str, str] | None:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT salt, hash FROM accounts WHERE name=?", (username,)
            ).fetchone()
        return {"salt": row[0], "hash": row[1]} if row else None

    def register(self, username: str, salt: str, password_hash: str) -> bool:
        with self.connection() as connection, connection:
            return bool(connection.execute(
                "INSERT INTO accounts VALUES (?, ?, ?) ON CONFLICT(name) DO NOTHING",
                (username, salt, password_hash),
            ).rowcount)

    def delete_user_data(
        self, username: str, delete_account: bool, *, salt: str
    ) -> tuple[int, bool]:
        if not username:
            return 0, False
        with self.connection() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                "SELECT 1 FROM accounts WHERE name=? AND salt=?", (username, salt)
            ).fetchone() is None:
                return 0, False
            reports = connection.execute("DELETE FROM reports WHERE owner=?", (username,)).rowcount
            connection.execute("DELETE FROM live WHERE owner=?", (username,))
            connection.execute("DELETE FROM cohort_runs WHERE user=?", (username,))
            account = delete_account and bool(connection.execute(
                "DELETE FROM accounts WHERE name=?", (username,)
            ).rowcount)
        return reports, account

    def report(self, session_id: str) -> dict[str, Any] | None:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT payload FROM reports WHERE id=?", (session_id,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def reports(self, limit: int | None = None, *, include_demo: bool = True) -> Iterator[dict[str, Any]]:
        with self.connection() as connection:
            for (payload,) in connection.execute(
                """SELECT payload FROM reports WHERE (? OR json_extract(payload, '$.cohort_demo') IS NOT 1)
                   ORDER BY id LIMIT ?""", (include_demo, -1 if limit is None else limit)
            ):
                yield json.loads(payload)

    def import_legacy(self, accounts: dict[str, dict[str, str]], reports: dict[str, dict]) -> None:
        with self.connection() as connection, connection:
            connection.executemany(
                "INSERT INTO accounts VALUES (?, ?, ?)",
                ((name, value["salt"], value["hash"]) for name, value in accounts.items()),
            )
            connection.executemany(
                "INSERT INTO reports VALUES (?, ?, ?)",
                ((key, str(value.get("user_id") or ""), _json(value))
                 for key, value in reports.items()),
            )

    def backup(self, target: Path) -> None:
        with self.connection() as connection:
            _copy_database(connection, target)

    @staticmethod
    def backup_file(source: Path, target: Path) -> None:
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as source_db:
            _integrity(source_db)
            if not _is_sokrat_database(source_db):
                raise ValueError("Версия схемы исходной базы SQLite не поддерживается")
            _copy_database(source_db, target)

    @staticmethod
    def restore(source: Path, target: Path) -> None:
        SQLiteStore.backup_file(source, target)
