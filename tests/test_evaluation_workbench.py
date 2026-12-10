"""Offline coordinator and reviewer journeys through the workbench CLI."""

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def run(*args, inputs="", check=True):
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "eval.workbench", *map(str, args)],
        cwd=ROOT,
        input=inputs,
        capture_output=True,
        encoding="utf-8",
        timeout=10,
    )
    if check:
        assert result.returncode == 0, result.stdout + result.stderr
    return result


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, record):
    path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")


def make_project(tmp_path, count=1):
    source = tmp_path / "cases.jsonl"
    rows = [
        {
            "id": f"secret-source-id-{i}",
            "question_id": f"secret-question-id-{i}",
            "question": f"Question {i}?",
            "answer": f"Candidate answer {i}.",
            "key_points": ["point one", "point two", "point three"],
            "expected_intent": "skip",
            "model": "private-model",
            "source": "private-source",
            "human_scores": [10, 10],
        }
        for i in range(count)
    ]
    source.write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )
    project = tmp_path / "project.json"
    run("prepare", source, project)
    return project


def make_packet(tmp_path, project, slot, suffix=""):
    packet = tmp_path / f"packet-{slot}{suffix}.json"
    run("packet", project, slot, packet)
    return packet


def rate_answer(score, points="covered partial missing"):
    return f"answer\n{score}\n{points}\n"


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_packet_contains_the_question_and_hides_source_and_machine_output(tmp_path):
    project = make_project(tmp_path)
    packet = make_packet(tmp_path, project, "a")
    cases = read_json(packet)["cases"]

    assert len(cases) == 1
    assert cases[0]["question"] == "Question 0?"
    assert cases[0]["answer"] == "Candidate answer 0."
    assert cases[0]["key_points"] == ["point one", "point two", "point three"]
    text = packet.read_text(encoding="utf-8")
    for hidden in (
        "private-model",
        "private-source",
        "secret-source-id-0",
        "secret-question-id-0",
        "expected_intent",
        "human_scores",
    ):
        assert hidden not in text


def test_review_resumes_after_quit_and_blocks_cross_slot_resume(tmp_path):
    project = make_project(tmp_path, count=2)
    packet_a = make_packet(tmp_path, project, "a")
    packet_b = make_packet(tmp_path, project, "b")
    review_a = tmp_path / "review-a.json"
    review_b = tmp_path / "review-b.json"

    initial = json.loads(run("queue", project, review_a, review_b).stdout)
    assert initial["agreement"]["paired_n"] == 0
    assert len(initial["pending"]) == 2
    assert all(case["missing"] == ["a", "b"] for case in initial["pending"])
    run("review", packet_a, review_a, inputs=rate_answer(5) + "q\n")
    first_case, second_case = read_json(packet_a)["cases"]
    first_ratings = read_json(review_a)["ratings"]
    assert set(first_ratings) == {first_case["case"]}
    assert first_ratings[first_case["case"]]["score"] == 5

    original = review_a.read_bytes()
    rejected = run("review", packet_b, review_a, inputs=rate_answer(10), check=False)
    assert rejected.returncode != 0
    assert review_a.read_bytes() == original

    run("review", packet_a, review_a, inputs=rate_answer(8))
    ratings = read_json(review_a)["ratings"]
    assert len(ratings) == 2
    assert ratings[first_case["case"]] == first_ratings[first_case["case"]]
    assert ratings[second_case["case"]]["score"] == 8


def test_out_of_range_score_leaves_case_open_for_retry(tmp_path):
    project = make_project(tmp_path)
    packet = make_packet(tmp_path, project, "a")
    review = tmp_path / "review-a.json"

    run("review", packet, review, inputs="answer\n0\n", check=False)
    if review.exists():
        assert not read_json(review)["ratings"]

    run("review", packet, review, inputs=rate_answer(4))
    (rating,) = read_json(review)["ratings"].values()
    assert rating["score"] == 4


