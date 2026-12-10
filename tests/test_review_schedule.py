import json
from datetime import datetime, timedelta, timezone

import pytest

from sokrat.review_schedule import list_review_items, update_review_item
from web import auth, server

UTC = timezone.utc
BASE_TIME = datetime(2026, 12, 8, 21, 30, tzinfo=UTC)
OWNER = "owner"
WEAK_ID = "aaaa0001"
STRONG_ID = "bbbb0002"


def write_report(folder, session_id, user, skill, score, *, when=BASE_TIME, learning_loop=None):
    data = {
        "session_id": session_id, "user_id": user, "role": "Python Developer", "level": "Junior",
        "finished_at": when.isoformat(), "summary": {"percentage": score * 10, "completed_count": 1},
        "questions": [{"question": f"Расскажи про {skill}", "skills": [skill]}],
        "scores": [{"score": score, "intent": "answer"}],
    }
    if learning_loop:
        data["learning_loop"] = learning_loop
    (folder / f"{session_id}.json").write_text(json.dumps(data), encoding="utf-8")


def test_due_dates_follow_latest_observed_score(tmp_path):
    write_report(tmp_path, WEAK_ID, OWNER, "Python", 2)
    write_report(tmp_path, STRONG_ID, OWNER, "SQL", 9)
    old = list_review_items(tmp_path, OWNER)
    assert [row["interval_days"] for row in old] == [1, 14]
    assert old[0]["due_at"] == (BASE_TIME + timedelta(days=1)).isoformat()

    after_practice = BASE_TIME + timedelta(days=2)
    new = {"version": 1, "reviews": {"1": {"followup_result": {"score": 7, "completed_at": after_practice.isoformat()}}}}
    write_report(tmp_path, WEAK_ID, OWNER, "Python", 2, learning_loop=new)
    write_report(tmp_path, "cccc0003", OWNER, "PYTHON", 4, when=BASE_TIME + timedelta(days=1))
    rows = list_review_items(tmp_path, OWNER)
    assert len(rows) == 2
    assert rows[0]["score"] == 7
    assert rows[0]["revision"] == "followup:0"
    assert rows[0]["due_at"] == (after_practice + timedelta(days=7)).isoformat()


def test_calendar_survives_timezone_change_and_repeated_completion(tmp_path):
    write_report(tmp_path, WEAK_ID, OWNER, "Python", 3, when=BASE_TIME.astimezone(timezone(timedelta(hours=3))))
    row = list_review_items(tmp_path, OWNER)[0]
    due = BASE_TIME + timedelta(days=1)
    assert datetime.fromisoformat(row["due_at"]) == due.astimezone(timezone(timedelta(hours=-8)))
    moved = update_review_item(tmp_path, OWNER, WEAK_ID, 1, row["revision"], "snooze", now=due)
    assert moved["due_at"] == (due + timedelta(days=1)).isoformat()
    done_at = due + timedelta(days=1)
    done = update_review_item(tmp_path, OWNER, WEAK_ID, 1, moved["revision"], "complete", now=done_at)
    retry = update_review_item(tmp_path, OWNER, WEAK_ID, 1, moved["revision"], "complete", now=done_at + timedelta(hours=5))
    assert retry == done
    assert done["last_completed_at"] == done_at.isoformat()
    assert list_review_items(tmp_path, OWNER) == [done]


def test_schedule_api_keeps_reports_private_and_handles_empty_history(tmp_path, monkeypatch):
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    monkeypatch.setattr(server, "SESSIONS_DIR", tmp_path)
    write_report(tmp_path, WEAK_ID, OWNER, "Python", 3)
    write_report(tmp_path, STRONG_ID, "other", "SQL", 9)
    with TestClient(server.app) as client:
        assert client.get("/api/review-schedule").status_code == 401
        client.cookies.set(auth.COOKIE_NAME, auth.make_token("empty"))
        assert client.get("/api/review-schedule").json() == {"items": []}
        client.cookies.set(auth.COOKIE_NAME, auth.make_token(OWNER))
        rows = client.get("/api/review-schedule").json()["items"]
        assert [row["session_id"] for row in rows] == [WEAK_ID]
        data = {"action": "complete", "revision": "interview:0"}
        assert client.post(f"/api/review-schedule/{STRONG_ID}/1", json=data).status_code == 404
        assert client.post(f"/api/review-schedule/{WEAK_ID}/9", json=data).status_code == 404
        path = f"/api/review-schedule/{WEAK_ID}/1"
        completed = client.post(path, json=data)
        assert completed.status_code == 200 and completed.json()["revision"] == "interview:1"
        assert client.post(path, json=data).json() == completed.json()
