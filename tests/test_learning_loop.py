import json

import pytest

from sokrat import learning_loop, privacy
from sokrat.analyzer import AnswerEvaluation
from sokrat.practice import PracticeEvaluation, PracticeTask
from sokrat.ratelimit import limiter
from web import auth, server

SESSION_ID = "abcdef12-3456"
OWNER = "practice-owner"
QUESTION = "Почему файл закрывается после блока with?"
SOLUTION = "Я бы использовал контекстный менеджер для закрытия файла при любой ветке выполнения."


@pytest.fixture
def review(tmp_path, monkeypatch):
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    path = tmp_path / f"{SESSION_ID}.json"
    path.write_text(json.dumps({
        "user_id": OWNER, "role": "Python Developer", "level": "Junior", "interview_type": "technical",
        "summary": {"percentage": 30}, "questions": [{"question": QUESTION, "skills": ["Python"]}],
        "scores": [{"score": 3, "intent": "answer", "weaknesses": ["Не объяснено поведение при исключении"]}],
    }), encoding="utf-8")
    monkeypatch.setattr(server, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(privacy, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(privacy, "delete_user_feedback", lambda user: 0)
    limiter.reset()
    with TestClient(server.app) as client:
        client.cookies.set(auth.COOKIE_NAME, auth.make_token(OWNER))
        yield client, path, f"/api/sessions/{SESSION_ID}/review/1"
    limiter.reset()


def test_learning_cycle_persists_and_retries_safely(review, monkeypatch):
    client, path, route = review
    tasks = []

    def exercise(kind, role, level, skills, prompt):
        tasks.append(prompt)
        return PracticeTask(kind, "Закрытие ресурса", "Предложи способ освободить ресурс при ошибке.", ["Обработка исключения"])

    followups = [{"question": QUESTION}, {"question": "Как надёжно закрыть соединение в обработчике запроса?"}]
    answers = iter([AnswerEvaluation(intent="clarification", feedback="Уточни"),
                    AnswerEvaluation(intent="answer", feedback="Ответ принят", score=8)])
    monkeypatch.setattr(learning_loop, "generate_task", exercise)
    monkeypatch.setattr(learning_loop, "evaluate_solution", lambda *args: PracticeEvaluation(7, "Рабочий подход"))
    monkeypatch.setattr(learning_loop, "generate_questions", lambda *args: [followups.pop(0)])
    monkeypatch.setattr(learning_loop, "analyze_answer_llm", lambda **kwargs: next(answers))

    original = client.get(route).json()
    assert original["exercise"] is None and original["original"]["score"] == 3
    assert client.post(f"{route}/followup", json={}).status_code == 400
    generated = client.post(f"{route}/exercise", json={}).json()
    assert generated["exercise"]["rubric"] == ["Обработка исключения"]
    assert client.post(f"{route}/exercise", json={}).json() == generated
    assert len(tasks) == 1 and QUESTION in tasks[0] and "при исключении" in tasks[0]
    assert client.post(f"{route}/solution", json={"text": SOLUTION}).json()["exercise_result"]["score"] == 7
    assert client.post(f"{route}/followup", json={}).status_code == 400
    assert client.get(route).json()["followup"] is None
    new_question = client.post(f"{route}/followup", json={}).json()["followup"]
    assert new_question and new_question != QUESTION
    assert client.post(f"{route}/answer", json={"text": SOLUTION}).status_code == 400
    completed = client.post(f"{route}/answer", json={"text": SOLUTION}).json()
    assert completed["followup_result"]["score"] == 8
    assert client.post(f"{route}/answer", json={"text": SOLUTION}).json() == completed
    assert json.loads(path.read_text(encoding="utf-8"))["summary"]["percentage"] == 30

    client.cookies.clear()
    assert client.get(route).status_code == 401
    client.cookies.set(auth.COOKIE_NAME, auth.make_token("other-user"))
    assert client.get(route).status_code == 404
    client.cookies.set(auth.COOKIE_NAME, auth.make_token(OWNER))
    assert client.get(route).json() == completed


def test_learning_cycle_keeps_legacy_reports_usable(review):
    client, path, route = review
    path.write_text(json.dumps({"user_id": OWNER, "summary": {}, "qa_pairs": [
        {"question_text": "Legacy question", "score": 0},
    ]}), encoding="utf-8")
    result = client.get(route).json()
    assert result["original"]["question"] == "Legacy question"
    assert result["original"]["skipped"]


def test_deletion_during_generation_does_not_restore_report(review, monkeypatch):
    client, path, route = review

    def delete_then_finish(kind, *args):
        privacy.delete_user_data(OWNER)
        return PracticeTask(kind, "Учебная задача", "Пример упражнения", ["Рубрика"])

    monkeypatch.setattr(learning_loop, "generate_task", delete_then_finish)
    assert client.post(f"{route}/exercise", json={}).status_code == 404
    assert not path.exists()