def test_same_output_has_one_writer_while_independent_reviewer_can_continue(tmp_path):
    project = make_project(tmp_path, count=2)
    packet_a = make_packet(tmp_path, project, "a")
    packet_b = make_packet(tmp_path, project, "b")
    review_a = tmp_path / "review-a.json"
    review_b = tmp_path / "review-b.json"
    command = [
        sys.executable, "-X", "utf8", "-m", "eval.workbench",
        "review", str(packet_a), str(review_a),
    ]

    with subprocess.Popen(
        command, cwd=ROOT, stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, encoding="utf-8",
    ) as owner:
        try:
            owner.stdin.write(rate_answer(5))
            owner.stdin.flush()
            deadline = time.monotonic() + 10
            while not review_a.is_file() and owner.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert review_a.is_file(), "First reviewer failed to save a rating"
            assert owner.poll() is None
            original = review_a.read_bytes()

            busy = run("review", packet_a, review_a, inputs=rate_answer(10), check=False)
            assert busy.returncode != 0
            assert "файл уже открыт на запись" in busy.stderr
            assert review_a.read_bytes() == original

            run("review", packet_b, review_b, inputs=rate_answer(6) * 2)
            assert len(read_json(review_b)["ratings"]) == 2

            owner.communicate(input="q\n", timeout=10)
            assert owner.returncode == 0
        finally:
            if owner.poll() is None:
                owner.kill()

    run("review", packet_a, review_a, inputs=rate_answer(8))
    assert sorted(rating["score"] for rating in read_json(review_a)["ratings"].values()) == [5, 8]


def test_queue_reports_both_independent_scores_and_exports_them_only_on_confirmation(
    tmp_path,
):
    project = make_project(tmp_path)
    review_a = tmp_path / "review-a.json"
    review_b = tmp_path / "review-b.json"
    packet_a = make_packet(tmp_path, project, "a")
    packet_b = make_packet(tmp_path, project, "b")
    run("review", packet_a, review_a, inputs=rate_answer(4))
    run("review", packet_b, review_b, inputs=rate_answer(7))

    report = json.loads(run("queue", project, review_a, review_b).stdout)
    assert report["agreement"]["paired_n"] == 1
    assert report["agreement"]["intent_exact_n"] == 1
    assert report["agreement"]["scored_n"] == 1
    assert report["agreement"]["score_exact_n"] == 0
    assert report["agreement"]["score_within_two_n"] == 0
    assert report["agreement"]["mean_absolute_score_difference"] == 3
    (disagreement,) = report["disagreements"]
    assert "score" in disagreement["fields"]
    assert disagreement["a"]["score"] == 4
    assert disagreement["b"]["score"] == 7

    draft = tmp_path / "draft.jsonl"
    run("export", project, review_a, review_b, draft)
    (draft_row,) = read_jsonl(draft)
    assert draft_row["expected_intent"] == "answer"
    assert "human_scores" not in draft_row

    confirmed = tmp_path / "confirmed.jsonl"
    run("export", project, review_a, review_b, confirmed, "--confirm-human")
    (confirmed_row,) = read_jsonl(confirmed)
    assert confirmed_row["id"] == "secret-source-id-0"
    assert confirmed_row["question"] == "Question 0?"
    assert confirmed_row["answer"] == "Candidate answer 0."
    assert confirmed_row["expected_intent"] == "answer"
    assert confirmed_row["human_scores"] == [4, 7]


