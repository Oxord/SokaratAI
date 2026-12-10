from sokrat import config, llm
from eval import eval_judge


def test_anymodel_configures_eval_and_preserves_provider_options(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "anymodel")
    monkeypatch.setenv("ANYMODEL_API_KEY", "synthetic-test-key")
    monkeypatch.setenv("ANYMODEL_BASE_URL", "https://anymodel.example/v1")
    monkeypatch.delenv("ANYMODEL_MODEL_TECH", raising=False)
    monkeypatch.delenv("ANYMODEL_MODEL_GENERAL", raising=False)
    monkeypatch.setenv("LLM_MAX_TOKENS", "-1")
    monkeypatch.delenv("LLM_TIMEOUT", raising=False)
    settings = config._load_settings()
    assert settings.MODEL_TECH == "cc/claude-sonnet-5"
    assert settings.MODEL_GENERAL == "ds/deepseek-v4-flash"

    monkeypatch.setattr(llm, "settings", settings)
    monkeypatch.setattr(llm, "ChatOpenAI", lambda **kwargs: kwargs)
    llm.get_chat_model_for.cache_clear()
    try:
        tech = llm.get_chat_model_for("tech")
        general = llm.get_chat_model_for("general")
        assert tech["timeout"] == 120 and tech["max_tokens"] == 4096
        assert "extra_body" not in tech
        assert general["extra_body"] == {"thinking": {"type": "disabled"}}
    finally:
        llm.get_chat_model_for.cache_clear()

    monkeypatch.setattr("openai.OpenAI", lambda **kwargs: kwargs)
    client = eval_judge.make_client()
    assert client["base_url"] == settings.LLM_BASE_URL and client["api_key"] == settings.LLM_API_KEY
    assert client["max_retries"] == 0
