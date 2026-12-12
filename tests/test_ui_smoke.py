"""Browser smoke test for the board.

Run with ``uv run pytest tests/test_ui_smoke.py``.  It uses an installed Chrome
(``channel="chrome"``) so no browser download is required; if neither Playwright nor
Chrome is available the test skips instead of failing the backend suite.
"""
import shutil
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright

from ai_dev_team.agents.planning import AcceptanceCheck, ProjectPlan
from ai_dev_team.db import Database
from ai_dev_team.domain import TaskSpec
from ai_dev_team.repository import TaskRepository
from ai_dev_team.settings_server import make_handler

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "ui-smoke-token"


def _launch(p):
    try:
        return p.chromium.launch(headless=True)
    except Exception:  # noqa: BLE001 - try the installed Chrome next
        try:
            return p.chromium.launch(channel="chrome", headless=True)
        except Exception as exc:  # noqa: BLE001 - no browser on this machine
            pytest.skip(f"Chrome/Chromium unavailable: {exc}")


def _server(tmp_path, *, project: bool, plan: bool = False, completed: bool = False,
            hub=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    cfg = tmp_path / "agents.yaml"
    shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)
    db = Database(tmp_path / "ui.sqlite3")
    db.initialize()
    repo = TaskRepository(db)
    if project:
        repo_path = tmp_path / "repo"
        repo_path.mkdir(exist_ok=True)
        (repo_path / ".git").mkdir(exist_ok=True)
        repo.create_project("p1", "Demo", str(repo_path))
        repo.create_task(TaskSpec(id="p1:T1", project_id="p1", title="Smoke card",
                                  description="x", acceptance_criteria=["ok"]))
        repo.start_run("run-1", "run", project_id="p1", label="smoke")
        repo.add_run_tasks("run-1", ["p1:T1"])
        repo.finish_run("run-1", "succeeded", 0)
        if plan:
            saved = ProjectPlan(
                summary="smoke", milestones=[{"name": "m", "goal": "g"}],
                completion_criteria=["ok"],
                acceptance_checks=[AcceptanceCheck(
                    criterion="ok", kind="manual", how_to_verify="look")])
            repo.save_plan("p1", "smoke", saved.model_dump(), ["p1:T1"])
        if completed:
            with repo.db.transaction() as conn:
                conn.execute("UPDATE tasks SET status='COMPLETED' WHERE id='p1:T1'")
    srv = ThreadingHTTPServer(("127.0.0.1", 0),
                              make_handler(cfg, TOKEN, db.path, hub=hub))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


@pytest.fixture
def ui_server(tmp_path):
    srv, url = _server(tmp_path / "ui", project=True)
    try:
        yield url
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.fixture
def empty_ui_server(tmp_path):
    srv, url = _server(tmp_path / "empty", project=False)
    try:
        yield url
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.fixture
def completed_ui_server(tmp_path):
    srv, url = _server(tmp_path / "done", project=True, plan=True, completed=True)
    try:
        yield url
    finally:
        srv.shutdown()
        srv.server_close()


def _button(page, text):
    return page.locator(f"button:has-text('{text}')").first


def test_step_buttons_follow_the_plan_and_task_state(empty_ui_server, ui_server,
                                                     completed_ui_server):
    """1 -> 2 -> 3 -> 4: each button is enabled only when its step is reachable."""
    with sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))

        # No project: the detail pane asks to add one; no step buttons exist.
        page.goto(f"{empty_ui_server}/?token={TOKEN}")
        page.wait_for_selector("#detail .card")
        assert "添加项目后" in page.locator("#detail").inner_text()

        # Project + task, no saved plan: ② is enabled, ③ has nothing to accept yet.
        page.goto(f"{ui_server}/?token={TOKEN}")
        page.wait_for_selector("#detail .card")
        page.wait_for_function(
            "document.getElementById('detail').textContent.includes('2 开发')")
        assert not _button(page, "开始正式开发").is_disabled()
        assert not _button(page, "处理合并队列").is_disabled()
        assert _button(page, "开始 Manager 验收").count() == 0
        assert "还没有保存的规划" in page.locator("#detail").inner_text()

        # Saved plan, task still READY: ③ now explains what is pending, still no button.
        page.goto(f"{completed_ui_server}/?token={TOKEN}")
        page.wait_for_selector("#detail .card")
        page.wait_for_function(
            "document.getElementById('detail').textContent.includes('3 整体验收')")
        # Every task is COMPLETED here, so the acceptance check can start.
        button = _button(page, "开始 Manager 验收")
        assert button.count() == 1 and not button.is_disabled()
        # ④ has no merge target until integration has commits.
        assert "还没有完成合并的任务" in page.locator("#detail").inner_text() or \
            _button(page, "合并到 main").count() == 0
        assert not errors
        browser.close()


