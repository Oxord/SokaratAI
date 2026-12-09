"""SQLite-backed training assignments for opt-in pilot groups."""
from __future__ import annotations

import argparse
import hashlib
import json
import secrets
import sqlite3
import statistics
import time
import uuid
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .config import settings
from .interview_rules import load_questions_db
from .prompts import load_prompt
from .storage import SQLiteStore

MIN_PARTICIPANTS = 5
_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_PLANS = {
    "python-junior": ("Python Developer", "py", ("Коллекции", "Декораторы", "Аргументы функций", "GIL")),
    "frontend-junior": (
        "Frontend Developer", "fe", ("Переменные", "Event Loop", "Сравнение", "Замыкания"),
    ),
    "product-junior": ("Product Manager", "pm", ("User Story", "MVP", "Методологии", "Бэклог")),
}
_MENTOR_GROUP = """
    SELECT g.id, g.name, o.demo FROM cohort_groups g
    JOIN cohort_organizations o ON o.id = g.organization_id
    JOIN cohort_mentors m ON m.organization_id = o.id
    WHERE g.id = ? AND m.user = ?
"""


class CohortError(ValueError):
    """Invalid input for an otherwise authorized operation."""


class CohortNotFound(CohortError):
    """The resource is absent or outside the current actor's scope."""


def _name(value: str) -> str:
    cleaned = " ".join(value.split())
    if not cleaned or len(cleaned) > 80:
        raise CohortError("Укажи название до 80 символов.")
    return cleaned


def _group(connection: sqlite3.Connection, group_id: str, mentor: str) -> tuple:
    result = connection.execute(_MENTOR_GROUP, (group_id, mentor)).fetchone()
    if result is None:
        raise CohortNotFound("Группа не найдена.")
    return result


def provision_organization(
    storage: SQLiteStore, name: str, mentor: str, *, demo: bool = False
) -> str:
    """Operator-only bootstrap. A mentor must already have an account."""
    organization_id = uuid.uuid4().hex
    with storage.connection() as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        if connection.execute("SELECT 1 FROM accounts WHERE name = ?", (mentor,)).fetchone() is None:
            raise CohortError("Сначала создай учётную запись наставника.")
        connection.execute(
            "INSERT INTO cohort_organizations VALUES (?, ?, ?)", (organization_id, _name(name), demo)
        )
        connection.execute("INSERT INTO cohort_mentors VALUES (?, ?)", (organization_id, mentor))
    return organization_id


def create_group(storage: SQLiteStore, mentor: str, organization_id: str, name: str) -> dict:
    group = {"id": uuid.uuid4().hex, "name": _name(name)}
    with storage.connection() as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        if connection.execute(
            "SELECT 1 FROM cohort_mentors WHERE organization_id = ? AND user = ?",
            (organization_id, mentor),
        ).fetchone() is None:
            raise CohortNotFound("Организация не найдена.")
        connection.execute(
            "INSERT INTO cohort_groups VALUES (?, ?, ?)", (group["id"], organization_id, group["name"])
        )
    return group


def _invite_digest(code: str) -> str:
    normalized = "".join(code.upper().split()).replace("-", "")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def create_invite(
    storage: SQLiteStore, group_id: str, mentor: str, days: int, max_uses: int
) -> dict:
    raw = "".join(secrets.choice(_ALPHABET) for _ in range(20))
    code = "-".join(raw[i:i + 5] for i in range(0, len(raw), 5))
    expires_at = int(time.time()) + days * 86400
    with storage.connection() as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        _group(connection, group_id, mentor)
        connection.execute(
            """INSERT INTO cohort_invites VALUES (?, ?, ?, ?)
               ON CONFLICT(group_id) DO UPDATE SET digest=excluded.digest,
                   expires_at=excluded.expires_at, remaining=excluded.remaining""",
            (group_id, _invite_digest(code), expires_at, max_uses),
        )
    return {"code": code, "expires_at": expires_at, "remaining": max_uses}


