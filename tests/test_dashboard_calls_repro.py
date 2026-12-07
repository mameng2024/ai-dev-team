"""Usage-log chain repro (v10.25).

The user reported the board's usage log empty ("暂无记录") while tasks had
run. The chain — model_calls table → /api/calls → dashboard table — is
exercised here end to end with seeded calls across all roles (planning,
both developers, review, one failure), plus the failure case: when
/api/calls fails, the table must say so instead of reading as "no calls
yet".

Same browser convention as tests/test_issues_ui.py: real Chromium if
available, installed Chrome next, skip (not fail) when neither exists.
"""
import json
import shutil
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright

from ai_dev_team.db import Database
from ai_dev_team.domain import TaskSpec
from ai_dev_team.obs import RING
from ai_dev_team.repository import TaskRepository
from ai_dev_team.settings_server import make_handler

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "calls-chain-test"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _launch(p):
    try:
        return p.chromium.launch(headless=True)
    except Exception:  # noqa: BLE001 - try the installed Chrome next
        try:
            return p.chromium.launch(channel="chrome", headless=True)
        except Exception as exc:  # noqa: BLE001 - no browser on this machine
            pytest.skip(f"Chrome/Chromium unavailable: {exc}")


def _server(base):
    """App server with one task and one call per stage, mirroring a real
    run: planning calls carry no task, the developers ran on T1 (one
    unmetered), the reviewer failed T1."""
    base.mkdir(parents=True, exist_ok=True)
    RING.rows.clear()
    cfg = base / "agents.yaml"
    shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)
    db = Database(base / "ui.sqlite3")
    db.initialize()
    repo = TaskRepository(db)
    repo_path = base / "repo"
    repo_path.mkdir(exist_ok=True)
    (repo_path / ".git").mkdir(exist_ok=True)
    repo.create_project("aidt-demo", "Demo", str(repo_path))
    repo.create_task(TaskSpec(id="aidt-demo:T1", project_id="aidt-demo", title="T1",
                             description="x", acceptance_criteria=["ok"]))
    repo.start_run("run-1", "run", project_id="aidt-demo", label="seed")
    repo.add_run_tasks("run-1", ["aidt-demo:T1"])
    repo.finish_run("run-1", "succeeded", 0)
    repo.record_call(role="manager", kind="llm", model="deepseek/deepseek-chat",
                     status="OK", project_id="aidt-demo", task_id=None,
                     input_text="plan", output_text="planned",
                     input_tokens=500, output_tokens=100, duration_ms=400)
    repo.record_call(role="architect", kind="llm", model="deepseek/deepseek-chat",
                     status="OK", project_id="aidt-demo", task_id=None,
                     input_text="plan", output_text="planned",
                     input_tokens=800, output_tokens=200, duration_ms=600)
    repo.record_call(role="developer-a", kind="opencode", model="agnes/agnes-3.0-flash",
                     status="OK", project_id="aidt-demo", task_id="aidt-demo:T1",
                     input_text="in", output_text="out", input_tokens=1200,
                     output_tokens=300, duration_ms=900)
    repo.record_call(role="developer-b", kind="direct", model="agnes/agnes-3.0-flash",
                     status="OK", project_id="aidt-demo", task_id="aidt-demo:T1",
                     input_text="in", output_text="out", input_tokens=0,
                     output_tokens=0, duration_ms=1100)
    repo.record_call(role="reviewer", kind="llm", model="deepseek/deepseek-chat",
                     status="FAILED", project_id="aidt-demo", task_id="aidt-demo:T1",
                     input_text="in", output_text="boom",
                     input_tokens=100, output_tokens=50, duration_ms=1200)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, TOKEN, db.path))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def _get(url, path):
    req = urllib.request.Request(url + path, headers={"X-Token": TOKEN})
    with OPENER.open(req, timeout=5) as r:
        return json.loads(r.read())


def test_calls_api_returns_seeded_rows_for_project(tmp_path):
    srv, url = _server(tmp_path / "api")
    try:
        calls = _get(url, "/api/calls?project=aidt-demo")["calls"]
        roles = {c["role"] for c in calls}
        assert roles == {"manager", "architect", "developer-a", "developer-b",
                         "reviewer"}, roles
        assert len(calls) == 5
        assert _get(url, "/api/calls?project=other")["calls"] == []
    finally:
        srv.shutdown()
        srv.server_close()


def _open_dashboard(page, url):
    page.goto(f"{url}/dashboard?token={TOKEN}&project=aidt-demo")
    page.wait_for_function(
        "document.querySelectorAll('#calls tr').length > 0", timeout=20000)
    page.wait_for_timeout(400)


def test_calls_table_renders_seeded_rows(tmp_path):
    srv, url = _server(tmp_path / "render")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            _open_dashboard(page, url)
            text = page.locator("#calls").inner_text()
            assert "T1" in text
            assert "deepseek-chat" in text
            assert "agnes-3.0-flash" in text
            assert "失败" in text
            assert "（规划/验收）" in text
            assert "暂无记录" not in text
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_calls_table_shows_load_failure(tmp_path):
    srv, url = _server(tmp_path / "fail")
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.route("**/api/calls*", lambda route: route.abort())
            _open_dashboard(page, url)
            text = page.locator("#calls").inner_text()
            assert "用量日志加载失败" in text
            assert "暂无记录" not in text
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
