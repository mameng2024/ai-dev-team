"""Issues page (v10.21).

Three things used to be wrong here: the page froze at the moment it was opened
(a running acceptance never showed up and its button stayed clickable), the
status-bar error count was plain text, and a stale-evidence acceptance showed
no way out (the only remedy, re-running the verification task, had no button).

Same browser convention as tests/test_ui_smoke.py: real Chromium if available,
installed Chrome next, skip (not fail) when neither exists.
"""
import json
import shutil
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright

from ai_dev_team.agents.planning import AcceptanceCheck, ProjectPlan
from ai_dev_team.db import Database
from ai_dev_team.domain import TaskSpec
from ai_dev_team.obs import RING
from ai_dev_team.repository import TaskRepository
from ai_dev_team.settings_server import make_handler

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "test-token"


def _launch(p):
    try:
        return p.chromium.launch(headless=True)
    except Exception:  # noqa: BLE001 - try the installed Chrome next
        try:
            return p.chromium.launch(channel="chrome", headless=True)
        except Exception as exc:  # noqa: BLE001 - no browser on this machine
            pytest.skip(f"Chrome/Chromium unavailable: {exc}")


def _server(base, *, completed, seed_error=False):
    """App server with a saved plan; the task is COMPLETED or still READY.

    No TEST_REPORT is ever stored, so a completed plan sits in
    NEEDS_MANAGER_CHECK with needs_reverify set.
    """
    base.mkdir(parents=True, exist_ok=True)
    # /api/errors merges the process-wide RING (WARNING+ log records) with
    # this server's errors.jsonl. Any earlier test that called start_server
    # attached RING to the root logger, so without this the error count here
    # depends on whatever other tests logged before us (full suite only).
    RING.rows.clear()
    cfg = base / "agents.yaml"
    shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)
    db = Database(base / "ui.sqlite3")
    db.initialize()
    repo = TaskRepository(db)
    repo_path = base / "repo"
    repo_path.mkdir(exist_ok=True)
    (repo_path / ".git").mkdir(exist_ok=True)
    repo.create_project("p1", "Demo", str(repo_path))
    repo.create_task(TaskSpec(id="p1:T1", project_id="p1", title="Smoke card",
                              description="x", acceptance_criteria=["ok"]))
    saved = ProjectPlan(
        summary="smoke", milestones=[{"name": "m", "goal": "g"}],
        completion_criteria=["ok"],
        acceptance_checks=[AcceptanceCheck(
            criterion="ok", kind="manual", how_to_verify="look")])
    repo.save_plan("p1", "smoke", saved.model_dump(), ["p1:T1"])
    if completed:
        with repo.db.transaction() as conn:
            conn.execute("UPDATE tasks SET status='COMPLETED' WHERE id='p1:T1'")
    if seed_error:
        (base / "errors.jsonl").write_text(json.dumps({
            "ts": "2026-12-07T12:00:00Z", "level": "ERROR", "logger": "p1",
            "message": "boom"}) + "\n", encoding="utf-8")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, TOKEN, db.path))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}", base / "ui.sqlite3"


def _open_issues(page, url):
    page.goto(f"{url}/?token={TOKEN}")
    page.wait_for_selector("#detail .card")
    page.click("button[data-tab='issues']")
    page.wait_for_selector("#issuesWrap .card")


