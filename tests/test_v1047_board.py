"""v10.47, board call table (Fable 4-1, 4-2, 4-4, 4-5).

4-1  The range note next to the tabs is quiet grey text on white with a
     grey border — not a second blue pill — and sits 16px from the tabs.
4-2  The call table reads in two tiers: main info (role, status, tokens,
     duration) at the table default, auxiliary cells (time, model) and
     the cache line one step smaller. 成功 stays grey text + green dot.
4-4  A long model id collapses to first 15 + "…" + last 13; the full id
     stays in the title attribute.
4-5  An empty 输出开头 shows "—" instead of a blank cell.

Helpers are copied from tests/test_v1044_dashboard.py per repo convention
(each test file carries its own _server/_launch/_open_*).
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
LONG_MODEL = "usage/model-" + "x" * 158  # 170 chars


def _launch(p):
    try:
        return p.chromium.launch(headless=True)
    except Exception:  # noqa: BLE001 - try the installed Chrome next
        try:
            return p.chromium.launch(channel="chrome", headless=True)
        except Exception as exc:  # noqa: BLE001 - no browser on this machine
            pytest.skip(f"Chrome/Chromium unavailable: {exc}")


def _server(base, seed=None):
    base.mkdir(parents=True, exist_ok=True)
    cfg = base / "agents.yaml"
    shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)
    db = Database(base / "ui.sqlite3")
    db.initialize()
    repo = TaskRepository(db, run_id="run-1")
    repo_path = base / "repo"
    repo_path.mkdir(exist_ok=True)
    (repo_path / ".git").mkdir(exist_ok=True)
    repo.create_project("p1", "Demo", str(repo_path))
    repo.create_tasks([
        TaskSpec(id="p1:T1", project_id="p1",
                 title="Implement percent(part, whole) in calc_demo.py",
                 description="x", acceptance_criteria=["ok"]),
        TaskSpec(id="p1:T2", project_id="p1", title="Add tests",
                 description="x", acceptance_criteria=["ok"]),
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


def _seed_calls(repo):
    """One long-model call (12,345/6,789 tokens, cache 6,172, 290300ms)
    plus two short ones (300ms, 45000ms); none carries output text, so
    every 输出开头 is empty."""
    repo.record_call(role="manager", kind="llm", model=LONG_MODEL, status="OK",
                     input_tokens=12345, output_tokens=6789, duration_ms=290300,
                     task_id="p1:T1", project_id="p1", cache_read_tokens=6172)
    repo.record_call(role="manager", kind="llm", model="m/short", status="OK",
                     input_tokens=10, output_tokens=5, duration_ms=300,
                     task_id="p1:T1", project_id="p1")
    repo.record_call(role="manager", kind="llm", model="m/short", status="OK",
                     input_tokens=10, output_tokens=5, duration_ms=45000,
                     task_id="p1:T1", project_id="p1")


def _open_board(tmp_path, seed):
    srv, url = _server(tmp_path, seed)
    pw = sync_playwright().start()
    browser = _launch(pw)
    page = browser.new_page(viewport={"width": 1400, "height": 900})
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(f"{url}/dashboard?token={TOKEN}")
    page.wait_for_selector("#tasks tr", timeout=20000)
    page.wait_for_selector("#calls tr", timeout=20000)
    return srv, pw, browser, page, errors


def _close(srv, pw, browser):
    browser.close()
    pw.stop()
    srv.shutdown()
    srv.server_close()


def test_range_note_is_quiet_grey(tmp_path):
    """4-1: the range note is white with a grey border and grey text —
    not a second blue pill — and sits 16px from the tabs."""
    srv, pw, browser, page, errors = _open_board(tmp_path / "pill", _seed_calls)
    try:
        m = page.evaluate("""() => {
          const probe = (prop, c) => { const s = document.createElement('span');
            s.style[prop] = c; document.body.appendChild(s);
            const v = getComputedStyle(s)[prop]; s.remove(); return v; };
          const pill = document.querySelector('#callFilter .filter-pill');
          const tabs = document.querySelector('.details-tabs');
          const cp = getComputedStyle(pill);
          const pr = pill.getBoundingClientRect(), tr = tabs.getBoundingClientRect();
          return {text: pill.textContent,
                  bg: cp.backgroundColor, color: cp.color,
                  border: cp.borderTopWidth + ' ' + cp.borderTopStyle,
                  weight: cp.fontWeight,
                  card: probe('backgroundColor', 'var(--card)'),
                  mute: probe('color', 'var(--mute)'),
                  line: probe('borderTopColor', 'var(--line)'),
                  borderColor: cp.borderTopColor,
                  gap: Math.round(pr.left - tr.right)}; }""")
        assert m["text"] == "全部历史 · 用量日志（所有角色）", m
        assert m["bg"] == m["card"], m
        assert m["color"] == m["mute"], m
        assert m["border"] == "1px solid", m
        assert m["borderColor"] == m["line"], m
        assert m["weight"] == "400", m
        assert m["gap"] == 16, m  # 10px bar gap + 6px #callFilter margin
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_call_table_two_tiers(tmp_path):
    """4-2: the call table reads in two tiers — main info (role, status,
    tokens, cost, duration) at the 13.5px table default in body ink;
    auxiliary cells (time, model, cache line, output preview) at 12px
    grey. The task id stays 12px mono, like the task table's id spans.
    成功 stays grey text + green dot."""
    srv, pw, browser, page, errors = _open_board(tmp_path / "tiers", _seed_calls)
    try:
        m = page.evaluate("""() => {
          const probe = c => { const s = document.createElement('span');
            s.style.color = c; document.body.appendChild(s);
            const v = getComputedStyle(s).color; s.remove(); return v; };
          const row = [...document.querySelectorAll('#calls tr')]
            .find(tr => tr.querySelector('.cachepct'));
          const tds = [...row.querySelectorAll('td')];
          const size = e => getComputedStyle(e).fontSize;
          const ok = row.querySelector('.call-ok');
          const dot = row.querySelector('.call-dot');
          const dur = tds[7], out = tds[8];
          return {time: size(tds[0]), role: size(tds[1]),
                  model: size(tds[2]), task: size(tds[3]),
                  status: size(tds[4]), tokens: size(tds[5]),
                  cost: size(tds[6]), dur: size(dur), out: size(out),
                  durColor: getComputedStyle(dur).color,
                  ink: probe('var(--ink)'),
                  cache: size(row.querySelector('.cachepct')),
                  okColor: getComputedStyle(ok).color,
                  mute: probe('var(--mute)'),
                  dotBg: getComputedStyle(dot).backgroundColor,
                  okGreen: probe('var(--ok)')}; }""")
        assert m["time"] == "12px" and m["model"] == "12px", m
        assert m["cache"] == "12px", m
        assert m["task"] == "12px", m  # mono id, unchanged
        assert m["out"] == "12px", m  # preview stays aux-tier grey
        for k in ("role", "status", "tokens", "cost", "dur"):
            assert m[k] == "13.5px", (k, m)
        assert m["durColor"] == m["ink"], m  # duration is main-tier dark
        assert m["okColor"] == m["mute"], m
        assert m["dotBg"] == m["okGreen"], m
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_long_model_middle_ellipsis(tmp_path):
    """4-4: a 170-char model id stays whole in the cell and is truncated
    once by CSS; the full id also stays in the title attribute."""
    srv, pw, browser, page, errors = _open_board(tmp_path / "mid", _seed_calls)
    try:
        m = page.evaluate("""() => {
          const cell = [...document.querySelectorAll('#calls td.modelcol')]
            .find(td => td.title.length > 100);
          return cell ? {text: cell.textContent, title: cell.title} : null; }""")
        assert m is not None, "no long-model cell"
        assert m["title"] == LONG_MODEL, m
        # Full id as text, one CSS ellipsis: no second, mid-string cut.
        assert m["text"] == LONG_MODEL, m
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_empty_output_preview_is_dash(tmp_path):
    """4-5: a call with no output text shows "—" in 输出开头, not a
    blank cell."""
    srv, pw, browser, page, errors = _open_board(tmp_path / "dash", _seed_calls)
    try:
        texts = page.locator("#calls td.outprev").all_inner_texts()
        assert len(texts) == 3, texts
        assert texts == ["—", "—", "—"], texts
        assert not errors
    finally:
        _close(srv, pw, browser)
