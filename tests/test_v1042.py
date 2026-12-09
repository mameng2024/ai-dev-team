"""v10.42: Fable review P0 fixes — flow icons, decision-section flash,
edge labels, task-table updated column.

1. 4-1: the ".flow svg" rule absolutely positioned every role icon inside
   the flow cards; it is now scoped to #flowSvg.
2. 1-1: the issues page mounted an empty "需裁决" card and removed it only
   after the task fetch resolved; it now mounts only once rows are known.
3. 4-2: the flow column gap is 64px (was 24px) and an edge label with no
   clear spot is hidden instead of drawn over card text.
4. 5-1: the board task table's 更新 column is nowrap with a 72pt floor,
   the room taken back from the 依赖 column.

Same browser convention as tests/test_issues_ui.py: real Chromium if
available, installed Chrome next, skip (not fail) when neither exists.
"""
import re
import shutil
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright

from ai_dev_team.agents.planning import ProjectPlan
from ai_dev_team.db import Database
from ai_dev_team.domain import TaskSpec, TaskStatus
from ai_dev_team.repository import TaskRepository
from ai_dev_team.settings_server import make_handler

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "v1042-test"


def _launch(p):
    try:
        return p.chromium.launch(headless=True)
    except Exception:  # noqa: BLE001 - try the installed Chrome next
        try:
            return p.chromium.launch(channel="chrome", headless=True)
        except Exception as exc:  # noqa: BLE001 - no browser on this machine
            pytest.skip(f"Chrome/Chromium unavailable: {exc}")


def _server_flow(base):
    """App server with a live flow (edges from fresh transitions) and a
    board task whose 更新 cell reads "N 小时前"."""
    base.mkdir(parents=True, exist_ok=True)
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
        TaskSpec(id="p1:T1", project_id="p1",
                 title="Implement percent(part, whole) in calc_demo.py",
                 description="x", acceptance_criteria=["ok"]),
        TaskSpec(id="p1:T2", project_id="p1", title="Add tests",
                 description="x", acceptance_criteria=["ok"],
                 dependencies=["p1:T1"]),
    ])
    repo.promote_ready("p1")
    for st in (TaskStatus.ASSIGNED, TaskStatus.RUNNING, TaskStatus.TESTING,
               TaskStatus.REVIEWING, TaskStatus.REWORK):
        repo.transition("p1:T1", st)
    repo.save_plan("p1", "smoke", ProjectPlan(
        summary="smoke", milestones=[{"name": "m", "goal": "g"}],
        completion_criteria=["ok"]).model_dump(), ["p1:T1", "p1:T2"])
    repo.start_run("run-1", "run", project_id="p1", label="seed")
    repo.add_run_tasks("run-1", ["p1:T1", "p1:T2"])
    repo.finish_run("run-1", "succeeded", 0)
    with repo.db.transaction() as conn:
        conn.execute("UPDATE tasks SET updated_at=datetime('now','-15 hours')"
                     " WHERE id='p1:T1'")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, TOKEN, db.path))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def _server_issues(base, *, decision=False):
    """App server for the issues page. With decision=True the project has a
    BLOCKED task whose last_error starts with "需裁决"."""
    base.mkdir(parents=True, exist_ok=True)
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
    if decision:
        with repo.db.transaction() as conn:
            conn.execute("UPDATE tasks SET status='BLOCKED',"
                         " last_error='需裁决：同一失败连续出现两次，请裁定。'"
                         " WHERE id='p1:T1'")
    repo.save_plan("p1", "smoke", ProjectPlan(
        summary="smoke", milestones=[{"name": "m", "goal": "g"}],
        completion_criteria=["ok"]).model_dump(), ["p1:T1"])
    repo.start_run("run-1", "run", project_id="p1", label="seed")
    repo.add_run_tasks("run-1", ["p1:T1"])
    repo.finish_run("run-1", "succeeded", 0)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, TOKEN, db.path))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def _open_flow(page, url):
    page.goto(f"{url}/?token={TOKEN}")
    page.wait_for_selector("#flow .agent", timeout=20000)


def _open_issues(page, url):
    page.goto(f"{url}/?token={TOKEN}")
    page.wait_for_selector("#detail .card")
    page.click("button[data-tab='issues']")
    page.wait_for_selector("#issuesWrap .card")


