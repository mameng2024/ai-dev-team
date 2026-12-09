"""v10.43: run/error display — the Manager ran 8m35s and failed with a
403, and the user could not see it anywhere useful:

1. Run page auto-scrolls to the top while running: forced re-renders
   (draft appearing, plan approved) rebuilt #detail without restoring
   the .mid scroll position, so the page jumped to the top mid-read.
2. The run page never showed the Manager had errored: after a failed
   call the card read "空闲".
3. The board showed the Manager call as failed but not why: the calls
   table only carried the raw output preview.
4. The raw litellm error is unreadable: it is now summarised to one
   line (model, HTTP status, reason, reset window) plus a next action.
5. A long call showed no retry progress: the card now shows elapsed
   time and, when there were transient retries, how many.

Same browser convention as tests/test_v1042.py: real Chromium if
available, installed Chrome next, skip (not fail) when neither exists.
"""
import json
import re
import shutil
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright

from ai_dev_team.agents.planning import ProjectPlan
from ai_dev_team.db import Database
from ai_dev_team.domain import TaskSpec, TaskStatus
from ai_dev_team.flow import flow_state
from ai_dev_team.llm_errors import summarize_llm_error
from ai_dev_team.repository import TaskRepository
from ai_dev_team.settings_server import make_handler

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "v1043-test"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

RAW_403 = ("ServiceUnavailableError: litellm.ServiceUnavailableError: "
           "ServiceUnavailableError: OpenAIException - "
           "[antigravity/gemini-4-hydrogen-high] [403]: "
           "HTTP 403 (reset after 1m 57s)")


# ---------- 4. error summariser ----------

def test_summarize_403_antigravity():
    """The exact error the user hit: model, status, reset window and the
    9router/Antigravity next action, all from the raw text."""
    s = summarize_llm_error(RAW_403)
    assert s is not None
    assert s["model"] == "antigravity/gemini-4-hydrogen-high"
    assert s["http_status"] == 403
    assert s["reset_s"] == 117
    assert "HTTP 403" in s["summary"]
    assert "1 分 57 秒" in s["summary"]
    assert "9router" in s["action"] and "Antigravity" in s["action"]


def test_summarize_truncated_input_still_finds_model_and_status():
    """The calls table only keeps the first 160 chars of the output; the
    summary must still work when the reset window is cut off — and must
    not invent one."""
    s = summarize_llm_error(RAW_403[:160])
    assert s is not None
    assert s["model"] == "antigravity/gemini-4-hydrogen-high"
    assert s["http_status"] == 403
    assert s["reset_s"] is None
    assert "后可重试" not in s["summary"]


def test_summarize_rate_limit_by_name():
    """RateLimitError with no status code in the text still reads as a
    429 (the SDK only raises it for 429s)."""
    s = summarize_llm_error("RateLimitError: 429 Too Many Requests")
    assert s is not None
    assert s["http_status"] == 429
    assert "限流" in s["summary"]
    assert "等重置窗口后重试" in s["action"]


def test_summarize_503_and_timeout():
    s = summarize_llm_error("InternalServerError: 503 Service Unavailable")
    assert s is not None and s["http_status"] == 503
    assert "暂不可用" in s["summary"]
    s = summarize_llm_error("litellm.Timeout: request timed out after 180s")
    assert s is not None and "超时" in s["summary"]


def test_summarize_403_other_provider_has_no_antigravity_action():
    """The Antigravity action is scoped to ag/ models; a 403 elsewhere
    must not point at the 9router console."""
    s = summarize_llm_error("OpenAIException - [openai/gpt-5] [403]: HTTP 403 Forbidden")
    assert s is not None and s["http_status"] == 403
    assert "Antigravity" not in s["action"]


def test_summarize_unknown_returns_none():
    assert summarize_llm_error("some plain text without any error markers") is None
    assert summarize_llm_error("") is None
    assert summarize_llm_error(None) is None


# ---------- 2/5. flow payload: error summary + retry count ----------

