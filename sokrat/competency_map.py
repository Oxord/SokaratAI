"""Vacancy-aligned interview planning and deterministic question selection."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace
from typing import Any

from .gap_analysis import canonical_skill, skill_pattern, skill_quote
from .question_generator import _normalize_question
from .resume_parser import scrub_pii

MAP_VERSION = 1
MAX_SKILLS = 10
MAX_CHECKS_PER_SKILL = 2
MUST_HAVE = "must_have"
NICE_TO_HAVE = "nice_to_have"

_PARTS = re.compile(r"\s*;\s*|(?<=[.!?])\s+|\s+(?:но|однако|but|however)\s+", re.I)
_OPTIONAL = re.compile(
    r"^(?:будет\s+плюсом|плюсом|желательно|преимуществом\s+будет|будет\s+преимуществом|"
    r"необязательн\w*|опционально|nice[ -]to[ -]have|preferred|bonus|optional|will\s+be\s+a\s+plus)\b", re.I,
)
_REQUIRED = re.compile(
    r"^(?:обязательн\w*|требовани[яе]|требуется|нуж(?:ен|на|но|ны)|мы\s+ожидаем|"
    r"must[ -]have|required|requirements|we\s+(?:require|expect))\b", re.I,
)
_END_OF_SECTION = re.compile(
    r"^(?:условия|мы\s+предлагаем|обязанности|о\s+компании|описание|"
    r"responsibilities|benefits|about|description)\s*(?:\([^()]*\)\s*)?:",
    re.I,
)
_EXCLUDED = re.compile(
    r"^(?:не\s+(?:требуется|нуж(?:ен|на|но|ны))|not\s+(?:needed|required)|no\s+need\s+for)\b",
    re.I,
)


@dataclass(frozen=True)
class Competency:
    key: str
    skill: str
    priority: str = MUST_HAVE
    priority_source: str = "assumption"
    source_quote: str | None = None


@dataclass
class Observations:
    asked: int = 0
    observed: int = 0
    last_score: int | None = None


def _source_parts(text: str) -> list[tuple[str, str | None]]:
    parts = []
    section = None
    for line in scrub_pii(text).splitlines():
        stripped = line.lstrip(" \t-•*#").rstrip()
        for part in _PARTS.split(line):
            part = part.lstrip(" \t-•*#").rstrip()
            if not part:
                continue
            if _END_OF_SECTION.search(part):
                section = None
            if _EXCLUDED.search(part):
                parts.append((part, "excluded"))
                continue
            priority = NICE_TO_HAVE if _OPTIONAL.search(part) else None
            if priority is None and _REQUIRED.search(part):
                priority = MUST_HAVE
            if priority and ":" in part and part == stripped:
                section = priority
            parts.append((part, priority or section))
    return parts


def extract_competencies(skills: list[str], vacancy_text: str) -> list[Competency]:
    parts = _source_parts(vacancy_text)
    result = {}
    for skill in skills:
        label = skill.strip()
        key = canonical_skill(label)
        if not key or key in result:
            continue
        pattern = skill_pattern(key)
        matches = [
            (priority, skill_quote(text, match))
            for text, priority in parts if (match := pattern.search(text))
        ]
        supported = [item for item in matches if item[0] != "excluded"]
        if matches and not supported:
            continue
        priority, quote = min(
            supported, key=lambda item: (MUST_HAVE, NICE_TO_HAVE, None).index(item[0]),
            default=(None, None),
        )
        result[key] = Competency(
            key, label, priority or MUST_HAVE, "vacancy" if priority else "assumption", quote,
        )
        if len(result) == MAX_SKILLS:
            break
    return list(result.values())


def edit_competencies(
    current: list[Competency], vacancy_text: str, edits: list[dict[str, str]]
) -> list[Competency]:
    """The caller replaces the map only after the whole edit has been validated."""
    keys = [canonical_skill(item["skill"]) for item in edits]
    if (len(keys) > MAX_SKILLS or "" in keys or len(set(keys)) != len(keys)
        or any(not item["skill"].strip().isprintable() for item in edits)):
        raise ValueError(f"Укажи до {MAX_SKILLS} разных навыков без пустых строк.")
    if any(item["priority"] not in (MUST_HAVE, NICE_TO_HAVE) for item in edits):
        raise ValueError("Укажи известный приоритет навыка.")
    existing = {row.key: row for row in current}
    inferred = {row.key: row for row in extract_competencies(
        [item["skill"] for item in edits], vacancy_text
    )}
    result = []
    for key, item in zip(keys, edits):
        saved = existing.get(key) or inferred.get(key) or Competency(key, item["skill"].strip())
        result.append(replace(
            saved, skill=item["skill"].strip(), priority=item["priority"],
            priority_source=(
                saved.priority_source if key in existing and saved.priority == item["priority"]
                else "user"
            ),
        ))
    return result


def competency_observations(scores: list[dict]) -> dict[str, Observations]:
    evidence: dict[str, Observations] = {}
    for score in scores:
        key = score.get("competency_key")
        if not key:
            continue
        measured = evidence.setdefault(key, Observations())
        measured.asked += 1
        if (score.get("intent") == "answer" and score.get("competency_observed", True)
            and type(score.get("score")) is int):
            measured.observed += 1
            measured.last_score = score["score"]
    return evidence


def map_view(
    plan: list[Competency], scores: list[dict] | None = None, *, include_quotes: bool = True
) -> dict[str, Any]:
    observations = competency_observations(scores or [])
    rows = []
    for competency in plan:
        evidence = observations.get(competency.key, Observations())
        row = {
            "skill": competency.skill,
            "priority": competency.priority,
            "priority_source": competency.priority_source,
            "asked": evidence.asked,
            "observations": evidence.observed,
            "status": "observed" if evidence.observed else (
                "asked_no_answer" if evidence.asked else "unasked"
            ),
        }
        if include_quotes:
            row["source_quote"] = competency.source_quote
        rows.append(row)
    return {"version": MAP_VERSION, "skills": rows}


def tag_question_pool(pool: list[dict], plan: list[Competency]) -> list[dict]:
    """A question gets one primary tag from its own text before it can be asked."""
    tagged = []
    seen: set[str] = set()
    for question in pool:
        text = question.get("question")
        if not isinstance(text, str) or not (normalized := _normalize_question(text)):
            continue
        if normalized in seen:
            continue
        seen.add(normalized)
        mentions = [
            (match.start(), -len(match.group()), row.key)
            for row in plan if (match := skill_pattern(row.key).search(text))
        ]
        competency_key = min(mentions)[-1] if mentions else None
        tagged.append({**question, "competency_key": competency_key})
    return tagged


def _selection_reason(row: Competency, observations: Observations) -> tuple[int, str]:
    required = row.priority == MUST_HAVE
    kind = "Обязательный навык" if required else "Дополнительный навык"
    if not observations.asked:
        return (0 if required else 2), f"{kind}. По нему ещё не было вопроса."
    if not observations.observed:
        return (1 if required else 3), f"{kind}. Пока нет оценённого ответа."
    if observations.last_score is not None and observations.last_score < 6:
        return (3 if required else 4), f"{kind}. Дополнительный вопрос после слабого ответа."
    return (6 if required else 7), f"{kind}. Проверяем глубину ответа другой задачей."


def choose_question(
    remaining: list[dict], plan: list[Competency], scores: list[dict],
    *, seed: str, gap_skills: list[str] | None = None,
) -> tuple[int, str] | None:
    observations = competency_observations(scores)
    by_key = {row.key: row for row in plan}
    gaps = {canonical_skill(skill) for skill in gap_skills or []}
    candidates = []
    for index, question in enumerate(remaining):
        key = question.get("competency_key")
        evidence = observations.get(key, Observations())
        if evidence.asked >= MAX_CHECKS_PER_SKILL:
            continue
        rank, reason = (
            _selection_reason(by_key[key], evidence)
            if key in by_key else (5, "Общий вопрос по роли.")
        )
        # Seed orders equal-ranked candidates without depending on the provider's order.
        token = f"{seed}\0{_normalize_question(question['question'])}".encode("utf-8")
        candidates.append((rank, key not in gaps, hashlib.sha256(token).digest(), index, reason))
    if not candidates:
        return None
    _, _, _, index, reason = min(candidates)
    return index, reason


def required_coverage_reached(plan: list[Competency], scores: list[dict]) -> bool:
    required = [row for row in plan if row.priority == MUST_HAVE] or plan
    evidence = competency_observations(scores)
    return bool(required) and all(evidence.get(row.key, Observations()).observed for row in required)
