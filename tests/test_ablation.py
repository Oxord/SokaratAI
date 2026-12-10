import json
from types import SimpleNamespace

import pytest

from eval.ablation import CASES, compare, generate_packet


class Generator:
    def __init__(self):
        self.prompts = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **args):
        assert args["model"] == "test-model" and args["temperature"] == 0.8
        self.prompts.append(args["messages"][0]["content"])
        questions = [{"question": f"Проверочный вопрос {n}?"} for n in range(6)]
        return SimpleNamespace(model="test-model", usage=None, choices=[
            SimpleNamespace(message=SimpleNamespace(content=json.dumps(questions))),
        ])


def test_ablation_enforces_budget_and_compares_blinded_reviews():
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    generator = Generator()
    with pytest.raises(ValueError, match="минимум 6"):
        generate_packet(generator, "test-model", cases, 5)
    assert not generator.prompts

    key, packet = generate_packet(generator, "test-model", cases, 6)
    assert len(packet) == 36
    assert sum(cases[0]["resume"] in prompt for prompt in generator.prompts) == 1
    assert all("arm" not in row and "resume" not in row for row in packet)
    first = [{**row, "relevance": 2 if key["assignments"][row["id"]]["arm"] == "context" else 1,
              "usefulness": 1, "factual_error": False} for row in packet]
    second = [{**row, "usefulness": 2} for row in first]
    assert "+1.00" in compare(key, first, second)
    with pytest.raises(ValueError, match="ровно один"):
        compare(key, first, second[:-1])