def test_plan_completion_unblocks_development_without_an_event(tmp_path):
    from ai_dev_team.event_hub import EventHub

    cfg = tmp_path / "agents.yaml"
    shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)
    db = Database(tmp_path / "ui.sqlite3")
    db.initialize()
    repo = TaskRepository(db)
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    (repo_path / ".git").mkdir()
    repo.create_project("p1", "Demo", str(repo_path))
    repo.create_task(TaskSpec(id="p1:T1", project_id="p1", title="Task", description="x",
                              acceptance_criteria=["ok"]))
    plan = ProjectPlan(summary="smoke", milestones=[{"name": "m", "goal": "g"}],
                       completion_criteria=["ok"])
    repo.save_plan("p1", "smoke", plan.model_dump(), ["p1:T1"])
    repo.promote_ready()

    class Jobs:
        def __init__(self):
            self.jobs = {}
            self.status = "running"
            self.on_finish = None

        def list(self):
            return [{"id": "plan-1", "kind": "plan", "project": "p1", "label": "规划",
                     "status": self.status, "started": time.time()}]
    jobs = Jobs()
    hub = EventHub(db.path, poll_s=0.03)
    hub.start()
    jobs.on_finish = lambda: hub.publish({"id": 0, "project_id": None, "task_id": None,
                                          "event_type": "JOB_FINISHED", "created_at": "",
                                          "payload": {}})
    srv = ThreadingHTTPServer(("127.0.0.1", 0),
                              make_handler(cfg, TOKEN, db.path, jobs=jobs, hub=hub))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{srv.server_port}/?token={TOKEN}")
            button = _button(page, "开始正式开发")
            assert button.is_disabled()
            jobs.status = "succeeded"
            jobs.on_finish()  # The real server emits this after process exit.
            page.wait_for_function(
                "!document.querySelector('#detail button').disabled && "
                "[...document.querySelectorAll('#detail button')].some(b => "
                "b.textContent.includes('开始正式开发') && !b.disabled)", timeout=6000)
            browser.close()
    finally:
        hub.close()
        srv.shutdown()
        srv.server_close()


def test_display_mode_switches_and_persists(ui_server):
    with sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(color_scheme="dark")
        page.goto(f"{ui_server}/dashboard?token={TOKEN}")
        page.wait_for_selector("#themeMode")

        page.select_option("#themeMode", "dark")
        assert page.evaluate("document.documentElement.dataset.theme") == "dark"
        # --bg dark is #0b0c0f (rgb 11,12,15) — the surface the review
        # rebalanced; the pin tracks the token.
        assert page.evaluate("getComputedStyle(document.body).backgroundColor") == "rgb(11, 12, 15)"

        page.reload()
        page.wait_for_selector("#themeMode")
        assert page.locator("#themeMode").input_value() == "dark"
        assert page.evaluate("document.documentElement.dataset.theme") == "dark"

        # An explicit light choice must win even when the OS is dark.
        page.select_option("#themeMode", "light")
        assert page.evaluate("document.documentElement.dataset.theme") == "light"
        # --bg light is #edecea (rgb 237,236,234).
        assert page.evaluate("getComputedStyle(document.body).backgroundColor") == "rgb(237, 236, 234)"

        # system follows the OS in both directions.
        page.select_option("#themeMode", "system")
        assert page.evaluate("document.documentElement.dataset.theme") == "dark"
        page.emulate_media(color_scheme="light")
        page.wait_for_function("document.documentElement.dataset.theme === 'light'")
        assert page.evaluate("document.documentElement.dataset.theme") == "light"

        page.goto(f"{ui_server}/settings?token={TOKEN}")
        page.wait_for_selector("#themeMode")
        assert page.locator("#themeMode").input_value() == "system"
        assert page.evaluate("document.documentElement.dataset.theme") == "light"
        browser.close()


