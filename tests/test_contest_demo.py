import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from sokrat import analytics, analyzer, feedback, history, practice, privacy, resume_parser, users, vacancy_parser
from sokrat.engine import Engine
from sokrat.nodes import save_session
from sokrat.ratelimit import limiter
from web import server

FIXTURES = Path(__file__).resolve().parents[1] / "docs" / "contest-2026" / "evidence" / "product"
PASSWORD = "synthetic-password"
ANSWER = "Файл — контекстный менеджер. При выходе файл закрывается даже при исключении."


class JudgeStub:
    def with_structured_output(self, *_args, **_kwargs):
        return self

    def invoke(self, messages):
        prompt = messages[-1].content
        if "DEMO_TIMEOUT" in prompt:
            raise TimeoutError("synthetic provider timeout")
        if "DEMO_INVALID" in prompt:
            return {"parsed": None, "raw": None}
        if "DEMO_CLARIFICATION" in prompt:
            return {"parsed": {"intent": "clarification", "feedback": "Вспомни, что происходит при выходе."}, "raw": None}
        quotes = ["контекстный менеджер", "файл закрывается", "даже при исключении"]
        points = [{"i": i, "status": "covered", "evidence": quote} for i, quote in enumerate(quotes, 1)]
        return {"parsed": {
            "intent": "answer", "feedback": "Все пункты раскрыты.", "score": 7, "points": points,
            "skills_touched": ["Python"], "role_fit": 9, "structure": 8, "literacy": 9, "oratory": 9, "depth": 8,
        }, "raw": None}


def configure_demo(tmp_path, monkeypatch):
    sessions = tmp_path / "sessions"
    for module in (server, save_session, history, analytics, privacy):
        monkeypatch.setattr(module, "SESSIONS_DIR", sessions)
    monkeypatch.setattr(users, "USERS_PATH", tmp_path / "users.json")
    monkeypatch.setattr(feedback, "FEEDBACK_PATH", tmp_path / "feedback.jsonl")
    monkeypatch.setattr(server, "_ADMINS", {"demo-mentor"})
    monkeypatch.setattr(server, "engine", Engine())
    monkeypatch.setattr("sokrat.engine.classify_role", lambda role: "tech")
    monkeypatch.setattr("sokrat.engine.generate_resources", lambda *args: [])
    limiter.reset()

    def json_stub(payload):
        return lambda *args, **kwargs: SimpleNamespace(invoke=lambda messages: SimpleNamespace(content=json.dumps(payload)))

    monkeypatch.setattr(vacancy_parser, "get_chat_model_for", json_stub({
        "title": "Python Developer", "level_guess": "Junior", "interview_type_guess": "technical", "skills": ["Python", "SQL"],
    }))
    monkeypatch.setattr(resume_parser, "get_chat_model_for", json_stub({
        "headline": "Junior Python Developer", "skills": ["Python", "Git"], "projects": ["Написал скрипт на Python для чтения CSV"],
    }))
    monkeypatch.setattr(practice, "get_chat_model_for", json_stub({
        "title": "Импорт CSV", "statement": "Опиши построчный импорт CSV, который продолжится после ошибочной строки.",
        "rubric": ["Построчное чтение", "Обработка неправильной строки"],
    }))
    monkeypatch.setattr(analyzer, "get_chat_model_for", lambda *args, **kwargs: JudgeStub())
    monkeypatch.setattr("sokrat.engine.get_personalized_questions", lambda *args: [
        {"id": "demo-with", "question": "Зачем открывать файл через with?", "skills": ["Python"],
         "key_points": ["Контекстный менеджер", "Закрытие файла", "Закрытие при исключении"], "key_points_source": "llm"},
        {"id": "demo-sql", "question": "Для чего GROUP BY?", "skills": ["SQL"]},
    ])
    return sessions


@pytest.fixture
def demo(tmp_path, monkeypatch):
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    sessions = configure_demo(tmp_path, monkeypatch)
    yield TestClient, sessions
    limiter.reset()


def post(client, route, **kwargs):
    response = client.post(route, **kwargs)
    assert response.status_code == 200, response.text
    return response.json()


