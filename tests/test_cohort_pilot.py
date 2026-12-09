import json
import sqlite3
from contextlib import closing

import pytest

from sokrat import cohorts, engine as engine_module, users
from sokrat.analyzer import AnswerEvaluation
from sokrat.storage import SQLiteStore, _APPLICATION_ID, _SCHEMA


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from sokrat.ratelimit import limiter
    from web import server

    store = SQLiteStore(tmp_path / "cohorts.sqlite3")
    engine = engine_module.Engine(store)
    monkeypatch.setattr(server, "engine", engine)
    monkeypatch.setattr(server, "HEAVY_PER_MINUTE", 0)
    monkeypatch.setattr(server, "INTERVIEWS_PER_DAY_USER", 0)
    monkeypatch.setattr(engine_module, "generate_resources", lambda *_: [])
    monkeypatch.setattr(engine_module, "analyze_answer_llm", lambda answer, **_: AnswerEvaluation(
        intent="answer", score=int(answer), feedback="Synthetic fixture",
    ))
    limiter.reset()

    def account(name):
        assert users.register(name, "synthetic-password", storage=store)
        client = TestClient(server.app)
        assert client.post("/api/auth/login", json={
            "username": name, "password": "synthetic-password",
        }).status_code == 200
        return client

    return store, account


def create_group(client, organization):
    request = {"organization_id": organization, "name": "Учебная группа"}
    response = client.post("/api/cohorts/groups", json=request)
    assert response.status_code == 200, response.text
    return response.json()["id"]


def invite(client, group, *, max_uses=50):
    response = client.post(f"/api/cohorts/groups/{group}/invite", json={
        "days": 7, "max_uses": max_uses,
    })
    assert response.status_code == 200, response.text
    return response.json()["code"]


def join(client, code):
    return client.post("/api/cohorts/join", json={"code": code, "share_aggregates": True})


def assign(client, group):
    response = client.post(f"/api/cohorts/groups/{group}/assignments", json={
        "plan_id": "python-junior", "title": "Повторение Python",
    })
    assert response.status_code == 200, response.text
    return response.json()["id"]


def complete(client, assignment, score):
    start = client.post(f"/api/cohorts/assignments/{assignment}/start")
    assert start.status_code == 200, start.text
    base = f"/api/interviews/{start.json()['id']}"
    state = client.get(f"{base}/question").json()
    for _ in range(4):
        revision = {"revision": state["question"]["revision"]}
        if score is None:
            response = client.post(f"{base}/skip", json=revision)
        else:
            response = client.post(f"{base}/answer", json={**revision, "text": str(score)})
        assert response.status_code == 200, response.text
        state = response.json()
    assert state["finished"]
    assert client.post(f"{base}/finish").status_code == 200
    return base.rsplit("/", 1)[1]


def test_organizations_are_isolated_and_invites_are_limited(pilot):
    store, account = pilot
    alice = account("mentor-alice")
    bob = account("mentor-bob")
    student = account("student")
    stranger = account("other-student")
    org_a = cohorts.provision_organization(store, "Вуз А", "mentor-alice")
    org_b = cohorts.provision_organization(store, "Вуз Б", "mentor-bob")
    group_a, group_b = create_group(alice, org_a), create_group(bob, org_b)
    assert alice.post("/api/cohorts/groups", json={
        "organization_id": org_b, "name": "Чужая группа",
    }).status_code == 404
    assert {g["id"] for org in alice.get("/api/cohorts").json()["organizations"]
            for g in org["groups"]} == {group_a}
    for suffix, method, params in (
        ("stats", "get", {}),
        ("invite", "post", {"json": {"days": 1, "max_uses": 2}}),
        ("invite", "delete", {}),
        ("assignments", "post", {"json": {"title": "Задание", "plan_id": "python-junior"}}),
    ):
        assert getattr(bob, method)(f"/api/cohorts/groups/{group_a}/{suffix}", **params).status_code == 404
        assert getattr(alice, method)(f"/api/cohorts/groups/{group_b}/{suffix}", **params).status_code == 404
    code = invite(alice, group_a, max_uses=1)
    assert student.post("/api/cohorts/join", json={
        "code": code, "share_aggregates": False,
    }).status_code == 400
    assert join(student, code).status_code == 200
    assert join(student, code).status_code == 200
    assert join(stranger, code).status_code == 404
    code = invite(alice, group_a)
    assert alice.delete(f"/api/cohorts/groups/{group_a}/invite").status_code == 200
    assert join(stranger, code).status_code == 404
    expired = invite(alice, group_a)
    with store.connection() as db, db:
        db.execute("UPDATE cohort_invites SET expires_at = 0 WHERE group_id = ?", (group_a,))
    assert join(stranger, expired).status_code == 404
    assignment = assign(alice, group_a)
    assert stranger.post(f"/api/cohorts/assignments/{assignment}/start").status_code == 404
    assert student.get(f"/api/cohorts/groups/{group_a}/stats").status_code == 404


