"""Deterministic selection and web coverage using only synthetic cases."""
from pathlib import Path

import pytest

from sokrat.competency_map import (
    choose_question,
    extract_competencies,
    map_view,
    required_coverage_reached,
    tag_question_pool,
)

VACANCY_A = "Обязательно: Python и Docker.\nБудет плюсом: Kubernetes."
VACANCY_B = "Требования: Python и PostgreSQL.\nЖелательно: Redis."


def question(text):
    return {"id": text, "question": text, "hints": [], "ideal_keywords": []}


def test_exported_plan_contains_only_grounded_quotes_and_marks_assumptions():
    rows = extract_competencies(["Python", "Docker", "Kubernetes", "Oracle", "K8s"], VACANCY_A)
    view = map_view(rows)["skills"]
    assert [row["skill"] for row in view] == ["Python", "Docker", "Kubernetes", "Oracle"]
    assert [row["priority"] for row in view][:3] == ["must_have", "must_have", "nice_to_have"]
    for row in view[:3]:
        assert row["source_quote"] in VACANCY_A
        assert row["priority_source"] == "vacancy"
    assert view[-1]["source_quote"] is None
    assert view[-1]["priority_source"] == "assumption"
    assert view[-1]["status"] == "unasked"


def test_vacancy_exclusions_do_not_become_required_skills():
    plan = extract_competencies(
        ["Docker", "Kubernetes"], "Не требуется Docker; необязательный навык: Kubernetes.",
    )
    assert [(row.skill, row.priority) for row in plan] == [("Kubernetes", "nice_to_have")]


def test_hh_heading_keeps_requirements_separate_from_responsibilities():
    plan = extract_competencies(["Python", "Redis", "Go"],
        "Требования (кратко): Python.\nОбязанности (кратко): Redis.\nОписание: Go.")
    assert [row.priority_source for row in plan] == ["vacancy", "assumption", "assumption"]


def test_fixed_pool_seed_invariant_and_limits_repetition():
    plan = extract_competencies(["Python", "Docker"], VACANCY_A)
    pool = tag_question_pool(
        [question("Что такое Python?"), question("  что такое python ? "),
         question("Как работает память в Python?"), question("Как устроен сборщик Python?"),
         question("Как собирается образ Docker?"), question("Как хранишь документацию?")],
        plan,
    )
    assert len(pool) == 5
    previous = [{"competency_key": "python", "intent": "skip", "score": 0}]
    selected, reason = choose_question(pool, plan, previous, seed="test")
    assert pool[selected]["competency_key"] == "docker"
    assert "обязательн" in reason.lower()
    seen_twice = [*previous, *previous]
    allowed = [candidate for candidate in pool if candidate["competency_key"] != "docker"]
    index, _ = choose_question(allowed, plan, seen_twice, seed="test")
    assert allowed[index]["competency_key"] is None
    forward = choose_question(pool, plan, [], seed="same")[0]
    reversed_pool = list(reversed(pool))
    reverse = choose_question(reversed_pool, plan, [], seed="same")[0]
    assert reversed_pool[reverse]["question"] == pool[forward]["question"]
    assert map_view(plan, previous)["skills"][0]["status"] == "asked_no_answer"


def test_adaptation_increases_distinct_coverage_under_the_same_three_question_budget():
    plan = extract_competencies(["Python", "Docker", "Kubernetes"], VACANCY_A)
    pool = tag_question_pool([
        question("Как сортируется список в Python?"),
        question("Как создать кортеж в Python?"),
        question("Как построить класс в Python?"),
        question("Как собрать Docker образ?"),
        question("Как проверить развёртывание в Kubernetes?"),
    ], plan)
    baseline = {q["competency_key"] for q in pool[:3]}
    scores = []
    for _ in range(3):
        index, _ = choose_question(pool, plan, scores, seed="demo")
        chosen = pool.pop(index)
        scores.append({"competency_key": chosen["competency_key"], "intent": "answer", "score": 8})
    adaptive = {score["competency_key"] for score in scores}
    assert baseline == {"python"}
    assert adaptive == {"python", "docker", "kubernetes"}