def revoke_invite(storage: SQLiteStore, group_id: str, mentor: str) -> None:
    with storage.connection() as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        _group(connection, group_id, mentor)
        connection.execute("DELETE FROM cohort_invites WHERE group_id = ?", (group_id,))


def join(storage: SQLiteStore, user: str, code: str, share_aggregates: bool) -> dict:
    if not share_aggregates:
        raise CohortError("Подтверди участие в обезличенной статистике группы.")
    with storage.connection() as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """SELECT g.id, g.name, i.remaining FROM cohort_invites i
               JOIN cohort_groups g ON g.id = i.group_id
               WHERE i.digest = ? AND i.expires_at > ?""",
            (_invite_digest(code), time.time()),
        ).fetchone()
        if row is None:
            raise CohortNotFound("Код приглашения недействителен.")
        group_id, name, remaining = row
        existing = connection.execute(
            "SELECT 1 FROM cohort_members WHERE group_id = ? AND user = ?", (group_id, user)
        ).fetchone()
        if existing is None:
            if remaining <= 0:
                raise CohortNotFound("Код приглашения недействителен.")
            connection.execute("INSERT INTO cohort_members VALUES (?, ?)", (group_id, user))
            connection.execute(
                "UPDATE cohort_invites SET remaining = remaining - 1 WHERE group_id = ?", (group_id,)
            )
    return {"id": group_id, "name": name}


def leave(storage: SQLiteStore, group_id: str, user: str) -> None:
    with storage.connection() as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """DELETE FROM cohort_runs WHERE user = ? AND assignment_id IN (
               SELECT id FROM cohort_assignments WHERE group_id = ?)""", (user, group_id)
        )
        connection.execute("DELETE FROM cohort_members WHERE group_id = ? AND user = ?", (group_id, user))


def _plan(plan_id: str) -> dict[str, Any]:
    try:
        role, prefix, skills = _PLANS[plan_id]
    except KeyError as exc:
        raise CohortError("Выбери доступную тренировку.") from exc
    bank = load_questions_db().get("roles", {}).get(role, {}).get("Junior", {}).get("technical", [])
    questions_by_id = {q["id"]: q for q in bank}
    try:
        questions = [questions_by_id[f"{prefix}_junior_tech_{i}"] for i in range(1, len(skills) + 1)]
    except KeyError as exc:
        raise CohortError("В банке сейчас нет полного набора вопросов для тренировки.") from exc
    return {"version": 1, "role": role, "level": "Junior", "skills": skills, "questions": questions}


def assign(storage: SQLiteStore, group_id: str, mentor: str, title: str, plan_id: str) -> dict:
    assignment = {"id": uuid.uuid4().hex, "title": _name(title)}
    plan = json.dumps(_plan(plan_id), ensure_ascii=False)
    with storage.connection() as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        _group(connection, group_id, mentor)
        connection.execute(
            "INSERT INTO cohort_assignments VALUES (?, ?, ?, ?)",
            (assignment["id"], group_id, assignment["title"], plan),
        )
    return assignment


def open_assignment(
    storage: SQLiteStore,
    assignment_id: str,
    user: str,
    snapshot: Callable[[dict, bool], dict],
    cutoff: float,
) -> dict:
    with storage.connection() as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        assignment = connection.execute(
            """SELECT a.plan, o.demo FROM cohort_assignments a
               JOIN cohort_groups g ON g.id = a.group_id
               JOIN cohort_organizations o ON o.id = g.organization_id
               JOIN cohort_members m ON m.group_id = g.id
               WHERE a.id = ? AND m.user = ?""", (assignment_id, user)
        ).fetchone()
        if assignment is None:
            raise CohortNotFound("Задание не найдено.")
        connection.execute("DELETE FROM live WHERE touched < ?", (cutoff,))
        current = connection.execute(
            """SELECT r.interview_id FROM cohort_runs r JOIN live l ON l.id = r.interview_id
               WHERE r.assignment_id = ? AND r.user = ? AND l.step = 'interview'""",
            (assignment_id, user),
        ).fetchone()
        if current is not None:
            return {"id": current[0]}
        connection.execute(
            """DELETE FROM cohort_runs WHERE assignment_id = ? AND user = ?
               AND interview_id NOT IN (SELECT id FROM reports)""", (assignment_id, user)
        )
        data = snapshot(json.loads(assignment[0]), bool(assignment[1]))
        connection.execute(
            "INSERT INTO live VALUES (?, ?, ?, 'interview', 1, ?)",
            (data["id"], user, data["touched_at"], json.dumps(data, ensure_ascii=False)),
        )
        connection.execute("INSERT INTO cohort_runs VALUES (?, ?, ?)", (data["id"], assignment_id, user))
    return {"id": data["id"]}


