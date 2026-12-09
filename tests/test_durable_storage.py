import json
import os
import subprocess
import sys

import pytest

from sokrat import feedback, users
from sokrat.analyzer import AnswerEvaluation
from sokrat import engine as interview
from sokrat.storage import SQLiteStore
from sokrat.storage_cli import migrate


@pytest.fixture
def app(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from sokrat.ratelimit import limiter
    from web import server

    limiter.reset()
    store = SQLiteStore(tmp_path / "pilot.sqlite3")
    monkeypatch.setattr(server, "engine", interview.Engine(store))
    monkeypatch.setattr(feedback, "FEEDBACK_PATH", tmp_path / "feedback.jsonl")
    monkeypatch.setattr(interview, "load_questions_db", lambda: {})
    monkeypatch.setattr(interview, "get_personalized_questions", lambda *_: [
        {"id": "first", "question": "First synthetic question"},
        {"id": "second", "question": "Second synthetic question"},
    ])
    monkeypatch.setattr(interview, "generate_resources", lambda *_: [])
    monkeypatch.setattr(interview, "analyze_answer_llm", lambda **_: AnswerEvaluation(
        intent="answer", score=8, feedback="Synthetic evaluation",
    ))
    with TestClient(server.app) as client:
        yield client, server, store


def setup_interview(client):
    interview_id = client.post("/api/interviews").json()["id"]
    path = f"/api/interviews/{interview_id}"
    assert client.post(f"{path}/role", json={"role": "Python Developer"}).status_code == 200
    assert client.post(f"{path}/params", json={
        "level": "Junior", "interview_type": "technical",
    }).status_code == 200
    started = client.post(f"{path}/start")
    assert started.status_code == 200, started.text
    return path, started.json()["question"]


def test_default_memory_mode_loses_state_after_restart():
    original = interview.Engine()
    created = original.create()
    assert original.get(created.id) is created
    with pytest.raises(interview.EngineError):
        interview.Engine().get(created.id)


def test_restart_retry_report_backup_restore_and_delete(app, tmp_path, monkeypatch):
    client, server, store = app
    credentials = {"username": "alice", "password": "synthetic-password"}
    assert client.post("/api/auth/register", json=credentials).status_code == 200
    path, first = setup_interview(client)
    answer = {"text": "Synthetic answer", "revision": first["revision"]}
    scored = client.post(f"{path}/answer", json=answer)
    assert scored.status_code == 200, scored.text
    assert scored.json()["question"]["number"] == 2

    monkeypatch.setattr(server, "engine", interview.Engine(SQLiteStore(store.path)))
    assert client.get("/api/interviews/active").json()[0]["answered"] == 1
    assert client.get(f"{path}/question").json()["question"]["number"] == 2
    assert client.post(f"{path}/answer", json=answer).json() == scored.json()
    assert client.post(f"{path}/answer", json={**answer, "text": "Different"}).status_code == 409

    backup = tmp_path / "backup.sqlite3"
    store.backup(backup)
    restored_path = tmp_path / "restored.sqlite3"
    SQLiteStore.restore(backup, restored_path)
    monkeypatch.setattr(server, "engine", interview.Engine(SQLiteStore(restored_path)))
    assert client.post("/api/auth/login", json=credentials).status_code == 200
    current = client.get(f"{path}/question").json()["question"]
    assert current["number"] == 2
    skipped = client.post(f"{path}/skip", json={"revision": current["revision"]})
    assert skipped.status_code == 200, skipped.text
    assert skipped.json()["finished"]
    assert client.get(f"{path}/question").json()["report_pending"]
    assert client.post(f"{path}/finish").status_code == 200
    session_id = path.rsplit("/", 1)[1]
    assert client.get(f"/api/sessions/{session_id}").status_code == 200
    assert client.get("/api/cabinet").json()["stats"]["sessions"] == 1
    removed = client.post("/api/account/delete-data", json={
        "password": credentials["password"], "delete_account": True,
    })
    assert removed.json() == {"sessions": 1, "feedback": 0, "account": True}
    assert client.post("/api/auth/login", json=credentials).status_code == 401
    assert client.get(path).status_code == 400


def test_failed_analysis_does_not_confirm_or_advance(app, monkeypatch):
    client, _, _ = app
    path, first = setup_interview(client)
    request = {"revision": first["revision"], "text": "Synthetic answer"}

    def fail(**_):
        raise RuntimeError("synthetic provider failure")

    analyze = interview.analyze_answer_llm
    monkeypatch.setattr(interview, "analyze_answer_llm", fail)
    assert client.post(f"{path}/answer", json=request).status_code == 400
    assert client.get(f"{path}/question").json()["question"] == first
    monkeypatch.setattr(interview, "analyze_answer_llm", analyze)
    assert client.post(f"{path}/answer", json=request).json()["question"]["number"] == 2


def test_new_process_resumes_via_the_web_api(app):
    client, _, store = app
    path, first = setup_interview(client)
    request = {"revision": first["revision"], "text": "Synthetic answer"}
    assert client.post(f"{path}/answer", json=request).status_code == 200
    script = """
import sys
from fastapi.testclient import TestClient
from web.server import app
with TestClient(app) as client:
    response = client.get(sys.argv[1] + '/question')
    response.raise_for_status()
    print(response.json()['question']['number'])
"""
    env = {**os.environ, "SOKRAT_STORAGE_PATH": str(store.path)}
    restarted = subprocess.run(
        [sys.executable, "-c", script, path],
        env=env, capture_output=True, check=True, timeout=20, text=True,
    )
    assert restarted.stdout.strip() == "2"


def test_authenticated_interview_is_hidden_from_other_account(app):
    client, _, _ = app
    first_user = {"username": "alice", "password": "synthetic-alice"}
    assert client.post("/api/auth/register", json=first_user).status_code == 200
    path, question = setup_interview(client)
    assert client.post("/api/auth/logout").status_code == 200
    assert client.post("/api/auth/register", json={
        "username": "boris", "password": "synthetic-boris",
    }).status_code == 200
    assert client.get("/api/interviews/active").json() == []
    assert client.get(f"{path}/question").status_code == 400
    assert client.post(f"{path}/skip", json={"revision": question["revision"]}).status_code == 400
    assert client.post("/api/auth/login", json=first_user).status_code == 200
    assert client.get(f"{path}/question").json()["question"] == question


def test_recreating_username_does_not_revive_old_cookie(app):
    client, _, _ = app
    from web.auth import COOKIE_NAME, make_token

    credentials = {"username": "alice", "password": "synthetic-old-password"}
    assert client.post("/api/auth/register", json=credentials).status_code == 200
    old_cookie = client.cookies[COOKIE_NAME]
    assert client.post("/api/account/delete-data", json={
        "password": credentials["password"], "delete_account": True,
    }).status_code == 200
    assert client.post("/api/auth/register", json={
        **credentials, "password": "synthetic-new-password",
    }).status_code == 200
    assert client.get("/api/interviews/active").status_code == 200
    for stale in (old_cookie, make_token("alice")):
        client.cookies.clear()
        client.cookies.set(COOKIE_NAME, stale)
        assert client.get("/api/interviews/active").status_code == 401


def test_failed_feedback_delete_leaves_account_available_for_retry(app, monkeypatch):
    client, server, store = app
    credentials = {"username": "alice", "password": "synthetic-password"}
    assert client.post("/api/auth/register", json=credentials).status_code == 200
    remove_feedback = server.delete_user_feedback

    def fail(_name):
        raise OSError("synthetic storage error")

    monkeypatch.setattr(server, "delete_user_feedback", fail)
    body = {"password": credentials["password"], "delete_account": True}
    with pytest.raises(OSError, match="synthetic storage error"):
        client.post("/api/account/delete-data", json=body)
    assert store.account("alice") is not None
    assert client.get("/api/interviews/active").status_code == 200
    monkeypatch.setattr(server, "delete_user_feedback", remove_feedback)
    assert client.post("/api/account/delete-data", json=body).json()["account"] is True


def test_admin_login_cannot_be_claimed_through_public_registration(app, monkeypatch):
    client, server, store = app
    monkeypatch.setattr(server, "_ADMINS", {"pilotadmin"})
    credentials = {"username": "pilotadmin", "password": "synthetic-password"}
    assert client.post("/api/auth/register", json=credentials).status_code == 409
    assert store.account("pilotadmin") is None
    assert users.register(credentials["username"], credentials["password"], storage=store)
    assert client.post("/api/auth/login", json=credentials).status_code == 200
    assert client.get("/api/admin/stats").status_code == 200


def test_migration_dry_run_and_password_hash_round_trip(tmp_path):
    legacy_users = tmp_path / "users.json"
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    users.register("alice", "synthetic-password", path=legacy_users)
    old_record = json.loads(legacy_users.read_text(encoding="utf-8"))["alice"]
    old_report = {
        "user_id": "alice", "session_id": "abcdefff", "role": "Python Developer",
        "started_at": "2026-01-01", "summary": {"percentage": 80},
        "qa_pairs": [{"question_text": "Synthetic question", "score": 8}],
    }
    (sessions / "abcdefff.json").write_text(json.dumps(old_report), encoding="utf-8")
    dst = tmp_path / "pilot.sqlite3"
    backup = tmp_path / "legacy.zip"

    assert migrate(legacy_users, sessions, dst) == {"accounts": 1, "reports": 1}
    assert not dst.exists()
    assert migrate(legacy_users, sessions, dst, backup=backup) == {"accounts": 1, "reports": 1}
    assert backup.is_file()
    store = SQLiteStore(dst)
    assert store.account("alice") == old_record
    assert users.verify("alice", "synthetic-password", storage=store)
    assert store.report("abcdefff") == old_report
    assert legacy_users.is_file() and (sessions / "abcdefff.json").is_file()


def test_import_refuses_malformed_legacy_without_writing(tmp_path):
    broken = tmp_path / "users.json"
    broken.write_text('{"alice": {"hash": "plaintext"}}', encoding="utf-8")
    dst = tmp_path / "pilot.sqlite3"
    backup = tmp_path / "legacy.zip"
    with pytest.raises(ValueError):
        migrate(broken, tmp_path / "sessions", dst, backup=backup)
    assert not dst.exists() and not backup.exists()


def test_import_refuses_unmapped_owner_but_keeps_guest_reports(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    daily = sessions / "abcdef12.json"
    users_path = tmp_path / "users.json"
    dst = tmp_path / "pilot.sqlite3"
    backup = tmp_path / "legacy.zip"
    daily.write_text(json.dumps({"user_id": "alice", "summary": {}}), encoding="utf-8")
    with pytest.raises(ValueError):
        migrate(users_path, sessions, dst, backup=backup)
    assert not dst.exists() and not backup.exists()
    daily.write_text(json.dumps({"user_id": "", "summary": {}}), encoding="utf-8")
    assert migrate(users_path, sessions, dst, backup=backup) == {"accounts": 0, "reports": 1}
    assert SQLiteStore(dst).report("abcdef12")["user_id"] == ""


def test_two_os_processes_commit_same_interview_revision_once(app):
    client, _, store = app
    path, first = setup_interview(client)
    script = """
import json, sys, time
from pathlib import Path
from sokrat.analyzer import AnswerEvaluation
from sokrat.engine import Engine
from sokrat.storage import SQLiteStore
import sokrat.engine as interview
phase = Path(sys.argv[1]).parent
marker = sys.argv[4]
other = 'a' if marker == 'b' else 'b'

def analyze(**_):
    (phase / marker).touch()
    limit = time.monotonic() + 10
    while not (phase / other).is_file():
        if time.monotonic() >= limit:
            raise TimeoutError('second process did not reach the same answer')
        time.sleep(0.02)
    return AnswerEvaluation(intent='answer', score=8, feedback='stub')

interview.analyze_answer_llm = analyze
engine = Engine(SQLiteStore(sys.argv[1]))
print(json.dumps(engine.change(sys.argv[2], '', engine.answer, 'identical', revision=int(sys.argv[3]))))
"""
    interview_id = path.rsplit("/", 1)[1]
    args = [sys.executable, "-c", script, str(store.path), interview_id, str(first["revision"])]
    with subprocess.Popen([*args, "a"], stdout=subprocess.PIPE, stderr=subprocess.PIPE) as left:
        with subprocess.Popen([*args, "b"], stdout=subprocess.PIPE, stderr=subprocess.PIPE) as right:
            out_right, err_right = right.communicate(timeout=20)
        out_left, err_left = left.communicate(timeout=20)
    assert left.returncode == right.returncode == 0, (err_left, err_right)
    assert json.loads(out_left) == json.loads(out_right)
    saved = interview.Engine(store).get(interview_id)
    assert len(saved.scores) == 1
    assert saved.question_num == 1
