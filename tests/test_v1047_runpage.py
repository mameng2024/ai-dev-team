"""v10.47, run page (Fable 2-1, 2-2, 2-3, 2-4, 2-6).

2-1  An errored card never dims: .agent.errored.unavail keeps opacity 1,
     while a merely unavailable card still greys out at .55.
2-2  The card reads in three groups — identity (name, model, effort),
     error (unavailability note, summary, suggested action), time row —
     with 8px between groups; the suggested action is dark text with a
     建议： prefix.
2-3  The config/offline 不可用 note is amber; red stays for run errors.
2-4  The time row sits 8px below the rest behind a fine line; an idle
     card with no last run shows no stray divider.
2-6  The flow legend carries a 失败 entry (red ring, distinct from the
     solid red 阻塞 dot).

Helpers are copied from tests/test_v1044_runpage.py and the failed-manager
seed from tests/test_v1043.py per repo convention (each test file carries
its own _server/_launch/_open_*).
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


def _seed_failed_manager(repo):
    repo.record_call(role="manager", kind="llm",
                     model="antigravity/gemini-4-hydrogen-high", status="ERROR",
                     output_text=RAW_403, duration_ms=515000, project_id="p1")


def _seed_failed_developer(repo):
    # A developer error too: per-dev enrichment attributes calls by exact
    # agent id, so the call must carry role="developer-a" (the fixture
    # configures developer-a/developer-b; there is no bare "developer"
    # card). With the error the card gets the model, hence the unavail
    # note as well as the error lines.
    repo.record_call(role="developer-a", kind="llm",
                     model="antigravity/gemini-4-hydrogen-high", status="ERROR",
                     output_text=RAW_403, duration_ms=515000, project_id="p1")


def _seed_failed_both(repo):
    _seed_failed_manager(repo)
    _seed_failed_developer(repo)


def _open_run(page, url):
    page.goto(f"{url}/?token={TOKEN}")
    page.wait_for_selector("#flow .agent", timeout=20000)


def _open_failed_manager(page, url):
    _open_run(page, url)
    page.wait_for_selector("#ag-manager .err-line", timeout=20000)


def test_errored_card_keeps_full_opacity(tmp_path):
    """2-1: the Manager card is errored (403) and unavail (no key in the
    fixture) at once — its reason stays at full strength, while a merely
    unavailable card (Architect) still dims its identity at .55.

    UI review R-2 moved the dimming from the whole card onto its identity
    rows, so the amber 不可用 note is the most readable thing on the card
    instead of the faintest."""
    srv, url = _server(tmp_path / "err-opaque", _seed_failed_manager)
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_failed_manager(page, url)
            page.wait_for_selector("#ag-architect.unavail", timeout=20000)
            m = page.evaluate("""() => {
              const op = s => getComputedStyle(
                document.querySelector(s)).opacity;
              return {mgrName: op('#ag-manager .name'),
                      mgrNote: op('#ag-manager .unavail-note'),
                      mgrCls: document.querySelector('#ag-manager').className,
                      archName: op('#ag-architect .name'),
                      archNote: op('#ag-architect .unavail-note')}; }""")
            assert "errored" in m["mgrCls"] and "unavail" in m["mgrCls"], m
            assert m["mgrName"] == "1" and m["mgrNote"] == "1", m
            assert m["archName"] == "0.55", m
            assert m["archNote"] == "1", m
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_error_lines_grouped_after_task(tmp_path):
    """2-2: the error group sits after .task and before the time row, on
    both a role card and a developer card; the effort line sits directly
    under the model line; the suggested action is dark text with 建议：."""
    srv, url = _server(tmp_path / "err-group", _seed_failed_both)
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_failed_manager(page, url)
            page.wait_for_selector("#ag-developer-a .err-group", timeout=20000)
            m = page.evaluate("""() => {
              const probe = c => { const s = document.createElement('span');
                s.style.color = c; document.body.appendChild(s);
                const v = getComputedStyle(s).color; s.remove(); return v; };
              const order = sel => [...document.querySelector(sel)
                .querySelector('.body').children]
                .map(e => e.className.split(' ')[0]
                  + (e.classList.contains('err-group') ? ':err-group' : ''));
              const mgr = document.querySelector('#ag-manager');
              const grp = mgr.querySelector('.err-group');
              const act = mgr.querySelector('.err-action');
              const cg = getComputedStyle(grp);
              const ca = getComputedStyle(act);
              return {mgrOrder: order('#ag-manager'),
                      devOrder: order('#ag-developer-a'),
                      grpKids: [...grp.children].map(e => e.className),
                      grpMargin: cg.marginTop,
                      actText: act.textContent,
                      actColor: ca.color, ink: probe('var(--ink)'),
                      mute: probe('var(--mute)')}; }""")
            # Identity (top-row, model, exec, task), error group, time row.
            assert m["mgrOrder"] == ["top-row", "meta", "meta", "meta",
                                     "err-group:err-group", "meta"], m
            assert m["devOrder"] == m["mgrOrder"], m
            # The unavailability note heads the group, then summary, action.
            assert m["grpKids"] == ["meta unavail-note", "meta err-line",
                                    "meta err-action"], m
            assert m["grpMargin"] == "8px", m
            assert m["actText"].startswith("建议："), m
            assert m["actColor"] == m["ink"], m
            assert m["actColor"] != m["mute"], m
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_unavail_note_is_amber_not_red(tmp_path):
    """2-3: the 不可用 note is amber (var(--warn)); the error summary
    stays red (var(--err)) — red is reserved for run errors."""
    srv, url = _server(tmp_path / "unavail-amber")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_run(page, url)
            page.wait_for_selector("#ag-manager .unavail-note", timeout=20000)
            m = page.evaluate("""() => {
              const probe = c => { const s = document.createElement('span');
                s.style.color = c; document.body.appendChild(s);
                const v = getComputedStyle(s).color; s.remove(); return v; };
              const note = document.querySelector('#ag-manager .unavail-note');
              return {note: getComputedStyle(note).color,
                      warn: probe('var(--warn)'),
                      err: probe('var(--err)'),
                      text: note.textContent}; }""")
            assert m["note"] == m["warn"], m
            assert m["note"] != m["err"], m
            assert m["text"].startswith("不可用："), m
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_lastdone_row_has_divider(tmp_path):
    """2-4: the time row sits 8px below the rest behind a fine line; an
    idle card with no last run shows no stray divider."""
    srv, url = _server(tmp_path / "lastdone-div", _seed_failed_manager)
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_failed_manager(page, url)
            page.wait_for_selector("#ag-manager .lastdone .ld-when",
                                  timeout=20000)
            m = page.evaluate("""() => {
              const mgr = getComputedStyle(
                document.querySelector('#ag-manager .lastdone'));
              const idle = getComputedStyle(
                document.querySelector('#ag-architect .lastdone'));
              return {mgr: {margin: mgr.marginTop, pad: mgr.paddingTop,
                            border: mgr.borderTopWidth},
                      idleBorder: idle.borderTopWidth,
                      idleText: document.querySelector(
                        '#ag-architect .lastdone').textContent}; }""")
            assert m["mgr"]["margin"] == "8px", m
            assert m["mgr"]["pad"] == "6px", m
            assert m["mgr"]["border"] == "1px", m
            assert m["idleBorder"] == "0px", m
            assert m["idleText"] == "", m
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_legend_has_error_entry(tmp_path):
    """2-6: the flow legend carries a 失败 entry — a miniature capsule in
    the same soft-red fill as the card's 失败 capsule, kept distinct from
    阻塞 by shape (pill vs square corner)."""
    srv, url = _server(tmp_path / "legend-err")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_run(page, url)
            m = page.evaluate("""() => {
              const probe = c => { const s = document.createElement('span');
                s.style.color = c; document.body.appendChild(s);
                const v = getComputedStyle(s).color; s.remove(); return v; };
              const items = [...document.querySelectorAll('.flowlegend span')]
                .map(e => e.textContent);
              const errDot = document.querySelector('.flowlegend i.err');
              const blkDot = document.querySelector('.flowlegend i.blk');
              const ce = getComputedStyle(errDot), cb = getComputedStyle(blkDot);
              return {items, errBg: ce.backgroundColor,
                      errBorderColor: ce.borderTopColor,
                      errRadius: ce.borderTopLeftRadius, blkRadius: cb.borderTopLeftRadius,
                      blkBg: cb.backgroundColor, errSoft: probe('var(--err-soft)'),
                      errRed: probe('var(--err)')}; }""")
            assert "失败" in m["items"], m
            assert m["errBg"] == m["errSoft"], m
            assert m["errBorderColor"] == m["errRed"], m
            assert m["blkBg"] == m["errSoft"], m
            assert m["errRadius"] != m["blkRadius"], m
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