def _assignments(connection: sqlite3.Connection, group_id: str):
    for assignment_id, title, plan in connection.execute(
        "SELECT id, title, plan FROM cohort_assignments WHERE group_id = ? ORDER BY rowid", (group_id,)
    ):
        yield {"id": assignment_id, "title": title}, json.loads(plan)


def _own_assignment(
    connection: sqlite3.Connection, assignment_id: str, user: str, size: int, cutoff: float
) -> dict:
    active = None
    report = None
    complete = None
    for interview_id, step, touched, payload in connection.execute(
        """SELECT r.interview_id, l.step, l.touched, p.payload FROM cohort_runs r
           LEFT JOIN live l ON l.id = r.interview_id LEFT JOIN reports p ON p.id = r.interview_id
           WHERE r.assignment_id = ? AND r.user = ? ORDER BY r.rowid DESC""", (assignment_id, user)
    ):
        if step == "interview" and touched >= cutoff:
            active = interview_id
        if payload is not None:
            report = report or interview_id
            if len(json.loads(payload).get("scores") or []) == size:
                complete = complete or interview_id
    if active is not None:
        return {"status": "in_progress", "interview_id": active, "report_id": complete or report}
    if complete or report:
        return {"status": "completed" if complete else "partial", "report_id": complete or report}
    return {"status": "not_started"}


def dashboard(storage: SQLiteStore, user: str, cutoff: float) -> dict:
    organizations = []
    memberships = []
    with storage.connection() as connection:
        connection.execute("BEGIN")
        for org_id, name, demo in connection.execute(
            """SELECT o.id, o.name, o.demo FROM cohort_organizations o
               JOIN cohort_mentors m ON m.organization_id = o.id WHERE m.user = ?
               ORDER BY o.name, o.id""", (user,)
        ):
            groups = [
                {"id": group_id, "name": group_name}
                for group_id, group_name in connection.execute(
                    "SELECT id, name FROM cohort_groups WHERE organization_id = ? ORDER BY name, id",
                    (org_id,),
                )
            ]
            organizations.append({"id": org_id, "name": name, "demo": bool(demo), "groups": groups})
        for group_id, name, org_name, demo in connection.execute(
            """SELECT g.id, g.name, o.name, o.demo FROM cohort_members m
               JOIN cohort_groups g ON g.id = m.group_id
               JOIN cohort_organizations o ON o.id = g.organization_id WHERE m.user = ?
               ORDER BY g.name, g.id""", (user,)
        ):
            assignments = [
                {
                    **info, "role": plan["role"], "level": plan["level"],
                    **_own_assignment(connection, info["id"], user, len(plan["questions"]), cutoff),
                }
                for info, plan in _assignments(connection, group_id)
            ]
            memberships.append({
                "id": group_id, "name": name, "organization": org_name, "demo": bool(demo),
                "assignments": assignments,
            })
    plans = [{"id": key, "label": f"{name} · Junior"} for key, (name, _, _) in _PLANS.items()]
    return {"organizations": organizations, "memberships": memberships, "plans": plans}


def scoring_key() -> str:
    components = ["cohort-points-v1", settings.LLM_PROVIDER, settings.MODEL_TECH, load_prompt("analyzer")]
    return hashlib.sha256(json.dumps(components, ensure_ascii=False).encode("utf-8")).hexdigest()


