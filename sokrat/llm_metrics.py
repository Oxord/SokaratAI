"""Bounded, process-local telemetry for LLM attempts. No request or response text."""
from __future__ import annotations

import json
import math
import re
from collections import defaultdict, deque
from dataclasses import asdict, dataclass
from threading import Lock
from typing import Any
from urllib.parse import urlsplit

_LABEL = re.compile(r"[A-Za-z0-9_.:/-]{1,160}")


def model_label(value: Any) -> str | None:
    return value if isinstance(value, str) and _LABEL.fullmatch(value) else None


@dataclass(frozen=True)
class Price:
    input_usd_per_million: float
    output_usd_per_million: float
    source: str


def load_prices(raw: str) -> dict[str, Price]:
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}

    prices = {}
    for model, entry in data.items():
        if not model_label(model) or not isinstance(entry, dict):
            continue
        source = entry.get("source")
        if not isinstance(source, str) or len(source) > 240 or any(
            char.isspace() or not char.isprintable() for char in source
        ):
            continue
        try:
            url = urlsplit(source)
        except ValueError:
            continue
        if (
            url.scheme != "https" or not url.hostname
            or url.username is not None or url.password is not None
            or url.query or url.fragment
        ):
            continue
        rates = (entry.get("input_usd_per_million"), entry.get("output_usd_per_million"))
        if any(type(rate) not in (int, float) or not 0 <= rate <= 1_000_000 for rate in rates):
            continue
        prices[model] = Price(*rates, source)
    return prices


def usage_tokens(message: Any) -> tuple[int | None, int | None]:
    metadata = getattr(message, "response_metadata", None) or {}
    usage = metadata.get("sokrat_usage")
    if not isinstance(usage, dict):
        return None, None

    def count(name: str) -> int | None:
        value = usage.get(name)
        return value if type(value) is int and 0 <= value <= 1_000_000_000 else None

    return count("prompt_tokens"), count("completion_tokens")


@dataclass(frozen=True)
class Attempt:
    operation: str
    provider: str
    requested_model: str | None
    actual_model: str | None
    fallback: bool
    ordinal: int
    outcome: str
    validation_scope: str
    duration_ms: float
    input_tokens: int | None
    output_tokens: int | None
    estimated_usd: float | None
    price_source: str | None

    def provenance(self) -> dict[str, Any]:
        return {
            "version": 1,
            "provider": self.provider,
            "requested_model": self.requested_model,
            "actual_model": self.actual_model,
            "fallback": self.fallback,
        }


class LLMetrics:
    def __init__(self, capacity: int = 200) -> None:
        self._lock = Lock()
        self._recent: deque[Attempt] = deque(maxlen=capacity)

    def record(self, attempt: Attempt) -> None:
        with self._lock:
            self._recent.append(attempt)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            sample = list(self._recent)
        groups = defaultdict(list)
        for attempt in sample:
            groups[attempt.operation].append(attempt)
        return {
            "version": 1,
            "sample_capacity": self._recent.maxlen,
            "sample_size": len(sample),
            "operations": {name: _operation_stats(rows) for name, rows in sorted(groups.items())},
            "recent_attempts": [asdict(attempt) for attempt in sample[-25:]],
        }


def _operation_stats(rows: list[Attempt]) -> dict[str, Any]:
    durations = sorted(row.duration_ms for row in rows)
    known_costs = [row.estimated_usd for row in rows if row.estimated_usd is not None]
    inputs = [row.input_tokens for row in rows if row.input_tokens is not None]
    outputs = [row.output_tokens for row in rows if row.output_tokens is not None]
    return {
        "attempts": len(rows),
        "retries": sum(row.ordinal > 1 for row in rows),
        "fallbacks": sum(row.fallback for row in rows),
        "errors": sum(row.outcome != "success" for row in rows),
        "validation_scopes": sorted({row.validation_scope for row in rows}),
        "p50_ms": durations[math.ceil(len(durations) * 0.50) - 1],
        "p95_ms": durations[math.ceil(len(durations) * 0.95) - 1],
        "known_input_tokens": sum(inputs) if inputs else None,
        "known_output_tokens": sum(outputs) if outputs else None,
        "unknown_usage_attempts": sum(row.input_tokens is None or row.output_tokens is None for row in rows),
        "known_cost_usd": round(sum(known_costs), 10) if known_costs else None,
        "unknown_cost_attempts": len(rows) - len(known_costs),
    }


llm_metrics = LLMetrics()
