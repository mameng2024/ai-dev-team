"""v10.35: acceptance verifies itself; provider probes stop crying wolf.

A: a command check can run the project's own CLI module (A1); the Manager
gets the full diff + lint + reviewer verdicts + contract results (A2); one
criterion gets one check (A3); the planner prefers command checks for
verifiable criteria (A4).
B: executor pseudo-providers probe through their CLI (B1); a single failed
liveness GET no longer greys a role (B2); the approve-and-run button follows
the same availability (draft gating).
"""
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from ai_dev_team.acceptance import (
    ManagerAcceptance,
    ManagerJudgement,
    run_command_checks,
    unsafe_command,
)
from ai_dev_team.agents.planning import AcceptanceCheck, ProjectPlan
from ai_dev_team.config_service import probe_provider
from ai_dev_team.contract import RequirementContract
from ai_dev_team.domain import TaskSpec
from ai_dev_team.llm import LLMError
from ai_dev_team.worktrees import WorktreeManager, git

PY = sys.executable
ROOT = Path(__file__).resolve().parents[1]
TOKEN = "tk-v1035"


def sh(cwd, *a):
    return git(Path(cwd), *a).stdout.strip()


class FakeLLM:
    def __init__(self, judgement=None, fail=False):
        self.judgement, self.fail, self.calls = judgement, fail, []

    def complete_json(self, agent_id, system, user, schema, task_id=None):
        self.calls.append((agent_id, user))
        if self.fail:
            raise LLMError("all models failed")
        return self.judgement


# ---------------------------------------------------------------- A1: allowlist


@pytest.mark.parametrize("cmd", [
    ["python", "-m", "calc_demo", "percent", "25", "200"],
    ["python", "-m", "pkg.mod"],
    ["python", "-m", "cli"],
])
def test_unsafe_command_allows_repo_module(tmp_path, cmd):
    (tmp_path / "calc_demo.py").write_text("print('x')\n")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("")
    (tmp_path / "cli").mkdir()
    (tmp_path / "cli" / "__main__.py").write_text("")
    assert unsafe_command(cmd, root=tmp_path) is None


@pytest.mark.parametrize("cmd", [
    ["python", "-m", "os"],
    ["python", "-m", "sys"],
    ["python", "-m", "requests"],
    ["python", "-m", "missing_mod"],
    ["python", "-m", "../evil"],
    ["python", "-m", "calc-demo"],
    ["python", "-m", "calc_demo", "../outside"],
    ["python", "-m", "calc_demo", ".env"],
])
def test_unsafe_command_still_refuses_non_repo_modules(tmp_path, cmd):
    (tmp_path / "calc_demo.py").write_text("print('x')\n")
    assert unsafe_command(cmd, root=tmp_path) is not None


def test_unsafe_command_repo_module_needs_root(tmp_path):
    (tmp_path / "calc_demo.py").write_text("print('x')\n")
    # Without a root to resolve against, the old strict rule applies.
    assert unsafe_command(["python", "-m", "calc_demo"], root=None) is not None
    assert unsafe_command(["python", "-m", "pytest", "-q"], root=None) is None


def test_run_command_checks_executes_repo_cli(tmp_path, monkeypatch):
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.setenv("PATH", str(Path(PY).parent) + os.pathsep + os.environ.get("PATH", ""))
    (tmp_path / "calc_demo.py").write_text(
        "import sys\n\n\ndef percent(part, whole):\n"
        "    if whole == 0:\n        raise ValueError('分母不能为0')\n"
        "    return part / whole * 100\n\n\nif __name__ == '__main__':\n"
        "    print(percent(int(sys.argv[2]), int(sys.argv[3])))\n")
    checks = [AcceptanceCheck(criterion="cli prints 12.5", kind="command",
                              command=["python", "-m", "calc_demo", "percent", "25", "200"])]
    out = run_command_checks(tmp_path, checks)
    assert len(out) == 1
    assert out[0].passed and out[0].exit_code == 0
    assert "12.5" in out[0].output_tail


# ---------------------------------------------------------------- A3: dedup


def _plan(checks, criteria):
    return ProjectPlan(summary="s", milestones=[{"name": "m", "goal": "g"}],
                       completion_criteria=criteria, acceptance_checks=checks)


def test_plan_checks_command_wins_over_manual_twin():
    cmd = AcceptanceCheck(criterion="tests pass", kind="command", command=["pytest"])
    man = AcceptanceCheck(criterion="tests pass", kind="manual", how_to_verify="look")
    for ordered in ([man, cmd], [cmd, man]):
        got = _plan(ordered, ["tests pass"]).checks()
        assert [(c.criterion, c.kind) for c in got] == [("tests pass", "command")]
        assert got[0].command == ["pytest"]


