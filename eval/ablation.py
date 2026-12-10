"""Compare vacancy-context and role-only questions using blinded independent reviewers."""
from __future__ import annotations

import argparse
import json
import random
from collections import Counter
from pathlib import Path
from statistics import fmean
from time import perf_counter

from eval.eval_judge import LOCAL_EVAL_DIR, REPO_ROOT, load_jsonl, make_client
from sokrat.question_generator import _normalize_question, _parse_json_array, question_prompt

CASES = REPO_ROOT / "docs/contest-2026/evidence/ai/ablation-inputs.json"
PER_ARM = 6
ARMS = ("control", "context")
SEED = 2026


def generate_packet(client, model: str, cases: list[dict], budget: int) -> tuple[dict, list[dict]]:
    if budget < len(cases) * len(ARMS):
        raise ValueError(f"Для абляции нужно минимум {len(cases) * len(ARMS)} вызовов.")
    rng = random.Random(SEED)
    key = {"seed": SEED, "model_requested": model, "temperature": 0.8, "calls": [], "assignments": {}}
    rows = []
    conditions = [(case, arm) for case in cases for arm in ARMS]
    rng.shuffle(conditions)
    for case, arm in conditions:
        context = f"Вакансия: {case['vacancy']}\nРезюме: {case['resume']}\nПробел: {case['gap']}"
        prompt = question_prompt(case["role"], "Junior", "technical", PER_ARM, [],
                                 job_context=context if arm == "context" else "")
        started = perf_counter()
        try:
            response = client.chat.completions.create(model=model, temperature=0.8,
                                                      messages=[{"role": "user", "content": prompt}])
            usage = response.usage
            raw = response.choices[0].message.content or ""
        except Exception as exc:
            key["calls"].append({"case": case["id"], "arm": arm, "latency_s": round(perf_counter() - started, 3),
                                 "error": type(exc).__name__})
            continue
        by_question = {}
        for item in _parse_json_array(raw):
            question = item.get("question")
            if isinstance(question, str) and _normalize_question(question):
                by_question.setdefault(_normalize_question(question), question.strip())
        questions = list(by_question.values())[:PER_ARM]
        key["calls"].append({"case": case["id"], "arm": arm, "model_served": response.model,
                             "latency_s": round(perf_counter() - started, 3), "returned": len(questions),
                             "prompt_tokens": getattr(usage, "prompt_tokens", None),
                             "completion_tokens": getattr(usage, "completion_tokens", None)})
        rows.extend(({"case": case["id"], "role": case["role"], "level": "Junior", "vacancy": case["vacancy"],
                      "gap": case["gap"], "question": question, "relevance": None, "usefulness": None,
                      "factual_error": None}, arm) for question in questions)
    rng.shuffle(rows)
    packet = []
    for index, (row, arm) in enumerate(rows, 1):
        item_id = f"Q{index:02}"
        key["assignments"][item_id] = {"case": row["case"], "arm": arm}
        packet.append({"id": item_id, **row})
    return key, packet


def compare(key: dict, first: list[dict], second: list[dict]) -> str:
    assignments = key["assignments"]
    counts = Counter((item["case"], item["arm"]) for item in assignments.values())
    if len(key["calls"]) != 6 or set(counts) != {(c, arm) for c in {"A", "B", "C"} for arm in ARMS} \
            or any(n != PER_ARM for n in counts.values()):
        raise ValueError("Для сравнения нужно по шесть вопросов в каждом из шести условий.")
    indexed = [{row["id"]: row for row in reviewed} for reviewed in (first, second)]
    for rows, source in zip(indexed, (first, second)):
        if set(rows) != set(assignments) or len(source) != len(rows):
            raise ValueError("У каждого эксперта должен быть ровно один результат на каждый вопрос.")
        for row in rows.values():
            if any(type(row.get(field)) is not int or row[field] not in range(3) for field in ("relevance", "usefulness")) \
                    or type(row.get("factual_error")) is not bool:
                raise ValueError(f"Заполни relevance и usefulness [0–2], factual_error [true/false]: {row['id']}.")
    models = {call.get("model_served") for call in key["calls"]}
    if None in models or len(models) != 1:
        raise ValueError("Сравнение требует одной фактически обслуживавшей модели.")
    relevance = {}
    lines = ["# Абляция контекста", "", f"Модель `{models.pop()}`. По два независимых ответа на вопрос.", "",
             "| Пара | Условие | n | Релевантность 0–2 | Полезность 0–2 | Фактическая ошибка по ≥1 оценке |",
             "|---|---|---:|---:|---:|---:|"]
    for case, arm in sorted(counts):
        indices = [i for i, item in assignments.items() if (item["case"], item["arm"]) == (case, arm)]
        mean = lambda field: fmean(fmean(rows[i][field] for rows in indexed) for i in indices)
        relevance[case, arm] = mean("relevance")
        failures = sum(any(rows[i]["factual_error"] for rows in indexed) for i in indices)
        lines.append(f"| {case} | {arm} | {len(indices)} | {relevance[case, arm]:.2f} | {mean('usefulness'):.2f} | {failures} |")
    delta = fmean(relevance[case, "context"] - relevance[case, "control"] for case in sorted({c for c, _ in counts}))
    return "\n".join([*lines, "", f"Средняя разница релевантности по трём парам: {delta:+.2f} балла. "
                      f"Цель +0.30 {'достигнута' if delta >= 0.3 else 'не достигнута'}. "
                      "Результат описывает эти синтетические вакансии.", ""])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    run = sub.add_parser("run")
    run.add_argument("--model", required=True)
    run.add_argument("--max-calls", required=True, type=int)
    report = sub.add_parser("report")
    report.add_argument("reviewer_one", type=Path)
    report.add_argument("reviewer_two", type=Path)
    args = parser.parse_args()
    directory = LOCAL_EVAL_DIR / "ablation"
    directory.mkdir(parents=True, exist_ok=True)
    mapping = directory / "conditions.json"
    try:
        if args.action == "run":
            blinded = directory / "review-packet.jsonl"
            if mapping.exists() or blinded.exists():
                raise ValueError("Пакет уже существует. Сохрани его отдельно перед новым запуском.")
            cases = json.loads(CASES.read_text(encoding="utf-8"))
            if args.max_calls < len(cases) * len(ARMS):
                raise ValueError("Бюджет меньше числа условий.")
            key, rows = generate_packet(make_client(), args.model, cases, args.max_calls)
            mapping.write_text(json.dumps(key, ensure_ascii=False, indent=2), encoding="utf-8")
            blinded.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
            print(f"Вызовов: {len(key['calls'])}. Вопросов: {len(rows)}. Для экспертов: {blinded}")
        else:
            if args.reviewer_one.resolve() == args.reviewer_two.resolve():
                raise ValueError("Нужны два отдельных файла разметки.")
            key = json.loads(mapping.read_text(encoding="utf-8"))
            result = compare(key, load_jsonl(args.reviewer_one), load_jsonl(args.reviewer_two))
            (directory / "report.md").write_text(result, encoding="utf-8")
            print(result)
    except (ValueError, OSError) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
