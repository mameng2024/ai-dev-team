"""v10.44 P1, run page + team flow group (re-implemented in the main repo):

1-3  The rail's three controls (display menu, collapse toggle, quit) each
     overrode the shared .btn look in a different way; they now inherit
     .btn and only quit's hover stays red.
1-5  The issues page's empty state was a single-line card-slim row; it is
     now a centred block (44px check badge, grey note, button to the run
     page). When other projects are still waiting, the old hint lines stay.
4-4  The flow's first row had uneven card heights; the row now stretches
     and the three role cards centre their content against the developer
     column.
4-5  The error summary's latest line was cut at 46ch; it now takes the
     remaining row width (flex: 1) and only ellipsises at the row's edge.
4-7  A developer card without a name showed the bare id ("developer-a");
     it now reads "开发 developer-a" like the static "经理 Manager" card.

Same browser convention as tests/test_v1042.py and test_v1043.py: real
Chromium if available, installed Chrome next, skip (not fail) when
neither exists.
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
from ai_dev_team.domain import TaskSpec, TaskStatus
from ai_dev_team.repository import TaskRepository
from ai_dev_team.settings_server import make_handler

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "v1044-test"


def _launch(p):
    try:
        return p.chromium.launch(headless=True)
    except Exception:  # noqa: BLE001 - try the installed Chrome next
        try:
            return p.chromium.launch(channel="chrome", headless=True)
        except Exception as exc:  # noqa: BLE001 - no browser on this machine
            pytest.skip(f"Chrome/Chromium unavailable: {exc}")


def _server(base, seed=None):
    """App server with a demo project; `seed(repo)` adds model calls."""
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
    if seed:
        seed(repo)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, TOKEN, db.path))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def _open_run(page, url):
    page.goto(f"{url}/?token={TOKEN}")
    page.wait_for_selector("#flow .agent", timeout=20000)


def test_rail_controls_match_btn(tmp_path):
    """1-3: display menu, collapse toggle and quit all inherit .btn now —
    same padding, border, background, colour and height as a plain .btn,
    and the menu's chevron is spaced by the same 4px gap at text size."""
    srv, url = _server(tmp_path / "rail")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_run(page, url)
            probe = page.evaluate("""() => {
              const probe = document.createElement('button');
              probe.className = 'btn'; probe.textContent = 'x';
              probe.style.position = 'fixed'; probe.style.left = '-9999px';
              document.body.appendChild(probe);
              const cs = s => { const c = getComputedStyle(s); return {
                pad: c.padding, border: c.borderTopWidth + ' ' + c.borderTopStyle
                  + ' ' + c.borderTopColor, bg: c.backgroundColor,
                color: c.color, font: c.fontSize + '/' + c.fontWeight,
                height: c.height }; };
              const out = { probe: cs(probe),
                toggle: cs(document.querySelector('#railToggle')),
                quit: cs(document.querySelector('#quit')),
                summaryGap: getComputedStyle(
                  document.querySelector('.disp-menu summary')).gap,
                chevSize: getComputedStyle(
                  document.querySelector('.disp-menu summary'), '::after').fontSize,
                chevMargin: getComputedStyle(
                  document.querySelector('.disp-menu summary'), '::after').marginLeft,
                summarySize: getComputedStyle(
                  document.querySelector('.disp-menu summary')).fontSize };
              probe.remove();
              return out; }""")
            assert probe["toggle"] == probe["probe"], probe
            assert probe["quit"] == probe["probe"], probe
            assert probe["summaryGap"] == "4px", probe
            assert probe["chevSize"] == probe["summarySize"], probe
            assert probe["chevMargin"] == "0px", probe
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_issues_empty_state(tmp_path):
    """1-5: with nothing waiting, the issues page shows a centred block —
    44px check badge, grey note and a button that opens the run page —
    and no card-slim row remains."""
    srv, url = _server(tmp_path / "empty")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_run(page, url)
            page.evaluate("showTab('issues')")
            page.wait_for_selector(".issues-empty", timeout=20000)
            assert page.locator(".card-slim").count() == 0
            assert page.locator("#issuesWrap h3").first.inner_text() == "待你处理（0）"
            badge = page.locator(".issues-empty-ic")
            assert badge.inner_text() == "✓"
            box = badge.bounding_box()
            assert box and abs(box["width"] - 44) <= 1 and abs(box["height"] - 44) <= 1, box
            assert "没有等你处理的事。" in page.locator(".issues-empty").inner_text()
            page.click(".issues-empty button")
            page.wait_for_function(
                "document.querySelector('#runView').classList.contains('on')",
                timeout=20000)
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_issues_empty_keeps_other_hint(tmp_path):
    """1-5: when another project is still waiting, the empty block stays
    hidden and the old two hint lines are kept instead."""
    srv, url = _server(tmp_path / "other")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_run(page, url)
            page.evaluate("showTab('issues')")
            page.wait_for_selector("#issuesWrap h3", timeout=20000)
            state = page.evaluate("""() => {
              ov.projects.push({id: 'p2', name: 'P2', counts: {},
                acceptance: {status: 'AWAITING_HUMAN', stale: false}});
              renderIssues();
              return { empty: !!document.querySelector('.issues-empty'),
                       hint: document.querySelector('#issuesWrap').innerText }; }""")
            assert not state["empty"], state
            assert "另有 1 个项目也在等你处理" in state["hint"], state
            assert "没有等你处理的事。" in state["hint"], state
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_flow_first_row_equal_height(tmp_path):
    """4-4: the flow row stretches so the manager card is as tall as the
    developer column. The content is top-aligned, not centred (v10.47,
    Fable 5-2-5): centring pushed the title row of the tallest card ~40px
    below its neighbours, so the state capsules could not be compared."""
    srv, url = _server(tmp_path / "flow")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_run(page, url)
            m = page.evaluate("""() => {
              const cs = s => getComputedStyle(document.querySelector(s));
              const mgr = document.querySelector('#ag-manager').getBoundingClientRect();
              const dev = document.querySelector('#devCol').getBoundingClientRect();
              return { flowAlign: cs('.flow').alignItems,
                       agentAlign: cs('#ag-manager').alignItems,
                       mgrH: mgr.height, devH: dev.height }; }""")
            assert m["flowAlign"] == "stretch", m
            assert m["agentAlign"] == "stretch", m
            assert abs(m["mgrH"] - m["devH"]) <= 2, m
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_err_latest_fills_row(tmp_path):
    """4-5: the latest-error line takes the remaining row width (flex: 1)
    with no 46ch cap, so it only ellipsises at the row's edge."""
    srv, url = _server(tmp_path / "err")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_run(page, url)
            m = page.evaluate("""() => {
              const box = document.createElement('div');
              box.className = 'err-summary';
              box.style.width = '800px';
              const probe = document.createElement('span');
              probe.className = 'err-latest';
              probe.textContent = '最近一条：' + '很长的错误文本'.repeat(40);
              box.appendChild(probe);
              document.body.appendChild(box);
              const c = getComputedStyle(probe);
              const out = { maxWidth: c.maxWidth, flexGrow: c.flexGrow,
                whiteSpace: c.whiteSpace,
                spanW: probe.getBoundingClientRect().width };
              box.remove();
              return out; }""")
            assert m["maxWidth"] == "none", m
            assert m["flexGrow"] == "1", m
            # One line: the summary fills the row and never wraps to a
            # second line (UI review R-1).
            assert m["spanW"] > 700, m
            assert m["whiteSpace"] == "nowrap", m
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_dev_card_title_prefixed(tmp_path):
    """4-7: a developer card without a name reads "开发 developer-a",
    like the static "经理 Manager" card."""
    srv, url = _server(tmp_path / "devtitle")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_run(page, url)
            name = page.locator("#ag-developer-a .name").inner_text()
            assert name.startswith("开发 developer-a"), name
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
