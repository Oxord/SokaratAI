"""Сопоставление навыков из вакансии с резюме кандидата (без LLM, детерминированно)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Any, Iterable

from .resume_parser import ResumeProfile, scrub_pii

_ALIASES: dict[str, str] = {
    "js": "javascript",
    "ts": "typescript",
    "py": "python",
    "golang": "go",
    "postgres": "postgresql",
    "psql": "postgresql",
    "k8s": "kubernetes",
    "mongo": "mongodb",
    "node": "nodejs",
    "node.js": "nodejs",
    "react.js": "react",
    "reactjs": "react",
    "vue.js": "vue",
    "vuejs": "vue",
    "ci cd": "ci/cd",
    "ml": "machine learning",
}


def canonical_skill(skill: str) -> str:
    """Каноническое имя навыка: нижний регистр, схлопнутые пробелы, алиасы."""
    s = re.sub(r"[^\w+#./ -]+", " ", skill.lower())
    s = re.sub(r"\s+", " ", s).strip()
    # «Python 3», «Vue 3», «Java 17» → базовое имя (версия не отдельный навык).
    s = re.sub(r"\s+v?\d+(\.\d+)*\+?$", "", s)
    return _ALIASES.get(s, s)


def _surface_forms(canon: str) -> set[str]:
    """Все написания навыка: каноническое + алиасы, указывающие на него."""
    forms = {canon}
    forms.update(alias for alias, target in _ALIASES.items() if target == canon)
    return forms


@lru_cache(maxsize=256)
def skill_pattern(skill: str) -> re.Pattern[str]:
    forms = sorted(_surface_forms(skill), key=lambda item: (-len(item), item))
    variants = "|".join(re.escape(form) for form in forms)
    return re.compile(rf"(?<![\w+#.])(?:{variants})(?![\w+#])", re.I)


_CLAUSE = re.compile(r"(?<=[.!?])\s+|\s*[,;]\s*|\s+(?:но|однако|but|however)\s+", re.I)
_HEADING = re.compile(
    r"^[\s#*•-]*(?P<title>цели?(?:\s+обучения)?|план(?:ы)?\s+обучения|что\s+хочу\s+изучить|"
    r"хочу\s+изучить|изучаю|learning\s+goals?|goals?|what\s+i\s+want\s+to\s+learn|"
    r"опыт(?:\s+работы)?|проекты|навыки|образование|достижения|"
    r"work\s+experience|experience|projects|skills|education|achievements)"
    r"\s*(?::\s*|$)",
    re.I,
)
_LEARNING = re.compile(
    r"\b(?:цели?|планы?\s+обучения|(?:хочу|планирую)\s+(?:изуч|осво)\w*|"
    r"изучаю|учусь|начал[аи]?\s+изучать|собираюсь\s+(?:изуч|осво)\w*|"
    r"learning|goals?|want\s+to\s+learn|plan\s+to\s+learn)\b",
    re.I,
)
_NEGATION = re.compile(
    r"\b(?:нет\s+(?:практического\s+)?опыта|без\s+опыта|"
    r"не\s+(?:работал|использовал|применял|занимал|умею|знаю|владею|настраива)\w*|"
    r"no\s+(?:hands-on\s+)?experience|never\s+(?:used|worked)|not\s+(?:used|worked)|"
    r"haven't\s+(?:used|worked)|did\s+not\s+(?:use|work))\b",
    re.I,
)
_ACTION_WORDS = (
    r"(?:разработал|разрабатывал|реализовал|использовал|применял|настроил|"
    r"настраивал|поддерживал|автоматизировал|проектировал|внедрил|работал|"
    r"написал|собрал|пишу|разрабатываю|used|built|developed|implemented|"
    r"deployed|maintained|configured|worked)(?:а|и)?"
)
_ACTION = re.compile(rf"\b{_ACTION_WORDS}\b", re.I)
_NOT_APPLIED = re.compile(
    rf"\b(?:не|never|not|did\s+not|didn't|haven't)\s+{_ACTION_WORDS}\b",
    re.I,
)
_OTHER_PERSON = re.compile(
    rf"\b(?:команда|наставник|коллега|коллеги|(?:the\s+)?team|mentor)\s+{_ACTION_WORDS}\b",
    re.I,
)


def _fragments(text: str) -> Iterable[tuple[str, bool]]:
    learning_section = False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        heading = _HEADING.match(line)
        if heading:
            learning_section = bool(_LEARNING.search(heading["title"]))
        for fragment in _CLAUSE.split(line):
            if fragment.strip():
                yield fragment.strip(), learning_section


def skill_quote(fragment: str, match: re.Match[str]) -> str:
    limit = 200
    if len(fragment) <= limit:
        return fragment
    start = max(0, min(match.start() - 95, len(fragment) - limit))
    return fragment[start:start + limit].strip()


def _check_resume(
    pattern: re.Pattern[str], fragments: list[tuple[str, bool]]
) -> tuple[str, str | None, str | None]:
    mention = None
    excluded = None
    for fragment, learning_section in fragments:
        match = pattern.search(fragment)
        if not match:
            continue
        quote = skill_quote(fragment, match)
        if (
            learning_section or _LEARNING.search(fragment) or _NEGATION.search(fragment)
            or _NOT_APPLIED.search(fragment) or _OTHER_PERSON.search(fragment)
        ):
            excluded = excluded or quote
        elif _ACTION.search(quote):
            return "matched", quote, None
        else:
            mention = mention or quote
    if mention:
        return "weak_evidence", mention, None
    if excluded:
        return "missing", excluded, "Фрагмент не подтверждает личное применение навыка."
    return "missing", None, None


@dataclass
class GapAnalysis:
    matched: list[str] = field(default_factory=list)
    weak_evidence: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    evidence: list[dict[str, Any]] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.matched) + len(self.weak_evidence) + len(self.missing)

    @property
    def coverage_pct(self) -> float:
        """Доля требований вакансии, подтверждённых резюме (слабое подтверждение — 0.5)."""
        if self.total == 0:
            return 0.0
        score = len(self.matched) + 0.5 * len(self.weak_evidence)
        return round(100.0 * score / self.total, 1)

    @property
    def focus_skills(self) -> list[str]:
        """На чём строить интервью: сначала пробелы, затем слабо подтверждённое."""
        return self.missing + self.weak_evidence

    def to_dict(self, *, include_evidence: bool = False) -> dict[str, Any]:
        result: dict[str, Any] = {
            "matched": self.matched,
            "weak_evidence": self.weak_evidence,
            "missing": self.missing,
            "coverage_pct": self.coverage_pct,
        }
        if include_evidence:
            result.update(evidence_version=1, evidence=self.evidence)
        return result

    def as_prompt_context(self) -> str:
        if self.total == 0:
            return ""
        lines = ["Сопоставление резюме кандидата с вакансией:"]
        if self.matched:
            lines.append(f"- В резюме описано применение: {', '.join(self.matched)}")
        if self.weak_evidence:
            lines.append(
                f"- Указано в навыках, но без примеров опыта: {', '.join(self.weak_evidence)}"
            )
        if self.missing:
            lines.append(f"- Нет подтверждения в резюме: {', '.join(self.missing)}")
        removed = [row["skill"] for row in self.evidence if row["excluded"]]
        if removed:
            lines.append(
                f"- Кандидат исключил из профиля: {', '.join(removed)}. "
                "Не используй эти упоминания как сведения о его опыте."
            )
        lines.append(
            "Уделяй больше вопросов пробелам и слабо подтверждённым навыкам; "
            "по подтверждённым проверяй глубину, опираясь на проекты из резюме."
        )
        return "\n".join(lines)


def analyze_gaps(
    vacancy_skills: list[str],
    resume: ResumeProfile,
    *,
    vacancy_text: str = "",
    excluded: Iterable[str] = (),
) -> GapAnalysis:
    fragments = list(_fragments(scrub_pii(resume.source_text)))
    requirements = list(_fragments(scrub_pii(vacancy_text)))
    removed = {canonical_skill(skill) for skill in excluded}
    result = GapAnalysis()
    buckets = {
        "matched": result.matched,
        "weak_evidence": result.weak_evidence,
        "missing": result.missing,
    }
    seen: set[str] = set()

    for skill in vacancy_skills:
        label = skill.strip()
        norm = canonical_skill(label)
        if not norm or norm in seen:
            continue
        seen.add(norm)

        pattern = skill_pattern(norm)
        status, resume_quote, reason = _check_resume(pattern, fragments)
        if norm in removed:
            status = "missing"
            reason = "Совпадение исключено тобой."
        buckets[status].append(label)
        vacancy_quote = next(
            (skill_quote(text, match) for text, _ in requirements if (match := pattern.search(text))),
            None,
        )
        result.evidence.append({
            "skill": label,
            "status": status,
            "vacancy_quote": vacancy_quote,
            "resume_quote": resume_quote,
            "reason": reason,
            "excluded": norm in removed,
            "suggestion": (
                "Уточни свою роль, задачу и результат, если можешь их подтвердить."
                if status == "matched"
                else "Если у тебя есть такой опыт, приведи конкретную задачу или проект."
            ),
        })
    return result


def resume_without_excluded(resume: ResumeProfile, excluded: set[str]) -> ResumeProfile:
    if not excluded:
        return resume
    patterns = [skill_pattern(skill) for skill in excluded]

    def retained(text: str) -> bool:
        return not any(pattern.search(text) for pattern in patterns)

    return replace(
        resume,
        headline=resume.headline if retained(resume.headline) else "",
        skills=[skill for skill in resume.skills if retained(skill)],
        experience=[text for text in resume.experience if retained(text)],
        projects=[text for text in resume.projects if retained(text)],
        achievements=[text for text in resume.achievements if retained(text)],
    )