def test_issues_shows_reverify_when_evidence_is_stale(tmp_path):
    srv, url, _ = _server(tmp_path / "stale", completed=True)
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_issues(page, url)
            page.wait_for_function(
                "document.getElementById('issuesWrap').innerText.includes('Manager 验收待进行')")
            page.locator("button:has-text('查看并启动验收')").first.click()
            # Scope to the issues wrap: the run page holds the same card while
            # its view is hidden, and a bare selector would wait on that one.
            page.wait_for_selector("#issuesWrap button:has-text('重新验证')")
            assert "重新验证" in page.locator("#issuesWrap").inner_text()
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_issues_page_updates_while_open(tmp_path):
    srv, url, db_path = _server(tmp_path / "live", completed=False)
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_issues(page, url)
            page.wait_for_function(
                "document.getElementById('issuesWrap').innerText.includes('没有等你处理的事')")
            # The task finishes elsewhere; the open issues page must follow.
            repo = TaskRepository(Database(db_path))
            with repo.db.transaction() as conn:
                conn.execute("UPDATE tasks SET status='COMPLETED' WHERE id='p1:T1'")
            page.wait_for_function(
                "document.getElementById('issuesWrap').innerText.includes('Manager 验收待进行')",
                # The overview's git snapshot is cached up to 10s, plus the 5s
                # poll; allow a full cache + poll cycle to turn over.
                timeout=30000)
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_code_block_strips_traceback_frames(tmp_path):
    # v10.23 1-1: Rich-style tracebacks arrive with box-drawing frames
    # (│ ❱ └──). codeBlock strips them, numbers the lines, and bolds the
    # final exception line as the conclusion.
    srv, url, _ = _server(tmp_path / "codeblock", completed=True)
    tb = (
        "╭─ Traceback (most recent call last) ─╮\n"
        "│ File \"cli.py\", line 466, in <module> │\n"
        "│   RoutingExecutor(routes, dev_exec, default=\"opencode\") │\n"
        "│ ❱ raise ValueError(\"boom\") │\n"
        "│ ValueError: default executor 'opencode' has no route │\n"
        "╰──────────────────────────────────────╯"
    )
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"{url}/?token={TOKEN}")
            page.wait_for_selector("#detail .card")
            text = page.evaluate(
                "(tb) => { const b = codeBlock(tb); document.body.append(b);"
                " return b.innerText; }", tb)
            for ch in ("│", "❱", "╭", "╰", "─"):
                assert ch not in text, f"frame char {ch!r} survived: {text!r}"
            assert "ValueError: default executor 'opencode' has no route" in text
            assert "RoutingExecutor(routes, dev_exec" in text
            assert page.locator(".cb-row.err").count() >= 1
            weight = page.locator(".cb-row.concl .cb-tx").evaluate(
                "el => getComputedStyle(el).fontWeight")
            assert int(weight) >= 700, weight
            assert page.locator(".cb-no").first.inner_text() == "1"
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_err_code_tag_shows_chinese_name(tmp_path):
    # Opus ①-3: the tag shows the Chinese short name in sans 12pt Medium,
    # the raw enum code only as a tooltip; unknown codes fall back to raw.
    srv, url, _ = _server(tmp_path / "errcode", completed=True)
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"{url}/?token={TOKEN}")
            page.wait_for_selector("#detail .card")
            got = page.evaluate(
                "() => { const box = document.createElement('div');"
                " box.append(errRow({ns:'job', code:'STALE_EVIDENCE', warn:false,"
                "  proj:'p1', label:'证据过期', exitCode:null, detail:''}),"
                "  errRow({ns:'job', code:'PROGRAMMING', warn:false, proj:'p1',"
                "  label:'程序缺陷', exitCode:1, detail:''}),"
                "  errRow({ns:'job', code:'JOB_FAIL', warn:false, proj:'p1',"
                "  label:'失败', exitCode:1, detail:''}));"
                " document.body.append(box);"
                " return [...box.querySelectorAll('.err-code')].map(t => ({"
                "  text: t.textContent, title: t.getAttribute('title'),"
                "  font: getComputedStyle(t).fontFamily,"
                "  size: getComputedStyle(t).fontSize,"
                "  weight: getComputedStyle(t).fontWeight })); }")
            assert got[0]["text"] == "验证证据过期", got[0]
            assert got[0]["title"] == "STALE_EVIDENCE", got[0]
            assert got[0]["size"] == "12px", got[0]
            assert got[0]["weight"] == "500", got[0]
            assert "monospace" not in got[0]["font"].lower(), got[0]["font"]
            assert got[1]["text"] == "程序缺陷" and got[1]["title"] == "PROGRAMMING"
            assert got[2]["text"] == "JOB_FAIL" and got[2]["title"] == "JOB_FAIL"
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_status_bar_error_count_jumps_to_issues(tmp_path):
    srv, url, _ = _server(tmp_path / "err", completed=True, seed_error=True)
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"{url}/?token={TOKEN}")
            page.wait_for_selector("#detail .card")
            # Do not assert the exact count: a WARNING logged mid-test by
            # anything in this process also lands in the shared RING and
            # inflates it. The test is about the jump, not the number.
            page.wait_for_function(
                "document.getElementById('sbErr').innerText.includes('错误')",
                timeout=20000)
            page.locator("#sbErr button").click()
            page.wait_for_function(
                "document.getElementById('issuesView').classList.contains('on')")
            # The status bar ("错误 1") is filled by loadOverview while the
            # issues list is filled by loadErrors; the click can land between
            # the two, so wait for the container first, then for the row.
            page.wait_for_selector("#issuesErrors", timeout=30000)
            page.wait_for_function(
                "document.querySelector('#issuesErrors').innerText.includes('boom')",
                timeout=30000)
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
