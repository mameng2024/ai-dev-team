"""v10.44: selected-state unification (Fable P1 1-4, 2-6, 5-2).

The three selected states share one language — pale blue fill
var(--accent-soft), blue text var(--accent-ink), 1px accent border —
with padding trimmed 1px per side so the outer box does not move.
The board's table/cards toggle (.seg copy), the records tabs, the chips
and the page nav keep their grey selected state on purpose, pending
judgment; the filter pill keeps its borderless blue fill.

Same browser convention as tests/test_v1043.py: real Chromium if
available, installed Chrome next, skip (not fail) when neither exists.
The mouse is parked away from the controls before every measurement so
:hover cannot pollute the reading.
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
UNIFIED = {"backgroundColor": "rgb(238, 241, 253)",
           "color": "rgb(36, 73, 200)",
           "borderTopColor": "rgb(47, 91, 234)",
           "borderTopWidth": "1px"}


def _launch(p):
    try:
        return p.chromium.launch(headless=True)
    except Exception:  # noqa: BLE001 - try the installed Chrome next
        try:
            return p.chromium.launch(channel="chrome", headless=True)
        except Exception as exc:  # noqa: BLE001 - no browser on this machine
            pytest.skip(f"Chrome/Chromium unavailable: {exc}")


def _server(base):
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
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, TOKEN, db.path))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def _open(tmp_path, path):
    srv, url = _server(tmp_path)
    pw = sync_playwright().start()
    browser = _launch(pw)
    page = browser.new_page(viewport={"width": 1400, "height": 900})
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(f"{url}{path}?token={TOKEN}")
    return srv, pw, browser, page, errors


def _close(srv, pw, browser):
    browser.close()
    pw.stop()
    srv.shutdown()
    srv.server_close()


def _styles(page, selector):
    return page.evaluate("""(sel) => {
      const el = document.querySelector(sel);
      const cs = getComputedStyle(el);
      return {backgroundColor: cs.backgroundColor, color: cs.color,
              borderTopColor: cs.borderTopColor,
              borderTopWidth: cs.borderTopWidth,
              height: el.getBoundingClientRect().height}; }""", selector)


def test_rail_tabs_selected_is_unified_blue(tmp_path):
    """2-6 (run page): the rail tab reads blue, unselected tabs stay
    transparent, and the selected tab is no taller than its siblings."""
    srv, pw, browser, page, errors = _open(tmp_path / "tabs", "/")
    try:
        page.wait_for_selector(".tabs button.on", timeout=20000)
        on = _styles(page, ".tabs button.on")
        off = _styles(page, ".tabs button:not(.on)")
        assert {k: on[k] for k in UNIFIED} == UNIFIED, on
        assert off["backgroundColor"] == "rgba(0, 0, 0, 0)", off
        assert on["height"] == off["height"], (on, off)
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_seg_selected_is_unified_blue(tmp_path):
    """1-4: the issues scope segment reads blue; the other segment stays
    transparent and both keep the same height.

    v10.47, Fable 1-6: the selected segment keeps the blue fill and blue
    text but no longer carries a border — the border doubled with the
    container's own border on the left edge and its square corners fought
    the container's radius. Padding is unchanged (5px 12px), so the
    outer box does not move.
    """
    srv, pw, browser, page, errors = _open(tmp_path / "seg", "/")
    try:
        page.click(".tabs button[data-tab='issues']")
        page.wait_for_selector(".issues-head .seg button.on", timeout=20000)
        page.mouse.move(700, 850)
        on = _styles(page, ".issues-head .seg button.on")
        off = _styles(page, ".issues-head .seg button:not(.on)")
        assert {k: on[k] for k in ("backgroundColor", "color")} == \
            {k: UNIFIED[k] for k in ("backgroundColor", "color")}, on
        assert on["borderTopWidth"] == "0px", on
        assert off["backgroundColor"] == "rgba(0, 0, 0, 0)", off
        assert on["height"] == off["height"], (on, off)
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_sidenav_selected_is_unified_blue(tmp_path):
    """2-6 (settings): the section nav reads blue, unselected links stay
    plain, and the selected link is no taller than its siblings."""
    srv, pw, browser, page, errors = _open(tmp_path / "nav", "/settings")
    try:
        page.wait_for_selector("#sideNav a.on", timeout=20000)
        on = _styles(page, "#sideNav a.on")
        off = _styles(page, "#sideNav a:not(.on)")
        assert {k: on[k] for k in UNIFIED} == UNIFIED, on
        assert off["backgroundColor"] == "rgba(0, 0, 0, 0)", off
        assert on["height"] == off["height"], (on, off)
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_details_tabs_selected_is_unified_blue(tmp_path):
    """5-2: the detail tab reads blue, and switching tabs moves the
    selection without moving the tab bar's outer box."""
    srv, pw, browser, page, errors = _open(tmp_path / "dtab", "/dashboard")
    try:
        page.wait_for_selector(".details-tabs .btn.on", timeout=20000)
        on = _styles(page, ".details-tabs .btn.on")
        assert {k: on[k] for k in UNIFIED} == UNIFIED, on
        before = page.evaluate(
            "() => JSON.stringify(document.querySelector('.details-tabs')"
            ".getBoundingClientRect().toJSON())")
        page.click(".details-tabs button[data-dtab='events']")
        page.wait_for_selector(
            ".details-tabs button[data-dtab='events'].on", timeout=20000)
        page.mouse.move(700, 850)
        # The .btn base animates background/border-color over 120ms; let
        # the switch settle before reading the selected styles.
        page.wait_for_timeout(300)
        after = page.evaluate(
            "() => JSON.stringify(document.querySelector('.details-tabs')"
            ".getBoundingClientRect().toJSON())")
        assert before == after, (before, after)
        new_on = _styles(page, ".details-tabs button[data-dtab='events']")
        old = _styles(page, ".details-tabs button[data-dtab='calls']")
        assert {k: new_on[k] for k in UNIFIED} == UNIFIED, new_on
        assert old["backgroundColor"] != UNIFIED["backgroundColor"], old
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_selected_styles_match_and_filter_pill_quiet(tmp_path):
    """Cross-check: all three selected states compute identically, and
    the filter pill reads as quiet grey text on white with a grey border
    (v10.47, Fable 4-1) — it no longer duplicates the selected states'
    blue fill."""
    srv, pw, browser, page, errors = _open(tmp_path / "x", "/")
    try:
        page.wait_for_selector(".tabs button.on", timeout=20000)
        rail = _styles(page, ".tabs button.on")
        page.goto(page.url.replace("/?token=", "/settings?token="))
        page.wait_for_selector("#sideNav a.on", timeout=20000)
        nav = _styles(page, "#sideNav a.on")
        page.goto(page.url.replace("/settings?token=", "/dashboard?token="))
        page.wait_for_selector(".details-tabs .btn.on", timeout=20000)
        tab = _styles(page, ".details-tabs .btn.on")
        got = [{k: s[k] for k in UNIFIED} for s in (rail, nav, tab)]
        assert got[0] == got[1] == got[2] == UNIFIED, got
        page.click("#tasks tr")
        page.wait_for_selector(".filter-pill", timeout=20000)
        page.mouse.move(700, 850)
        pill = page.evaluate("""() => {
          const probe = (prop, c) => { const s = document.createElement('span');
            s.style[prop] = c; document.body.appendChild(s);
            const v = getComputedStyle(s)[prop]; s.remove(); return v; };
          const cs = getComputedStyle(document.querySelector('.filter-pill'));
          return {backgroundColor: cs.backgroundColor, color: cs.color,
                  borderTopWidth: cs.borderTopWidth,
                  borderTopColor: cs.borderTopColor,
                  card: probe('backgroundColor', 'var(--card)'),
                  mute: probe('color', 'var(--mute)'),
                  line: probe('borderTopColor', 'var(--line)')}; }""")
        assert pill["backgroundColor"] == pill["card"], pill
        assert pill["color"] == pill["mute"], pill
        assert pill["borderTopWidth"] == "1px", pill
        assert pill["borderTopColor"] == pill["line"], pill
        assert not errors
    finally:
        _close(srv, pw, browser)
