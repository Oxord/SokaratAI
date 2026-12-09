import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import httpx
import pytest
from langchain_core.messages import HumanMessage

from sokrat import config, llm
from sokrat.llm_metrics import LLMetrics


_PRIVATE = "synthetic-private-answer"
_MODEL = "observed-v1"
_USAGE = {"prompt_tokens": 24, "completion_tokens": 6, "total_tokens": 30}
_EVALUATION = json.dumps({"intent": "answer", "score": 8, "feedback": "Synthetic evaluation"})


def _reply(content=_EVALUATION, *, model=_MODEL, usage=None):
    payload = {"choices": [
        {"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}
    ]}
    if model is not None:
        payload["model"] = model
    if usage is not None:
        payload["usage"] = usage
    return httpx.Response(200, json=payload)


@pytest.fixture
def provider(monkeypatch):
    events = []
    queue = []
    delays = []
    constructor = llm._ObservedChatOpenAI
    recorder = LLMetrics()

    def respond(request):
        assert request.url.host in {"primary.invalid", "fallback.invalid"}
        events.append((request.url.host, json.loads(request.content)))
        event = queue.pop(0)
        if event == "timeout":
            raise httpx.ReadTimeout("synthetic timeout", request=request)
        if isinstance(event, int):
            return httpx.Response(event, json={"error": {"message": _PRIVATE}})
        return event

    primary = replace(
        config.settings,
        LLM_PROVIDER="deepseek",
        LLM_API_KEY="synthetic-api-key",
        LLM_BASE_URL="https://primary.invalid",
        MODEL_TECH="requested-primary",
    )
    supported_fallback = replace(
        primary,
        LLM_PROVIDER="openrouter",
        LLM_BASE_URL="https://fallback.invalid",
        MODEL_TECH="requested-fallback",
    )
    monkeypatch.setattr(llm, "settings", primary)
    monkeypatch.setattr(llm, "fallback_settings", lambda: None)
    monkeypatch.setattr(llm, "llm_metrics", recorder)
    monkeypatch.setattr(llm, "sleep", delays.append)
    monkeypatch.setenv("LLM_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("LLM_TIMEOUT", "5")
    monkeypatch.setenv("LLM_PRICES_JSON", json.dumps({
        f"{provider_name}/{_MODEL}": {
            "input_usd_per_million": 1,
            "output_usd_per_million": 2,
            "source": "https://prices.example/synthetic",
        }
        for provider_name in ("deepseek", "openrouter")
    }))
    llm.get_chat_model_for.cache_clear()
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        def model(**kwargs):
            assert kwargs["max_retries"] == 0
            assert kwargs["timeout"] == 5
            return constructor(http_client=client, **kwargs)

        monkeypatch.setattr(llm, "_ObservedChatOpenAI", model)
        yield queue, events, delays, recorder, supported_fallback
    llm.get_chat_model_for.cache_clear()


def test_timeout_429_and_explicit_fallback_have_one_step_and_three_attempts(provider, monkeypatch):
    queue, events, delays, recorder, fallback = provider
    monkeypatch.setattr(llm, "fallback_settings", lambda: fallback)
    queue.extend(["timeout", 429, _reply(usage=_USAGE)])
    budget = llm.LLMBudget(1, 3)
    with llm.llm_budget(budget):
        model = llm.get_chat_model_for(operation="test_fallback").bind(response_format={"type": "json_object"})
        value, receipt = model.invoke_checked([HumanMessage(content=_PRIVATE)], lambda reply: json.loads(reply.content))
        with pytest.raises(llm.LLMError, match="Лимит") as exc:
            model.invoke([HumanMessage(content=_PRIVATE)])

    assert exc.value.code == "budget_exceeded"
    assert value["score"] == 8
    assert budget.steps == 1 and budget.attempts == 3
    assert [host for host, _ in events] == ["primary.invalid", "primary.invalid", "fallback.invalid"]
    assert delays == [0.25, 0.5]
    assert receipt.provenance() == {
        "version": 1,
        "provider": "openrouter",
        "requested_model": "requested-fallback",
        "actual_model": _MODEL,
        "fallback": True,
    }
    assert receipt.estimated_usd == pytest.approx(0.000036)
    assert receipt.price_source == "https://prices.example/synthetic"
    snapshot = recorder.snapshot()
    assert snapshot["operations"]["test_fallback"]["unknown_cost_attempts"] == 2
    assert [row["outcome"] for row in snapshot["recent_attempts"]] == ["timeout", "rate_limited", "success"]
    assert _PRIVATE not in json.dumps(snapshot)


def test_missing_usage_and_model_remain_unknown(provider):
    queue, _, _, recorder, _ = provider
    queue.extend([_reply(model=None), _reply(usage={"prompt_tokens": 24})])
    for _ in range(2):
        llm.get_chat_model_for(operation="test_metadata").invoke([HumanMessage(content=_PRIVATE)])
    first, second = recorder.snapshot()["recent_attempts"]
    assert first["validation_scope"] == second["validation_scope"] == "transport"
    assert first["actual_model"] is None
    assert first["input_tokens"] is first["output_tokens"] is first["estimated_usd"] is None
    assert second["actual_model"] == _MODEL
    assert second["input_tokens"] == 24
    assert second["output_tokens"] is second["estimated_usd"] is None


def test_rejected_provider_is_not_retried_and_error_contains_no_upstream_body(provider, monkeypatch):
    queue, events, delays, _, fallback = provider
    monkeypatch.setattr(llm, "fallback_settings", lambda: fallback)
    queue.append(401)
    with pytest.raises(llm.LLMError) as exc:
        llm.get_chat_model_for().invoke([HumanMessage(content=_PRIVATE)])
    assert exc.value.code == "rejected"
    assert _PRIVATE not in str(exc.value)
    assert exc.value.__cause__ is None
    assert len(events) == 1 and events[0][0] == "primary.invalid"
    assert not delays


def test_fallback_requires_explicit_selection_and_its_own_key(monkeypatch):
    monkeypatch.setattr(config, "settings", replace(config.settings, LLM_PROVIDER="deepseek"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-key")
    monkeypatch.delenv("LLM_FALLBACK_PROVIDER", raising=False)
    assert config.fallback_settings() is None
    monkeypatch.setenv("LLM_FALLBACK_PROVIDER", "openrouter")
    assert config.fallback_settings().LLM_PROVIDER == "openrouter"
    monkeypatch.delenv("OPENROUTER_API_KEY")
    assert config.fallback_settings() is None


def test_shared_budget_reserves_steps_and_attempts_atomically():
    budget = llm.LLMBudget(max_steps=9, max_attempts=3)

    def reserve(_):
        try:
            budget.take_attempt(first=True)
        except llm.LLMError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=8) as executor:
        assert sum(executor.map(reserve, range(16))) == 3
    assert budget.steps == budget.attempts == 3


def test_web_answer_failure_repair_and_budget_preserve_interview(provider, monkeypatch, tmp_path, caplog):
    from fastapi.testclient import TestClient

    from sokrat import engine as interview
    from sokrat import metrics as http_metrics
    from sokrat.ratelimit import limiter
    from web import server
    from web.auth import COOKIE_NAME, make_token

    queue, events, _, recorder, _ = provider
    queue.extend([429, "timeout", 503, _reply("{INVALID_PRIVATE", usage=_USAGE), _reply(usage=_USAGE)])
    monkeypatch.setenv("SOKRAT_LLM_SESSION_STEPS", "2")
    monkeypatch.setenv("SOKRAT_LLM_SESSION_ATTEMPTS", "8")
    limiter.reset()
    monkeypatch.setattr(server, "engine", interview.Engine())
    monkeypatch.setattr(server, "llm_metrics", recorder)
    monkeypatch.setattr(http_metrics, "ERRORS_PATH", tmp_path / "http.jsonl")
    monkeypatch.setattr(interview, "get_personalized_questions", lambda *_: [
        {"id": "first", "question": "First synthetic question"},
        {"id": "second", "question": "Second synthetic question"},
    ])
    saved = []
    monkeypatch.setattr(interview, "save_session_node", lambda data: saved.append(data) or {"saved_path": "synthetic"})
    with TestClient(server.app) as client:
        assert client.get("/api/admin/stats").status_code == 401
        interview_id = client.post("/api/interviews").json()["id"]
        path = f"/api/interviews/{interview_id}"
        assert client.post(f"{path}/role", json={"role": "Python Developer"}).status_code == 200
        assert client.post(f"{path}/params", json={"level": "Junior", "interview_type": "technical"}).status_code == 200
        assert client.post(f"{path}/start").json()["question"]["number"] == 1

        failed = client.post(f"{path}/answer", json={"text": _PRIVATE})
        assert failed.status_code == 503 and failed.json()["code"] == "unavailable"
        assert _PRIVATE not in failed.text
        assert client.get(f"{path}/question").json()["question"]["number"] == 1

        accepted = client.post(f"{path}/answer", json={"text": _PRIVATE})
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["question"]["number"] == 2
        assert accepted.json()["evaluation_provenance"]["actual_model"] == _MODEL
        assert client.post(f"{path}/answer", json={"text": "Another synthetic answer"}).json()["code"] == "budget_exceeded"
        assert client.get(f"{path}/question").json()["question"]["number"] == 2
        report = client.post(f"{path}/finish").json()
        monkeypatch.setattr(server, "_ADMINS", {"synthetic-admin"})
        client.cookies.set(COOKIE_NAME, make_token("synthetic-admin"))
        stats = client.get("/api/admin/stats")
        assert stats.status_code == 200
        assert stats.json()["llm"] == recorder.snapshot()
        assert _PRIVATE not in stats.text

    assert len(events) == 5
    assert len(events[4][1]["messages"]) == 2
    assert all(host == "primary.invalid" for host, _ in events)
    assert report["counted"] == 1 and len(saved) == 1
    assert len(saved[0]["scores"]) == 1
    assert saved[0]["scores"][0]["evaluation_provenance"]["actual_model"] == _MODEL
    assert report["items"][0]["evaluation_provenance"]["actual_model"] == _MODEL
    operations = recorder.snapshot()["operations"]["answer_evaluation"]
    assert operations["attempts"] == 5 and operations["errors"] == 4
    assert operations["validation_scopes"] == ["schema"]
    assert operations["unknown_cost_attempts"] == 3
    assert _PRIVATE not in caplog.text
    assert "INVALID_PRIVATE" not in json.dumps(recorder.snapshot())


@pytest.mark.parametrize("malformed", [
    {"intent": "answer", "feedback": "Synthetic evaluation"},
    {"intent": "answer", "score": None, "feedback": "Synthetic evaluation"},
    {"intent": "answer", "score": "8", "feedback": "Synthetic evaluation"},
    {"intent": "unsupported", "score": 8, "feedback": "Synthetic evaluation"},
])
def test_semantically_invalid_evaluation_is_repaired(provider, malformed):
    from sokrat.analyzer import analyze_answer_llm

    queue, events, _, recorder, _ = provider
    queue.extend([_reply(json.dumps(malformed)), _reply()])
    result = analyze_answer_llm("Python Developer", "Junior", "technical", "Synthetic?", [], _PRIVATE, 0)
    assert result.intent == "answer" and result.score == 8
    assert len(events) == 2
    assert [row["outcome"] for row in recorder.snapshot()["recent_attempts"]] == [
        "invalid_response", "success",
    ]


def test_legacy_report_does_not_require_provenance():
    from sokrat.engine import build_report_view

    view = build_report_view({"scores": [{"score": 6}], "summary": {"counted_count": 1}})
    assert view["items"][0]["score"] == 6
    assert view["items"][0]["evaluation_provenance"] is None
