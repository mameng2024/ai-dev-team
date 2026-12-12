"""v10.44: dashboard group (Fable P1 5-3, 5-4, 5-5, 5-6, 5-7, 5-9, 5-10, 5-11).

Same browser convention as tests/test_v1043.py: real Chromium if
available, installed Chrome next, skip (not fail) when neither exists.

_server builds two dependency-free tasks (both READY) and run-1 (label
"seed"); the repo is constructed with run_id="run-1" so seeded usage
rows are tagged to the run — the board API filters usage by the
selected run, and untagged rows never appear. State machine note:
REWORK only goes back to READY, never straight to ASSIGNED, so the
rework seed walks tasks back through READY.
"""
import re
import shutil
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright

from ai_dev_team.agents.planning import ProjectPlan
from ai_dev_team.db import Database
from ai_dev_team.domain import ReviewResult, TaskSpec, TaskStatus
from ai_dev_team.repository import TaskRepository
from ai_dev_team.settings_server import make_handler

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "v1044-test"
LONG_MODEL = "usage/model-" + "x" * 158  # 170 chars
CALL_WIDTHS = [104, 172, 148, 104, 84, 150, 88, 84, 230]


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
    plus two short ones (300ms, 45000ms); usage row for the usage tab."""
    repo.record_call(role="manager", kind="llm", model=LONG_MODEL, status="OK",
                     input_tokens=12345, output_tokens=6789, duration_ms=290300,
                     task_id="p1:T1", project_id="p1", cache_read_tokens=6172)
    repo.record_call(role="manager", kind="llm", model="m/short", status="OK",
                     input_tokens=10, output_tokens=5, duration_ms=300,
                     task_id="p1:T1", project_id="p1")
    repo.record_call(role="manager", kind="llm", model="m/short", status="OK",
                     input_tokens=10, output_tokens=5, duration_ms=45000,
                     task_id="p1:T1", project_id="p1")
    repo.record_usage("usage/model", 12345, 6789, "OK", cache_read_tokens=6172)


def _seed_second_run_yunxing(repo):
    """A second run whose label is the bare kind "运行" — the kind must
    not be repeated next to 最近一次运行 / in the run switch."""
    repo.start_run("run-2", "run", project_id="p1", label="运行")
    repo.add_run_tasks("run-2", ["p1:T1", "p1:T2"])
    repo.finish_run("run-2", "succeeded", 0)


def _walk(repo, tid, *states):
    for st in states:
        repo.transition(tid, st)


def _seed_pass_100(repo):
    _walk(repo, "p1:T1", TaskStatus.ASSIGNED, TaskStatus.RUNNING,
          TaskStatus.TESTING, TaskStatus.REVIEWING)
    repo.apply_review(ReviewResult(task_id="p1:T1", verdict="PASS", score=100,
                                   reviewer_model="m/reviewer"))


def _seed_rework_mixed(repo):
    # T1 fails tests: TESTING -> REWORK -> READY, keeps the rework note
    # and stays incomplete, so its 最近返工 row must show.
    _walk(repo, "p1:T1", TaskStatus.ASSIGNED, TaskStatus.RUNNING,
          TaskStatus.TESTING)
    repo.fail_tests("p1:T1", ["测试 test_percent 未通过：3/4 不等于 0.75"])
    # T2 is sent back once, then walks the whole pipeline to COMPLETED:
    # its note must NOT show any more.
    _walk(repo, "p1:T2", TaskStatus.ASSIGNED, TaskStatus.RUNNING,
          TaskStatus.TESTING, TaskStatus.REVIEWING)
    repo.apply_review(ReviewResult(task_id="p1:T2", verdict="REWORK", score=40,
                                   required_fixes=["把除数判断修一下"],
                                   reviewer_model="m/reviewer"))
    _walk(repo, "p1:T2", TaskStatus.ASSIGNED, TaskStatus.RUNNING,
          TaskStatus.TESTING, TaskStatus.REVIEWING)
    repo.apply_review(ReviewResult(task_id="p1:T2", verdict="PASS", score=100,
                                   reviewer_model="m/reviewer"))
    # record_merge moves MERGE_QUEUED -> MERGED -> COMPLETED (rule 6).
    repo.record_merge("p1:T2", "abc1234")


def _open_board(tmp_path, seed, embed=False):
    srv, url = _server(tmp_path, seed)
    pw = sync_playwright().start()
    browser = _launch(pw)
    page = browser.new_page(viewport={"width": 1400, "height": 900})
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(f"{url}/dashboard?token={TOKEN}" + ("&embed=1" if embed else ""))
    page.wait_for_selector("#tasks tr", timeout=20000)
    return srv, pw, browser, page, errors


def _close(srv, pw, browser):
    browser.close()
    pw.stop()
    srv.shutdown()
    srv.server_close()


def test_calls_table_fixed_column_widths(tmp_path):
    """5-3: fixed layout, declared column widths, long model ellipsised
    instead of squeezing the rest of the table.

    v10.47, Fable 4-4: the long id is now cut in JS (first 15 + "…" +
    last 13), so the CSS ellipsis no longer engages — the old
    scrollWidth > clientWidth probe is replaced by the truncated form
    itself, with the full id in the title. The column widths above
    still prove the table does not stretch.
    """
    srv, pw, browser, page, errors = _open_board(tmp_path / "w", _seed_calls)
    try:
        page.wait_for_selector("#calls tr", timeout=20000)
        widths = page.evaluate(
            "() => [...document.querySelectorAll('#pane-calls thead th')]"
            ".map(th => th.getBoundingClientRect().width)")
        assert len(widths) == 9
        # Global border-box: the declared width already includes the 18px
        # cell padding; the table is 8px wider than the column sum, so the
        # fixed layout spreads ~1px per column.
        for actual, want in zip(widths, CALL_WIDTHS):
            assert abs(actual - want) <= 3, (actual, want, widths)
        assert page.evaluate(
            "() => getComputedStyle(document.querySelector('#pane-calls table'))"
            ".tableLayout") == "fixed"
        cell = page.evaluate("""() => {
          const cell = [...document.querySelectorAll('#calls td.modelcol')]
            .find(td => td.title.length > 100);
          return cell ? {text: cell.textContent, title: cell.title,
                         ellipsis: getComputedStyle(cell).textOverflow,
                         nowrap: getComputedStyle(cell).whiteSpace} : null; }""")
        assert cell is not None, "no long-model cell"
        assert cell["title"] == LONG_MODEL, cell
        # The full id is the cell text; CSS truncates the tail once. The old
        # middle-ellipsis then got ellipsized again by CSS, hiding the
        # distinguishing tail behind two ellipses (UI review P1).
        assert cell["text"] == LONG_MODEL, cell
        assert cell["ellipsis"] == "ellipsis" and cell["nowrap"] == "nowrap", cell
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_calls_token_thousands_and_cache_line(tmp_path):
    """5-4: token pair with thousands separators, cache share on its own
    line; same separators in the usage tab."""
    srv, pw, browser, page, errors = _open_board(tmp_path / "tok", _seed_calls)
    try:
        page.wait_for_selector("#calls tr", timeout=20000)
        cell = page.evaluate("""() => {
          const row = [...document.querySelectorAll('#calls tr')]
            .find(tr => tr.textContent.includes('usage/model-'));
          const td = row.querySelectorAll('td')[5];
          return {text: td.textContent,
                  cache: td.querySelector('.cachepct')?.textContent || ''}; }""")
        assert "12,345 / 6,789" in cell["text"], cell
        assert cell["cache"] == "缓存 50%", cell
        page.click("button[data-dtab='usage']")
        page.wait_for_selector("#pane-usage:not([hidden]) #usage tr", timeout=20000)
        usage = page.evaluate("""() => [...document.querySelectorAll('#usage tr')]
          .map(tr => [...tr.querySelectorAll('td')].map(td => td.textContent))""")
        row = [r for r in usage if r and r[0] == "usage/model"]
        assert row, usage
        assert row[0][2] == "12,345" and row[0][3] == "6,789", row
        assert row[0][4] == "50%", row
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_review_pass_weight(tmp_path):
    """5-5: the PASS verdict reads as regular prose (通过 · 100) in the
    ok colour; the 0/3 retry cell is untouched."""
    srv, pw, browser, page, errors = _open_board(tmp_path / "pass", _seed_pass_100)
    try:
        page.wait_for_selector("#tasks span.review-pass", timeout=20000)
        weight = page.evaluate(
            "() => getComputedStyle(document.querySelector('#tasks span.review-pass'))"
            ".fontWeight")
        assert weight == "400", weight
        assert "通过 · 100" in page.locator("#tasks span.review-pass").inner_text()
        row_text = page.evaluate("""() => [...document.querySelectorAll('#tasks tr')]
          .find(tr => tr.textContent.includes('T1')).textContent""")
        assert "0/3" in row_text, row_text
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_embed_header_and_seg_toggle(tmp_path):
    """5-6: embedded in the app shell there is no sticky white bar, and
    the table/cards toggle is the shared segmented control."""
    srv, pw, browser, page, errors = _open_board(tmp_path / "emb", None, embed=True)
    try:
        header = page.evaluate("""() => { const h = document.querySelector('body.embed header');
          const cs = getComputedStyle(h);
          const on = document.querySelector('.seg button.on');
          const chip = document.querySelector('.chip.on') ||
                       document.querySelector('.chip');
          return {position: cs.position, bg: cs.backgroundColor,
                  border: cs.borderBottomWidth,
                  toggleIsSeg: document.querySelector('.viewtoggle')
                    .classList.contains('seg'),
                  segBg: getComputedStyle(on).backgroundColor,
                  chipBg: getComputedStyle(chip).backgroundColor,
                  mainPadTop: getComputedStyle(document.querySelector('main'))
                    .paddingTop}; }""")
        assert header["position"] == "static", header
        assert header["bg"] == "rgba(0, 0, 0, 0)", header
        assert header["border"] == "0px", header
        assert header["toggleIsSeg"], header
        assert header["segBg"] == header["chipBg"], header
        assert header["mainPadTop"] == "16px", header
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_run_kind_label_hidden(tmp_path):
    """5-7: a run whose label is the bare kind "运行" shows no kind next
    to 最近一次运行, in the run bar, or in the run switch."""
    srv, pw, browser, page, errors = _open_board(tmp_path / "kind", _seed_second_run_yunxing)
    try:
        page.wait_for_selector("#runbar .run", timeout=20000)
        # The scope is said once, on the run bar: the table heading is bare.
        hint = page.locator("#runHint").inner_text()
        assert hint == "", hint
        bar = page.locator("#runbar .run").inner_text()
        assert bar.startswith("运行"), bar
        assert "最近一次" in bar, bar
        options = page.evaluate(
            "() => [...document.querySelectorAll('.run-switch option')]"
            ".map(o => o.textContent)")
        assert options, "run switch must list both runs"
        assert not any("运行" in o for o in options), options
        assert re.search(r"^\d{2}/\d{2} \d{2}:\d{2} · 完成$", options[0]), options
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_rework_row_only_when_incomplete(tmp_path):
    """5-9: the 最近返工 row shows while the task is incomplete (table
    and cards) and disappears once the task is COMPLETED."""
    srv, pw, browser, page, errors = _open_board(tmp_path / "rw", _seed_rework_mixed)
    try:
        page.wait_for_selector("#tasks tr", timeout=20000)
        rows = page.evaluate("""() => [...document.querySelectorAll('#tasks tr')]
          .map(tr => tr.textContent)""")
        t1 = next(r for r in rows if "T1" in r)
        t2 = next(r for r in rows if "T2" in r)
        assert "最近返工：" in t1, t1
        assert "最近返工：" not in t2, t2
        page.click("#viewCards")
        page.wait_for_selector("#cardView .taskcard", timeout=20000)
        assert page.locator(
            'details[data-det-key="card:p1:T1:rework"]').count() == 1
        assert page.locator(
            'details[data-det-key="card:p1:T2:rework"]').count() == 0
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_zero_chips_muted(tmp_path):
    """5-10: a zero count reads quiet — muted colour, weight 400 — while
    a non-zero count stays a headline number."""
    srv, pw, browser, page, errors = _open_board(tmp_path / "zero", None)
    try:
        chips = page.evaluate("""() => [...document.querySelectorAll('#counts .chip')]
          .map(c => ({num: c.querySelector('b').textContent,
                      zero: c.classList.contains('zero'),
                      weight: getComputedStyle(c.querySelector('b')).fontWeight,
                      color: getComputedStyle(c.querySelector('b')).color,
                      mute: getComputedStyle(c.querySelector('span')).color}))""")
        assert chips, "no chips rendered"
        for c in chips:
            if c["num"] == "0":
                assert c["zero"], c
                assert c["weight"] == "400", c
                assert c["color"] == c["mute"], c
            else:
                assert not c["zero"], c
                assert c["weight"] == "700", c
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_duration_format(tmp_path):
    """5-11: durations read 300 ms / 45 秒 / 4 分 50 秒 — same shape as
    the run page's flowSecs."""
    srv, pw, browser, page, errors = _open_board(tmp_path / "dur", _seed_calls)
    try:
        page.wait_for_selector("#calls tr", timeout=20000)
        durs = page.evaluate("""() => [...document.querySelectorAll('#calls tr')]
          .map(tr => tr.querySelectorAll('td')[7].textContent.trim())""")
        assert "300 ms" in durs, durs
        assert "45 秒" in durs, durs
        assert "4 分 50 秒" in durs, durs
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_static_markers():
    """Static markers: runKindLabel is defined once and used at all three
    call sites; the fixed column widths and the new secs() shape are in
    the sources."""
    js = (ROOT / "src" / "ai_dev_team" / "dashboard.js").read_text(encoding="utf-8")
    css = (ROOT / "src" / "ai_dev_team" / "dashboard.css").read_text(encoding="utf-8")
    assert js.count("runKindLabel(") >= 2  # definition + the run switch
    assert "function runKindLabel(r)" in js
    assert "table-layout: fixed" in css
    for i, w in enumerate(CALL_WIDTHS, 1):
        assert f"#pane-calls th:nth-child({i}) {{ width: {w}px; }}" in css
    assert "Math.floor(s/60)} 分 ${s%60} 秒" in js
    assert ".chip.zero b" in css and ".cachepct" in css
