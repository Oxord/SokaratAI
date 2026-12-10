"""Persisted practice and a follow-up question for a weak interview answer."""
from __future__ import annotations

import json
import logging
from dataclasses import asdict
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from threading import Lock

from .analyzer import analyze_answer_llm, judge_points, score_explanation
from .engine import EngineError
from .nodes.save_session import SESSION_FILES_LOCK, _atomic_write_json
from .practice import PracticeError, PracticeTask, evaluate_solution, generate_task
from .question_generator import _normalize_question, generate_questions
from .summary_builder import is_skipped

log = logging.getLogger(__name__)
_LOCKS = tuple(Lock() for _ in range(32))
_VERSION = 1


class ReportNotFound(Exception):
    pass


def _read_report(path: Path, user: str) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ReportNotFound from None
    if not isinstance(data, dict) or not user or data.get("user_id") != user or not isinstance(data.get("summary"), dict):
        raise ReportNotFound
    return data


def _review_scope(data: dict, number: int) -> tuple[dict, list[str]]:
    questions = data.get("questions") or []
    scores = data.get("scores") or []
    if not questions and isinstance(data.get("qa_pairs"), list):
        scores = data["qa_pairs"]
        questions = [{"question": item.get("question_text", "")} for item in scores]
    if not 1 <= number <= min(len(questions), len(scores)):
        raise ReportNotFound
    question, score = questions[number - 1], scores[number - 1]
    text = str(question.get("question") or "").strip()
    score_value = score.get("score")
    if not text or type(score_value) is not int or not 0 <= score_value <= 6:
        raise EngineError("Упражнение доступно для вопроса с результатом до 6 баллов или пропуска.")
    weaknesses = [str(point)[:240] for point in (score.get("weaknesses") or [])[:3]]
    competency = question.get("competency_skill") or score.get("competency_skill")
    if not competency:
        tags = question.get("skills") or []
        competency = tags[0] if tags else question.get("competency_key")
    return {
        "question": text,
        "score": score_value,
        "skipped": is_skipped(score),
        "weaknesses": weaknesses,
        "competency": competency,
        "key_points": question.get("key_points") or [],
        "ideal_answer": str(score.get("ideal_answer") or ""),
    }, [str(q.get("question") or "") for q in questions]


def _review_record(data: dict, number: int) -> dict:
    storage = data.get("learning_loop") or {"version": _VERSION, "reviews": {}}
    if storage.get("version") != _VERSION:
        raise EngineError("Эта версия практики пока не поддерживается.")
    return storage["reviews"].get(str(number), {})


def _public_review(original: dict, progress: dict) -> dict:
    followup = progress.get("followup")
    return {
        "original": {key: original[key] for key in ("question", "score", "skipped", "weaknesses", "competency")},
        "exercise": progress.get("exercise"),
        "exercise_result": progress.get("exercise_result"),
        "followup": followup.get("question") if followup else None,
        "followup_result": progress.get("followup_result"),
    }


def read_review(path: Path, user: str, number: int) -> dict:
    data = _read_report(path, user)
    original, _ = _review_scope(data, number)
    return _public_review(original, _review_record(data, number))


_ACTION_RESULT = {
    "exercise": "exercise",
    "solution": "exercise_result",
    "followup": "followup",
    "answer": "followup_result",
}
_REQUIRED = {"solution": "exercise", "followup": "exercise_result", "answer": "followup"}


def take_step(path: Path, user: str, number: int, action: str, text: str) -> dict:
    # Serialize retries for the same report. File writes and deletion share a shorter lock.
    with _LOCKS[hash(path) % len(_LOCKS)]:
        data = _read_report(path, user)
        original, existing = _review_scope(data, number)
        progress = dict(_review_record(data, number))
        result_key = _ACTION_RESULT[action]
        if result_key in progress:
            return _public_review(original, progress)
        if action in _REQUIRED and _REQUIRED[action] not in progress:
            raise EngineError("Сначала заверши предыдущий шаг практики.")
        try:
            progress[result_key] = _perform(data, original, existing, progress, action, text.strip())
        except PracticeError as exc:
            raise EngineError("Не получилось обработать упражнение. Проверь решение и попробуй снова.") from exc
        with SESSION_FILES_LOCK:
            current = _read_report(path, user)
            storage = current.setdefault("learning_loop", {"version": _VERSION, "reviews": {}})
            storage["reviews"][str(number)] = progress
            try:
                _atomic_write_json(path, current)
            except OSError as exc:
                raise EngineError("Не удалось сохранить практику. Попробуй снова.") from exc
        return _public_review(original, progress)


def _perform(data: dict, original: dict, existing: list[str], progress: dict, action: str, text: str) -> dict:
    role = str(data.get("role") or "")
    level = str(data.get("level") or "")
    skills = list(data.get("required_skills") or [])
    role_category = str(data.get("role_category") or "tech")
    interview_type = str(data.get("interview_type") or "technical")
    if action == "solution":
        result = asdict(evaluate_solution(PracticeTask(**progress["exercise"]), text, level))
        return {**result, "solution": text}
    if action == "answer":
        if not text:
            raise EngineError("Напиши ответ на новый вопрос.")
        question = progress["followup"]
        try:
            analysis = analyze_answer_llm(
                role=role, level=level, interview_type=interview_type,
                question=question["question"], hints=[], answer=text, clarifications_used=2,
                required_skills=skills, role_category=role_category, **judge_points(question),
            )
        except Exception as exc:
            log.warning("follow-up analysis failed (%s)", type(exc).__name__)
            raise EngineError("Не удалось разобрать ответ. Попробуй отправить ещё раз.") from exc
        if analysis.intent != "answer":
            raise EngineError("Напиши содержательный ответ на новый вопрос.")
        score, source = analysis.final_score()
        if score is None:
            raise EngineError("Не удалось оценить ответ. Попробуй отправить ещё раз.")
        return {"score": score, "answer": text, "feedback": analysis.feedback, "completed_at": datetime.now(timezone.utc).isoformat(),
                "score_explanation": score_explanation(analysis, question, text, source)}

    context = (
        f"Компетенция: {original['competency'] or 'определи по вопросу'}\n"
        f"Тема для отработки: {original['question']}\n"
        f"Замечания по первому ответу: {', '.join(original['weaknesses']) or 'ответ был слабым или пропущен'}\n"
        f"Проверяемые знания: {', '.join(original['key_points']) or 'определи по вопросу'}"
    )
    if action == "exercise":
        kind = "code" if role_category == "tech" else "design"
        return asdict(generate_task(kind, role, level, skills, f"{context}\nПодготовь адресное упражнение на эту тему."))
    prompt = (
        f"{context}\nПодготовь другой вопрос той же сложности по той же теме. "
        "Проверь применение знаний на новом примере. Не включай решение или эталонный ответ в формулировку."
    )
    generated = generate_questions(role, level, interview_type, 1, existing, skills, role_category, prompt)
    originals = [_normalize_question(question) for question in existing]
    for candidate in generated:
        normalized = _normalize_question(candidate["question"])
        repeated = any(SequenceMatcher(None, normalized, prior).ratio() >= 0.9 for prior in originals)
        answer_fragments = [_normalize_question(point) for point in [original["ideal_answer"], *original["key_points"]]]
        exposes_answer = any(len(fragment) >= 24 and fragment in normalized for fragment in answer_fragments)
        if normalized and not repeated and not exposes_answer:
            return candidate
    raise EngineError("Не удалось подобрать новый вопрос. Попробуй ещё раз.")