def test_only_observed_required_skills_count_toward_early_finish():
    plan = extract_competencies(["Python", "Docker", "Kubernetes"], VACANCY_A)
    evidence = [
        {"competency_key": "python", "intent": "answer", "score": 0},
        {"competency_key": "docker", "intent": "skip", "score": 0},
        {"competency_key": "docker", "intent": "answer", "score": 1, "competency_observed": False},
    ]
    assert not required_coverage_reached(plan, evidence)
    evidence.append({"competency_key": "docker", "intent": "answer", "score": 3})
    assert required_coverage_reached(plan, evidence)
    assert map_view(plan, evidence)["skills"][-1]["status"] == "unasked"


def test_web_edits_plan_recovers_start_and_preserves_unobserved_skill_status(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from sokrat import engine as engine_module
    from sokrat.analyzer import AnswerEvaluation
    from sokrat.nodes import save_session
    from sokrat.ratelimit import limiter
    from sokrat.vacancy_parser import VacancyContext
    from web import server

    sources = {
        VACANCY_A: ["Python", "Docker", "Kubernetes"],
        VACANCY_B: ["Python", "PostgreSQL", "Redis"],
    }
    engine = engine_module.Engine()
    monkeypatch.setattr(server, "engine", engine)
    monkeypatch.setattr(
        engine_module, "extract_vacancy_context",
        lambda text: VacancyContext(
            title="Python Developer", level_guess="Junior", interview_type_guess="technical",
            skills=sources[text], source_text=text,
        ),
    )
    calls = []

    def pool(*args):
        calls.append(args)
        if len(calls) == 1:
            return []
        return [question("Как собираешь образ Docker?"), question("Что такое Kubernetes?")]

    monkeypatch.setattr(engine_module, "get_personalized_questions", pool)
    monkeypatch.setattr(engine_module, "generate_resources", lambda *_: [])
    monkeypatch.setattr(engine_module, "analyze_answer_llm", lambda **_: AnswerEvaluation(
        intent="answer", score=8, feedback="Синтетический ответ",
    ))
    monkeypatch.setattr(save_session, "SESSIONS_DIR", tmp_path)
    limiter.reset()

    with TestClient(server.app) as client:
        first = client.post("/api/interviews").json()["id"]
        second = client.post("/api/interviews").json()["id"]
        endpoints = [f"/api/interviews/{session}" for session in (first, second)]
        first_plan, second_plan = (
            client.post(f"{endpoint}/vacancy", json={"text": source}).json()["competency_map"]
            for endpoint, source in zip(endpoints, sources)
        )
        assert first_plan != second_plan
        endpoint = endpoints[0]
        duplicate = {"competencies": [
            {"skill": "Kubernetes", "priority": "must_have"},
            {"skill": "K8s", "priority": "nice_to_have"},
        ]}
        assert client.post(f"{endpoint}/params", json=duplicate).status_code == 400
        assert client.get(endpoint).json()["competency_map"] == first_plan

        edit = {"mode": "quick", "competencies": [
            {"skill": "Docker", "priority": "must_have"},
            {"skill": "Kubernetes", "priority": "nice_to_have"},
            {"skill": "Redis", "priority": "nice_to_have"},
        ]}
        updated = client.post(f"{endpoint}/params", json=edit).json()
        assert [row["skill"] for row in updated["competency_map"]["skills"]] == [
            "Docker", "Kubernetes", "Redis",
        ]
        failed_start = client.post(f"{endpoint}/start")
        assert failed_start.status_code == 400
        assert client.get(endpoint).json()["step"] == "setup"
        opened = client.post(f"{endpoint}/start").json()["question"]
        assert opened["competency"]["skill"] == "Docker"
        assert opened["competency"]["reason"]

        skipped = client.post(f"{endpoint}/skip").json()
        assert skipped["question"]["competency"]["skill"] == "Kubernetes"
        result = client.post(f"{endpoint}/answer", json={"text": "Синтетический ответ"})
        assert result.json()["finished"]
        current = client.get(f"{endpoint}/question").json()
        assert current["finished"] and current["report_pending"]
        report = client.post(f"{endpoint}/finish").json()
        assert report["readiness"] is None and report["readiness_note"]
        statuses = {row["skill"]: row["status"] for row in report["competency_map"]["skills"]}
        assert statuses == {"Docker": "asked_no_answer", "Kubernetes": "observed", "Redis": "unasked"}
        saved = Path(tmp_path, f"{first}.json").read_text(encoding="utf-8")
        assert "Обязательно" not in saved and VACANCY_A not in saved
        assert "competency_map" in saved
