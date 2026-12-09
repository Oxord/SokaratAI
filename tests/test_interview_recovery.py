"""Offline checks for recovery while a question is being answered."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event

import pytest

from sokrat import engine as engine_module
from sokrat.analyzer import AnswerEvaluation
from sokrat.ratelimit import limiter
from web import server


@pytest.fixture
def interview(monkeypatch):
    from fastapi.testclient import TestClient

    engine = engine_module.Engine()
    iv = engine.create()
    iv.step = "interview"
    iv.min_q = 3
    iv.max_q = 6
    iv.questions = [{"question": f"Question {number}"} for number in range(1, 7)]
    monkeypatch.setattr(server, "engine", engine)
    monkeypatch.setattr(
        engine_module,
        "analyze_answer_llm",
        lambda **_: AnswerEvaluation(intent="answer", score=8, feedback="Synthetic"),
    )
    limiter.reset()
    return TestClient(server.app), engine, iv


def test_stale_answer_or_skip_does_not_mutate_the_next_question(interview):
    client, _, iv = interview
    path = f"/api/interviews/{iv.id}"
    response = client.post(f"{path}/skip")
    assert response.status_code == 200
    assert response.json()["question"]["number"] == 2

    for endpoint, body in (
        ("answer", {"text": "First question", "expected_question": 1}),
        ("skip", {"expected_question": 1}),
    ):
        assert client.post(f"{path}/{endpoint}", json=body).status_code == 409

    assert iv.question_num == 1
    assert len(iv.answers) == 1
    assert client.get(f"{path}/question").json()["question"]["number"] == 2


def test_reopening_an_early_stop_does_not_show_an_extra_question(interview):
    client, _, iv = interview
    path = f"/api/interviews/{iv.id}"
    for number in range(1, 4):
        response = client.post(
            f"{path}/answer", json={"text": "Synthetic", "expected_question": number}
        )
        assert response.status_code == 200

    assert response.json()["finished"]
    assert iv.question_num < len(iv.questions)
    current = client.get(f"{path}/question").json()
    assert current["finished"] and current["question"] is None
    assert current["processed"] == 3


def test_recovery_waits_for_the_in_flight_answer(interview, monkeypatch):
    _, engine, iv = interview
    analysis_started = Event()
    release_analysis = Event()
    recovery_started = Event()

    def analyze(**_):
        analysis_started.set()
        assert release_analysis.wait(timeout=5)
        return AnswerEvaluation(intent="answer", score=8, feedback="Synthetic")

    def recover():
        recovery_started.set()
        return engine.current_question(iv)

    monkeypatch.setattr(engine_module, "analyze_answer_llm", analyze)
    with ThreadPoolExecutor(max_workers=2) as pool:
        answer = pool.submit(engine.answer, iv, "Synthetic")
        try:
            assert analysis_started.wait(timeout=3)
            state = pool.submit(recover)
            assert recovery_started.wait(timeout=3)
            with pytest.raises(TimeoutError):
                state.result(timeout=0.2)
        finally:
            release_analysis.set()
        assert answer.result(timeout=3)["question"]["number"] == 2
        assert state.result(timeout=3)["question"]["number"] == 2
