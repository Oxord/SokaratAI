"""A per-user review schedule derived from the latest observation of each topic."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

from .engine import EngineError
from .history import load_sessions
from .learning_loop import ReportNotFound, _read_report
from .nodes.save_session import SESSION_FILES_LOCK, _atomic_write_json
from .summary_builder import is_skipped

_VERSION = 1
_REPORT_ID = re.compile(r"[0-9a-fA-F-]{8,64}")


def _when(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _interval(score: int) -> tuple[int, str]:
    if score <= 3:
        return 1, "Тема пока даётся с трудом"
    if score <= 6:
        return 3, "Ответ частично раскрыл тему"
    if score <= 8:
        return 7, "Тема раскрыта, стоит закрепить"
    return 14, "Уверенный ответ, достаточно редкого повторения"


@dataclass(frozen=True)
class Observation:
    session_id: str
    number: int
    topic: str
    competency: bool
    score: int
    when: datetime
    source: str
    progress: dict

    @property
    def key(self) -> tuple[bool, str]:
        return self.competency, " ".join(self.topic.casefold().split())

    @property
    def record_key(self) -> str:
        return f"{self.number}:{self.source}"

    def view(self) -> dict:
        interval, reason = _interval(self.score)
        due = self.progress.get("due_at") or (self.when + timedelta(days=interval)).isoformat()
        revision = self.progress.get("revision", 0)
        return {
            "session_id": self.session_id, "number": self.number, "topic": self.topic, "score": self.score,
            "reason": reason, "interval_days": interval, "due_at": due,
            "revision": f"{self.source}:{revision}", "last_completed_at": self.progress.get("last_completed_at"),
        }


def _observations(data: dict, session_id: str, finished: datetime) -> Iterator[Observation]:
    scores = data.get("scores") or []
    questions = data.get("questions") or []
    if not questions and isinstance(data.get("qa_pairs"), list):
        scores = [item for item in data["qa_pairs"] if isinstance(item, dict)]
        questions = [{"question": item.get("question_text")} for item in scores]
    practice = data.get("learning_loop") or {}
    reviews = practice.get("reviews", {}) if practice.get("version") == 1 else {}
    storage = data.get("spaced_review") or {}
    progress = storage.get("items", {}) if storage.get("version") == _VERSION else {}

    for number, (question, score) in enumerate(zip(questions, scores), 1):
        if not isinstance(question, dict) or not isinstance(score, dict):
            continue
        skill = question.get("competency_skill") or score.get("competency_skill")
        if not skill:
            tags = question.get("skills") or score.get("skills_touched") or []
            skill = tags[0] if tags else question.get("competency_key")
        topic = str(skill or question.get("question") or "").strip()
        original = score.get("score")
        if not topic or type(original) is not int or not 0 <= original <= 10:
            continue
        updated = (reviews.get(str(number)) or {}).get("followup_result") or {}
        followup = updated.get("score")
        if type(followup) is int and 0 <= followup <= 10:
            source, value = "followup", followup
            observed = _when(updated.get("completed_at")) or finished
        else:
            source, value, observed = "interview", 0 if is_skipped(score) else original, finished
        yield Observation(session_id, number, topic, bool(skill), value, observed, source,
                          progress.get(f"{number}:{source}") or {})


def _latest(sessions_dir: Path, user: str) -> list[Observation]:
    if not user:
        return []
    result: dict[tuple[bool, str], Observation] = {}
    for row in load_sessions(sessions_dir):
        session_id = row["session_id"]
        if row["user_id"] != user or not _REPORT_ID.fullmatch(session_id):
            continue
        finished = _when(row["ts"])
        if finished is None:
            continue
        try:
            data = _read_report(sessions_dir / f"{session_id}.json", user)
        except ReportNotFound:
            continue
        for item in _observations(data, session_id, finished):
            previous = result.get(item.key)
            if previous is None or item.when >= previous.when:
                result[item.key] = item
    return list(result.values())


def list_review_items(sessions_dir: Path, user: str) -> list[dict]:
    return sorted((item.view() for item in _latest(sessions_dir, user)), key=lambda row: (row["due_at"], row["topic"]))


def update_review_item(
    sessions_dir: Path, user: str, session_id: str, number: int, revision: str,
    action: str, now: datetime | None = None,
) -> dict:
    now = now or datetime.now(timezone.utc)
    with SESSION_FILES_LOCK:
        item = next((row for row in _latest(sessions_dir, user) if row.session_id == session_id and row.number == number), None)
        if item is None:
            raise ReportNotFound
        view = item.view()
        if revision != view["revision"]:
            return view
        progress = dict(item.progress)
        if action == "complete":
            progress["last_completed_at"] = now.isoformat()
            due = now + timedelta(days=view["interval_days"])
        else:
            due = max(now, _when(view["due_at"]) or now) + timedelta(days=1)
        progress.update(due_at=due.isoformat(), revision=progress.get("revision", 0) + 1)
        path = sessions_dir / f"{session_id}.json"
        data = _read_report(path, user)
        storage = data.setdefault("spaced_review", {"version": _VERSION, "items": {}})
        if storage.get("version") != _VERSION:
            raise EngineError("Эта версия расписания пока не поддерживается.")
        storage["items"][item.record_key] = progress
        try:
            _atomic_write_json(path, data)
        except OSError as exc:
            raise EngineError("Не удалось обновить срок. Попробуй снова.") from exc
        return Observation(item.session_id, item.number, item.topic, item.competency, item.score, item.when, item.source, progress).view()