def test_plan_checks_still_fill_missing_criteria_as_manual():
    cmd = AcceptanceCheck(criterion="tests pass", kind="command", command=["pytest"])
    kinds = {c.criterion: c.kind
             for c in _plan([cmd], ["tests pass", "looks good"]).checks()}
    assert kinds == {"tests pass": "command", "looks good": "manual"}


# ---------------------------------------------------------------- A2/A5: evidence


@pytest.fixture
def calc_proj(tmp_path, repo, monkeypatch):
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.setenv("PATH", str(Path(PY).parent) + os.pathsep + os.environ.get("PATH", ""))
    project = tmp_path / "CalcDemo"
    (project / "tests").mkdir(parents=True)
    sh(project, "init", "-q", "-b", "main")
    (project / "calc_demo.py").write_text(
        "import sys\n\n\ndef percent(part, whole):\n"
        "    if whole == 0:\n"
        "        raise ValueError('分母不能为0')\n"
        "    return part / whole * 100\n\n\nif __name__ == '__main__':\n"
        "    print(percent(int(sys.argv[2]), int(sys.argv[3])))\n")
    (project / "app.py").write_text("def greet():\n    return 'hi'\n")
    (project / "tests" / "test_app.py").write_text(
        "from app import greet\n\ndef test_greet():\n    assert greet() == 'hi'\n")
    (project / ".ai-dev-team.yaml").write_text(
        f"test_commands:\n  - [{PY!r}, -m, pytest, -q, -p, no:cacheprovider, tests/test_app.py]\n")
    sh(project, "add", ".")
    sh(project, "commit", "-qm", "base")
    with repo.db.transaction() as conn:
        conn.execute("UPDATE projects SET repo_path=? WHERE id='p1'", (str(project),))
    repo.create_tasks([TaskSpec(id="p1:T1", project_id="p1", title="t", description="d",
                                acceptance_criteria=["ok"])])
    wt = WorktreeManager(project, "p1", "main")
    return repo, wt, project


def _save_plan(repo, checks, contract=None):
    plan = ProjectPlan(summary="calc", milestones=[{"name": "m", "goal": "g"}],
                       completion_criteria=[c.criterion for c in checks],
                       acceptance_checks=checks)
    return repo.save_plan("p1", "add percent", plan.model_dump(), ["p1:T1"],
                          contract=contract)


def _complete(repo):
    from ai_dev_team.tester import TestReport

    with repo.db.transaction() as conn:
        conn.execute("UPDATE tasks SET status='COMPLETED' WHERE id='p1:T1'")
    project = repo.get_project("p1")
    r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=project["repo_path"],
                       capture_output=True, text=True, check=False)
    repo.add_artifact("p1:T1", "TEST_REPORT",
                      TestReport(passed=True, scope="full",
                                 commit_sha=r.stdout.strip() or None).model_dump())


def _store_review(repo):
    with repo.db.transaction() as conn:
        conn.execute(
            "INSERT INTO reviews(id,task_id,execution_id,verdict,score,reviewer_model,"
            "findings_json,required_fixes_json) VALUES(?,?,?,?,?,?,?,?)",
            ("r1", "p1:T1", None, "PASS", 95, "stubprov/rev-model",
             json.dumps([{"severity": "minor", "file_path": "calc_demo.py", "line": 3,
                          "description": "docstring missing"}]),
             json.dumps([])))


def test_changes_carries_full_diff_not_just_stat(calc_proj):
    repo, wt, _project = calc_proj
    integ = wt.ensure_integration()
    (integ / "extra.py").write_text("MARKER_FULL_DIFF\n\n\ndef extra():\n    return 42\n")
    sh(integ, "add", "extra.py")
    sh(integ, "commit", "-qm", "add extra")
    changes = ManagerAcceptance(FakeLLM(), repo, wt)._changes()
    assert "extra.py" in changes
    assert "MARKER_FULL_DIFF" in changes  # the body, not just the --stat line
    assert "def extra" in changes


def test_lint_reports_clean_and_violations(calc_proj):
    repo, wt, _project = calc_proj
    ma = ManagerAcceptance(FakeLLM(), repo, wt)
    integ = wt.ensure_integration()
    (integ / "extra.py").write_text("import os\n\n\ndef extra():\n    return 42\n")
    sh(integ, "add", "extra.py")
    sh(integ, "commit", "-qm", "add extra with unused import")
    lint = ma._lint(integ)
    assert "ruff check found problems" in lint and "extra.py" in lint
    (integ / "extra.py").write_text("def extra():\n    return 42\n")
    sh(integ, "add", "extra.py")
    sh(integ, "commit", "-qm", "clean it up")
    assert ma._lint(integ).startswith("ruff check: clean")


