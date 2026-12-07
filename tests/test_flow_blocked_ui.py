"""Flow page after v10.25: no blocked-task strip, jump lands on the card.

v10.24 added a "阻塞任务" strip above the diagram; the user found the role
cards already show where it is stuck (red badge, click for the reason), so
v10.25 deletes the strip and the "去查看" jump lands on the blocked stage's
card instead (scroll + one flash). The strip's data (flow payload `blocked`)
stays: it still drives the card badges and the red edges.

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


def _server(base, *, variant="dep-first"):
    """App server with three BLOCKED tasks, one per blocked stage.

    dep-first (default): T1 waits on an unmerged dependency (T0) — no stage
    role; T2 was last touched by the Reviewer; T3 by developer-a.
    role-first: T1 was last touched by the Reviewer; T2 waits on T0; T3 by
    developer-a. The issues page's "去查看阻塞" always carries the first
    blocked task, so the two variants exercise both jump outcomes.
    Finished calls on every role keep the cards at realistic (tall) heights,
    as in the reported screenshot.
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
    if variant == "role-first":
        specs = [
            TaskSpec(id="p1:T0", project_id="p1", title="base", description="x",
                     acceptance_criteria=["ok"]),
            TaskSpec(id="p1:T1", project_id="p1", title="review failed", description="x",
                     acceptance_criteria=["ok"]),
            TaskSpec(id="p1:T2", project_id="p1",
                     title="Implement percent(part, whole) in calc_demo.py",
                     description="x", acceptance_criteria=["ok"], dependencies=["p1:T0"]),
            TaskSpec(id="p1:T3", project_id="p1", title="dev failed", description="x",
                     acceptance_criteria=["ok"]),
        ]
    else:
        specs = [
            TaskSpec(id="p1:T0", project_id="p1", title="base", description="x",
                     acceptance_criteria=["ok"]),
            TaskSpec(id="p1:T1", project_id="p1",
                     title="Implement percent(part, whole) in calc_demo.py",
                     description="x", acceptance_criteria=["ok"], dependencies=["p1:T0"]),
            TaskSpec(id="p1:T2", project_id="p1", title="review failed", description="x",
                     acceptance_criteria=["ok"]),
            TaskSpec(id="p1:T3", project_id="p1", title="dev failed", description="x",
                     acceptance_criteria=["ok"]),
        ]
    repo.create_tasks(specs)
    first = "p1:T1" if variant == "role-first" else "p1:T2"
    with repo.db.transaction() as conn:
        if variant == "role-first":
            conn.execute("UPDATE tasks SET status='BLOCKED',"
                         " last_error='reviewer rejected: contract mismatch'"
                         " WHERE id='p1:T1'")
            conn.execute("UPDATE tasks SET status='BLOCKED' WHERE id='p1:T2'")
        else:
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
                     task_id=first, project_id="p1")
    repo.record_call(role="developer-a", kind="opencode", model="m", status="ERROR",
                     task_id="p1:T3", project_id="p1")
    repo.record_call(role="developer-b", kind="opencode", model="m", status="OK",
                     task_id="p1:T0", project_id="p1")
    repo.save_plan("p1", "smoke", ProjectPlan(
        summary="smoke", milestones=[{"name": "m", "goal": "g"}],
        completion_criteria=["ok"]).model_dump(), ["p1:T1", "p1:T2", "p1:T3"])
    # Without a run the dashboard returns no tasks, so the issues page's
    # "去查看阻塞" would have nothing to carry to the flow page.
    repo.start_run("run-1", "run", project_id="p1", label="seed")
    repo.add_run_tasks("run-1", ["p1:T1", "p1:T2", "p1:T3"])
    repo.finish_run("run-1", "succeeded", 0)
    srv = ThreadingHTTPServer((("127.0.0.1", 0)), make_handler(cfg, TOKEN, db.path))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def _open_run(page, url):
    page.goto(f"{url}/?token={TOKEN}")
    page.wait_for_selector("#flow .agent")
    # The blocked stage cards are marked on the first flow poll.
    page.wait_for_selector("#flow .agent.blocked")


def test_flow_blocked_strip_is_gone(tmp_path):
    """v10.25: the strip element is gone, but the stage cards are still marked."""
    srv, url = _server(tmp_path / "gone")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_run(page, url)
            assert page.locator("#flowBlocked").count() == 0
            assert "blocked" in (page.locator("#ag-reviewer").get_attribute("class") or "")
            assert "blocked" in (page.locator("#ag-developer-a").get_attribute("class") or "")
            assert "blocked" not in (page.locator("#ag-developer-b").get_attribute("class") or "")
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


def _open_issues(page, url):
    page.goto(f"{url}/?token={TOKEN}")
    page.wait_for_selector("#detail .card")
    page.click("button[data-tab='issues']")
    page.wait_for_selector("#issuesWrap .card")
    page.wait_for_selector("#issuesWrap button:has-text('去查看阻塞')")


def test_flow_blocked_jump_from_issues_highlights_stage_card(tmp_path):
    srv, url = _server(tmp_path / "jump", variant="role-first")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_issues(page, url)
            page.locator("#issuesWrap button:has-text('去查看阻塞')").first.click()
            # The jump carries the first blocked task (T1, stuck at review):
            # the Reviewer card flashes once the flow page renders it.
            page.wait_for_selector("#ag-reviewer.flash-blocked")
            assert page.locator("#runView").is_visible()
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_flow_blocked_jump_dep_wait_highlights_no_card(tmp_path):
    srv, url = _server(tmp_path / "jump-dep")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_issues(page, url)
            page.locator("#issuesWrap button:has-text('去查看阻塞')").first.click()
            # The jump carries the first blocked task (T1, waiting on its
            # dependency): there is no stage card, so nothing flashes —
            # even after several poll cycles.
            page.wait_for_function(
                "document.getElementById('runView').classList.contains('on')")
            page.wait_for_timeout(3000)
            assert page.locator("#flow .agent.flash-blocked").count() == 0
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_flow_devcol_has_no_background(tmp_path):
    """v10.25: the Developer column's shared grey background is gone."""
    srv, url = _server(tmp_path / "devcol")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_run(page, url)
            style = page.evaluate("""() => {
              const cs = getComputedStyle(document.getElementById("devCol"));
              return {bg: cs.backgroundColor, img: cs.backgroundImage};
            }""")
            assert style["bg"] == "rgba(0, 0, 0, 0)", style
            assert style["img"] == "none", style
            # The column still stacks both Developer cards.
            assert page.locator("#devCol .agent").count() == 2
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