def test_flow_role_icons_stay_inside_their_chip(tmp_path):
    """4-1: the ".flow svg" rule used to absolutely position every role
    icon at its card's top-left, leaving the coloured chip empty."""
    srv, url = _server_flow(tmp_path / "icons")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_flow(page, url)
            page.wait_for_selector("#flow .role-ic svg", timeout=20000)
            bad = page.evaluate("""() => {
              const out = [];
              document.querySelectorAll("#flow .role-ic").forEach(ic => {
                const svg = ic.querySelector("svg");
                if(!svg){ out.push("missing svg"); return; }
                if(getComputedStyle(svg).position === "absolute")
                  out.push("svg is absolute");
                const r = svg.getBoundingClientRect(),
                      b = ic.getBoundingClientRect();
                if(!(r.left >= b.left - 1 && r.top >= b.top - 1 &&
                     r.right <= b.right + 1 && r.bottom <= b.bottom + 1))
                  out.push("svg outside its chip");
              });
              return out;
            }""")
            assert bad == [], bad
            # The edge overlay itself must still be the absolutely
            # positioned layer covering the diagram.
            assert page.locator("#flowSvg").evaluate(
                "el => getComputedStyle(el).position") == "absolute"
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_flow_column_gap_is_64px(tmp_path):
    """4-2a: the inter-card gap is 64px (48pt) so edge labels fit between
    cards; the min-width floor grows with the wider gaps."""
    srv, url = _server_flow(tmp_path / "gap")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_flow(page, url)
            assert page.locator("#flow").evaluate(
                "el => getComputedStyle(el).columnGap") == "64px"
            assert page.locator("#flow").evaluate(
                "el => getComputedStyle(el).minWidth") == "884px"
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_pick_label_point_returns_null_when_no_clear_spot(tmp_path):
    """4-2b (unit): pickLabelPoint returns null when every sampled point
    overlaps a card, which is what the hide-fallback keys on."""
    srv, url = _server_flow(tmp_path / "pick")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_flow(page, url)
            page.wait_for_selector("#flowSvg", timeout=20000)
            res = page.evaluate("""() => {
              const NS = "http://www.w3.org/2000/svg";
              const line = document.createElementNS(NS, "path");
              line.setAttribute("d", "M0,0 L200,0");
              document.querySelector("#flowSvg").appendChild(line);
              const geo = {lx: 100, ly: 10, anchor: "middle"};
              const blocked = pickLabelPoint(line, geo, 80,
                [{l: 0, t: 0, r: 1000, b: 1000}]);
              const clear = pickLabelPoint(line, geo, 80, []);
              line.remove();
              return {blocked, clear: clear ? {x: clear.x, y: clear.y} : null};
            }""")
            assert res["blocked"] is None, res
            assert res["clear"] is not None, res
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_flow_edge_labels_never_cover_card_text(tmp_path):
    """4-2b (rendered): every visible edge-label plate clears all cards
    under pickLabelPoint's own rule (4px shrink); a label with no clear
    spot is hidden instead of drawn over a card."""
    srv, url = _server_flow(tmp_path / "labels")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_flow(page, url)
            # A horizontal edge path has a zero-height box, so Playwright
            # never calls it "visible": wait for attachment instead.
            page.wait_for_selector("#flowEdges path.edge", state="attached",
                                   timeout=20000)
            page.wait_for_selector("#flowEdges .elabel-bg", timeout=20000)
            bad = page.evaluate("""() => {
              const s = 4, out = [];
              const cards = [...document.querySelectorAll("#flow .agent")].map(b => {
                const r = b.getBoundingClientRect();
                return {l: r.left, t: r.top, r: r.right, b: r.bottom};
              });
              const labels = [...document.querySelectorAll("#flowEdges .elabel-bg")];
              if(!labels.length) out.push("no labels rendered");
              for(const bg of labels){
                const r = bg.getBoundingClientRect();
                const box = {l: r.left, t: r.top, r: r.right, b: r.bottom};
                for(const c of cards){
                  if(box.l < c.r - s && box.r > c.l + s &&
                     box.t < c.b - s && box.b > c.t + s)
                    out.push("label overlaps a card");
                }
              }
              return out;
            }""")
            assert bad == [], bad
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_issues_decision_section_not_mounted_when_empty(tmp_path):
    """1-1: with no 需裁决 rows the section must never be mounted — not
    even while the task fetch is still in flight. The old code mounted
    the empty card synchronously and removed it after the fetch, so it
    flashed on every poll; holding the fetch open exposes that."""
    srv, url = _server_issues(tmp_path / "empty")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))

            def _delay(route):
                time.sleep(3)
                route.continue_()

            page.route("**/api/dashboard?*", _delay)
            page.goto(f"{url}/?token={TOKEN}")
            page.wait_for_selector("#detail .card")
            page.click("button[data-tab='issues']")
            page.wait_for_function(
                "document.getElementById('issuesWrap').innerText.includes('待你处理')")
            assert "需裁决" not in page.locator("#issuesWrap").inner_text()
            page.unroute("**/api/dashboard?*")
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_issues_decision_section_mounts_with_rows(tmp_path):
    """1-1 (positive path): with 需裁决 rows the section mounts, ahead of
    the approval queue, with the escalated task and its question."""
    srv, url = _server_issues(tmp_path / "rows", decision=True)
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_issues(page, url)
            page.wait_for_function(
                "document.getElementById('issuesWrap').innerText.includes('需裁决')",
                timeout=20000)
            text = page.locator("#issuesWrap").inner_text()
            assert "同一失败连续出现两次" in text
            assert "去查看" in text
            order = page.evaluate("""() => [...document.querySelectorAll("#issuesWrap > .card")]
                .map(c => c.querySelector("h3")?.textContent || "")""")
            assert order[0].startswith("需裁决"), order
            assert order[1].startswith("待你处理"), order
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_task_table_updated_column_single_line(tmp_path):
    """5-1: the 更新 column stays on one line ("N 小时前") with a 72pt
    floor; the 依赖 column carries the matching class."""
    srv, url = _server_flow(tmp_path / "upd")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"{url}/dashboard?token={TOKEN}")
            page.wait_for_selector("#tableView tbody tr", timeout=20000)
            row = page.locator("#tableView tbody tr",
                               has_text="Implement percent").first
            upd = row.locator("td").last
            assert re.search(r"\d+ 小时前", upd.inner_text()), upd.inner_text()
            assert upd.evaluate(
                "el => getComputedStyle(el).whiteSpace") == "nowrap"
            assert upd.evaluate(
                "el => getComputedStyle(el).minWidth") == "96px"
            assert upd.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
            assert row.locator("td.deps").count() == 1
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