def test_app_dialog_focus_trap_and_escape(ui_server):
    with sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(f"{ui_server}/?token={TOKEN}")
        page.evaluate("document.getElementById('quit').focus()")
        page.evaluate("""() => { const m=document.getElementById('diffMask');
            m.hidden=false; diffRelease=trapFocus(m, closeDiff); }""")
        assert page.evaluate("document.activeElement.id") == "diffClose"
        page.keyboard.press("Tab")
        page.keyboard.press("Tab")  # second Tab wraps back inside the dialog
        assert page.evaluate(
            "document.getElementById('diffMask').contains(document.activeElement)")
        page.keyboard.press("Escape")
        assert page.evaluate("document.getElementById('diffMask').hidden")
        assert page.evaluate("document.activeElement.id") == "quit"
        assert not errors
        browser.close()


def test_dashboard_cards_mobile_and_keyboard(ui_server):
    with sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 390, "height": 844})
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(f"{ui_server}/dashboard?token={TOKEN}")
        page.wait_for_selector("#cardView .taskcard")
        assert page.locator("#cardView").is_visible()
        assert page.locator("#counts button").count() == 6
        assert page.locator(".chips").evaluate("el => getComputedStyle(el).display") == "grid"
        assert page.locator("#viewCards").get_attribute("aria-pressed") == "true"
        ready_filter = page.locator("#counts button").filter(has_text="就绪")
        ready_filter.click()
        page.wait_for_function("document.querySelectorAll('#tasks tr.click').length === 0")
        ready_filter.click()
        page.wait_for_function("document.querySelectorAll('#tasks tr.click').length === 1")

        page.set_viewport_size({"width": 1280, "height": 900})
        page.click("#viewTable")
        assert page.locator("#viewTable").get_attribute("aria-pressed") == "true"
        assert page.locator("#tableView").is_visible()
        assert page.evaluate(
            "getComputedStyle(document.querySelector('#tasks td')).position") == "sticky"

        row = page.locator("#tasks tr").first
        row.focus()
        page.keyboard.press("Enter")
        page.wait_for_function(
            "document.getElementById('callFilter').textContent.includes('p1:T1')")
        assert not errors
        browser.close()


def test_single_sse_preserved_details_and_responsive_stack(ui_server):
    with sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 900, "height": 800})
        errors = []
        sse_urls = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.on("request", lambda req: sse_urls.append(req.url) if "/api/events/stream" in req.url else None)

        page.goto(f"{ui_server}/?token={TOKEN}")
        page.wait_for_selector("#runView .left")
        # Narrow screen (<1040px) stacks .left and .mid vertically without squeezing.
        stacked = page.evaluate("""() => {
            const l = document.querySelector('#runView .left').getBoundingClientRect();
            const m = document.querySelector('#runView .mid').getBoundingClientRect();
            return m.top >= l.bottom - 1 && document.documentElement.scrollWidth <= window.innerWidth + 1;
        }""")
        assert stacked
        # Embedded board reuses parent's SSE rather than opening a second EventSource.
        page.click("button[data-tab='board']")
        page.wait_for_selector("#boardFrame")
        frame = page.frame_locator("#boardFrame")
        frame.locator("#tasks tr").first.wait_for()
        assert frame.locator("#themeMode").is_hidden()
        assert len(sse_urls) == 1
        assert not errors
        browser.close()


