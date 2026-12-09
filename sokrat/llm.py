from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import lru_cache
from threading import Lock
from time import perf_counter, sleep
from typing import Any, TypeVar

from langchain_openai import ChatOpenAI
from openai import APIConnectionError, APIStatusError, APITimeoutError

from .config import Settings, fallback_settings, settings
from .llm_metrics import Attempt, Price, llm_metrics, load_prices, model_label, usage_tokens

T = TypeVar("T")

_ERRORS = {
    "budget_exceeded": (429, "Лимит запросов к модели для этого интервью исчерпан."),
    "timeout": (503, "Модель не успела ответить. Попробуй ещё раз."),
    "rate_limited": (503, "Модель временно ограничила запросы. Попробуй позже."),
    "unavailable": (503, "Модель временно недоступна. Попробуй ещё раз."),
    "invalid_response": (502, "Модель вернула ответ в неверном формате. Попробуй ещё раз."),
    "rejected": (502, "Провайдер отклонил запрос к модели."),
    "not_configured": (503, "Сервис анализа не настроен."),
}
_TRANSIENT = {"timeout", "rate_limited", "unavailable"}


class LLMError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        self.status_code, message = _ERRORS[code]
        super().__init__(message)


def _setting(name: str, default: int, ceiling: int) -> int:
    try:
        value = int(os.getenv(name, ""))
    except ValueError:
        return default
    return value if 1 <= value <= ceiling else default


@dataclass
class LLMBudget:
    max_steps: int = field(default_factory=lambda: _setting("SOKRAT_LLM_SESSION_STEPS", 40, 1000))
    max_attempts: int = field(default_factory=lambda: _setting("SOKRAT_LLM_SESSION_ATTEMPTS", 60, 1000))
    steps: int = field(default=0, init=False)
    attempts: int = field(default=0, init=False)
    _lock: Lock = field(default_factory=Lock, init=False, repr=False)

    def take_attempt(self, *, first: bool) -> None:
        with self._lock:
            if self.attempts >= self.max_attempts or (first and self.steps >= self.max_steps):
                raise LLMError("budget_exceeded")
            self.attempts += 1
            self.steps += int(first)


_budget: ContextVar[LLMBudget | None] = ContextVar("sokrat_llm_budget", default=None)


@contextmanager
def llm_budget(budget: LLMBudget) -> Iterator[None]:
    token = _budget.set(budget)
    try:
        yield
    finally:
        _budget.reset(token)


class _ObservedChatOpenAI(ChatOpenAI):
    def _create_chat_result(self, response, *args, **kwargs):
        result = super()._create_chat_result(response, *args, **kwargs)
        data = response if isinstance(response, dict) else response.model_dump()
        for generation in result.generations:
            # LangChain may put the requested model into model_name when it is absent upstream.
            generation.message.response_metadata["sokrat_actual_model"] = data.get("model")
            generation.message.response_metadata["sokrat_usage"] = data.get("usage")
        return result


@dataclass(frozen=True)
class Backend:
    provider: str
    model: str
    client: Any = field(repr=False)


def _make_backend(config: Settings, category: str, temperature: float) -> Backend:
    model = config.MODEL_GENERAL if category == "general" else config.MODEL_TECH
    headers = None
    if config.LLM_PROVIDER == "openrouter":
        headers = {
            "HTTP-Referer": config.OPENROUTER_REFERER or "https://sokrat.local",
            "X-Title": "Sokrat AI Interviewer",
        }
    client = None
    if config.LLM_API_KEY:
        client = _ObservedChatOpenAI(
            model=model,
            api_key=config.LLM_API_KEY,
            base_url=config.LLM_BASE_URL,
            temperature=temperature,
            timeout=_setting("LLM_TIMEOUT", 60, 180),
            max_retries=0,
            default_headers=headers,
        )
    return Backend(config.LLM_PROVIDER, model, client)


def _failure(exc: Exception) -> str:
    if isinstance(exc, (APITimeoutError, TimeoutError)):
        return "timeout"
    if isinstance(exc, APIStatusError):
        if exc.status_code == 429:
            return "rate_limited"
        if exc.status_code in (408, 504):
            return "timeout"
        if exc.status_code == 409 or exc.status_code >= 500:
            return "unavailable"
        return "rejected"
    if isinstance(exc, APIConnectionError):
        return "unavailable"
    if isinstance(exc, (ValueError, TypeError, KeyError)):
        return "invalid_response"
    return "rejected"


