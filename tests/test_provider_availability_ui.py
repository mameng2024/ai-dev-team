"""Provider-down greying + Manager-model-failed approve gating (v10.22).

Same browser convention as tests/test_ui_smoke.py: real Chromium if
available, installed Chrome next, skip (not fail) when neither exists.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright

from ai_dev_team.acceptance import AcceptanceReport
from ai_dev_team.agents.planning import AcceptanceCheck, ProjectPlan
from ai_dev_team.db import Database
from ai_dev_team.domain import TaskSpec
from ai_dev_team.repository import TaskRepository
from ai_dev_team.settings_server import make_handler

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "test-token-123"


def _launch(p):
    try:
        return p.chromium.launch(headless=True)
    except Exception:  # noqa: BLE001 - try the installed Chrome next
        try:
            return p.chromium.launch(channel="chrome", headless=True)
        except Exception as exc:  # noqa: BLE001 - no browser on this machine
            pytest.skip(f"Chrome/Chromium unavailable: {exc}")


class _StubModels(BaseHTTPRequestHandler):
    """A provider whose /models answers: the "up" side of the test."""

    def do_GET(self):
        body = json.dumps({"data": [{"id": "stub-model"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def _stub_server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _StubModels)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _write_config(base, stub_port):
    cfg = base / "agents.yaml"
    cfg.write_text(f"""defaults:
  timeout_s: 180
  max_retries: 3
  max_concurrency: 2
  lease_seconds: 900
providers:
  deadprov:
    api_key_env: DEAD_KEY
    api_base: http://127.0.0.1:1/v1
  stubprov:
    api_key_env: STUB_KEY
    api_base: http://127.0.0.1:{stub_port}/v1
agents:
  manager:
    role: MANAGER
    provider: deadprov
    model: deadprov/manager-model
    reasoning: medium
    fallbacks: []
  architect:
    role: ARCHITECT
    provider: stubprov
    model: stubprov/arch-model
    reasoning: medium
    fallbacks: []
  developer-a:
    role: DEVELOPER
    provider: deadprov
    model: deadprov/dev-model
    reasoning: medium
    fallbacks: []
    executor: direct
  developer-b:
    role: DEVELOPER
    provider: stubprov
    model: stubprov/dev-model
    reasoning: medium
    fallbacks: []
    executor: direct
  reviewer:
    role: REVIEWER
    provider: stubprov
    model: stubprov/rev-model
    reasoning: medium
    fallbacks: []
