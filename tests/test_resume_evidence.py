"""Offline checks for source-grounded resume preparation."""

from __future__ import annotations

from io import BytesIO
import json
from types import SimpleNamespace

import pytest

from sokrat import resume_parser
from sokrat.gap_analysis import analyze_gaps
from sokrat.resume_parser import ResumeProfile


RESUME_TEXT = (
    "Разработал сервис на Python 3 и настроил Docker для локального запуска.\n"
    "Навыки: JS и HTML.\n"
    "Не работал с Terraform.\n"
    "План обучения:\n"
    "Kubernetes и Ansible.\n"
)

VACANCY_TEXT = (
    "Нужен коммерческий опыт с Python.\n"
    "Используем JavaScript, Docker и Terraform.\n"
    "Плюсом будут Java, Kubernetes и Ansible."
)

DOCKER_VACANCY = "Experience with Docker is required."


def test_gap_evidence_is_verbatim_and_keeps_mentions_separate_from_experience():
    profile = ResumeProfile(source_text=RESUME_TEXT, skills=["JS", "Terraform", "Kubernetes"])
    gaps = analyze_gaps(
        ["Python", "JavaScript", "Docker", "Terraform", "Java", "Kubernetes", "Ansible"],
        profile,
        vacancy_text=VACANCY_TEXT,
    )

    assert gaps.matched == ["Python", "Docker"]
    assert gaps.weak_evidence == ["JavaScript"]
    assert gaps.missing == ["Terraform", "Java", "Kubernetes", "Ansible"]

    rows = {row["skill"]: row for row in gaps.to_dict(include_evidence=True)["evidence"]}
    for skill in gaps.matched + gaps.weak_evidence:
        assert rows[skill]["resume_quote"]
        assert rows[skill]["resume_quote"] in RESUME_TEXT
        assert rows[skill]["vacancy_quote"]
        assert rows[skill]["vacancy_quote"] in VACANCY_TEXT
    assert rows["Python"]["status"] == "matched"
    assert rows["JavaScript"]["status"] == "weak_evidence"
    assert rows["Kubernetes"]["status"] == "missing"
    assert "evidence" not in gaps.to_dict()


def test_negated_action_does_not_confirm_skill():
    text = "Не разрабатывал проекты на TypeScript."
    gaps = analyze_gaps(["TypeScript"], ResumeProfile(source_text=text))

    assert gaps.matched == []
    assert gaps.missing == ["TypeScript"]
    assert gaps.to_dict(include_evidence=True)["evidence"][0]["resume_quote"] == text


def model_stub(monkeypatch, payload, *, module=resume_parser):
    prompts = []

    def invoke(messages):
        prompts.append(messages[0].content)
        return SimpleNamespace(content=json.dumps(payload, ensure_ascii=False))

    monkeypatch.setattr(
        module, "get_chat_model_for", lambda *args, **kwargs: SimpleNamespace(invoke=invoke)
    )
    return prompts


def test_resume_projection_drops_unsupported_claims_and_does_not_serialize_source(monkeypatch):
    verified = "Разработал сервис на Python 3 и настроил Docker для локального запуска."
    prompts = model_stub(monkeypatch, {
        "headline": "15 лет в компании Fiction Labs",
        "years_experience": 15,
        "skills": ["Python", "Docker", "Kubernetes"],
        "experience": [verified, "Работал в Fiction Labs"],
        "achievements": ["Сократил задержку на 80%"],
    })

    profile = resume_parser.parse_resume(
        f"{verified}\nПроект используется на учебном стенде.\nСвязь: candidate@example.test"
    )
    serialized = profile.to_dict()
    encoded = json.dumps(serialized, ensure_ascii=False)

    assert profile.years_experience is None
    assert profile.experience == [verified]
    assert set(profile.skills) == {"Python", "Docker"}
    assert "Fiction Labs" not in encoded
    assert "80%" not in encoded
    assert "учебном стенде" not in encoded
    assert "candidate@example.test" not in prompts[0]
    assert "candidate@example.test" not in profile.source_text


def test_source_grounding_cannot_drop_negation_from_a_factual_claim(monkeypatch):
    denial = "Не работал в Fiction Labs."
    model_stub(monkeypatch, {
        "headline": "Работал в Fiction Labs.",
        "skills": ["Python"],
        "experience": ["Работал в Fiction Labs."],
        "years_experience": 3,
    })
    profile = resume_parser.parse_resume(
        denial + "\nНет 3 лет опыта работы.\nРазработал сервис на Python для проверки заданий учебного проекта."
    )
    assert profile.skills == ["Python"]
    assert not profile.headline
    assert not profile.experience
    assert profile.years_experience is None


