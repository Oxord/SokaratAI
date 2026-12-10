"""Start the contest demo with synthetic replies on loopback only."""
from __future__ import annotations

import argparse
import os
import runpy
from pathlib import Path

from pytest import MonkeyPatch


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    path = args.data.resolve()
    path.mkdir(parents=True, exist_ok=True)
    # Set these before importing the application so its startup never opens live files.
    for name, file_name in {"SESSION_DIR": "sessions", "USERS_PATH": "users.json", "FEEDBACK_PATH": "feedback.jsonl",
                            "ERRORS_PATH": "errors.jsonl", "SOKRAT_SECRET_PATH": ".secret"}.items():
        os.environ[name] = str(path / file_name)
    os.environ["SOKRAT_COOKIE_SECURE"] = "false"
    os.environ["SOKRAT_SECRET"] = ""
    os.environ["LLM_PROVIDER"] = "deepseek"
    os.environ["DEEPSEEK_API_KEY"] = ""
    os.environ["DEEPSEEK_BASE_URL"] = "http://127.0.0.1:1"
    fixture = runpy.run_path(str(Path(__file__).resolve().parents[1] / "tests/test_contest_demo.py"))
    import uvicorn

    with MonkeyPatch.context() as patch:
        fixture["configure_demo"](path, patch)
        patch.setattr(fixture["server"], "llm_configured", lambda: True)
        patch.setattr(fixture["server"], "get_stt_client", lambda: None)
        patch.setattr(fixture["server"], "tts_enabled", lambda: False)
        patch.setattr("sokrat.vacancy_parser._looks_like_url", lambda text: False)
        uvicorn.run(fixture["server"].app, host="127.0.0.1", port=args.port, access_log=False)


if __name__ == "__main__":
    main()
