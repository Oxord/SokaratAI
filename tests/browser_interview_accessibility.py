"""Run with Python and Playwright Chromium. All HTTP is fulfilled in-process."""

import json
import mimetypes
from pathlib import Path
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


STATIC = Path(__file__).resolve().parents[1] / "web" / "static"
ORIGIN = "http://sokrat.test"
SESSION = "synthetic-interview"
INTERVIEW = f"/api/interviews/{SESSION}"
ANSWER = "Синтетический ответ: индекс ускоряет поиск."


def question(number, maximum=6):
    return {
        "number": number,
        "max": maximum,
        "min": 4,
        "text": f"Синтетический вопрос {number}: как устроен индекс в базе данных?",
        "type_label": "Техническое",
        "time_limit": None,
    }


def report(counted):
    return {
        "role": "Синтетическая роль",
        "level": "Junior",
        "type_label": "Техническое",
        "percentage": 80 if counted else 0,
        "total_score": 8 if counted else 0,
        "max_possible": 10 if counted else 0,
        "verdict": "Strong" if counted else "Needs Work",
        "counted": counted,
        "skipped": 0,
        "items": [
            {
                "number": 1,
                "question": question(1)["text"],
                "answer": ANSWER,
                "score": 8,
                "feedback": "Синтетическая обратная связь.",
            }
        ] if counted else [],
    }


class InterviewStub:
    def __init__(self, fail_open=False, last_question=False, report_count=1):
        self.failed_open = not fail_open
        self.last_question = last_question
        self.report_count = report_count
        self.number = 1
        self.answers = []
        self.answer_questions = []
        self.pending_answer = None
        self.finish_calls = 0
        self.finished = False
        self.unexpected = []
        self.setup = {
            "id": SESSION, "step": "setup", "role": "", "level": "", "interview_type": "",
            "mode": "short", "persona": "friendly", "skills": [],
        }

    def handle(self, route):
        req = route.request
        url = urlsplit(req.url)
        path = url.path
        if url.netloc != urlsplit(ORIGIN).netloc:
            self.unexpected.append(req.url)
            route.abort()
            return
        if path == "/" or path.startswith("/static/"):
            name = "index.html" if path == "/" else path.removeprefix("/static/")
            asset = STATIC / name
            content_type = mimetypes.guess_type(asset.name)[0]
            route.fulfill(path=asset, content_type=content_type)
        elif path == "/api/config":
            route.fulfill(json={
                "user": None, "stt": False, "tts": False, "practice": [], "llm_ready": True,
                "roles": ["Python Developer"], "levels": [{"key": "Junior", "label": "Junior"}],
                "types": [{"key": "technical", "label": "Техническое"}],
                "modes": [{"key": "short", "label": "Короткое"}],
                "personas": [{"key": "friendly", "label": "Дружелюбный"}],
            })
        elif path == "/api/interviews" and req.method == "POST":
            route.fulfill(json=self.setup)
        elif path in [f"{INTERVIEW}/role", f"{INTERVIEW}/params"]:
            patch = json.loads(req.post_data)
            if "skills" in patch:
                patch["skills"] = [skill.strip() for skill in patch["skills"].split(",") if skill.strip()]
            self.setup.update(patch)
            route.fulfill(json=self.setup)
        elif path == f"{INTERVIEW}/start":
            route.fulfill(json={"question": question(1), "setup": self.setup})
        elif path == f"{INTERVIEW}/question":
            if not self.failed_open:
                self.failed_open = True
                route.fulfill(status=503, json={"error": "Синтетический сбой загрузки"})
            else:
                route.fulfill(json={"finished": self.finished, "question": question(self.number)})
        elif path == f"{INTERVIEW}/answer":
            payload = json.loads(req.post_data)
            self.answers.append(payload["text"])
            self.answer_questions.append(payload["expected_question"])
            self.pending_answer = route
        elif path == f"{INTERVIEW}/finish":
            self.finish_calls += 1
            if self.finish_calls == 1:
                route.fulfill(status=503, json={"error": "Синтетический сбой завершения"})
            else:
                self.finished = True
                route.fulfill(json=report(self.report_count))
        elif path == f"{INTERVIEW}/report":
            route.fulfill(json=report(self.report_count))
        else:
            self.unexpected.append(req.url)
            route.fulfill(status=404)

    def resolve_answer(self, fail=False):
        route, self.pending_answer = self.pending_answer, None
        if fail:
            route.fulfill(status=400, json={"error": "Синтетический сбой анализа"})
            return
        self.number += 1
        route.fulfill(json={
            "kind": "scored",
            "score": 8,
            "verdict": "Отлично",
            "verdict_key": "excellent",
            "feedback": "Синтетическая обратная связь.",
            "finished": self.last_question,
            "question": None if self.last_question else question(self.number),
        })