def register(client, name):
    post(client, "/api/auth/register", json={"username": name, "password": PASSWORD})


def prepare_interview(client):
    session_id = post(client, "/api/interviews")["id"]
    base = f"/api/interviews/{session_id}"
    vacancy = (FIXTURES / "demo-vacancy.txt").read_text(encoding="utf-8")
    post(client, f"{base}/vacancy", json={"text": vacancy})
    with (FIXTURES / "demo-resume.txt").open("rb") as resume:
        setup = post(client, f"{base}/resume", files={"file": ("resume.txt", resume, "text/plain")})
    assert "SQL" in setup["gaps"]["missing"]
    post(client, f"{base}/params", json={"mode": "quick"})
    assert post(client, f"{base}/start")["question"]["number"] == 1
    return session_id, base


@pytest.mark.parametrize("trial", range(3))
def test_complete_demo_with_mocked_provider(demo, trial):
    client_type, _ = demo
    with client_type(server.app) as client:
        register(client, f"demo-student-{trial}")
        session_id, base = prepare_interview(client)
        assert client.get(f"{base}/question").json()["question"]["number"] == 1
        assert post(client, f"{base}/answer", json={"text": "DEMO_CLARIFICATION"})["kind"] == "clarification"
        for marker in ("DEMO_TIMEOUT", "DEMO_INVALID"):
            assert client.post(f"{base}/answer", json={"text": marker}).status_code == 400
            assert client.get(f"{base}/question").json()["question"]["number"] == 1
        assert post(client, f"{base}/answer", json={"text": ANSWER})["score"] == 9
        post(client, f"{base}/skip")
        report = post(client, f"{base}/finish")
        assert (report["percentage"], report["answer_percentage"], report["completed_count"]) == (45, 90, 2)
        explanation = report["items"][0]["score_explanation"]
        assert explanation["status"] == "valid"
        assert "«контекстный менеджер»" in client.get(f"{base}/report.md").text
        assert client.get(f"/api/sessions/{session_id}").json()["saved"]
        assert post(client, f"{base}/practice", json={"kind": "code"})["rubric"]
        assert client.get("/api/admin/analytics").status_code == 404


def test_parallel_persistence_restart_backup_and_user_isolation(demo, monkeypatch, tmp_path):
    client_type, sessions = demo

    def finish_one(number):
        name = f"demo-user-{number}"
        with client_type(server.app) as client:
            register(client, name)
            session_id, base = prepare_interview(client)
            post(client, f"{base}/answer", json={"text": f"{ANSWER} Пример {number}."})
            post(client, f"{base}/finish")
            return session_id, name

    with ThreadPoolExecutor(max_workers=10) as pool:
        records = list(pool.map(finish_one, range(10)))
    owners = {r[0]: r[1] for r in records}
    assert len(owners) == len(list(sessions.glob("*.json"))) == 10
    assert not list(sessions.glob("*.tmp"))
    for path in sessions.glob("*.json"):
        record = json.loads(path.read_text(encoding="utf-8"))
        assert owners[record["session_id"]] == record["user_id"]
        assert record["answers"][0].endswith(f"Пример {record['user_id'].rsplit('-', 1)[-1]}.")

    restored = tmp_path / "restored"
    shutil.copytree(sessions, restored)
    for module in (server, save_session, history, analytics, privacy):
        monkeypatch.setattr(module, "SESSIONS_DIR", restored)
    with client_type(server.app) as client:
        session_id, name = records[0]
        post(client, "/api/auth/login", json={"username": name, "password": PASSWORD})
        _, active = prepare_interview(client)
        monkeypatch.setattr(server, "engine", Engine())
        assert client.get(f"{active}/question").status_code == 400
        assert client.get(f"/api/sessions/{session_id}").status_code == 200
        assert client.get(f"/api/sessions/{records[1][0]}").status_code == 404
        result = post(client, "/api/account/delete-data", json={"password": PASSWORD, "delete_account": True})
        assert result["sessions"] == 1 and result["account"]

    with client_type(server.app) as mentor:
        register(mentor, "demo-mentor")
        payload = mentor.get("/api/admin/analytics").json()
        assert payload["sessions"] == payload["unique_users"] == 9