def test_work_in_one_clause_does_not_confirm_a_skill_mentioned_in_another():
    text = "Работал с Python, Docker указан в списке инструментов команды."
    gaps = analyze_gaps(["Python", "Docker"], ResumeProfile(source_text=text))
    assert gaps.matched == ["Python"]
    assert gaps.weak_evidence == ["Docker"]


def fixture_file(extension: str, text: str) -> bytes:
    if extension == "txt":
        return text.encode("utf-8")
    output = BytesIO()
    if extension == "docx":
        from docx import Document

        document = Document()
        document.add_paragraph(text)
        document.save(output)
    else:
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

        writer = PdfWriter()
        page = writer.add_blank_page(width=595, height=842)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({
                NameObject("/F1"): DictionaryObject({
                    NameObject("/Type"): NameObject("/Font"),
                    NameObject("/Subtype"): NameObject("/Type1"),
                    NameObject("/BaseFont"): NameObject("/Helvetica"),
                }),
            }),
        })
        stream = DecodedStreamObject()
        stream.set_data(b"BT /F1 12 Tf 40 790 Td (" + text.encode("ascii") + b") Tj ET")
        page.replace_contents(stream)
        writer.write(output)
    return output.getvalue()


@pytest.fixture
def interview_client(monkeypatch):
    from fastapi.testclient import TestClient

    from sokrat import engine as interview_engine, vacancy_parser
    from sokrat.ratelimit import limiter
    from web import server

    limiter.reset()
    monkeypatch.setattr(server, "engine", interview_engine.Engine())
    model_stub(
        monkeypatch,
        {"title": "Python Developer", "skills": ["Docker"]},
        module=vacancy_parser,
    )
    with TestClient(server.app) as client:
        response = client.post("/api/interviews")
        assert response.status_code == 200, response.text
        endpoint = f"/api/interviews/{response.json()['id']}"
        response = client.post(f"{endpoint}/vacancy", json={"text": DOCKER_VACANCY})
        assert response.status_code == 200, response.text
        yield client, endpoint


@pytest.mark.parametrize("extension", ["txt", "pdf", "docx"])
def test_real_resume_file_formats_upload_and_produce_source_evidence(
    extension, interview_client, monkeypatch
):
    client, endpoint = interview_client
    text = (
        "Used Docker to run a Python service locally and prepared container images for testing."
        " My project runs automated checks on each build."
    )
    model_stub(monkeypatch, {"skills": ["Docker"], "experience": [text]})

    response = client.post(
        f"{endpoint}/resume",
        files={"file": (f"resume.{extension}", fixture_file(extension, text))},
    )

    assert response.status_code == 200, response.text
    gaps = response.json()["gaps"]
    assert gaps["matched"] == ["Docker"]
    evidence = gaps["evidence"][0]
    assert evidence["resume_quote"] in text
    assert evidence["vacancy_quote"] in DOCKER_VACANCY


def test_failed_resume_upload_can_retry_and_user_correction_recalculates_gaps(
    interview_client, monkeypatch
):
    client, endpoint = interview_client
    text = (
        "Настроил Docker для локального запуска сервиса и проверил работу контейнеров "
        "на учебном стенде. Поддерживал автоматическую сборку."
    )
    prompts = model_stub(monkeypatch, {"skills": ["Docker"], "experience": [text]})

    bad = client.post(f"{endpoint}/resume", files={"file": ("resume.docx", b"not a DOCX")})
    assert bad.status_code == 400, bad.text
    assert client.get(endpoint).json()["resume"] is None
    assert not prompts

    good = client.post(f"{endpoint}/resume", files={"file": ("resume.txt", text.encode("utf-8"))})
    assert good.status_code == 200, good.text
    assert good.json()["gaps"]["matched"] == ["Docker"]

    correction = f"{endpoint}/resume/corrections"
    corrected = client.post(correction, json={"skill": "Docker", "excluded": True})
    assert corrected.status_code == 200, corrected.text
    assert corrected.json()["gaps"]["matched"] == []
    assert "Docker" in corrected.json()["gaps"]["missing"]
    assert client.get(endpoint).json()["gaps"] == corrected.json()["gaps"]

    restored = client.post(correction, json={"skill": "Docker", "excluded": False})
    assert restored.status_code == 200, restored.text
    assert restored.json()["gaps"]["matched"] == ["Docker"]
    assert len(prompts) == 1

    removed = client.delete(f"{endpoint}/resume")
    assert removed.status_code == 200, removed.text
    assert removed.json()["resume"] is None
    assert removed.json()["gaps"] is None