def test_dashboard_preserves_details_and_traps_callbox_focus(tmp_path):
    srv, url = _server(tmp_path / "det", project=True, plan=True, completed=True)
    db = Database(tmp_path / "det" / "ui.sqlite3")
    with db.transaction() as conn:
        conn.execute("UPDATE tasks SET last_error=? WHERE id='p1:T1'", ("E" * 160,))
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"{url}/dashboard?token={TOKEN}")
            det = page.locator("#tasks details[data-det-key='tbl:p1:T1:err']")
            det.wait_for()
            det.locator("summary").click()
            assert det.evaluate("el => el.open") is True
            page.evaluate("() => load()")
            page.wait_for_timeout(150)
            assert page.locator("#tasks details[data-det-key='tbl:p1:T1:err']").evaluate("el => el.open") is True
            page.locator("#tasks tr.click").first.click()
            page.wait_for_function("document.getElementById('callFilter').textContent.includes('p1:T1')")
            page.evaluate("selectRun('missing-run')")
            page.wait_for_function(
                "document.getElementById('callFilter').textContent.includes('全部历史')")
            # Verify openCall modal focus trap with #callIn/#callOut keyboard focusability.
            page.evaluate("""() => {
                document.getElementById('callTitle').textContent = 'test';
                document.getElementById('callIn').textContent = 'in';
                document.getElementById('callOut').textContent = 'out';
                document.getElementById('callBox').classList.add('on');
                document.getElementById('closeCall').focus();
            }""")
            for _ in range(6):
                page.keyboard.press("Tab")
                assert page.evaluate("document.getElementById('callBox').contains(document.activeElement)")
            page.keyboard.press("Escape")
            assert page.evaluate("!document.getElementById('callBox').classList.contains('on')")
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_call_log_keeps_history_across_runs(tmp_path):
    """The call log is a complete project history, not only the selected run."""
    from ai_dev_team.db import Database
    from ai_dev_team.repository import TaskRepository

    base = tmp_path / "calls"
    srv, url = _server(base, project=True)
    db = Database(base / "ui.sqlite3")
    old = TaskRepository(db, run_id="an-older-run")
    old.record_call(role="manager", kind="llm", model="old-manager-model", status="OK",
                    project_id="p1", input_text="PLAN", output_text="PLANNED")
    with db.transaction() as conn:
        conn.execute("UPDATE model_calls SET created_at='2020-01-01 00:00:00' "
                     "WHERE model='old-manager-model'")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            page.goto(f"{url}/dashboard?token={TOKEN}")
            page.wait_for_function(
                "document.getElementById('calls').innerText.includes('经理 Manager')")
            assert "old-manager-model" in page.locator("#calls").inner_text()
            assert "全部历史" in page.locator("#callFilter").inner_text()
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_team_view_polls_without_sse_or_running_job(tmp_path):
    """A CLI run may start while SSE is connected; the team view must still update."""
    from ai_dev_team.db import Database
    from ai_dev_team.event_hub import EventHub
    from ai_dev_team.repository import TaskRepository

    base = tmp_path / "flow"
    hub = EventHub(None)  # an SSE connection that never delivers a data event
    srv, url = _server(base, project=True, hub=hub)
    db = Database(base / "ui.sqlite3")
    repo = TaskRepository(db)
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            page.goto(f"{url}/?token={TOKEN}")
            page.wait_for_selector("#projects .proj")
            page.wait_for_timeout(1200)  # let EventSource connect and sseOpen become true
            repo.start_call(role="architect", kind="llm", model="arch",
                            project_id="p1", input_text="PLAN")
            page.wait_for_function(
                "document.querySelector('#ag-architect .state').innerText.includes('思考中')",
                timeout=6000)
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_project_sync_and_picker_keyboard_navigation(ui_server):
    with sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(f"{ui_server}/?token={TOKEN}")
        page.wait_for_selector("#projects .proj")
        page.click("button[data-tab='board']")
        page.wait_for_selector("#boardFrame")
        frame = page.frame_locator("#boardFrame")
        frame.locator("#project").wait_for()
        frame.locator("#tasks tr").first.wait_for()
        assert frame.locator("#project").input_value() == "p1"

        page.goto(f"{ui_server}/settings?token={TOKEN}")
        page.wait_for_selector("#agents input.model")
        inp = page.locator("#agents input.model").first
        inp.click()
        page.wait_for_selector(".picker .pi[data-val]")
        inp.press("ArrowDown")
        assert page.locator(".picker .pi.active[data-val]").count() == 1
        chosen = page.locator(".picker .pi.active[data-val]").get_attribute("data-val")
        inp.press("Enter")
        assert inp.input_value() == chosen
        assert page.locator(".picker").count() == 0
        assert not errors
        browser.close()


