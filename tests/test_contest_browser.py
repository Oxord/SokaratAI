"""Opt-in Chromium walkthrough and actual process restart for the offline contest demo."""
from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.request import urlopen

import pytest

pytestmark = pytest.mark.skipif(os.getenv("RUN_CONTEST_BROWSER") != "1", reason="Optional Chromium walkthrough")
ROOT = Path(__file__).resolve().parents[1]
INPUTS = ROOT / "docs/contest-2026/evidence/product"
ANSWER = "Файл — контекстный менеджер. При выходе файл закрывается даже при исключении."


@contextmanager
def offline_server(data, port, log_path):
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen([sys.executable, "-m", "scripts.contest_offline", "--data", str(data),
                                    "--port", str(port)], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
        address = f"http://127.0.0.1:{port}"
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and process.poll() is None:
                try:
                    with urlopen(f"{address}/healthz", timeout=1) as response:
                        if response.status == 200:
                            break
                except OSError:
                    time.sleep(0.1)
            else:
                pytest.fail(f"Server did not start: {log_path.read_text(encoding='utf-8', errors='replace')}")
            yield address
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)


def walkthrough(page, address, artifacts):
    from playwright.sync_api import expect

    def show(time_ms=1400):
        if artifacts:
            page.wait_for_timeout(time_ms)

    page.goto(f"{address}/#/register")
    page.locator("input[autocomplete=username]").fill("contest-browser-demo")
    page.locator("input[autocomplete=new-password]").fill("synthetic-browser-only")
    page.get_by_role("button", name="Создать аккаунт").click()
    expect(page.get_by_role("heading", name="Привет, contest-browser-demo!")).to_be_visible()
    page.goto(f"{address}/#/new")
    vacancy = page.get_by_placeholder(re.compile("Вставь ссылку"))
    vacancy.fill((INPUTS / "demo-vacancy.txt").read_text(encoding="utf-8"))
    show()
    page.get_by_role("button", name="Разобрать вакансию").click()
    expect(page.get_by_text(re.compile("Вакансия разобрана"))).to_be_visible()
    page.get_by_role("button", name="Далее →").click()
    page.locator("input[type=file]").set_input_files(INPUTS / "demo-resume.txt")
    expect(page.get_by_text("SQL", exact=True).last).to_be_visible()
    show(2500)
    page.get_by_role("button", name="Далее →").click()
    page.get_by_role("button", name=re.compile("Начать интервью")).click()
    question = page.get_by_text("Зачем открывать файл через with?", exact=True)
    expect(question).to_be_visible()
    interview_url = page.url
    page.reload()
    expect(question).to_be_visible()
    message = page.get_by_placeholder(re.compile("Напиши ответ"))
    for text, expected in (("DEMO_CLARIFICATION", 200), ("DEMO_TIMEOUT", 400), ("DEMO_INVALID", 400), (ANSWER, 200)):
        message.fill(text)
        with page.expect_response(lambda response: response.url.endswith("/answer")) as result:
            page.get_by_role("button", name="Отправить", exact=True).click()
        assert result.value.status == expected
        if expected != 200:
            expect(message).to_have_value(text)
    expect(page.get_by_text("Для чего GROUP BY?", exact=True)).to_be_visible()
    show(2200)
    page.get_by_role("button", name="Пропустить", exact=True).click()
    expect(page.get_by_text(re.compile(r"Качество данных ответов: 90%"))).to_be_visible()
    page.get_by_text(re.compile(r"1\. Зачем открывать файл через with\?")).click()
    expect(page.get_by_text("контекстный менеджер", exact=True)).to_be_visible()
    show(2900)
    if artifacts:
        page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
        page.screenshot(path=artifacts / "demo-browser-report.png", full_page=True)
    with page.expect_download() as downloaded:
        page.get_by_role("link", name=re.compile("Скачать отчёт")).click()
    assert "45.0%" in downloaded.value.path().read_text(encoding="utf-8")
    page.get_by_role("button", name=re.compile("Задача на код")).click()
    expect(page.get_by_text(re.compile("Построчное чтение"))).to_be_visible()
    show(2800)
    page.evaluate("window.print = () => { window.contestPrintRequested = true; }")
    page.get_by_role("button", name=re.compile("PDF")).click()
    assert page.evaluate("window.contestPrintRequested") is True
    printed = page.pdf(print_background=True)
    assert printed.startswith(b"%PDF-") and len(printed) > 10_000
    return interview_url.rsplit("/", 1)[-1]


@pytest.mark.parametrize("trial", range(3))
def test_offline_contest_browser(trial, tmp_path):
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    from playwright.sync_api import expect

    output = os.getenv("CONTEST_CAPTURE_DIR")
    artifacts = Path(output).resolve() if output and trial == 0 else None
    if artifacts:
        artifacts.mkdir(parents=True, exist_ok=True)
    data = tmp_path / "instance"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.getenv("CONTEST_BROWSER_CHANNEL", "msedge"))
        context = browser.new_context(viewport={"width": 1280, "height": 800}, accept_downloads=True,
                                      record_video_dir=tmp_path if artifacts else None,
                                      record_video_size={"width": 1280, "height": 800} if artifacts else None)
        context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(f"http://127.0.0.1:{port}/")
                      else route.abort())
        context.add_init_script("""document.addEventListener('DOMContentLoaded', () => {
          const label = document.createElement('span');
          label.textContent = 'Синтетическое демо · ответы модели заменены заглушкой';
          label.style.cssText = 'pointer-events:none;position:fixed;right:10px;bottom:5px;z-index:9999;'
            + 'padding:4px 8px;background:#1f2143;color:white;font:14px Arial,sans-serif';
          document.body.append(label);
        });""")
        page = context.new_page()
        page.set_default_timeout(9_000)
        with offline_server(data, port, tmp_path / "initial.log") as address:
            interview_id = walkthrough(page, address, artifacts)
            # Start a second interview so the restart can distinguish active and completed data.
            active = page.request.post(f"{address}/api/interviews").json()["id"]
            base = f"{address}/api/interviews/{active}"
            assert page.request.post(f"{base}/role", data={"role": "Python Developer"}).ok
            assert page.request.post(f"{base}/params", data={"level": "Junior", "interview_type": "technical"}).ok
            assert page.request.post(f"{base}/start").ok
            assert page.request.get(f"{base}/question").ok
        backup = tmp_path / "restored"
        shutil.copytree(data, backup)
        with offline_server(backup, port, tmp_path / "restored.log") as address:
            page.goto(f"{address}/#/saved/{interview_id}")
            expect(page.get_by_text(re.compile(r"Качество данных ответов: 90%"))).to_be_visible()
            assert page.request.get(f"{base}/question").status == 400
            assert page.request.get(f"{address}/api/admin/analytics").status == 404
            if artifacts:
                page.wait_for_timeout(2400)
        video = page.video
        context.close()
        if video and artifacts:
            video.save_as(artifacts / "demo-browser-offline.webm")
        browser.close()
