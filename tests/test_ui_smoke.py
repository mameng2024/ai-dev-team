"""Browser smoke test for the board.

Run with ``uv run pytest tests/test_ui_smoke.py``.  It uses an installed Chrome
(``channel="chrome"``) so no browser download is required; if neither Playwright nor
Chrome is available the test skips instead of failing the backend suite.
"""
import shutil
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright

from ai_dev_team.db import Database
from ai_dev_team.domain import TaskSpec
from ai_dev_team.repository import TaskRepository
from ai_dev_team.settings_server import make_handler

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "ui-smoke-token"


@pytest.fixture
def ui_server(tmp_path):
    cfg = tmp_path / "agents.yaml"
    shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)
    db = Database(tmp_path / "ui.sqlite3")
    db.initialize()
    repo = TaskRepository(db)
    repo.create_project("p1", "Demo", str(tmp_path / "repo"))
    repo.create_task(TaskSpec(id="p1:T1", project_id="p1", title="Smoke card",
                              description="x", acceptance_criteria=["ok"]))
    repo.start_run("run-1", "run", project_id="p1", label="smoke")
    repo.add_run_tasks("run-1", ["p1:T1"])
    repo.finish_run("run-1", "succeeded", 0)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, TOKEN, db.path))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_port}"
    finally:
        srv.shutdown()
        srv.server_close()


def test_display_mode_switches_and_persists(ui_server):
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception:  # noqa: BLE001 - try the installed Chrome next
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
            except Exception as exc:  # noqa: BLE001 - no browser on this machine
                pytest.skip(f"Chrome/Chromium unavailable: {exc}")
        page = browser.new_page(color_scheme="dark")
        page.goto(f"{ui_server}/dashboard?token={TOKEN}")
        page.wait_for_selector("#themeMode")

        page.select_option("#themeMode", "dark")
        assert page.evaluate("document.documentElement.dataset.theme") == "dark"
        assert page.evaluate("getComputedStyle(document.body).backgroundColor") == "rgb(11, 12, 15)"

        page.reload()
        page.wait_for_selector("#themeMode")
        assert page.locator("#themeMode").input_value() == "dark"
        assert page.evaluate("document.documentElement.dataset.theme") == "dark"

        # An explicit light choice must win even when the OS is dark.
        page.select_option("#themeMode", "light")
        assert page.evaluate("document.documentElement.dataset.theme") == "light"
        assert page.evaluate("getComputedStyle(document.body).backgroundColor") == "rgb(246, 246, 244)"

        # system follows the OS in both directions.
        page.select_option("#themeMode", "system")
        assert page.evaluate("document.documentElement.dataset.theme") == "dark"
        page.emulate_media(color_scheme="light")
        page.wait_for_function("document.documentElement.dataset.theme === 'light'")
        assert page.evaluate("document.documentElement.dataset.theme") == "light"

        page.goto(f"{ui_server}/settings?token={TOKEN}")
        page.wait_for_selector("#themeMode")
        assert page.locator("#themeMode").input_value() == "system"
        assert page.evaluate("document.documentElement.dataset.theme") == "light"
        browser.close()


def test_app_dialog_focus_trap_and_escape(ui_server):
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception:  # noqa: BLE001 - try the installed Chrome next
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
            except Exception as exc:  # noqa: BLE001 - no browser on this machine
                pytest.skip(f"Chrome/Chromium unavailable: {exc}")
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(f"{ui_server}/?token={TOKEN}")
        page.evaluate("document.getElementById('quit').focus()")
        page.evaluate("""() => { const m=document.getElementById('diffMask');
            m.hidden=false; diffRelease=trapFocus(m, closeDiff); }""")
        assert page.evaluate("document.activeElement.id") == "diffClose"
        page.keyboard.press("Tab")
        page.keyboard.press("Tab")  # second Tab wraps back inside the dialog
        assert page.evaluate(
            "document.getElementById('diffMask').contains(document.activeElement)")
        page.keyboard.press("Escape")
        assert page.evaluate("document.getElementById('diffMask').hidden")
        assert page.evaluate("document.activeElement.id") == "quit"
        assert not errors
        browser.close()


def test_dashboard_cards_mobile_and_keyboard(ui_server):
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception:  # noqa: BLE001 - try the installed Chrome next
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
            except Exception as exc:  # noqa: BLE001 - no browser on this machine
                pytest.skip(f"Chrome/Chromium unavailable: {exc}")
        page = browser.new_page(viewport={"width": 390, "height": 844})
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(f"{ui_server}/dashboard?token={TOKEN}")
        page.wait_for_selector("#cardView .taskcard")
        assert page.locator("#cardView").is_visible()
        assert page.locator("#viewCards").get_attribute("aria-pressed") == "true"

        page.set_viewport_size({"width": 1280, "height": 900})
        page.click("#viewTable")
        assert page.locator("#viewTable").get_attribute("aria-pressed") == "true"
        assert page.locator("#tableView").is_visible()
        assert page.evaluate(
            "getComputedStyle(document.querySelector('#tasks td')).position") == "sticky"

        row = page.locator("#tasks tr").first
        row.focus()
        page.keyboard.press("Enter")
        page.wait_for_function(
            "document.getElementById('callFilter').textContent.includes('p1:T1')")
        assert not errors
        browser.close()