@dataclass(frozen=True)
class ReliableChatModel:
    primary: Backend
    fallback: Backend | None
    operation: str
    max_attempts: int
    prices: dict[str, Price] = field(repr=False)
    options: dict[str, Any] = field(default_factory=dict, repr=False)

    def bind(self, **options: Any) -> ReliableChatModel:
        return replace(self, options={**self.options, **options})

    def invoke(self, messages: Any) -> Any:
        message, _ = self.invoke_checked(messages, None)
        return message

    def invoke_checked(
        self, messages: Any, validate: Callable[[Any], T] | None, *, repair_messages: Any = None
    ) -> tuple[T, Attempt]:
        """Run one logical step with bounded transport and validation retries."""
        if self.primary.client is None:
            raise LLMError("not_configured")
        backend = self.primary
        budget = _budget.get()
        repair_used = False
        for ordinal in range(1, self.max_attempts + 1):
            if budget is not None:
                budget.take_attempt(first=ordinal == 1)

            started = perf_counter()
            response = None
            outcome = "success"
            try:
                response = backend.client.invoke(messages, **self.options)
                if not extract_text(response.content).strip():
                    raise ValueError("empty model response")
                value = validate(response) if validate is not None else response
            except Exception as exc:
                outcome = _failure(exc)

            receipt = self._record(
                backend, response, ordinal, outcome, started,
                validation_scope="transport" if validate is None else "schema",
            )
            if outcome == "success":
                return value, receipt

            if ordinal == self.max_attempts:
                break
            if outcome == "invalid_response" and repair_messages is not None and not repair_used:
                messages = repair_messages
                repair_used = True
            elif outcome in _TRANSIENT:
                if self.fallback is not None and ordinal == self.max_attempts - 1:
                    backend = self.fallback
                sleep(min(0.25 * 2 ** (ordinal - 1), 2.0))
            else:
                break
        raise LLMError(outcome) from None

    def _record(
        self, backend: Backend, reply: Any, ordinal: int, outcome: str, started: float,
        *, validation_scope: str,
    ) -> Attempt:
        metadata = getattr(reply, "response_metadata", None) or {}
        actual = model_label(metadata.get("sokrat_actual_model"))
        inputs, outputs = usage_tokens(reply)
        price = self.prices.get(f"{backend.provider}/{actual}") if actual else None
        cost = None
        if price is not None and inputs is not None and outputs is not None:
            cost = round((inputs * price.input_usd_per_million + outputs * price.output_usd_per_million) / 1e6, 10)
        receipt = Attempt(
            operation=self.operation,
            provider=backend.provider,
            requested_model=model_label(backend.model),
            actual_model=actual,
            fallback=backend is self.fallback,
            ordinal=ordinal,
            outcome=outcome,
            validation_scope=validation_scope,
            duration_ms=round((perf_counter() - started) * 1000, 3),
            input_tokens=inputs,
            output_tokens=outputs,
            estimated_usd=cost,
            price_source=price.source if price else None,
        )
        llm_metrics.record(receipt)
        return receipt


@lru_cache(maxsize=32)
def get_chat_model_for(
    category: str = "tech", temperature: float = 0.7, *, operation: str = "chat"
) -> ReliableChatModel:
    fallback = fallback_settings()
    return ReliableChatModel(
        _make_backend(settings, category, temperature),
        _make_backend(fallback, category, temperature) if fallback else None,
        operation,
        _setting("LLM_MAX_ATTEMPTS", 3, 5),
        load_prices(os.getenv("LLM_PRICES_JSON", "")),
    )


def llm_configured() -> bool:
    """True, если для активного провайдера задан API-ключ."""
    return bool(settings.LLM_API_KEY)


def get_chat_model(temperature: float = 0.7) -> ReliableChatModel:
    return get_chat_model_for("tech", temperature)


def extract_text(content: Any) -> str:
    """Normalize LangChain strings and text blocks from compatible providers."""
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
    return ""