def test_assignment_round_trip_small_cells_and_separate_demo(pilot):
    from sokrat.analytics import aggregate

    store, account = pilot
    mentor = account("mentor-demo")
    organization = cohorts.provision_organization(store, "Демо", "mentor-demo", demo=True)
    group = create_group(mentor, organization)
    code, assignment = invite(mentor, group), assign(mentor, group)
    students = [account(f"student-{i}") for i in range(5)]
    stats_path = f"/api/cohorts/groups/{group}/stats"
    for student in students:
        assert join(student, code).status_code == 200
    first = students[0]
    def dashboard():
        return first.get("/api/cohorts").json()["memberships"][0]["assignments"][0]
    assert dashboard()["status"] == "not_started"
    pending = first.post(f"/api/cohorts/assignments/{assignment}/start").json()["id"]
    assert dashboard()["status"] == "in_progress"
    assert first.post(f"/api/cohorts/assignments/{assignment}/start").json()["id"] == pending
    report = complete(first, assignment, 6)
    assert report == pending
    assert dashboard()["status"] == "completed"
    assert "Демонстрационная тренировка" in first.get(f"/api/interviews/{report}/report.md").text
    assert mentor.get(f"/api/sessions/{report}").status_code == 404
    assert mentor.get(f"/api/interviews/{report}/report").status_code == 400
    assert mentor.post("/api/feedback", json={"session_id": report, "rating": 5}).status_code == 404
    assert first.post("/api/feedback", json={"session_id": report, "rating": 5}).status_code == 400
    assert mentor.get(stats_path).json()["assignments"][0]["metrics"] is None

    for student in students[1:]:
        complete(student, assignment, 6)
    assert mentor.get(stats_path).json()["assignments"][0]["metrics"]["score_band"] == [60, 79]
    for student in students:
        complete(student, assignment, 8)
    summary = mentor.get(stats_path).json()
    metrics = summary["assignments"][0]["metrics"]
    assert summary["demo"] is True
    assert metrics["score_band"] == [80, 100]
    assert metrics["trend"] == "up"
    assert all(item["coverage_band"] is None for item in metrics["skills"])
    assert "student-" not in mentor.get(stats_path).text
    assert "Synthetic fixture" not in mentor.get(stats_path).text
    assert aggregate(storage=store)["sessions"] == 0
    assert first.get("/api/cabinet").json()["stats"]["sessions"] == 0

    for i in range(5, 10):
        student = account(f"student-{i}")
        assert join(student, code).status_code == 200
        complete(student, assignment, None)
    mixed = mentor.get(stats_path).json()["assignments"][0]["metrics"]
    assert all(item["coverage_band"] == [40, 59] for item in mixed["skills"])
    assert first.delete(f"/api/cohorts/groups/{group}/membership").status_code == 200
    assert first.get("/api/cohorts").json()["memberships"] == []
    departed = mentor.get(stats_path).json()["assignments"][0]["metrics"]
    assert all(item["coverage_band"] is None for item in departed["skills"])
    assert departed["trend"] is None


def test_v1_storage_backup_can_upgrade_without_losing_records(tmp_path):
    old = tmp_path / "version-one.sqlite3"
    report = {"user_id": "mentor-v1", "summary": {"percentage": 80}}
    with closing(sqlite3.connect(old)) as connection, connection:
        for statement in _SCHEMA:
            connection.execute(statement)
        connection.execute(f"PRAGMA application_id={_APPLICATION_ID}")
        connection.execute("PRAGMA user_version=1")
        connection.execute("INSERT INTO accounts VALUES (?, ?, ?)", ("mentor-v1", "salt", "hash"))
        connection.execute("INSERT INTO reports VALUES (?, ?, ?)", ("aabbccdd", "mentor-v1", json.dumps(report)))
    restored = tmp_path / "restored.sqlite3"
    SQLiteStore.restore(old, restored)
    with closing(sqlite3.connect(old)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (1,)
    current = SQLiteStore(restored)
    with current.connection() as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (2,)
    assert current.account("mentor-v1") == {"salt": "salt", "hash": "hash"}
    assert current.report("aabbccdd") == report
    assert cohorts.provision_organization(current, "Организация", "mentor-v1")