def test_review_summary_uses_stored_verdict(calc_proj):
    repo, wt, _project = calc_proj
    _store_review(repo)
    summary = ManagerAcceptance(FakeLLM(), repo, wt)._review_summary("p1", ["p1:T1"])
    assert "PASS (score 95)" in summary
    assert "docstring missing" in summary
    assert "calc_demo.py:3" in summary
    assert "no reviewer verdicts" in ManagerAcceptance(
        FakeLLM(), repo, wt)._review_summary("p1", ["p1:TX"])


def test_calc_demo_acceptance_needs_human_only_for_subjective(calc_proj):
    """A5: everything mechanically checkable is decided by a program; only
    the genuinely subjective criterion still needs a person."""
    repo, wt, _project = calc_proj
    _store_review(repo)
    checks = [
        AcceptanceCheck(criterion="tests pass", kind="command",
                        command=["python", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                 "tests/test_app.py"]),
        AcceptanceCheck(criterion="cli prints 12.5", kind="command",
                        command=["python", "-m", "calc_demo", "percent", "25", "200"]),
        AcceptanceCheck(criterion="no lint errors", kind="command",
                        command=["python", "-m", "ruff", "check", "calc_demo.py"]),
        AcceptanceCheck(criterion="dark mode looks right", kind="manual",
                        how_to_verify="open Settings, switch theme"),
    ]
    contract = RequirementContract(request="add percent",
                                   artifacts=["calc_demo.py"]).model_dump()
    # One committed change on the integration branch, so the Manager's
    # prompt carries a real full diff to judge preservation from.
    integ = wt.ensure_integration()
    text = (integ / "calc_demo.py").read_text()
    (integ / "calc_demo.py").write_text(
        text.replace("def percent(part, whole):\n",
                     'def percent(part, whole):\n'
                     '    """Return part as a percentage of whole."""\n'))
    sh(integ, "add", "calc_demo.py")
    sh(integ, "commit", "-qm", "docstring")
    _save_plan(repo, checks, contract=contract)
    _complete(repo)
    llm = FakeLLM(ManagerJudgement(criteria=[
        {"criterion": c.criterion, "status": "met", "evidence": "checked"}
        for c in checks], summary="all good"))
    report = ManagerAcceptance(llm, repo, wt).run("p1")
    by = {c.criterion: c for c in report.criteria}
    assert by["tests pass"].status == "met" and by["tests pass"].decided_by == "program"
    assert by["cli prints 12.5"].status == "met" and by["cli prints 12.5"].decided_by == "program"
    assert by["no lint errors"].status == "met" and by["no lint errors"].decided_by == "program"
    assert by["dark mode looks right"].status == "needs_human"
    assert report.verdict == "READY_FOR_HUMAN"
    prompt = llm.calls[0][1]
    assert "Full diff:" in prompt and "def percent" in prompt
    assert "ruff check: clean" in prompt
    assert "PASS (score 95)" in prompt
    assert "Requirement contract checks:" in prompt and "calc_demo.py: passed" in prompt


# ---------------------------------------------------------------- B1/B2: probe


@pytest.fixture(autouse=True)
def _clear_probe_state(monkeypatch):
    from ai_dev_team import config_service

    config_service._probe_cache.clear()
    config_service._auto_prices.clear()
    config_service._probe_failure_streak.clear()
    config_service._cli_models_cache.clear()
    yield
    config_service._probe_cache.clear()
    config_service._auto_prices.clear()
    config_service._probe_failure_streak.clear()
    config_service._cli_models_cache.clear()


def _http_cfg(base: str, name: str = "router", env: str = "PROBE_TEST_KEY") -> dict:
    return {"providers": {name: {"api_key_env": env, "api_base": base, "no_proxy": True}},
            "agents": {}}