def _comparable_attempt(report: dict, question_ids: list[str], key: str) -> tuple[float, list[bool]] | None:
    scores = report.get("scores") or []
    if len(scores) != len(question_ids):
        return None
    for score, question_id in zip(scores, question_ids):
        if (
            score.get("cohort_scoring_key") != key or score.get("question_id") != question_id
            or type(score.get("score")) is not int or not 0 <= score["score"] <= 10
        ):
            return None
    return (
        10 * statistics.fmean(score["score"] for score in scores),
        [score["intent"] == "answer" for score in scores],
    )


def _assignment_metrics(
    connection: sqlite3.Connection, assignment_id: str, group_id: str, plan: dict, key: str,
) -> dict | None:
    question_ids = [q["id"] for q in plan["questions"]]
    by_user: dict[str, list[tuple[float, list[bool]]]] = defaultdict(list)
    for user, payload in connection.execute(
        """SELECT r.user, p.payload FROM cohort_runs r JOIN reports p ON p.id = r.interview_id
           JOIN cohort_members m ON m.user = r.user AND m.group_id = ?
           WHERE r.assignment_id = ? ORDER BY p.rowid""", (group_id, assignment_id)
    ):
        attempt = _comparable_attempt(json.loads(payload), question_ids, key)
        if attempt is not None:
            by_user[user].append(attempt)
    if len(by_user) < MIN_PARTICIPANTS:
        return None
    latest = [attempts[-1] for attempts in by_user.values()]
    changes = [attempts[-1][0] - attempts[0][0] for attempts in by_user.values() if len(attempts) > 1]
    trend = None
    if len(changes) >= MIN_PARTICIPANTS:
        delta = statistics.fmean(changes)
        trend = "up" if delta >= 10 else "down" if delta <= -10 else "stable"
    skills = []
    for i, skill in enumerate(plan["skills"]):
        covered = sum(flags[i] for _, flags in latest)
        if min(covered, len(latest) - covered) >= MIN_PARTICIPANTS:
            skills.append({"name": skill, "coverage_band": _band(100 * covered / len(latest))})
        else:
            skills.append({"name": skill, "coverage_band": None})
    return {
        "score_band": _band(statistics.fmean(score for score, _ in latest)),
        "trend": trend,
        "skills": skills,
    }


def _band(value: float) -> list[int]:
    low = min(80, 20 * int(value // 20))
    return [low, 100 if low == 80 else low + 19]


def stats(storage: SQLiteStore, group_id: str, mentor: str) -> dict:
    with storage.connection() as connection:
        connection.execute("BEGIN")
        _, name, demo = _group(connection, group_id, mentor)
        members = connection.execute(
            "SELECT COUNT(*) FROM cohort_members WHERE group_id = ?", (group_id,)
        ).fetchone()[0]
        invite = connection.execute(
            "SELECT expires_at, remaining FROM cohort_invites WHERE group_id = ? AND expires_at > ?",
            (group_id, time.time()),
        ).fetchone()
        key = scoring_key()
        assignments = [
            {**info, "role": plan["role"], "level": plan["level"],
             "metrics": _assignment_metrics(connection, info["id"], group_id, plan, key)}
            for info, plan in _assignments(connection, group_id)
        ]
    return {
        "id": group_id, "name": name, "demo": bool(demo), "members": members,
        "min_participants": MIN_PARTICIPANTS, "assignments": assignments,
        "invite": {"expires_at": invite[0], "remaining": invite[1]} if invite else None,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=provision_organization.__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--mentor", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--demo", action="store_true")
    args = parser.parse_args()
    if not args.database.is_file():
        parser.error("Сначала настрой SQLite и создай учётную запись наставника.")
    try:
        organization_id = provision_organization(
            SQLiteStore(args.database), args.name, args.mentor.strip().lower(), demo=args.demo
        )
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps({"organization_id": organization_id, "demo": args.demo}))


if __name__ == "__main__":
    main()