def test_flow_last_done_carries_error_summary(repo):
    repo.record_call(role="manager", kind="llm",
                     model="antigravity/gemini-4-hydrogen-high", status="ERROR",
                     output_text=RAW_403, duration_ms=515000, project_id="p1")
    done = flow_state(repo.db.path, "p1")["roles"]["manager"]["last_done"]
    assert done["status"] == "ERROR"
    assert done["error_summary"] is not None
    assert done["error_summary"]["http_status"] == 403
    assert "1 分 57 秒" in done["error_summary"]["summary"]
    assert "9router" in done["error_summary"]["action"]


def test_flow_ok_call_has_no_error_summary(repo):
    repo.record_call(role="manager", kind="llm", model="m", status="OK",
                     output_text="{}", project_id="p1")
    done = flow_state(repo.db.path, "p1")["roles"]["manager"]["last_done"]
    assert done["status"] == "OK" and done["error_summary"] is None


def test_flow_thinking_carries_retry_count(repo):
    repo.start_call(role="manager", kind="llm",
                    model="antigravity/gemini-4-hydrogen-high", project_id="p1")
    for _ in range(2):
        repo.record_usage("antigravity/gemini-4-hydrogen-high", 0, 0, "RETRY",
                          task_id=None)
    mgr = flow_state(repo.db.path, "p1")["roles"]["manager"]
    assert mgr["thinking"] is True
    assert mgr["retries"] == 2


def test_flow_thinking_without_retries_has_no_count(repo):
    repo.start_call(role="manager", kind="llm", model="m", project_id="p1")
    mgr = flow_state(repo.db.path, "p1")["roles"]["manager"]
    assert mgr["thinking"] is True
    assert "retries" not in mgr


# ---------- 3. calls API carries the summary ----------

def test_model_calls_row_carries_error_summary(repo):
    repo.record_call(role="manager", kind="llm",
                     model="antigravity/gemini-4-hydrogen-high", status="ERROR",
                     output_text=RAW_403, project_id="p1")
    [row] = repo.model_calls("p1")
    assert row["error_summary"] is not None
    assert row["error_summary"]["http_status"] == 403


def test_calls_api_single_call_carries_error_summary(tmp_path, repo):
    cid = repo.record_call(role="manager", kind="llm",
                           model="antigravity/gemini-4-hydrogen-high",
                           status="ERROR", output_text=RAW_403, project_id="p1")
    cfg = tmp_path / "agents.yaml"
    shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, "tk", repo.db.path))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        req = urllib.request.Request(base + f"/api/calls/{cid}",
                                     headers={"X-Token": "tk"})
        with OPENER.open(req, timeout=5) as r:
            call = json.loads(r.read())
        assert call["error_summary"]["http_status"] == 403
        req = urllib.request.Request(base + "/api/calls?project=p1",
                                     headers={"X-Token": "tk"})
        with OPENER.open(req, timeout=5) as r:
            rows = json.loads(r.read())["calls"]
        assert rows[0]["error_summary"]["http_status"] == 403
    finally:
        srv.shutdown()
        srv.server_close()


# ---------- browser tests ----------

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


def _seed_running_manager_with_retries(repo):
    repo.start_call(role="manager", kind="llm",
                    model="antigravity/gemini-4-hydrogen-high", project_id="p1")
    for _ in range(2):
        repo.record_usage("antigravity/gemini-4-hydrogen-high", 0, 0, "RETRY",
                          task_id=None)


def _open_run(page, url):
    page.goto(f"{url}/?token={TOKEN}")
    page.wait_for_selector("#flow .agent", timeout=20000)