class _ModelsHandler(BaseHTTPRequestHandler):
    code = 200

    def log_message(self, *args):  # quiet
        pass

    def do_GET(self):
        body = json.dumps({"data": [{"id": "a"}, {"id": "b"}, {"id": "c"}]}).encode()
        self.send_response(type(self).code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture()
def stub_server():
    servers = []

    def start(code: int = 200) -> str:
        handler = type("H", (_ModelsHandler,), {"code": code})
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        return f"http://127.0.0.1:{srv.server_address[1]}/v1"

    yield start
    for srv in servers:
        srv.shutdown()


def test_probe_opencode_uses_cli_list(monkeypatch):
    from ai_dev_team import config_service

    monkeypatch.setattr(config_service, "list_opencode_models", lambda: {
        "provider": "opencode", "status": "ok",
        "models": [{"id": "deepseek-v4.1-flash-free"}],
        "all_models": [{"id": "opencode/deepseek-v4.1-flash-free"}]})
    out = probe_provider({"providers": {}}, "opencode")
    assert out["status"] == "ok" and out["models"] == 1
    # CLI down: unreachable, never "unknown_provider" — the executor exists,
    # it is the list that cannot be read.
    monkeypatch.setattr(config_service, "list_opencode_models", lambda: {
        "provider": "opencode", "status": "unreachable",
        "detail": "no binary", "models": []})
    out = probe_provider({"providers": {}}, "opencode")
    assert out["status"] == "unreachable"


def test_probe_omp_uses_cli_list(monkeypatch):
    from ai_dev_team import config_service

    monkeypatch.setattr(config_service, "list_omp_models", lambda: {
        "provider": "omp", "status": "ok",
        "models": [{"id": "9router/ag/x"}], "providers": ["9router"]})
    out = probe_provider({"providers": {}}, "omp")
    assert out["status"] == "ok" and out["models"] == 1


def test_probe_opencode_http_provider_still_uses_http(stub_server, monkeypatch):
    # A provider literally named "opencode" in the config keeps the HTTP path.
    monkeypatch.setenv("PROBE_TEST_KEY", "secret")
    out = probe_provider(_http_cfg(stub_server(200), name="opencode"), "opencode")
    assert out["status"] == "ok" and out["models"] == 3


class _FakeResp:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _CountingOpener:
    """Fails the first `fail_first` opens, then answers /models."""

    def __init__(self, fail_first=0):
        self.calls = 0
        self.fail_first = fail_first

    def open(self, req, timeout=None):
        import urllib.error

        self.calls += 1
        if self.calls <= self.fail_first:
            raise urllib.error.URLError("connection refused")
        return _FakeResp({"data": [{"id": "a"}, {"id": "b"}]})


@pytest.fixture()
def counting_http(monkeypatch):
    import urllib.request

    opener = _CountingOpener()
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **k: opener)
    yield opener


def _age_cache(seconds: float) -> None:
    from ai_dev_team import config_service

    for key, (ts, res, raw) in list(config_service._probe_cache.items()):
        config_service._probe_cache[key] = (ts - seconds, res, raw)


def test_probe_retries_once_then_succeeds(counting_http, monkeypatch):
    monkeypatch.setenv("PROBE_TEST_KEY", "secret")
    counting_http.fail_first = 1
    out = probe_provider(_http_cfg("http://127.0.0.1:20128/v1"), "router")
    assert out["status"] == "ok" and out["models"] == 2
    assert counting_http.calls == 2  # first GET + one retry


def test_probe_single_failure_is_transient_then_persistent(counting_http, monkeypatch):
    monkeypatch.setenv("PROBE_TEST_KEY", "secret")
    counting_http.fail_first = 10**9  # always down
    cfg = _http_cfg("http://127.0.0.1:20128/v1")
    first = probe_provider(cfg, "router")
    assert first["status"] == "unreachable" and first["transient"] is True
    assert counting_http.calls == 2  # initial + retry, counted once
    # A re-read inside the failure TTL is the same observation, not a
    # second failure: still transient, no extra fetch.
    again = probe_provider(cfg, "router")
    assert again["transient"] is True and counting_http.calls == 2
    _age_cache(2.1)
    second = probe_provider(cfg, "router")
    assert second["status"] == "unreachable" and second["transient"] is False
    assert counting_http.calls == 4


def test_probe_streak_resets_on_success(counting_http, monkeypatch):
    monkeypatch.setenv("PROBE_TEST_KEY", "secret")
    counting_http.fail_first = 10**9
    cfg = _http_cfg("http://127.0.0.1:20128/v1")
    assert probe_provider(cfg, "router")["transient"] is True
    _age_cache(2.1)
    assert probe_provider(cfg, "router")["transient"] is False
    counting_http.fail_first = 0
    _age_cache(2.1)
    assert probe_provider(cfg, "router")["status"] == "ok"
    # The next failure starts a fresh streak: transient again.
    counting_http.fail_first = 10**9
    _age_cache(21.0)
    assert probe_provider(cfg, "router")["transient"] is True


