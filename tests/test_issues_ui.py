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
import time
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


def _server(base, *, completed, seed_error=False, blocked=False,
            dispute=False, dispute_report=False):
    """App server with a saved plan; the task is COMPLETED or still READY.

    No TEST_REPORT is ever stored, so a completed plan sits in
    NEEDS_MANAGER_CHECK with needs_reverify set. With ``dispute`` the task
    is a BLOCKED verification task whose Developer disputed the contract
    (v10.46); ``dispute_report`` also stores a passing TEST_REPORT so the
    dispute can be ruled in the Developer's favour.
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
    title = "Run full regression suite" if dispute else "Smoke card"
    repo.create_task(TaskSpec(id="p1:T1", project_id="p1", title=title,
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
    if blocked:
        with repo.db.transaction() as conn:
            conn.execute("UPDATE tasks SET status='BLOCKED' WHERE id='p1:T1'")
    if dispute:
        with repo.db.transaction() as conn:
            conn.execute(
                "UPDATE tasks SET status='BLOCKED', last_error=? WHERE id='p1:T1'",
                (("需裁决：开发者异议：This verification task requires the worktree "
                  "to stay unchanged"),))
        if dispute_report:
            repo.add_artifact("p1:T1", "TEST_REPORT",
                              {"passed": True, "commands": [], "scope": "full"})
        # Without a run the dashboard returns no tasks, so the issues page's
        # 需裁决 section would have nothing to show (same as
        # test_flow_blocked_ui's "去查看阻塞" seed).
        repo.start_run("run-1", "run", project_id="p1", label="seed")
        repo.add_run_tasks("run-1", ["p1:T1"])
        repo.finish_run("run-1", "succeeded", 0)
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




def test_status_bar_error_count_jumps_to_error_card(tmp_path):
    # v10.25: the issues page no longer carries the error list, so the
    # status-bar error count lands on the run view's error card instead.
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
                "document.getElementById('runView').classList.contains('on')")
            # The error card shows the summary; it must be visible once
            # the jump lands on the run view.
            page.wait_for_selector("#errCard:not([hidden])", timeout=30000)
            assert "错误" in page.locator("#errCard").inner_text()
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_issues_sections_blocked_and_errors_removed(tmp_path):
    # v10.25: the issues page keeps only the approval queue ("待你处理").
    # The board shows the same blocked/failed and per-task error states,
    # so the "阻塞 / 失败" and "最近错误与警告" sections are gone — even
    # when the project has a blocked task and a recorded error.
    srv, url, _ = _server(tmp_path / "trimmed", completed=False,
                          seed_error=True, blocked=True)
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_issues(page, url)
            page.wait_for_function(
                "document.getElementById('issuesWrap').innerText.includes('去查看阻塞')",
                timeout=30000)
            text = page.locator("#issuesWrap").inner_text()
            assert "待你处理" in text
            assert "阻塞 / 失败" not in text
            assert "最近错误与警告" not in text
            assert "boom" not in text
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def _wait_status(db_path, tid, want, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        repo = TaskRepository(Database(db_path))
        if repo.status_of(tid).value == want:
            return True
        time.sleep(0.2)
    return False


def test_dispute_support_button(tmp_path):
    # v10.46: a 需裁决 row carries 支持开发者 / 驳回异议 next to 去查看.
    # Supporting a verification task with a passing TEST_REPORT completes it
    # and the row leaves the issues page.
    srv, url, db_path = _server(tmp_path / "dispute-ok", completed=False,
                                dispute=True, dispute_report=True)
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.on("dialog", lambda d: d.accept())
            _open_issues(page, url)
            page.wait_for_function(
                "document.getElementById('issuesWrap').innerText.includes('需裁决')",
                timeout=30000)
            wrap = page.locator("#issuesWrap")
            assert "支持开发者" in wrap.inner_text()
            assert "驳回异议" in wrap.inner_text()
            wrap.locator("button:has-text('支持开发者')").first.click()
            assert _wait_status(db_path, "p1:T1", "COMPLETED")
            # The issue-task list is cached up to 20s; allow a full cycle.
            page.wait_for_function(
                "(!document.getElementById('issuesWrap').innerText.includes('需裁决'))",
                timeout=30000)
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_dispute_reject_button(tmp_path):
    # v10.46: rejecting a dispute requeues the single task; the row leaves
    # the issues page. No TEST_REPORT is needed for a reject.
    srv, url, db_path = _server(tmp_path / "dispute-no", completed=False,
                                dispute=True)
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.on("dialog", lambda d: d.accept())
            _open_issues(page, url)
            page.wait_for_function(
                "document.getElementById('issuesWrap').innerText.includes('需裁决')",
                timeout=30000)
            wrap = page.locator("#issuesWrap")
            wrap.locator("button:has-text('驳回异议')").first.click()
            assert _wait_status(db_path, "p1:T1", "READY")
            page.wait_for_function(
                "(!document.getElementById('issuesWrap').innerText.includes('需裁决'))",
                timeout=30000)
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_dispute_support_without_report_is_refused(tmp_path):
    # v10.46: support without a passing TEST_REPORT is an honest refusal —
    # the task stays BLOCKED, the row stays, and the toast names the reason.
    srv, url, db_path = _server(tmp_path / "dispute-refused", completed=False,
                                dispute=True)
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.on("dialog", lambda d: d.accept())
            _open_issues(page, url)
            page.wait_for_function(
                "document.getElementById('issuesWrap').innerText.includes('需裁决')",
                timeout=30000)
            page.locator("#issuesWrap button:has-text('支持开发者')").first.click()
            page.wait_for_function(
                "document.getElementById('toast').innerText.includes('裁决失败')",
                timeout=10000)
            assert "没有通过的测试报告" in page.locator("#toast").inner_text()
            assert not _wait_status(db_path, "p1:T1", "COMPLETED", timeout=3)
            assert "需裁决" in page.locator("#issuesWrap").inner_text()
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
