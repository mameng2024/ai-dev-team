"""v10.52, the five-screenshot design review (Top-5 + per-page).

1. Step badges in three states (done green tick / current blue / locked
   outline); the unnumbered 团队协作 card sits above step 1 so 1-4 read
   continuously.
2. Status capsules unified: a failed role card's 失败 capsule is soft red
   even though the card also carries .done, 不可用 is soft amber on a
   finished card, and the status bar names the failed roles instead of
   saying 空闲 over red cards.
3. Board: a failed call row is one line; the role column reads
   开发 developer-a with the instance letter on the icon; a missing
   duration renders —; an empty run shows one statement, not four.
4. Settings: no accent-filled 依次测试全部 on the five agent cards, the
   Developer cards carry A/B icon badges, and the cards do not overlap
   (the overlap in the review's long screenshot was a stitching artefact).

Helpers copied from tests/test_v1047_runpage.py per repo convention.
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
from ai_dev_team.repository import TaskRepository
from ai_dev_team.settings_server import make_handler

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "test-token"

RAW_403 = ("ServiceUnavailableError: litellm.ServiceUnavailableError: "
           "ServiceUnavailableError: OpenAIException - "
           "[antigravity/gemini-4-hydrogen-high] [403]: "
           "HTTP 403 (reset after 1m 57s)")


def _launch(p):
    try:
        return p.chromium.launch(headless=True)
    except Exception:  # noqa: BLE001 - try the installed Chrome next
        try:
            return p.chromium.launch(channel="chrome", headless=True)
        except Exception as exc:  # noqa: BLE001 - no browser on this machine
            pytest.skip(f"Chrome/Chromium unavailable: {exc}")


def _server(base, seed=None, with_tasks=True):
    """App server with demo project p1; `seed(repo)` adds model calls."""
    base.mkdir(parents=True, exist_ok=True)
    cfg = base / "agents.yaml"
    shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)
    db = Database(base / "ui.sqlite3")
    db.initialize()
    repo = TaskRepository(db)
    repo_path = base / "repo"
    repo_path.mkdir(exist_ok=True)
    repo.create_project("p1", "Demo", str(repo_path))
    if with_tasks:
        repo.create_tasks([
            TaskSpec(id="p1:T1", project_id="p1", title="Implement percent",
                     description="x", acceptance_criteria=["ok"]),
            TaskSpec(id="p1:T2", project_id="p1", title="Add tests",
                     description="x", acceptance_criteria=["ok"],
                     dependencies=["p1:T1"]),
        ])
        repo.promote_ready("p1")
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


def _seed_failed_manager_ok_reviewer(repo):
    repo.record_call(role="manager", kind="llm",
                     model="antigravity/gemini-4-hydrogen-high", status="ERROR",
                     output_text=RAW_403, duration_ms=515000, project_id="p1")
    repo.record_call(role="reviewer", kind="llm",
                     model="deepseek/deepseek-v4-pro", status="OK",
                     output_text="pass", duration_ms=45000, project_id="p1")


def _open_run(page, url):
    page.goto(f"{url}/?token={TOKEN}")
    page.wait_for_selector("#flow .agent", timeout=20000)


def test_step_badges_three_states_and_flow_first(tmp_path):
    srv, url = _server(tmp_path / "steps")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_run(page, url)
            page.wait_for_selector(".stepnum.is-done", timeout=20000)
            m = page.evaluate("""() => {
              const probe = c => { const s = document.createElement('span');
                s.style.color = c; document.body.appendChild(s);
                const v = getComputedStyle(s).color; s.remove(); return v; };
              const kids = [...document.querySelector('.mid').children]
                .map(e => e.id || e.className);
              const badges = [...document.querySelectorAll('.stepnum')]
                .map(e => ({cls: e.className, bg: getComputedStyle(e).backgroundColor,
                            txt: e.textContent}));
              return {kids, badges, ok: probe('var(--ok)')}; }""")
            # 1 planned already -> done; 2 is the current step; 3-4 locked.
            assert m["badges"][0]["cls"] == "stepnum is-done", m
            assert m["badges"][0]["bg"] == m["ok"], m
            assert m["badges"][1]["cls"] == "stepnum", m
            assert m["badges"][1]["bg"] == "rgb(59, 91, 219)", m
            assert m["badges"][2]["cls"] == "stepnum is-locked", m
            assert m["badges"][3]["cls"] == "stepnum is-locked", m
            # The digit stays in the DOM even on the green tick.
            assert [b["txt"] for b in m["badges"]] == ["1", "2", "3", "4"], m
            # 团队协作 above step 1: the numbered steps read continuously.
            assert m["kids"].index("flowCard") < m["kids"].index("step1"), m
            assert m["kids"].index("step1") < m["kids"].index("detail"), m
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_failed_and_unavailable_capsules_keep_their_colour(tmp_path):
    srv, url = _server(tmp_path / "capsules", _seed_failed_manager_ok_reviewer)
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_run(page, url)
            page.wait_for_selector("#ag-manager .err-line", timeout=20000)
            page.wait_for_timeout(500)  # capsule colours transition over .25s
            m = page.evaluate("""() => {
              const probe = c => { const s = document.createElement('span');
                s.style.color = c; document.body.appendChild(s);
                const v = getComputedStyle(s).color; s.remove(); return v; };
              const st = sel => { const e = document.querySelector(sel);
                return {txt: e.textContent, bg: getComputedStyle(e).backgroundColor}; };
              return {mgr: st('#ag-manager .state'), rev: st('#ag-reviewer .state'),
                      errSoft: probe('var(--err-soft)'), warnSoft: probe('var(--warn-soft)'),
                      sb: document.getElementById('sbState').textContent,
                      sbCls: document.getElementById('sbStateItem').className}; }""")
            # Manager: 失败 in soft red, not the grey .done capsule.
            assert m["mgr"]["txt"] == "失败", m
            assert m["mgr"]["bg"] == m["errSoft"], m
            # Reviewer finished OK but its provider has no key: 不可用 amber.
            assert m["rev"]["txt"] == "不可用", m
            assert m["rev"]["bg"] == m["warnSoft"], m
            # The status bar names the failed role instead of saying 空闲.
            assert m["sb"] == "1 个角色失败", m
            assert "sb-clickable" in m["sbCls"], m
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def _seed_board_calls(repo):
    repo.record_call(role="manager", kind="llm",
                     model="antigravity/gemini-4-hydrogen-high", status="ERROR",
                     output_text=RAW_403, duration_ms=515000, project_id="p1")
    # OK call with no reported duration: the cell must read —, not blank.
    repo.record_call(role="developer-a", kind="opencode",
                     model="deepseek/deepseek-flash", status="OK",
                     output_text="done", input_tokens=1200, output_tokens=300,
                     duration_ms=None, project_id="p1", task_id="p1:T1")
    repo.record_call(role="reviewer", kind="llm",
                     model="deepseek/deepseek-v4-pro", status="OK",
                     output_text="pass", input_tokens=900, output_tokens=120,
                     duration_ms=45000, project_id="p1", task_id="p1:T1")


def test_board_failed_row_one_line_role_label_and_dash(tmp_path):
    srv, url = _server(tmp_path / "boardrow", _seed_board_calls)
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"{url}/dashboard?token={TOKEN}")
            page.wait_for_selector("#calls .call-err", timeout=20000)
            m = page.evaluate("""() => {
              const rows = [...document.querySelectorAll('#calls tr')];
              const failed = rows.find(r => r.querySelector('.call-err'));
              const okDev = rows.find(r => r.textContent.includes('developer-a'));
              const okRev = rows.find(r => r.textContent.includes('Reviewer'));
              const tds = r => [...r.querySelectorAll('td')];
              return {
                failedH: Math.round(failed.getBoundingClientRect().height),
                okH: Math.round(okRev.getBoundingClientRect().height),
                devRole: tds(okDev)[1].textContent.trim(),
                devDur: tds(okDev)[7].textContent.trim(),
                letter: okDev.querySelector('.role-letter')?.dataset.letter || null,
                errInCell: failed.querySelector('td.outprev').scrollWidth
                  <= failed.querySelector('td.outprev').clientWidth + 400,
              }; }""")
            # One ellipsized line: a failed row is no taller than a success.
            assert m["failedH"] <= m["okH"] + 4, m
            assert m["devRole"].startswith("开发 developer-a"), m
            assert m["devDur"] == "—", m
            assert m["letter"] == "A", m
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_board_empty_run_single_statement(tmp_path):
    srv, url = _server(tmp_path / "boardempty", with_tasks=False)
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"{url}/dashboard?token={TOKEN}")
            page.wait_for_selector("body.board-empty", timeout=20000)
            m = page.evaluate("""() => {
              const disp = sel => getComputedStyle(document.querySelector(sel)).display;
              return {empty: document.body.classList.contains('board-empty'),
                      table: disp('#tableView'), title: disp('#tasksTitle'),
                      search: disp('.task-search'),
                      chips: document.getElementById('counts').textContent.trim(),
                      taskRows: document.querySelectorAll('#tasks tr').length}; }""")
            assert m["table"] == "none", m
            assert m["title"] == "none", m
            assert m["search"] == "none", m
            assert "本次运行无任务" in m["chips"], m
            assert m["taskRows"] == 0, m
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_step_badge_and_legend_centring(tmp_path):
    """v10.53 follow-up: every step badge is the same 24px circle in all
    three states, the done tick's box is centred in its circle, and each
    flow-legend swatch is vertically centred on its label text."""
    srv, url = _server(tmp_path / "centring")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_run(page, url)
            page.wait_for_selector(".stepnum.is-done .stepcheck svg", timeout=20000)
            m = page.evaluate("""() => {
              const mid = r => ({x: r.x + r.width / 2, y: r.y + r.height / 2});
              const badges = [...document.querySelectorAll('.stepnum')]
                .map(e => { const r = e.getBoundingClientRect();
                  return {w: r.width, h: r.height, mid: mid(r)}; });
              const done = document.querySelector('.stepnum.is-done');
              const tickMid = mid(done.querySelector('.stepcheck svg')
                .getBoundingClientRect());
              const doneMid = mid(done.getBoundingClientRect());
              const legend = [...document.querySelectorAll('.flowlegend > span')]
                .map(s => { const ir = s.querySelector('i').getBoundingClientRect();
                  const sr = s.getBoundingClientRect();
                  return Math.abs(mid(ir).y - mid(sr).y); });
              return {sizes: badges.map(b => [b.w, b.h]),
                      tickDx: Math.abs(tickMid.x - doneMid.x),
                      tickDy: Math.abs(tickMid.y - doneMid.y),
                      legendDy: legend}; }""")
            assert all(s == [24, 24] for s in m["sizes"]), m
            assert m["tickDx"] <= 1 and m["tickDy"] <= 1, m
            assert m["legendDy"] and max(m["legendDy"]) <= 1, m
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_settings_cards_no_primary_overlap_and_letters(tmp_path):
    srv, url = _server(tmp_path / "settings")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"{url}/settings?token={TOKEN}")
            page.wait_for_selector("#agents .card", timeout=20000)
            page.wait_for_timeout(500)
            m = page.evaluate("""() => {
              const rects = [...document.querySelectorAll('#agents > *')]
                .map(e => { const r = e.getBoundingClientRect();
                  return {id: e.id || e.className, x: r.x, y: r.y,
                          r: r.right, b: r.bottom}; });
              let overlap = false;
              for (let i = 0; i < rects.length; i++)
                for (let j = i + 1; j < rects.length; j++) {
                  const a = rects[i], b = rects[j];
                  if (a.x < b.r && b.x < a.r && a.y < b.b && b.y < a.b) overlap = true;
                }
              return {
                primaries: [...document.querySelectorAll('#agents button.primary')]
                  .map(b => b.textContent),
                letters: [...document.querySelectorAll('#agents .role-letter')]
                  .map(e => e.dataset.letter),
                overlap,
                cards: rects.length,
              }; }""")
            assert m["primaries"] == [], m
            assert m["letters"] == ["A", "B"], m
            assert m["cards"] == 6, m  # 5 agent cards + 添加 Developer slot
            assert not m["overlap"], m
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
