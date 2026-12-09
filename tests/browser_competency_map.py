"""Optional end-to-end browser flow through the local ASGI app and synthetic pool."""
from __future__ import annotations

from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright

from sokrat import engine as interview
from sokrat.analyzer import AnswerEvaluation
from sokrat.nodes import save_session
from sokrat.ratelimit import limiter
from sokrat.vacancy_parser import VacancyContext
from web import server


def test_editable_competencies_drive_questions_and_report(monkeypatch, tmp_path):
    source = "Обязательно: Docker.\nБудет плюсом: Kubernetes."
    monkeypatch.setattr(server, "engine", interview.Engine())
    monkeypatch.setattr(server, "llm_configured", lambda: True)
    monkeypatch.setattr(interview, "extract_vacancy_context", lambda text: VacancyContext(
        title="Python Developer", skills=["Docker", "Kubernetes"], source_text=text,
        level_guess="Junior", interview_type_guess="technical",
    ))
    pools = iter([[], [
        {"id": "kubernetes", "question": "Как работает Kubernetes?"},
        {"id": "docker", "question": "Как собирается образ Docker?"},
    ], [{"id": "legacy", "question": "Как работает список в Python?"}]])
    received_skills = []

    def pool(*args):
        received_skills.append(list(args[4]))
        return next(pools)

    monkeypatch.setattr(interview, "get_personalized_questions", pool)
    monkeypatch.setattr(interview, "analyze_answer_llm", lambda **_: AnswerEvaluation(
        intent="answer", score=8, feedback="Синтетический разбор.",
    ))
    monkeypatch.setattr(interview, "generate_resources", lambda *_: [])
    monkeypatch.setattr(save_session, "SESSIONS_DIR", tmp_path)
    limiter.reset()

    with TestClient(server.app, base_url="http://sokrat.test") as client, sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 360, "height": 820})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def route_request(route):
            request = route.request
            url = urlsplit(request.url)
            if url.netloc != "sokrat.test":
                route.abort()
                return
            response = client.request(
                request.method, url.path + ("?" + url.query if url.query else ""),
                headers={key: value for key, value in request.headers.items()
                         if key in ("content-type", "accept")},
                content=request.post_data_buffer,
            )
            route.fulfill(
                status=response.status_code, body=response.content,
                content_type=response.headers.get("content-type", "application/octet-stream"),
            )

        page.route("**/*", route_request)
        page.goto("http://sokrat.test/#/new")
        page.locator("textarea").fill(source)
        page.get_by_role("button", name="Разобрать вакансию").click()
        page.get_by_role("button", name="Далее").click()
        page.get_by_role("button", name="Пропустить").click()
        expect(page.get_by_role("heading", name="Компетенции вакансии")).to_be_visible()
        expect(page.get_by_text("Обязательно: Docker.", exact=True)).to_be_visible()
        page.get_by_label("Новый навык").fill("Redis")
        page.get_by_role("button", name="Добавить навык").click()
        redis = page.get_by_label("Приоритет навыка Redis")
        expect(redis).to_have_value("must_have")
        redis.select_option("nice_to_have")
        expect(redis).to_be_focused()
        expect(redis).to_have_value("nice_to_have")

        start = page.get_by_role("button", name="Начать интервью")
        start.click()
        expect(page.get_by_text("Не удалось подготовить вопросы.", exact=False)).to_be_visible()
        start.click()
        expect(page.get_by_text("Как собирается образ Docker?")).to_be_visible()
        expect(page.get_by_text("По нему ещё не было вопроса.", exact=False)).to_be_visible()
        page.get_by_role("button", name="Пропустить").click()
        expect(page.get_by_text("Как работает Kubernetes?")).to_be_visible()
        page.locator("textarea").fill("Синтетический ответ для демонстрации.")
        page.get_by_role("button", name="Отправить").click()

        expect(page.get_by_role("heading", name="Покрытие компетенций")).to_be_visible()
        expect(page.get_by_text("Для индекса готовности нужны оценённые ответы", exact=False)).to_be_visible()
        expect(page.get_by_text("Redis · Будет плюсом · Не проверено", exact=True)).to_be_visible()
        expect(page.get_by_text("Docker · Обязательный · Нет оценённого ответа (0 из 1)", exact=True)).to_be_visible()
        expect(page.get_by_text("Kubernetes · Будет плюсом · Есть оценённый ответ (1 из 1)", exact=True)).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth") == 360

        # A plain role should launch on the first click after editing the legacy skills field.
        page.goto("http://sokrat.test/#/new")
        page.get_by_role("button", name="Готовая роль").click()
        page.get_by_role("button", name="Python Developer").click()
        page.get_by_role("button", name="Далее").click()
        page.get_by_role("button", name="Пропустить").click()
        page.get_by_role("button", name="Junior", exact=True).click()
        page.get_by_role("button", name="Техническое (стек, фреймворки, инструменты)").click()
        page.get_by_label("Навыки в фокусе", exact=False).fill("Python")
        page.get_by_role("button", name="Начать интервью").click()
        expect(page.get_by_text("Как работает список в Python?")).to_be_visible()
        assert received_skills[-1] == ["Python"]
        assert not errors
        browser.close()
