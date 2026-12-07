"""Flow page blocked-task strip (v10.24).

The flow page used to show only a "阻塞 1" count, with no way to see which
task is stuck or where; and the "通过验收" return line cut straight through
the second Developer card. These tests seed BLOCKED tasks and check the
strip, the card/edge marking, the jump from the issues page, and the
return-line geometry — all as geometry/text assertions, never screenshots.

Same browser convention as tests/test_issues_ui.py: real Chromium if
available, installed Chrome next, skip (not fail) when neither exists.
"""
import shutil
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright

from ai_dev_team.agents.planning import ProjectPlan
from ai_dev_team.db import Database
from ai_dev_team.domain import TaskSpec
from ai_dev_team.obs import RING
from ai_dev_team.repository import TaskRepository
from ai_dev_team.settings_server import make_handler

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "flow-blocked-ui-test"


def _launch(p):
    try:
        return p.chromium.launch(headless=True)
    except Exception:  # noqa: BLE001 - try the installed Chrome next
        try:
            return p.chromium.launch(channel="chrome", headless=True)
        except Exception as exc:  # noqa: BLE001 - no browser on this machine
            pytest.skip(f"Chrome/Chromium unavailable: {exc}")


def _server(base):
    """App server with three BLOCKED tasks, one per blocked stage.

    T1 waits on an unmerged dependency (T0); T2 was last touched by the
    Reviewer; T3 by developer-a. Finished calls on every role keep the
    cards at realistic (tall) heights, as in the reported screenshot.
    """
    base.mkdir(parents=True, exist_ok=True)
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
    repo.create_tasks([
        TaskSpec(id="p1:T0", project_id="p1", title="base", description="x",
                 acceptance_criteria=["ok"]),
        TaskSpec(id="p1:T1", project_id="p1",
                 title="Implement percent(part, whole) in calc_demo.py",
                 description="x", acceptance_criteria=["ok"], dependencies=["p1:T0"]),
        TaskSpec(id="p1:T2", project_id="p1", title="review failed", description="x",
                 acceptance_criteria=["ok"]),
        TaskSpec(id="p1:T3", project_id="p1", title="dev failed", description="x",
                 acceptance_criteria=["ok"]),
    ])
    with repo.db.transaction() as conn:
        conn.execute("UPDATE tasks SET status='BLOCKED' WHERE id='p1:T1'")
        conn.execute("UPDATE tasks SET status='BLOCKED',"
                     " last_error='reviewer rejected: contract mismatch'"
                     " WHERE id='p1:T2'")
        conn.execute("UPDATE tasks SET status='BLOCKED', last_error='dev exploded'"
                     " WHERE id='p1:T3'")
    repo.record_call(role="manager", kind="llm", model="m", status="OK",
                     project_id="p1")
    repo.record_call(role="architect", kind="llm", model="m", status="OK",
                     project_id="p1")
    repo.record_call(role="reviewer", kind="llm", model="m", status="ERROR",
                     task_id="p1:T2", project_id="p1")
    repo.record_call(role="developer-a", kind="opencode", model="m", status="ERROR",
                     task_id="p1:T3", project_id="p1")
    repo.record_call(role="developer-b", kind="opencode", model="m", status="OK",
                     task_id="p1:T0", project_id="p1")
    repo.save_plan("p1", "smoke", ProjectPlan(
        summary="smoke", milestones=[{"name": "m", "goal": "g"}],
        completion_criteria=["ok"]).model_dump(), ["p1:T1", "p1:T2", "p1:T3"])
    # Without a run the dashboard returns no tasks, so the issues page's
    # "去查看" would have nothing to carry to the flow page.
    repo.start_run("run-1", "run", project_id="p1", label="seed")
    repo.add_run_tasks("run-1", ["p1:T1", "p1:T2", "p1:T3"])
    repo.finish_run("run-1", "succeeded", 0)
    srv = ThreadingHTTPServer((("127.0.0.1", 0)), make_handler(cfg, TOKEN, db.path))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def _open_run(page, url):
    page.goto(f"{url}/?token={TOKEN}")
    page.wait_for_selector("#flow .agent")
    page.wait_for_selector("#flowBlocked:not([hidden])")


def test_flow_blocked_strip_lists_reason_and_stage(tmp_path):
    srv, url = _server(tmp_path / "strip")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_run(page, url)
            strip = page.locator("#flowBlocked")
            text = strip.inner_text()
            assert "T1" in text
            assert "Implement percent(part, whole) in calc_demo.py" in text
            assert "等依赖合并：T0" in text
            assert "T2" in text
            assert "reviewer rejected: contract mismatch" in text
            assert "卡在：审核" in text
            assert "T3" in text
            assert "dev exploded" in text
            assert "卡在：开发" in text
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_flow_blocked_marks_stage_card_and_edge(tmp_path):
    srv, url = _server(tmp_path / "marks")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_run(page, url)
            # The blocked stage cards carry the red badge; the untouched
            # Developer does not.
            assert "blocked" in (page.locator("#ag-reviewer").get_attribute("class") or "")
            assert "阻塞" in page.locator("#ag-reviewer .state").inner_text()
            assert "blocked" in (page.locator("#ag-developer-a").get_attribute("class") or "")
            assert "blocked" not in (page.locator("#ag-developer-b").get_attribute("class") or "")
            # Edges into/out of a blocked stage run red. The reviewer is
            # blocked, so both developer>reviewer lines are red; only
            # developer-a's own architect>developer line is.
            assert page.locator("path.edge[data-edge='developer>reviewer'].blocked").count() == 2
            assert page.locator("path.edge[data-edge='architect>developer'].blocked").count() == 1
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_flow_blocked_jump_from_issues_highlights_row(tmp_path):
    srv, url = _server(tmp_path / "jump")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"{url}/?token={TOKEN}")
            page.wait_for_selector("#detail .card")
            page.click("button[data-tab='issues']")
            page.wait_for_selector("#issuesWrap .card")
            page.wait_for_selector("#issuesWrap button:has-text('去查看')")
            page.locator("#issuesWrap button:has-text('去查看')").first.click()
            # The jump carries the first blocked task (T1): its strip row
            # flashes once the flow page renders it.
            page.wait_for_selector("#flowBlocked [data-task='p1:T1'].flash")
            assert page.locator("#runView").is_visible()
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_flow_return_edge_clears_both_developer_cards(tmp_path):
    srv, url = _server(tmp_path / "edge")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_run(page, url)
            page.wait_for_selector("path.edge[data-edge='reviewer>manager']")
            geom = page.evaluate("""() => {
              const flow = document.getElementById("flow");
              const fr = flow.getBoundingClientRect();
              const cardBottom = Math.max(...[...flow.querySelectorAll(".agent")]
                .map(b => b.getBoundingClientRect().bottom - fr.top));
              const path = document.querySelector("path.edge[data-edge='reviewer>manager']");
              const nums = path.getAttribute("d").match(/-?\\d+\\.?\\d*/g).map(Number);
              const ys = nums.filter((_, i) => i % 2 === 1);
              return {cardBottom, maxY: Math.max(...ys)};
            }""")
            # The return line's horizontal run must sit below every card
            # Old code only cleared manager/reviewer and cut through
            # developer-b; allow 2px for sub-pixel rounding.
            assert geom["maxY"] > geom["cardBottom"] - 2, geom
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
