"""Issues page, needs-decision rows (v10.47, Fable 1-1..1-6).

The 需裁决 card: the title carries the row count; the two ruling buttons
form one equal-weight group with 去查看 as a borderless text link; the
task title is the main info and the project a small grey tag; rows are
separated by fine dividers; a developer dispute reads as an amber tag
plus dark body text; the selected scope segment has no border.

Helpers are copied from tests/test_issues_ui.py per repo convention (each
test file carries its own _server/_launch/_open_*).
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


def _open_dispute(page, url):
    """Issues page with one 需裁决 dispute row mounted (v10.47)."""
    _open_issues(page, url)
    page.wait_for_function(
        "document.getElementById('issuesWrap').innerText.includes('需裁决')",
        timeout=30000)
    page.wait_for_selector("#issuesWrap .dec-item", timeout=30000)


def _dispute_server(tmp_path, name):
    return _server(tmp_path / name, completed=False,
                   dispute=True, dispute_report=True)


def test_decision_ruling_buttons_grouped_and_jump_is_link(tmp_path):
    """1-1: the two ruling buttons form one equal-weight group; 去查看 is a
    borderless text link (with ›) 16px from the group."""
    srv, url, _ = _dispute_server(tmp_path, "dec-11")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_dispute(page, url)
            wrap = page.locator("#issuesWrap")
            assert wrap.locator(".dec-actions").count() == 1
            btns = wrap.locator(".dec-actions button")
            assert btns.count() == 2
            assert btns.nth(0).inner_text() == "支持开发者"
            assert btns.nth(1).inner_text() == "驳回异议"
            for i in (0, 1):
                cls = btns.nth(i).get_attribute("class")
                assert "btn btn-sm" in cls and "primary" not in cls, cls
            jump = wrap.locator("button.dec-jump")
            assert jump.inner_text() == "去查看 ›"
            m = page.evaluate("""() => {
              const j = document.querySelector('button.dec-jump');
              const g = document.querySelector('.dec-actions');
              const cj = getComputedStyle(j);
              const jr = j.getBoundingClientRect();
              const gr = g.getBoundingClientRect();
              return {border: cj.borderTopWidth, bg: cj.backgroundColor,
                      marginLeft: cj.marginLeft,
                      gap: Math.round(jr.left - gr.right)}; }""")
            assert m["border"] == "0px" and m["bg"] == "rgba(0, 0, 0, 0)", m
            assert m["marginLeft"] == "8px", m
            assert m["gap"] == 16, m  # 8px row gap + 8px margin
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_decision_row_title_is_main_info(tmp_path):
    """1-2: the task title is the main info (13px dark semibold); the
    project reads as a small grey tag on the same baseline."""
    srv, url, _ = _dispute_server(tmp_path, "dec-12")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_dispute(page, url)
            m = page.evaluate("""() => {
              const probe = c => { const s = document.createElement('span');
                s.style.color = c; document.body.appendChild(s);
                const v = getComputedStyle(s).color; s.remove(); return v; };
              const t = document.querySelector('.dec-title');
              const g = document.querySelector('.dec-proj');
              const ct = getComputedStyle(t), cg = getComputedStyle(g);
              const rt = t.getBoundingClientRect(), rg = g.getBoundingClientRect();
              return {title: {size: ct.fontSize, weight: ct.fontWeight,
                              color: ct.color, ink: probe('var(--ink)'),
                              bottom: Math.round(rt.bottom)},
                      proj: {size: cg.fontSize, color: cg.color,
                             mute: probe('var(--mute)'),
                             bottom: Math.round(rg.bottom)},
                      titleText: t.textContent, projText: g.textContent}; }""")
            assert m["titleText"] == "Run full regression suite", m
            assert m["projText"] == "Demo", m
            assert m["title"]["size"] == "13.5px", m
            assert m["title"]["weight"] == "600", m
            assert m["title"]["color"] == m["title"]["ink"], m
            assert m["proj"]["size"] == "12px", m
            assert m["proj"]["color"] == m["proj"]["mute"], m
            assert abs(m["title"]["bottom"] - m["proj"]["bottom"]) <= 2, m
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_decision_rows_have_dividers(tmp_path):
    """1-3: the intro carries a divider 12px below it; items are separated
    by a fine line; the two lines inside an item sit 4px apart."""
    srv, url, _ = _dispute_server(tmp_path, "dec-13")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_dispute(page, url)
            m = page.evaluate("""() => {
              const intro = document.querySelector('.dec-intro');
              const ci = getComputedStyle(intro);
              const disp = document.querySelector('.dec-dispute');
              const item = document.querySelector('.dec-item');
              const clone = item.cloneNode(true);
              item.after(clone);
              const border = getComputedStyle(clone).borderTopWidth;
              clone.remove();
              return {introBorder: ci.borderBottomWidth,
                      introMargin: ci.marginBottom,
                      introPad: ci.paddingBottom,
                      disputeMargin: getComputedStyle(disp).marginTop,
                      itemBorder: border}; }""")
            assert m["introBorder"] == "1px", m
            assert m["introMargin"] == "12px", m
            assert m["introPad"] == "12px", m
            assert m["disputeMargin"] == "4px", m
            assert m["itemBorder"] == "1px", m
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_dispute_renders_tag_and_dark_body(tmp_path):
    """1-4: 开发者异议 is a small amber tag; the body is dark text, not red;
    the displayed text drops the 需裁决： prefix."""
    srv, url, _ = _dispute_server(tmp_path, "dec-14")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_dispute(page, url)
            wrap = page.locator("#issuesWrap")
            tag = wrap.locator(".dec-tag")
            assert tag.inner_text() == "开发者异议"
            m = page.evaluate("""() => {
              const probe = c => { const s = document.createElement('span');
                s.style.color = c; s.style.backgroundColor = c;
                document.body.appendChild(s);
                const cs = getComputedStyle(s);
                const v = {color: cs.color, bg: cs.backgroundColor};
                s.remove(); return v; };
              const t = document.querySelector('.dec-tag');
              const d = document.querySelector('.dec-dispute');
              const ct = getComputedStyle(t), cd = getComputedStyle(d);
              return {tagBg: ct.backgroundColor, tagColor: ct.color,
                      warn: probe('var(--warn)'),
                      warnSoft: probe('var(--warn-soft)'),
                      bodyColor: cd.color,
                      ink: probe('var(--ink)').color,
                      err: probe('var(--err)').color,
                      text: d.textContent}; }""")
            assert m["tagBg"] == m["warnSoft"]["bg"], m
            assert m["tagColor"] == m["warn"]["color"], m
            assert m["bodyColor"] == m["ink"], m
            assert m["bodyColor"] != m["err"], m
            assert not m["text"].startswith("需裁决："), m
            assert "This verification task requires" in m["text"], m
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_decision_card_title_carries_count(tmp_path):
    """1-5: the 需裁决 card title carries the row count like 待你处理（N）."""
    srv, url, _ = _dispute_server(tmp_path, "dec-15")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_dispute(page, url)
            titles = page.locator("#issuesWrap h3").all_inner_texts()
            assert "需裁决（1）" in titles, titles
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_scope_segment_selected_has_no_border(tmp_path):
    """1-6: the selected scope segment reads blue with no border — the
    border doubled with the container's own border on the left edge."""
    srv, url, _ = _dispute_server(tmp_path, "dec-16")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_dispute(page, url)
            m = page.evaluate("""() => {
              const b = document.querySelector('.issues-head .seg button.on');
              const c = getComputedStyle(b);
              return {border: c.borderTopWidth, pad: c.padding,
                      bg: c.backgroundColor, color: c.color}; }""")
            assert m["border"] == "0px", m
            assert m["pad"] == "5px 12px", m
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