class InterviewAccessibility(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.addClassCleanup(cls.playwright.stop)
        cls.browser = cls.playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def open(self, stub, view="interview", width=360):
        page = self.browser.new_page(
            viewport={"width": width, "height": 740}, reduced_motion="reduce"
        )
        page.set_default_timeout(3000)
        self.addCleanup(page.close)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        self.addCleanup(lambda: self.assertEqual(errors, []))
        self.addCleanup(lambda: self.assertEqual(stub.unexpected, []))
        page.route("**/*", stub.handle)
        page.goto(f"{ORIGIN}/#{'/new' if view == 'new' else f'/{view}/{SESSION}'}")
        return page

    def assert_no_horizontal_overflow(self, page):
        content_width, viewport_width = page.evaluate("[document.documentElement.scrollWidth, innerWidth]")
        self.assertEqual(content_width, viewport_width)

    def enter_answer(self, page):
        answer = page.get_by_role("textbox", name="Твой ответ")
        if not answer.evaluate("(el) => el === document.activeElement"):
            page.keyboard.press("Tab")
        expect(answer).to_be_focused()
        page.keyboard.insert_text(ANSWER)
        page.keyboard.press("Control+Enter")
        expect(page.get_by_role("button", name="Отправить")).to_be_disabled()
        return answer

    def test_keyboard_recovery_and_early_report_at_360(self):
        stub = InterviewStub(fail_open=True)
        page = self.open(stub)
        retry = page.get_by_role("button", name="Повторить загрузку")
        expect(retry).to_be_visible(timeout=1500)
        expect(retry).to_be_focused()
        page.keyboard.press("Enter")
        expect(page.get_by_text(question(1)["text"])).to_be_visible()
        expect(page.get_by_role("progressbar")).to_have_attribute("value", "0")
        self.assert_no_horizontal_overflow(page)

        answer = self.enter_answer(page)
        expect(page.get_by_text("Проверяю ответ…")).to_be_visible()
        page.keyboard.press("Control+Enter")
        page.keyboard.press("Control+Enter")
        self.assertEqual(stub.answers, [ANSWER])
        stub.resolve_answer(fail=True)

        expect(page.get_by_role("alert")).to_contain_text("Синтетический сбой анализа")
        expect(answer).to_have_value(ANSWER)
        expect(answer).to_be_focused()
        self.assertEqual(
            answer.evaluate("(el) => getComputedStyle(el).outlineWidth"), "3px"
        )
        page.keyboard.press("Control+Enter")
        expect(page.get_by_text("Проверяю ответ…")).to_be_visible()
        stub.resolve_answer()
        expect(page.get_by_text(question(2)["text"])).to_be_visible()
        expect(answer).to_have_value("")
        expect(page.get_by_role("progressbar")).to_have_attribute("value", "1")
        self.assertEqual(stub.answers, [ANSWER, ANSWER])
        expect(page.get_by_text(ANSWER, exact=True)).to_have_count(1)

        for _ in range(3):
            page.keyboard.press("Tab")
        finish = page.get_by_role("button", name="Завершить интервью")
        expect(finish).to_be_focused()
        page.keyboard.press("Enter")
        dialog = page.get_by_role("dialog", name="Завершить интервью?")
        expect(dialog).to_be_visible()
        expect(dialog).to_contain_text("Обработано: 1 из 6")
        expect(dialog.get_by_role("button", name="Продолжить интервью")).to_be_focused()
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        expect(finish).to_be_focused()
        self.assertEqual(stub.finish_calls, 0)

        page.keyboard.press("Enter")
        page.keyboard.press("Tab")
        page.keyboard.press("Enter")
        expect(page.get_by_role("alert")).to_contain_text("Синтетический сбой завершения")
        expect(page.get_by_role("button", name="Повторить формирование отчёта")).to_be_focused()
        page.keyboard.press("Enter")
        expect(page.get_by_role("heading", name="Отчёт об интервью")).to_be_focused()
        expect(page.get_by_text("Результат: 80%")).to_be_visible()
        expect(page.get_by_text("Оценено: 1. Пропущено: 0.")).to_be_visible()
        expect(page.get_by_text("Отчёт охватывает только обработанные вопросы.")).to_be_visible()
        self.assertEqual(stub.finish_calls, 2)
        self.assert_no_horizontal_overflow(page)

    def test_keyboard_only_wizard_reaches_a_question(self):
        stub = InterviewStub()
        page = self.open(stub, "new")
        expect(page.get_by_role("heading", name="К какому собеседованию готовимся?")).to_be_focused()
        page.keyboard.press("Tab")
        page.keyboard.press("Tab")
        role_tab = page.get_by_role("button", name="Готовая роль")
        expect(role_tab).to_be_focused()
        page.keyboard.press("Enter")
        expect(role_tab).to_have_attribute("aria-pressed", "true")
        expect(role_tab).to_be_focused()
        page.keyboard.press("Tab")
        page.keyboard.press("Tab")
        role = page.get_by_role("button", name="Python Developer")
        expect(role).to_be_focused()
        page.keyboard.press("Enter")
        expect(role).to_have_attribute("aria-pressed", "true")
        page.keyboard.press("Tab")
        expect(page.get_by_role("button", name="Далее")).to_be_focused()
        page.keyboard.press("Enter")
        expect(page.get_by_role("heading", name="Резюме (необязательно)")).to_be_focused()
        for _ in range(3):
            page.keyboard.press("Tab")
        expect(page.get_by_role("button", name="Пропустить")).to_be_focused()
        page.keyboard.press("Enter")
        expect(page.get_by_role("heading", name="Настрой интервью")).to_be_focused()
        for label in ["Junior", "Техническое"]:
            page.keyboard.press("Tab")
            option = page.get_by_role("button", name=label, exact=True)
            expect(option).to_be_focused()
            page.keyboard.press("Enter")
            expect(option).to_have_attribute("aria-pressed", "true")
            expect(option).to_be_focused()
        for _ in range(7):
            page.keyboard.press("Tab")
        expect(page.get_by_role("button", name="Начать интервью")).to_be_focused()
        page.keyboard.press("Enter")
        expect(page.get_by_role("heading", name=question(1)["text"])).to_be_focused()
        self.assert_no_horizontal_overflow(page)

    def test_ambiguous_submission_rechecks_step_and_keeps_old_draft(self):
        stub = InterviewStub()
        page = self.open(stub)
        expect(page.get_by_text(question(1)["text"])).to_be_visible()
        answer = self.enter_answer(page)
        expect(page.get_by_text("Проверяю ответ…")).to_be_visible()
        stub.number = 2
        stub.pending_answer.abort()
        verify = page.get_by_role("button", name="Проверить состояние")
        expect(verify).to_be_focused()
        expect(answer).to_have_value(ANSWER)
        expect(page.get_by_role("button", name="Отправить")).to_be_disabled()
        page.keyboard.press("Enter")
        expect(page.get_by_role("heading", name=question(2)["text"])).to_be_visible()
        expect(answer).to_have_value("")
        expect(page.get_by_text("Черновик предыдущего ответа")).to_be_visible()
        expect(page.locator(".draft-text")).to_have_text(ANSWER)
        self.assertEqual(stub.answers, [ANSWER])
        self.assertEqual(stub.answer_questions, [1])

    def test_questions_and_composer_fit_common_widths(self):
        for width in [360, 768, 1440]:
            with self.subTest(width=width):
                page = self.open(InterviewStub(), width=width)
                heading = page.get_by_role("heading", name=question(1)["text"])
                expect(heading).to_be_in_viewport()
                composer = page.get_by_role("form", name="Ответ на вопрос")
                expect(composer).to_be_in_viewport()
                question_box = heading.bounding_box()
                self.assertLess(question_box["y"] + question_box["height"], composer.bounding_box()["y"])
                self.assert_no_horizontal_overflow(page)

    def test_automatic_finish_failure_keeps_report_retry(self):
        stub = InterviewStub(last_question=True)
        page = self.open(stub)
        expect(page.get_by_text(question(1)["text"])).to_be_visible()
        self.enter_answer(page)
        expect(page.get_by_text("Проверяю ответ…")).to_be_visible()
        stub.resolve_answer()
        expect(page.get_by_role("alert")).to_contain_text("Синтетический сбой завершения")
        retry = page.get_by_role("button", name="Повторить формирование отчёта")
        expect(retry).to_be_focused()
        expect(page.get_by_role("button", name="Отправить")).to_be_disabled()
        page.keyboard.press("Enter")
        expect(page.get_by_text("Результат: 80%")).to_be_visible()
        self.assertEqual(stub.answers, [ANSWER])
        self.assertEqual(stub.finish_calls, 2)

    def test_empty_report_describes_insufficient_evidence(self):
        stub = InterviewStub(report_count=0)
        page = self.open(stub, "report")
        expect(page.get_by_role("heading", name="Недостаточно оценённых ответов")).to_be_visible(timeout=1500)
        expect(page.get_by_text("Оценено: 0. Пропущено: 0.")).to_be_visible()
        self.assert_no_horizontal_overflow(page)


if __name__ == "__main__":
    unittest.main()
