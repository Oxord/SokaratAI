"""Shared summary builder — used by app.py and the LangGraph summary node.
Pure logic: takes per-question scores and produces an aggregated report dict
(scores, dimensions, skills coverage, recommendation)."""
from __future__ import annotations

from .analyzer import DIMENSION_LABELS

SCORING_VERSION = "completed-steps-rubric-v1"
LEGACY_SCORING_VERSION = "legacy"
_SKIP_INTENTS = {"skip", "dont_know"}

RECOMMENDATION_TEMPLATES: dict[str, str] = {
    "Insufficient Data": "Заверши хотя бы один вопрос, чтобы получить итог интервью.",
    "Strong": (
        "Отличный результат! Ты уверенно ответил на большинство вопросов. "
        "Ты хорошо подготовлен к этому уровню. "
        "Сосредоточься на паре слабых мест из списка выше — и будешь готов к реальному интервью."
    ),
    "Competent": (
        "Хорошая база. Ты понимаешь ключевые концепции, но есть области для роста. "
        "Проработай темы из раздела «Над чем поработать» — это значительно укрепит твою позицию. "
        "Продолжай практиковаться, и скоро выйдешь на уверенный уровень."
    ),
    "Needs Work": (
        "Есть над чем поработать. Не расстраивайся — это именно то, для чего и создан Сократ. "
        "Повтори фундаментальные концепции по темам из раздела «Над чем поработать». "
        "Попробуй пройти интервью ещё раз через несколько дней — результат улучшится."
    ),
}


def compute_dimension_averages(scores: list[dict]) -> dict[str, float]:
    averages: dict[str, float] = {}
    for key in DIMENSION_LABELS:
        values = [s.get(key) for s in scores if isinstance(s.get(key), int)]
        averages[key] = round(sum(values) / len(values), 1) if values else 0.0
    return averages


def compute_skills_coverage(
    required_skills: list[str], questions: list[dict], scores: list[dict]
) -> list[dict]:
    coverage: list[dict] = []
    for skill in required_skills:
        key = skill.casefold()
        hits = [
            0 if is_skipped(score) else score["score"] for question, score in zip(questions, scores)
            if any(tag.casefold() == key for tag in question.get("skills") or [])
        ]
        evidence = any(
            score["score"] > 0 and not is_skipped(score)
            and any(tag.casefold() == key for tag in score.get("skills_touched") or [])
            for score in scores
        )
        status = "demonstrated" if evidence else "not_demonstrated" if hits else "not_tested"
        coverage.append(
            {
                "skill": skill,
                "questions_count": len(hits),
                "avg_score": round(sum(hits) / len(hits), 1) if hits else 0.0,
                "status": status,
            }
        )
    return coverage


def is_skipped(score: dict) -> bool:
    intent = score.get("intent")
    return intent in _SKIP_INTENTS or (intent is None and score.get("score") == 0)


def compute_summary(
    role: str,
    level: str,
    interview_type: str,
    questions: list[dict],
    answers: list[str],
    scores: list[dict],
    required_skills: list[str] | None = None,
) -> dict:
    steps = [
        s for s in scores
        if s.get("intent") in (None, "answer", "skip", "dont_know")
        and type(s.get("score")) is int
        and 0 <= s["score"] <= 10
    ]
    counted = [s for s in steps if not is_skipped(s)]
    total = sum(s["score"] for s in counted)
    max_possible = len(steps) * 10
    avg = total / len(steps) if steps else 0.0
    percentage = round(avg * 10, 1)

    if not steps:
        verdict = "Insufficient Data"
    elif avg >= 8.0:
        verdict = "Strong"
    elif avg >= 6.5:
        verdict = "Competent"
    else:
        verdict = "Needs Work"

    strengths = [
        question["question"]
        for question, s in zip(questions, steps)
        if not is_skipped(s) and s["score"] >= 8
    ]
    improvements = [
        question["question"]
        for question, s in zip(questions, steps)
        if not is_skipped(s) and s["score"] <= 6
    ]

    elapsed_values = [
        s["elapsed_seconds"]
        for s in steps
        if isinstance(s.get("elapsed_seconds"), (int, float))
    ]
    total_time = sum(elapsed_values)
    avg_time = total_time / len(elapsed_values) if elapsed_values else 0.0

    return {
        "scoring_version": SCORING_VERSION,
        "level": level,
        "avg_score": round(avg, 1),
        "total_score": total,
        "max_possible": max_possible,
        "percentage": percentage,
        "answer_percentage": round(total * 10 / len(counted), 1) if counted else None,
        "verdict": verdict,
        "strengths": strengths,
        "improvements": improvements,
        "skipped_count": len(steps) - len(counted),
        "counted_count": len(counted),
        "completed_count": len(steps),
        "planned_count": max(len(questions), len(steps)),
        "recommendation": (
            "Дай хотя бы один содержательный ответ, чтобы получить оценку качества ответов."
            if steps and not counted else RECOMMENDATION_TEMPLATES[verdict]
        ),
        "per_question": steps,
        "skills_coverage": compute_skills_coverage(required_skills or [], questions, steps),
        "dimensions": compute_dimension_averages(counted),
        "total_time_seconds": round(total_time, 1),
        "avg_time_seconds": round(avg_time, 1),
    }
