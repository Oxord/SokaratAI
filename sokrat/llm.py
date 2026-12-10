from __future__ import annotations

import os
from functools import lru_cache
from typing import Any

from langchain_openai import ChatOpenAI

from .config import _safe_int, settings


def model_name_for(category: str = "tech") -> str:
    """Имя модели, которую get_chat_model_for возьмёт для этой категории."""
    model_by_category = {
        "tech": settings.MODEL_TECH,
        "general": settings.MODEL_GENERAL,
    }
    return model_by_category.get(category, settings.MODEL_TECH)


@lru_cache(maxsize=8)
def get_chat_model_for(category: str = "tech", temperature: float = 0.7) -> ChatOpenAI:
    model = model_name_for(category)
    headers = None
    options: dict[str, Any] = {}
    timeout = 60
    if settings.LLM_PROVIDER == "anymodel":
        timeout = _safe_int(os.getenv("LLM_TIMEOUT"), 120)
        options["max_tokens"] = _safe_int(os.getenv("LLM_MAX_TOKENS"), 4096)
        if model.startswith("ds/"):
            options["extra_body"] = {"thinking": {"type": "disabled"}}
    if settings.LLM_PROVIDER == "openrouter":
        headers = {
            "HTTP-Referer": settings.OPENROUTER_REFERER or "https://sokrat.local",
            "X-Title": "Sokrat AI Interviewer",
        }
    return ChatOpenAI(
        model=model,
        api_key=settings.LLM_API_KEY or "missing",
        base_url=settings.LLM_BASE_URL,
        temperature=temperature,
        timeout=timeout,
        max_retries=2,
        default_headers=headers,
        **options,
    )


def llm_configured() -> bool:
    """True, если для активного провайдера задан API-ключ."""
    return bool(settings.LLM_API_KEY)


def get_chat_model(temperature: float = 0.7) -> ChatOpenAI:
    return get_chat_model_for("tech", temperature)


def extract_text(content: Any) -> str:
    """Normalize LangChain message content to a plain string.

    Some providers (notably Anthropic via OpenRouter) return content as a
    list of blocks like [{"type": "text", "text": "..."}]; OpenAI-compatible
    endpoints return a plain string. This helper handles both shapes.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return str(content)
