"""Optional Chromium smoke test through real, in-process pilot routes."""
import re
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from sokrat.cohorts import provision_organization
from test_cohort_pilot import pilot


def open_dashboard(browser, client):
    page = browser.new_page(viewport={"width": 360, "height": 800})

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
    page.goto("http://sokrat.test/cohorts")
    return page


def test_mentor_and_learner_views_use_the_same_assignment(pilot):
    store, account = pilot
    mentor = account("browser-mentor")
    stranger = account("browser-stranger")
    student = account("browser-student")
    provision_organization(store, "Демо Вуз", "browser-mentor", demo=True)
    provision_organization(store, "Другой Вуз", "browser-stranger")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = open_dashboard(browser, mentor)
        expect(page.get_by_role("heading", name="Демо Вуз")).to_be_visible()
        expect(page.get_by_role("heading", name="Другой Вуз")).to_have_count(0)
        page.get_by_label("Название группы").fill("Группа демо")
        page.get_by_role("button", name="Создать группу").click()
        expect(page.get_by_role("heading", name="Группа демо")).to_be_visible()
        page.get_by_role("button", name="Выпустить код").click()
        code_pattern = re.compile(r"[A-Z2-9]{5}(?:-[A-Z2-9]{5}){3}")
        invite = page.locator(".cohort-invite")
        expect(invite).to_contain_text(code_pattern)
        code = code_pattern.search(invite.inner_text()).group()
        page.get_by_label("Название задания").fill("База Python")
        page.get_by_role("button", name="Назначить тренировку").click()
        expect(page.get_by_text("Статистика появится", exact=False)).to_be_visible()

        peer = open_dashboard(browser, stranger)
        expect(peer.get_by_role("heading", name="Другой Вуз")).to_be_visible()
        expect(peer.get_by_role("heading", name="Группа демо")).to_have_count(0)

        learner = open_dashboard(browser, student)
        field = learner.get_by_label("Код приглашения")
        learner.get_by_label("Согласен включать", exact=False).check()
        field.fill("unknown")
        field.press("Enter")
        expect(learner.get_by_role("status")).to_contain_text("Код приглашения недействителен")
        field.fill(code)
        field.press("Enter")
        expect(learner.get_by_role("heading", name="База Python")).to_be_visible()
        expect(learner.get_by_text("Не начато", exact=False)).to_be_visible()
        assert learner.evaluate("document.documentElement.scrollWidth") == 360
        learner.get_by_role("button", name="Начать тренировку").click()
        expect(learner.get_by_text("Чем отличается list от tuple", exact=False)).to_be_visible()
        learner.goto("http://sokrat.test/cohorts")
        expect(learner.get_by_text("В процессе", exact=False)).to_be_visible()
        expect(learner.get_by_role("link", name="Продолжить")).to_be_visible()
        browser.close()