@pytest.mark.parametrize("wide", [False, True])
def test_run_page_keeps_reading_position_on_forced_render(tmp_path, wide):
    """1: a forced re-render (draft appearing, plan approved) rebuilt
    #detail from scratch, destroying the browser's own scroll anchor:
    the draft panel adds ~230px above the viewport, so the card the user
    was reading slid down by that much even though scrollTop was kept.
    The render must put the same content back under the viewport. The
    scroller is #runView on narrow layouts (<=1100px, .mid is
    overflow:visible) and .mid on wide ones — both are covered."""
    srv, url = _server(tmp_path / ("scroll-wide" if wide else "scroll"))
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            vp = ({"width": 1400, "height": 500} if wide
                  else {"width": 900, "height": 360})
            scroller = ".mid" if wide else "#runView"
            page = browser.new_page(viewport=vp)
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_run(page, url)
            page.wait_for_function(
                "() => [...document.querySelectorAll('#detail .card h3')]"
                ".some(h => h.textContent.includes('② 开发'))",
                timeout=20000)
            measure = f"""() => {{
              const m = document.querySelector("{scroller}");
              const card = [...document.querySelectorAll('#detail .card h3')]
                .find(h => h.textContent.includes('② 开发'))?.closest('.card');
              return {{st: m.scrollTop,
                       off: Math.round(card.getBoundingClientRect().top
                                       - m.getBoundingClientRect().top)}}; }}"""
            page.evaluate(f"document.querySelector('{scroller}').scrollTop = 99999")
            before = page.evaluate(measure)
            assert before["st"] > 100, f"run page not scrollable: {before}"
            # Draft appears: the force-render path loadDraft takes when the
            # plan lands (and the same path approve/discard take).
            page.evaluate("""() => {
              draftState = {summary: 's', request: 'r',
                            tasks: [{id: 'p1:T9', title: 't9', dependencies: []}]};
              renderAll(true); }""")
            after = page.evaluate(measure)
            assert abs(after["off"] - before["off"]) <= 2, (
                f"reading position lost when the draft appeared: "
                f"{before} -> {after}")
            # Draft goes away again (approved or discarded).
            page.evaluate("() => { draftState = null; renderAll(true); }")
            gone = page.evaluate(measure)
            assert abs(gone["off"] - before["off"]) <= 2, (
                f"reading position lost when the draft went away: "
                f"{before} -> {gone}")
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_manager_card_shows_error_summary(tmp_path):
    """2+4: after a failed Manager call the card reads 出错 (not 空闲)
    and shows the one-liner under the model line."""
    srv, url = _server(tmp_path / "errcard", _seed_failed_manager)
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_run(page, url)
            page.wait_for_selector("#ag-manager .err-line", timeout=20000)
            assert page.locator("#ag-manager .state").inner_text() == "出错"
            line = page.locator("#ag-manager .err-line").inner_text()
            assert "HTTP 403" in line and "1 分 57 秒" in line, line
            action = page.locator("#ag-manager .err-action").inner_text()
            assert "9router" in action and "Antigravity" in action, action
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_manager_inspector_shows_error_summary(tmp_path):
    """2+4 (inspector): opening the Manager shows the reason and the
    next action, not just 上次未成功."""
    srv, url = _server(tmp_path / "insp", _seed_failed_manager)
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_run(page, url)
            page.wait_for_selector("#ag-manager .err-line", timeout=20000)
            page.click("#ag-manager")
            page.wait_for_selector("#inspectorCard .insp-err", timeout=20000)
            text = page.locator("#inspectorCard").inner_text()
            assert "出错原因" in text and "HTTP 403" in text, text
            assert "建议" in text and "9router" in text, text
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_manager_card_shows_retry_count_while_running(tmp_path):
    """5: while the Manager call is in flight the card shows elapsed
    time and how many transient retries it has already burned."""
    srv, url = _server(tmp_path / "retry", _seed_running_manager_with_retries)
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_run(page, url)
            page.wait_for_function(
                "document.querySelector('#ag-manager .state').textContent"
                ".includes('已重试 2 次')", timeout=20000)
            state = page.locator("#ag-manager .state").inner_text()
            assert state.startswith("工作中"), state
            assert re.search(r"工作中 \d+ 秒 · 已重试 2 次", state), state
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_board_call_row_shows_error_summary(tmp_path):
    """3: on the board, the failed Manager call row leads with the
    one-liner instead of the raw output preview."""
    srv, url = _server(tmp_path / "board", _seed_failed_manager)
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"{url}/dashboard?token={TOKEN}")
            page.wait_for_selector("#calls tr", timeout=20000)
            page.wait_for_selector("#calls .call-err", timeout=20000)
            row = page.locator("#calls tr", has_text="经理").first
            assert "HTTP 403" in row.inner_text(), row.inner_text()
            assert "1 分 57 秒" in row.inner_text(), row.inner_text()
            assert "9router" in row.inner_text(), row.inner_text()
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