def test_overview_card_data_and_states(empty_ui_server, ui_server):
    """UI03: the 项目总览 card reorganises /api/overview + /api/flow + /api/jobs +
    /api/errors, keeps the four-role state visible on every sub-tab and shows explicit
    empty / unselected / error states."""
    with sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))

        # 1) no project at all: explicit empty state, no crash, no invented data
        page.goto(f"{empty_ui_server}/?token={TOKEN}")
        page.wait_for_function(
            "document.getElementById('ovBody').innerText.includes('还没有登记任何项目')")
        # the four-role summary shows up even with no project (flow loads regardless)
        page.wait_for_function(
            "document.querySelectorAll('#ovFlow .ov-chip[data-role]').length === 4")
        assert "配置问题" in page.locator("#ovBody").inner_text()

        # 2) project present: path, default branch, real counts, four-role chips,
        #    latest run (/api/jobs) and errors (/api/errors) come from the API
        page.goto(f"{ui_server}/?token={TOKEN}")
        page.wait_for_selector("#projects .proj")
        page.wait_for_function(
            "document.querySelectorAll('#ovFlow .ov-chip[data-role]').length === 4")
        ov_text = page.locator("#ovBody").inner_text()
        assert "Demo" in ov_text
        assert "默认分支" in ov_text and "main" in ov_text
        assert "等待依赖 1" in ov_text          # real count from /api/overview
        assert "最近运行" in ov_text and "最近错误" in ov_text
        assert "还没有填" in ov_text            # configuration problem from /api/overview
        # 最近运行 reports the newest run from /api/jobs (none while the job list is empty)
        recent = page.locator("#recentRuns").inner_text()
        assert "还没有运行记录" in recent or "完成" in recent or "失败" in recent
        # the four-role state stays visible on the 运行历史 sub-tab as well
        page.click("#subTabs button[data-subtab='runs']")
        page.wait_for_function(
            "document.getElementById('projectsPanel').style.display === 'none'")
        assert page.locator("#ovFlow .ov-chip[data-role]").count() == 4
        page.click("#subTabs button[data-subtab='projects']")
        assert page.locator("#ovFlow .ov-chip[data-role]").count() == 4

        # 3) /api/overview failing: explicit error state + retry action
        page.route("**/api/overview", lambda route: route.fulfill(
            status=500, content_type="application/json", body='{"error": "boom"}'))
        page.evaluate("loadOverview()")
        page.wait_for_function(
            "document.getElementById('ovBody').innerText.includes('/api/overview 读取失败')")
        assert "boom" in page.locator("#ovBody").inner_text()
        assert page.locator("#ovBody button:has-text('重试')").count() == 1
        assert not errors
        browser.close()


def test_overview_uses_only_approved_endpoints(ui_server):
    """The overview must not introduce a /api/dashboard dependency for 最近运行."""
    with sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page()
        requested = []
        page.on("request", lambda req: requested.append(req.url))
        page.goto(f"{ui_server}/?token={TOKEN}")
        page.wait_for_selector("#projects .proj")
        page.wait_for_function(
            "document.querySelectorAll('#ovFlow .ov-chip[data-role]').length === 4")
        page.wait_for_function(
            "document.getElementById('ovBody').innerText.includes('最近运行')")
        assert not [u for u in requested if "/api/dashboard" in u]
        for path in ("/api/overview", "/api/flow", "/api/jobs", "/api/errors"):
            assert any(path in u for u in requested), path
        browser.close()
