"""Optional browser smoke test. Run explicitly with Playwright Chromium installed."""
from __future__ import annotations

import json
from types import SimpleNamespace
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright

from sokrat import resume_parser, vacancy_parser
from sokrat.engine import Engine
from sokrat.ratelimit import limiter
from web import server


def test_resume_loading_correction_and_keyboard_restore(monkeypatch):
    vacancy = "Required for the advertised position: experience with Docker."
    quote = "Used Docker to run a Python service locally and prepared container images for testing."
    resume = quote + " The project is synthetic."

    def stub(module, payload):
        def reply(_messages):
            return SimpleNamespace(content=json.dumps(payload))

        monkeypatch.setattr(module, "get_chat_model_for", lambda *_args, **_kwargs: SimpleNamespace(
            invoke=reply,
        ))

    stub(vacancy_parser, {"title": "Python Developer", "skills": ["Docker"]})
    stub(resume_parser, {"skills": ["Docker"], "experience": [quote]})
    monkeypatch.setattr(server, "llm_configured", lambda: True)
    monkeypatch.setattr(server, "engine", Engine())
    limiter.reset()

    with TestClient(server.app, base_url="http://sokrat.test") as client, sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 360, "height": 800})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def route_request(route):
            request = route.request
            url = urlsplit(request.url)
            if url.netloc != "sokrat.test":
                route.abort()
                return
            response = client.request(
                request.method,
                url.path + ("?" + url.query if url.query else ""),
                headers={key: value for key, value in request.headers.items()
                         if key in ("content-type", "accept")},
                content=request.post_data_buffer,
            )
            route.fulfill(
                status=response.status_code,
                body=response.content,
                content_type=response.headers.get("content-type", "application/octet-stream"),
            )

        page.route("**/*", route_request)
        page.goto("http://sokrat.test/#/new")
        page.locator("textarea").fill(vacancy)
        page.get_by_role("button", name="Разобрать вакансию").click()
        page.get_by_role("button", name="Далее").click()
        upload = page.locator('input[type="file"]')
        upload.set_input_files({
            "name": "damaged.docx", "mimeType": "application/octet-stream", "buffer": b"bad docx",
        })
        expect(page.locator("#app").get_by_role("status")).to_contain_text("не удалось прочитать файл")
        upload.set_input_files({
            "name": "resume.txt", "mimeType": "text/plain", "buffer": resume.encode("utf-8"),
        })
        expect(page.get_by_text("Описано применение")).to_be_visible()
        expect(page.get_by_text(vacancy, exact=True)).to_be_visible()
        expect(page.get_by_text(quote, exact=True)).to_be_visible()

        page.get_by_role("button", name="Исключить совпадение по навыку Docker").click()
        expect(page.get_by_text("Нет подтверждения")).to_be_visible()
        restore = page.get_by_role("button", name="Вернуть совпадение по навыку Docker")
        expect(restore).to_be_focused()
        restore.press("Enter")
        expect(page.get_by_text("Описано применение")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth") == 360
        assert not errors
        browser.close()
