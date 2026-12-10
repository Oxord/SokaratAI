"""Offline coordinator and reviewer commands for the Sokrat eval JSONL format."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import statistics
import sys
import tempfile
from uuid import uuid4

SCHEMA = 1
INTENTS = ("answer", "clarification", "dont_know", "skip", "meta")
POINT_STATES = ("covered", "partial", "missing")
REVIEW_FIELDS = ("question", "answer", "role", "level", "interview_type")
EVAL_TEXT_FIELDS = (
    "role", "level", "interview_type", "persona_style", "pair_id", "variant",
    "origin", "split", "kind",
)
EVAL_LIST_FIELDS = ("required_skills", "hints", "ideal_keywords")


class WorkbenchError(ValueError):
    """An invalid input or an incomplete review."""


def clean_text(value: object, name: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise WorkbenchError(f"{name}: нужна строка")
    if any(not char.isprintable() and char not in "\r\n\t" for char in value):
        raise WorkbenchError(f"{name}: недопустимый управляющий символ")
    return value


def text_list(value: object, name: str) -> list[str]:
    if not isinstance(value, list):
        raise WorkbenchError(f"{name}: нужен список строк")
    return [clean_text(item, name) for item in value]


def rubric_from(item: dict) -> dict:
    required = [" ".join(text.split()) for text in text_list(item.get("key_points"), "key_points")]
    optional = item.get("bonus_points")
    bonus = [
        " ".join(text.split())
        for text in text_list([] if optional is None else optional, "bonus_points")
    ]
    if not 3 <= len(required) <= 6 or len(bonus) > 3:
        raise WorkbenchError("Рубрика должна содержать 3–6 обязательных и до 3 бонусных пунктов")
    if len({point.casefold() for point in required + bonus}) != len(required + bonus):
        raise WorkbenchError("Пункты рубрики должны быть уникальны")
    return {"key_points": required, "bonus_points": bonus}


def read_object(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise WorkbenchError(f"{path.name}: нужен объект JSON")
    return data


def read_artifact(path: Path, kind: str) -> dict:
    data = read_object(path)
    if data.get("schema") != SCHEMA or data.get("artifact") != kind:
        raise WorkbenchError(f"{path.name}: ожидался файл {kind} схемы {SCHEMA}")
    return data


def write_text(path: Path, content: str, *, replace: bool = False) -> None:
    stream = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False
    )
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(content)
        if replace:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def write_object(path: Path, data: dict, *, replace: bool = False) -> None:
    write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", replace=replace)


@contextmanager
def writer_lock(path: Path):
    resolved = path.resolve()
    lock_path = resolved.with_name(f"{resolved.name}.lock")
    # The OS releases the lock if the process exits, including during input.
    with lock_path.open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise WorkbenchError(f"{path.name}: файл уже открыт на запись") from exc
        yield


def source_example(raw: dict) -> dict:
    example = {
        "id": clean_text(raw.get("id"), "id"),
        "question": clean_text(raw.get("question"), "question"),
        "answer": clean_text(raw.get("answer"), "answer", allow_empty=True),
    }
    example["question_id"] = clean_text(raw.get("question_id", example["id"]), "question_id")
    for field in EVAL_TEXT_FIELDS:
        if field in raw:
            example[field] = clean_text(raw[field], field, allow_empty=True)
    if "control" in raw:
        if type(raw["control"]) is not bool:
            raise WorkbenchError("control: нужно логическое значение")
        example["control"] = raw["control"]
    for field in EVAL_LIST_FIELDS:
        if raw.get(field) is not None:
            example[field] = text_list(raw[field], field)
    for field in ("clarifications_used", "elapsed_seconds"):
        if field in raw:
            value = raw[field]
            if type(value) is int and value >= 0:
                example[field] = value
            elif field == "elapsed_seconds" and isinstance(value, str):
                example[field] = clean_text(value, field)
            else:
                raise WorkbenchError(f"{field}: неверное значение")
    return example


def prepare(args: argparse.Namespace) -> None:
    cases = {}
    rubrics = {}
    ids = set()
    with args.source.open(encoding="utf-8-sig") as source:
        for number, line in enumerate(source, start=1):
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
                if not isinstance(raw, dict):
                    raise WorkbenchError("ожидался объект")
                example = source_example(raw)
                if example["id"] in ids:
                    raise WorkbenchError("повторяющийся id")
                key = example["question_id"]
                revision = {"revision": 1, **rubric_from(raw)}
                if key in rubrics and rubrics[key] != revision:
                    raise WorkbenchError("у одного question_id различаются рубрики")
                rubrics[key] = revision
                ids.add(example["id"])
                cases[uuid4().hex] = example
            except ValueError as exc:
                raise WorkbenchError(f"Строка {number}: {exc}") from exc
    if not cases:
        raise WorkbenchError("Набор примеров пуст")
    write_object(args.project, {
        "schema": SCHEMA,
        "artifact": "project",
        "project_id": uuid4().hex,
        "reviewer_keys": {slot: uuid4().hex for slot in ("a", "b")},
        "cases": cases,
        "rubrics": rubrics,
        "rubric_log": [],
    })


def packet(args: argparse.Namespace) -> None:
    project = read_artifact(args.project, "project")
    ticket = project["reviewer_keys"][args.slot]
    cases = project["cases"]
    ordered_ids = sorted(cases, key=lambda case: hashlib.sha256((ticket + case).encode()).digest())
    rows = []
    for case in ordered_ids:
        example = cases[case]
        visible = {key: example[key] for key in REVIEW_FIELDS if key in example}
        rubric = project["rubrics"][example["question_id"]]
        rows.append({"case": case, **visible, **rubric})
    write_object(args.output, {
        "schema": SCHEMA,
        "artifact": "packet",
        "project_id": project["project_id"],
        "slot": args.slot,
        "ticket": ticket,
        "cases": rows,
    })


def rating_valid(rating: object, rubric: dict) -> bool:
    if not isinstance(rating, dict) or rating.get("revision") != rubric["revision"]:
        return False
    intent, score, points = rating.get("intent"), rating.get("score"), rating.get("points")
    if intent not in INTENTS or not isinstance(points, list):
        return False
    if intent != "answer":
        return score is None and not points
    return (
        type(score) is int
        and 1 <= score <= 10
        and len(points) == len(rubric["key_points"]) + len(rubric["bonus_points"])
        and all(point in POINT_STATES for point in points)
    )


def read_ratings(
    path: Path, project_id: str, slot: str, ticket: str, rubrics_by_case: dict
) -> dict:
    state = read_artifact(path, "review")
    if (state.get("project_id"), state.get("slot"), state.get("ticket")) != (
        project_id, slot, ticket
    ):
        raise WorkbenchError(f"{path.name}: файл принадлежит другому пакету или разметчику")
    ratings = state.get("ratings")
    if not isinstance(ratings, dict):
        raise WorkbenchError(f"{path.name}: некорректный журнал разметки")
    current = {}
    for case, rating in ratings.items():
        rubric = rubrics_by_case.get(case)
        if rubric is None or not isinstance(rating, dict):
            raise WorkbenchError(f"{path.name}: неизвестный пример или некорректная оценка")
        revision = rating.get("revision")
        if type(revision) is int and 0 < revision < rubric["revision"]:
            continue  # Изменённый пример заново выдаётся обоим разметчикам.
        if not rating_valid(rating, rubric):
            raise WorkbenchError(f"{path.name}: некорректная оценка примера {case}")
        current[case] = {
            field: rating[field] for field in ("revision", "intent", "score", "points")
        }
    return current


def ask(prompt: str, parse, error: str):
    while True:
        answer = input(prompt).strip().lower()
        if answer == "q":
            raise EOFError
        result = parse(answer)
        if result is not None:
            return result
        print(error)


def parse_score(value: str) -> int | None:
    return int(value) if value in ("1", "2", "3", "4", "5", "6", "7", "8", "9", "10") else None


def parse_points(value: str, count: int) -> list[str] | None:
    points = value.split()
    if len(points) == count and all(point in POINT_STATES for point in points):
        return points
    return None


def reviewer_marks(example: dict) -> dict:
    context = " · ".join(example[field] for field in ("role", "level") if example.get(field))
    if context:
        print(f"\n{context}")
    print(f"\nВопрос\n{example['question']}\n\nОтвет\n{example['answer']}")
    intent = ask(
        "Тип (answer, clarification, dont_know, skip, meta, q): ",
        lambda value: value if value in INTENTS else None,
        "Выбери один из указанных типов.",
    )
    score = None
    points = []
    if intent == "answer":
        required = example["key_points"]
        bonus = example["bonus_points"]
        print("\nОбязательные пункты")
        print("\n".join(f"{index}. {point}" for index, point in enumerate(required, 1)))
        if bonus:
            print("\nБонусные пункты")
            print("\n".join(f"Б{index}. {point}" for index, point in enumerate(bonus, 1)))
        count = len(required) + len(bonus)
        score = ask("Балл 1–10 (q — выход): ", parse_score, "Введи целое число от 1 до 10.")
        points = ask(
            "Статусы по порядку (covered, partial, missing): ",
            lambda value: parse_points(value, count),
            f"Нужно {count} допустимых статусов через пробел.",
        )
    return {"revision": example["revision"], "intent": intent, "score": score, "points": points}


def review(args: argparse.Namespace) -> None:
    work = read_artifact(args.packet, "packet")
    cases = {row["case"]: row for row in work["cases"]}
    if len(cases) != len(work["cases"]):
        raise WorkbenchError("В пакете есть повторяющиеся примеры")
    project_id, slot, ticket = (work[field] for field in ("project_id", "slot", "ticket"))
    with writer_lock(args.output):
        exists = args.output.exists()
        ratings = read_ratings(args.output, project_id, slot, ticket, cases) if exists else {}
        for case, example in cases.items():
            if case in ratings:
                continue
            print(f"Размечено {len(ratings)} из {len(cases)}")
            try:
                rating = reviewer_marks(example)
            except (EOFError, KeyboardInterrupt):
                print("\nПауза. Завершённые оценки сохранены.")
                break
            updated = {**ratings, case: rating}
            write_object(args.output, {
                "schema": SCHEMA, "artifact": "review", "project_id": project_id,
                "slot": slot, "ticket": ticket, "ratings": updated,
            }, replace=exists)
            ratings = updated
            exists = True
    print(f"Размечено {len(ratings)} из {len(cases)}")


def collect(args: argparse.Namespace) -> tuple[dict, dict, dict]:
    project = read_artifact(args.project, "project")
    by_case = {
        case: project["rubrics"][example["question_id"]]
        for case, example in project["cases"].items()
    }
    def load(slot: str, path: Path) -> dict:
        try:
            return read_ratings(
                path, project["project_id"], slot, project["reviewer_keys"][slot], by_case
            )
        except FileNotFoundError:
            return {}

    left, right = load("a", args.left), load("b", args.right)
    return project, left, right


def summarize_reviews(project: dict, left: dict, right: dict) -> dict:
    pending = []
    disagreements = []
    paired_n = 0
    intent_exact_n = 0
    score_distances = []
    for case in project["cases"]:
        missing = [slot for slot, ratings in (("a", left), ("b", right)) if case not in ratings]
        if missing:
            pending.append({"case": case, "missing": missing})
            continue
        first, second = left[case], right[case]
        paired_n += 1
        intent_exact_n += first["intent"] == second["intent"]
        if first["score"] is not None and second["score"] is not None:
            score_distances.append(abs(first["score"] - second["score"]))
        differences = [field for field in ("intent", "score", "points") if first[field] != second[field]]
        if differences:
            disagreements.append({
                "case": case, "revision": first["revision"], "fields": differences,
                "a": first, "b": second,
            })
    return {
        "pending": pending,
        "disagreements": disagreements,
        "agreement": {
            "paired_n": paired_n,
            "intent_exact_n": intent_exact_n,
            "scored_n": len(score_distances),
            "score_exact_n": score_distances.count(0),
            "score_within_two_n": sum(distance <= 2 for distance in score_distances),
            "mean_absolute_score_difference": (
                statistics.fmean(score_distances) if score_distances else None
            ),
        },
    }


def queue(args: argparse.Namespace) -> None:
    print(json.dumps(summarize_reviews(*collect(args)), ensure_ascii=False, indent=2))


def export(args: argparse.Namespace) -> None:
    project, left, right = collect(args)
    summary = summarize_reviews(project, left, right)
    if summary["pending"]:
        raise WorkbenchError(f"Нужны две оценки для каждого примера. Ожидают: {len(summary['pending'])}")
    resolutions = read_object(args.resolutions) if args.resolutions else {}
    required = {
        row["case"] for row in summary["disagreements"] if "intent" in row["fields"]
    }
    if resolutions.keys() != required:
        raise WorkbenchError("Заполни решения по всем расхождениям intent из команды queue")
    rows = []
    for case, example in project["cases"].items():
        first, second = left[case], right[case]
        rubric = project["rubrics"][example["question_id"]]
        intent = first["intent"]
        row = {**example, "key_points": rubric["key_points"], "bonus_points": rubric["bonus_points"]}
        if case in required:
            resolution = resolutions[case]
            if not isinstance(resolution, dict) or resolution.get("intent") not in (
                first["intent"], second["intent"]
            ):
                raise WorkbenchError(f"{case}: итоговый intent должен совпадать с одной из оценок")
            revision = resolution.get("revision")
            if type(revision) is not int or revision != rubric["revision"]:
                raise WorkbenchError(f"{case}: решение относится к другой версии рубрики")
            intent = resolution["intent"]
            row["intent_resolution_reason"] = clean_text(resolution.get("reason"), "reason")
        row.update({
            "expected_intent": intent,
            "rubric_revision": rubric["revision"],
            "review_ratings": {"a": first, "b": second},
            "labels_provenance": "human_confirmed" if args.confirm_human else "unverified",
        })
        if args.confirm_human and intent == "answer" and first["intent"] == second["intent"]:
            row["human_scores"] = [first["score"], second["score"]]
        rows.append(json.dumps(row, ensure_ascii=False))
    write_text(args.output, "\n".join(rows) + "\n")


def revise_rubric(args: argparse.Namespace) -> None:
    revised = rubric_from(read_object(args.rubric))
    reason = clean_text(args.reason, "reason")
    with writer_lock(args.project):
        project = read_artifact(args.project, "project")
        old = project["rubrics"].get(args.question_id)
        if old is None:
            raise WorkbenchError("Не найден question_id")
        if revised == {field: old[field] for field in revised}:
            raise WorkbenchError("Пункты рубрики совпадают с текущими")
        new = {"revision": old["revision"] + 1, **revised}
        project["rubric_log"].append({
            "question_id": args.question_id, "before": old, "after": new,
            "reason": reason, "changed_at": datetime.now(timezone.utc).isoformat(),
        })
        project["rubrics"][args.question_id] = new
        write_object(args.project, project, replace=True)


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(description="Локальная независимая разметка ответов Сократа")
    commands = cli.add_subparsers(dest="command", required=True)

    command = commands.add_parser("prepare", help="Подготовить закрытый проект из JSONL")
    command.add_argument("source", type=Path)
    command.add_argument("project", type=Path)
    command.set_defaults(run=prepare)

    command = commands.add_parser("packet", help="Выгрузить слепой пакет для разметчика")
    command.add_argument("project", type=Path)
    command.add_argument("slot", choices=("a", "b"))
    command.add_argument("output", type=Path)
    command.set_defaults(run=packet)

    command = commands.add_parser("review", help="Начать или продолжить разметку")
    command.add_argument("packet", type=Path)
    command.add_argument("output", type=Path)
    command.set_defaults(run=review)

    for name, action, help_text in (
        ("queue", queue, "Посмотреть согласие, расхождения и недостающие оценки"),
        ("export", export, "Экспортировать JSONL для eval"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("project", type=Path)
        command.add_argument("left", type=Path)
        command.add_argument("right", type=Path)
        command.set_defaults(run=action)
        if name == "export":
            command.add_argument("output", type=Path)
            command.add_argument("--resolutions", type=Path)
            command.add_argument("--confirm-human", action="store_true", help=(
                "Координатор проверил, что оба файла созданы независимыми разметчиками"
            ))

    command = commands.add_parser("revise-rubric", help="Внести изменение в рубрику с причиной")
    command.add_argument("project", type=Path)
    command.add_argument("question_id")
    command.add_argument("rubric", type=Path)
    command.add_argument("--reason", required=True)
    command.set_defaults(run=revise_rubric)
    return cli


def main() -> int:
    args = parser().parse_args()
    try:
        args.run(args)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