def test_intent_disagreement_requires_explicit_resolution_before_export(tmp_path):
    project = make_project(tmp_path)
    packet_a = make_packet(tmp_path, project, "a")
    packet_b = make_packet(tmp_path, project, "b")
    review_a = tmp_path / "review-a.json"
    review_b = tmp_path / "review-b.json"
    run("review", packet_a, review_a, inputs=rate_answer(6))
    run("review", packet_b, review_b, inputs="meta\n")

    report = json.loads(run("queue", project, review_a, review_b).stdout)
    (disagreement,) = report["disagreements"]
    assert "intent" in disagreement["fields"]
    assert report["agreement"]["scored_n"] == 0

    output = tmp_path / "resolved.jsonl"
    rejected = run("export", project, review_a, review_b, output, check=False)
    assert rejected.returncode != 0
    assert not output.exists()

    resolutions = tmp_path / "resolutions.json"
    revision = read_json(packet_a)["cases"][0]["revision"]
    resolution = {"intent": "meta", "reason": "Session question"}
    export_with_resolution = (
        "export", project, review_a, review_b, output,
        "--resolutions", resolutions, "--confirm-human",
    )
    for invalid in (resolution, {**resolution, "revision": revision + 1}):
        write_json(resolutions, {disagreement["case"]: invalid})
        rejected = run(*export_with_resolution, check=False)
        assert rejected.returncode != 0
        assert not output.exists()

    write_json(
        resolutions, {disagreement["case"]: {**resolution, "revision": revision}}
    )
    run(*export_with_resolution)
    (row,) = read_jsonl(output)
    assert row["expected_intent"] == "meta"
    assert "human_scores" not in row


def test_revising_rubric_keeps_unaffected_ratings_and_reopens_changed_case(tmp_path):
    project = make_project(tmp_path, count=2)
    review_a = tmp_path / "review-a.json"
    review_b = tmp_path / "review-b.json"
    packet_a = make_packet(tmp_path, project, "a")
    packet_b = make_packet(tmp_path, project, "b")
    run("review", packet_a, review_a, inputs=rate_answer(5) * 2)
    run("review", packet_b, review_b, inputs=rate_answer(6) * 2)
    old_cases = {case["question"]: case for case in read_json(packet_a)["cases"]}
    old_a = read_json(review_a)["ratings"]

    rubric = tmp_path / "rubric.json"
    original = project.read_bytes()
    write_json(rubric, {"key_points": ["updated one", "updated one", "updated three"]})
    rejected = run(
        "revise-rubric", project, "secret-question-id-0", rubric,
        "--reason", "Reject invalid criteria",
        check=False,
    )
    assert rejected.returncode != 0
    assert project.read_bytes() == original

    write_json(rubric, {"key_points": ["updated one", "updated two", "updated three"]})
    run(
        "revise-rubric", project, "secret-question-id-0", rubric,
        "--reason", "Clarified assessment criteria",
    )
    report = json.loads(run("queue", project, review_a, review_b).stdout)
    assert report["agreement"]["paired_n"] == 1
    assert report["pending"]

    packet = make_packet(tmp_path, project, "a", "-updated")
    updated_cases = {case["question"]: case for case in read_json(packet)["cases"]}
    revised = updated_cases["Question 0?"]
    assert revised["case"] == old_cases["Question 0?"]["case"]
    assert revised["revision"] > old_cases["Question 0?"]["revision"]
    assert revised["key_points"] == ["updated one", "updated two", "updated three"]
    assert updated_cases["Question 1?"] == old_cases["Question 1?"]

    run("review", packet, review_a, inputs=rate_answer(9))
    ratings = read_json(review_a)["ratings"]
    unchanged_id = old_cases["Question 1?"]["case"]
    assert ratings[unchanged_id] == old_a[unchanged_id]
    assert ratings[revised["case"]]["score"] == 9
    assert ratings[revised["case"]]["revision"] == revised["revision"]


@pytest.mark.parametrize(
    "contents",
    [
        "",
        "{invalid json}\n",
        '{"id":"p","question":"Q?","answer":"A","key_points":["duplicate","duplicate","other"]}\n',
    ],
)
def test_prepare_rejects_invalid_inputs_without_creating_project(tmp_path, contents):
    source = tmp_path / "invalid.jsonl"
    source.write_text(contents, encoding="utf-8")
    project = tmp_path / "project.json"

    rejected = run("prepare", source, project, check=False)
    assert rejected.returncode != 0
    assert not project.exists()

    prepared = make_project(tmp_path)
    assert prepared == project
    assert project.is_file()
