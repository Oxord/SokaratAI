"""Проверка связи с LLM-провайдером: python -m sokrat.llm_check"""
from __future__ import annotations

import json
import sys

from langchain_core.messages import HumanMessage

from .config import settings
from .llm import LLMError, extract_text, get_chat_model_for, llm_configured


def main() -> int:
    print(f"Провайдер: {settings.LLM_PROVIDER}")
    if not llm_configured():
        print("✗ API-ключ не задан (DEEPSEEK_API_KEY / OPENROUTER_API_KEY в .env)")
        return 1

    ok = True
    for category in ("tech", "general"):
        try:
            model = get_chat_model_for(category, temperature=0.0, operation="provider_check")
            model.invoke([HumanMessage(content="Ответь одним словом: ок")])
            print(f"✓ {category}: обычный запрос прошёл")
        except LLMError as exc:
            print(f"✗ {category}: обычный запрос не прошёл: {exc}")
            ok = False
            continue
        try:
            model = get_chat_model_for(category, temperature=0.0, operation="provider_check").bind(
                response_format={"type": "json_object"}
            )
            raw = extract_text(
                model.invoke([HumanMessage(content='Верни JSON вида {"status": "ok"}')]).content
            )
            json.loads(raw)
            print(f"✓ {category}: JSON-режим работает")
        except (LLMError, ValueError):
            print(f"✗ {category}: JSON-режим не прошёл")
            ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