def test_probe_deterministic_statuses_are_never_transient(stub_server, monkeypatch):
    monkeypatch.setenv("PROBE_TEST_KEY", "secret")
    out = probe_provider(_http_cfg(stub_server(401)), "router")
    assert out["status"] == "auth" and "transient" not in out
    monkeypatch.delenv("PROBE_TEST_KEY", raising=False)
    out = probe_provider(_http_cfg("http://127.0.0.1:20128/v1"), "router")
    assert out["status"] == "no_key" and "transient" not in out
    out = probe_provider({"providers": {}}, "nope")
    assert out["status"] == "unknown_provider" and "transient" not in out


# ------------------------------------------------- draft button (browser test)


def _launch(p):
    try:
        return p.chromium.launch(headless=True)
    except Exception:  # noqa: BLE001 - try the installed Chrome next
        try:
            return p.chromium.launch(channel="chrome", headless=True)
        except Exception as exc:  # noqa: BLE001 - no browser on this machine
            pytest.skip(f"Chrome/Chromium unavailable: {exc}")


class _StubModels(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"data": [{"id": "stub-model"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def _stub_http_server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _StubModels)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_approve_and_run_enabled_when_opencode_developers_probe_ok(tmp_path,
                                                                    monkeypatch):
    """The draft panel's approve-and-run button was permanently greyed out:
    it is disabled when every developer fails devAvail(), and both
    developers failed only because the opencode probe answered
    unknown_provider. With the CLI probe fixed, the button must be usable."""
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright

    from ai_dev_team.db import Database
    from ai_dev_team.repository import TaskRepository
    from ai_dev_team.settings_server import make_handler

    # Fake `opencode` binary: prints a readable model list and leaves a
    # marker so the test can prove the probe actually ran the CLI.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    marker = tmp_path / "opencode_calls.log"
    script = bindir / "opencode"
    script.write_text(
        f"#!/bin/sh\necho called >> {marker}\n"
        "printf '%s\\n' 'opencode/deepseek-v4.1-flash-free' 'opencode/big-pickle'\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    stub = _stub_http_server()
    cfg = tmp_path / "agents.yaml"
    cfg.write_text(f"""defaults:
  timeout_s: 180
  max_retries: 3
  max_concurrency: 2
  lease_seconds: 900
providers:
  stubprov:
    api_key_env: STUB_KEY
    api_base: http://127.0.0.1:{stub.server_address[1]}/v1
agents:
  manager:
    role: MANAGER
    provider: stubprov
    model: stubprov/manager-model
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
    provider: opencode
    model: opencode/deepseek-v4.1-flash-free
    reasoning: medium
    fallbacks: []
    executor: opencode
  developer-b:
    role: DEVELOPER
    provider: opencode
    model: opencode/deepseek-v4.1-flash-free
    reasoning: medium
    fallbacks: []
    executor: opencode
  reviewer:
    role: REVIEWER
    provider: stubprov
    model: stubprov/rev-model
    reasoning: medium
    fallbacks: []
""")
    monkeypatch.setenv("STUB_KEY", "y")
    db = Database(tmp_path / "ui.sqlite3")
    db.initialize()
    repo = TaskRepository(db)
    repo_path = tmp_path / "repo"
    repo_path.mkdir(exist_ok=True)
    (repo_path / ".git").mkdir(exist_ok=True)
    repo.create_project("p1", "Demo", str(repo_path))
    repo.save_plan_draft("p1", "做 X", {"summary": "s1"},
                         [TaskSpec(id="p1:t1", project_id="p1", title="一",
                                   description="d").model_dump()])
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, TOKEN, db.path))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"http://127.0.0.1:{srv.server_port}/?token={TOKEN}")
            page.wait_for_selector(".draft-card", timeout=20000)
            # Prove the board probe actually ran the CLI (the old probe
            # never did: it answered unknown_provider from the config).
            deadline = time.time() + 20
            while not marker.exists() and time.time() < deadline:
                time.sleep(0.2)
            assert marker.exists(), "the board probe never ran the opencode CLI"
            page.wait_for_timeout(1500)
            assert page.locator("#ag-developer-a.unavail").count() == 0
            assert page.locator("#ag-developer-b.unavail").count() == 0
            assert page.locator("button:has-text('批准并开始开发')").is_enabled()
            assert page.locator("button:has-text('仅批准')").is_enabled()
            assert page.locator(".draft-card .c-warn").count() == 0
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
        stub.shutdown()
        stub.server_close()