""", encoding="utf-8")
    return cfg


def _server(base, *, completed=True, seed_model_down=False):
    """App server with a saved plan; the task is COMPLETED or still READY.

    No TEST_REPORT is ever stored, so a completed plan sits in
    NEEDS_MANAGER_CHECK with needs_reverify set. With seed_model_down, a
    GAPS Manager report with manager_model_ok=False is stored instead.
    """
    base.mkdir(parents=True, exist_ok=True)
    stub = _stub_server()
    cfg = _write_config(base, stub.server_port)
    db = Database(base / "ui.sqlite3")
    db.initialize()
    repo = TaskRepository(db)
    repo_path = base / "repo"
    repo_path.mkdir(exist_ok=True)
    (repo_path / ".git").mkdir(exist_ok=True)
    repo.create_project("p1", "Demo", str(repo_path))
    repo.create_task(TaskSpec(id="p1:T1", project_id="p1", title="Smoke card",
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
    if seed_model_down:
        report = AcceptanceReport(
            verdict="GAPS", criteria=[], tests_passed=True, test_summary="",
            checks=[], summary="Manager model unavailable; only the program checks were judged.",
            follow_ups=[("Manager 模型没有响应（all models failed）：请先充值或更换 Manager 模型，"
                        "再重新做 Manager 验收。")],
            human_focus=[], screenshots=[], manager_model_ok=False)
        repo.add_acceptance("p1", repo.latest_plan("p1")["id"], "MANAGER", "GAPS",
                            report.model_dump(), integration_sha=None)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, TOKEN, db.path))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, stub, f"http://127.0.0.1:{srv.server_port}"


def test_provider_down_greys_card_and_disables_start(tmp_path, monkeypatch):
    # Keys must exist or the probe answers no_key without touching the
    # network; localhost must bypass any egress proxy in the environment.
    monkeypatch.setenv("DEAD_KEY", "x")
    monkeypatch.setenv("STUB_KEY", "y")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    srv, stub, url = _server(tmp_path / "down")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"{url}/?token={TOKEN}")
            page.wait_for_selector("#detail .card")
            # Flow poll (1.5s) + probe round: deadprov is connection-refused,
            # stubprov answers /models.
            page.wait_for_selector("#ag-manager.unavail", timeout=30000)
            assert "不可用：deadprov 未连接" in \
                page.locator("#ag-manager .unavail-note").inner_text()
            assert page.locator("#ag-architect.unavail").count() == 0
            assert page.locator("#ag-developer-b.unavail").count() == 0
            assert page.locator("#ag-developer-a.unavail").count() == 1
            start = page.locator("#acceptCard button:has-text('开始 Manager 验收')")
            assert start.is_disabled()
            assert "Manager 不可用" in (start.get_attribute("title") or "")
            # Reverify only runs pytest, so it stays available.
            assert page.locator("#acceptCard button:has-text('重新验证')").is_enabled()
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
        stub.shutdown()
        stub.server_close()


def test_router_down_checks_summary_is_a_link(tmp_path, monkeypatch):
    # Opus ②-1: a down router appears in the checks list as one amber
    # summary row ("deadprov 未连接") with only "→ 查看" as the link that
    # scrolls to the router card; the red flag lives only on the card's
    # own status line. v10.47, Fable 3-4: the whole row used to be one
    # link, so the body text rendered blue like a link.
    monkeypatch.setenv("DEAD_KEY", "x")
    monkeypatch.setenv("STUB_KEY", "y")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    srv, stub, url = _server(tmp_path / "downlink")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"{url}/settings?token={TOKEN}")
            page.wait_for_selector("#router-card-deadprov", timeout=20000)
            page.wait_for_selector("#router-card-deadprov span.err", timeout=30000)
            page.wait_for_selector(
                "#checks li a[href='#router-card-deadprov']", timeout=30000)
            link = page.locator("#checks li a[href='#router-card-deadprov']")
            assert link.count() == 1
            assert link.inner_text() == "→ 查看"
            li = link.locator("xpath=ancestor::li[1]")
            body = page.evaluate(
                "() => { const li = document.querySelector("
                "\"#checks li a[href='#router-card-deadprov']\").closest('li');"
                # v10.49: the badge has its own mark column; the body is the
                # text column's own text nodes.
                " const body = li.querySelector('.check-text') || li;"
                " return [...body.childNodes]"
                " .filter(n => n.nodeType === Node.TEXT_NODE)"
                " .map(n => n.textContent).join('').trim(); }")
            assert body == "deadprov 未连接", body
            assert "err" not in (li.get_attribute("class") or "")
            assert page.locator("#checks li.err", has_text="deadprov").count() == 0
            # The link scrolls the router card into view.
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(300)
            link.click()
            page.wait_for_timeout(600)
            top = page.evaluate(
                "() => document.getElementById('router-card-deadprov')"
                ".getBoundingClientRect().top")
            # scrollIntoView lands the card top at the viewport edge; allow
            # a couple of pixels of sub-pixel rounding either way.
            assert -2 <= top < page.viewport_size["height"], top
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
        stub.shutdown()
        stub.server_close()


def test_approve_disabled_when_manager_model_failed(tmp_path, monkeypatch):
    monkeypatch.setenv("DEAD_KEY", "x")
    monkeypatch.setenv("STUB_KEY", "y")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    srv, stub, url = _server(tmp_path / "modeldown", seed_model_down=True)
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"{url}/?token={TOKEN}")
            page.wait_for_selector("#detail .card")
            page.click("button[data-tab='issues']")
            page.wait_for_selector("#issuesWrap .card")
            page.locator("button:has-text('查看验收缺口')").first.click()
            btn = page.locator("#issuesWrap button:has-text('验收通过')")
            page.wait_for_function(
                "() => [...document.querySelectorAll('#issuesWrap button')]"
                ".some(b => b.textContent.includes('验收通过') && b.disabled)",
                timeout=30000)
            assert btn.is_disabled()
            assert "Manager 模型没有响应" in (btn.get_attribute("title") or "")
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
        stub.shutdown()
        stub.server_close()
