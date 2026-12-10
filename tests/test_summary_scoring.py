import json

import pytest

from sokrat.analytics import aggregate
from sokrat.analyzer import AnswerEvaluation, score_explanation
from sokrat.engine import Engine, build_report_view, report_markdown
from sokrat.history import build_dynamics
from sokrat.readiness import compute_readiness
from sokrat.summary_builder import LEGACY_SCORING_VERSION, SCORING_VERSION, compute_summary
from web import server


def test_one_correct_answer_and_nine_skips():
    questions = [{"question": f"Question {i}"} for i in range(10)]
    scores = [{"intent": "answer", "score": 10}] + [{"intent": "skip", "score": 0}] * 9
    result = compute_summary("Python Developer", "junior", "tech", questions, [], scores)

    assert result["percentage"] == 10
    assert result["max_possible"] == 100
    assert result["answer_percentage"] == 100
    assert result["counted_count"] == 1
    assert result["completed_count"] == 10


def test_zero_answer_skips_and_non_evaluated_turns_are_distinct():
    questions = [
        {"question": "First", "skills": ["Python"]},
        {"question": "Second", "skills": ["Python"]},
        {"question": "Third", "skills": ["SQL"]},
    ]
    scores = [
        {"intent": "clarification", "score": 0},
        {"intent": "meta", "score": 0},
        {"intent": "answer", "score": 0},
        {"intent": "dont_know", "score": 0},
        {"intent": "answer", "score": None},
    ]
    result = compute_summary("Python Developer", "junior", "tech", questions, [], scores, ["Python", "SQL"])

    assert result["completed_count"] == 2
    assert result["counted_count"] == 1
    assert result["skipped_count"] == 1
    assert result["max_possible"] == 20
    assert result["answer_percentage"] == 0
    assert [entry["status"] for entry in result["skills_coverage"]] == ["not_demonstrated", "not_tested"]


def test_partial_report_and_empty_interview(monkeypatch):
    engine = Engine()
    monkeypatch.setattr(engine, "_persist", lambda interview: None)
    monkeypatch.setattr("sokrat.engine.generate_resources", lambda *args: [])
    interview = engine.create()
    interview.step = "interview"
    interview.questions = [{"question": "First"}, {"question": "Second"}]
    interview.scores = [{"intent": "skip", "score": 0}]
    interview.answers = [""]

    result = engine.finish(interview)

    assert result["percentage"] == 0
    assert result["answer_percentage"] is None
    assert result["planned_count"] == 2
    assert result["completed_count"] == 1
    assert "Выполнено вопросов: 1/2" in report_markdown(result)
    assert compute_readiness(interview.summary)["index"] is None

    empty = engine.create()
    empty.step = "interview"
    assert engine.finish(empty)["verdict"] == "Insufficient Data"


def test_report_api_does_not_count_failed_calls_or_clarifications(monkeypatch):
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    engine = Engine()
    monkeypatch.setattr(server, "engine", engine)
    monkeypatch.setattr(engine, "_persist", lambda interview: None)
    monkeypatch.setattr("sokrat.engine.generate_resources", lambda *args: [])
    interview = engine.create()
    interview.step = "interview"
    interview.questions = [{"question": "First"}, {"question": "Second"}]
    interview.max_q = 2
    replies = iter([
        AnswerEvaluation(intent="answer", feedback="Invalid without a score"),
        AnswerEvaluation(intent="clarification", feedback="A clarification"),
        AnswerEvaluation(intent="answer", feedback="A wrong answer", score=0),
    ])
    monkeypatch.setattr("sokrat.engine.analyze_answer_llm", lambda **kwargs: next(replies))
    client = TestClient(server.app)
    url = f"/api/interviews/{interview.id}"

    assert client.post(f"{url}/answer", json={"text": "First attempt"}).status_code == 400
    assert client.post(f"{url}/answer", json={"text": "What do you mean?"}).json()["kind"] == "clarification"
    assert interview.question_num == 0
    attempt = client.post(f"{url}/answer", json={"text": "Retry"}).json()
    assert attempt["score"] == 0 and not attempt["skipped"]
    assert client.post(f"{url}/skip").json()["skipped"]
    assert client.post(f"{url}/finish").status_code == 200
    report = client.get(f"{url}/report").json()
    assert report["completed_count"] == 2
    assert report["counted"] == 1
    assert report["skipped"] == 1
    markdown = client.get(f"{url}/report.md").text
    assert "**1. First** — 0/10" in markdown
    assert "**2. Second** — пропущено" in markdown


def test_legacy_reports_and_progress_keep_scoring_versions_separate(tmp_path):
    legacy = {"percentage": 95, "counted_count": 1}
    current = {"percentage": 40, "completed_count": 2, "scoring_version": SCORING_VERSION, "level": "junior"}
    for session_id, level, summary in (
        ("legacy", "junior", legacy),
        ("different", "middle", {**current, "percentage": 80}),
        ("comparable", "junior", {**current, "percentage": 20}),
    ):
        record = {
            "role": "Python Developer", "level": level, "session_id": session_id,
            "user_id": "alice", "finished_at": "2026-12-10T09:00:00+00:00", "summary": summary,
        }
        (tmp_path / f"{session_id}.json").write_text(json.dumps(record), encoding="utf-8")

    saved_report = build_report_view({"summary": legacy})
    assert saved_report["percentage"] == 95
    assert saved_report["scoring_version"] == LEGACY_SCORING_VERSION
    assert "прежней методике" in report_markdown(saved_report)
    dynamics = build_dynamics(current, "Python Developer", "new", tmp_path, "alice")
    assert dynamics["points"] == [20, 40]
    assert build_dynamics(legacy, "Python Developer", "new", tmp_path, "alice") is None

    cohort = aggregate(tmp_path)
    assert cohort["sessions"] == 2
    assert cohort["avg_percentage"] == 50
    assert cohort["sessions_by_scoring_version"] == {LEGACY_SCORING_VERSION: 1, SCORING_VERSION: 2}


def test_score_explanation_shows_only_quotes_found_in_the_answer():
    question = {"key_points": ["Пункт A", "Пункт B", "Пункт C"], "key_points_source": "human"}
    analysis = AnswerEvaluation(intent="answer", feedback="", score=8, points=[
        {"point": "Пункт A", "status": "covered", "evidence": "один поток"},
        {"point": "Пункт B", "status": "partial", "evidence": "выдуманная фраза"},
        {"point": "Пункт C", "status": "missing", "evidence": ""},
    ])
    explanation = score_explanation(analysis, question, "Это один\n поток.", "rules")

    assert explanation["status"] == "unverified_evidence"
    assert [point["quote"] for point in explanation["points"]] == ["один поток", "", ""]
    fallback = score_explanation(analysis, question, "", "model_fallback")
    assert fallback["status"] == "model_fallback"
    assert fallback["points"] == []
