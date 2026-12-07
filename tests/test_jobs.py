"""Unified page: whitelisted background jobs and the overview API."""
import json
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from ai_dev_team.jobs import Job, JobError, JobManager, build_argv
from ai_dev_team.settings_server import _maybe_start_acceptance, make_handler

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "t" * 32
OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open


def test_build_argv_whitelist(tmp_path):
    with pytest.raises(JobError):
        build_argv("shell", {"cmd": "rm -rf /"})
    with pytest.raises(JobError):
        build_argv("run", {"project": "x; rm -rf /"})
    with pytest.raises(JobError):
        build_argv("run", {"project": "p", "mode": "--evil"})
    with pytest.raises(JobError, match="Git"):
        build_argv("project_add", {"id": "p", "path": str(tmp_path)})
    assert build_argv("run", {"project": "p", "mode": "opencode"}) == (
        ["run", "p", "--opencode"], "p")
    assert build_argv("plan", {"project": "p", "request": "加一个夜间模式"})[0][-1] == "--no-save"
    assert "--no-save" not in build_argv("plan", {"project": "p", "request": "加一个夜间模式",
                                                  "save": True})[0]


def test_job_output_stop_and_single_mutating_job(tmp_path, monkeypatch):
    fake = tmp_path / "fakepy"
    fake.write_text("#!/bin/sh\necho start $@\nsleep 30\n")
    fake.chmod(0o755)
    jm = JobManager(python=str(fake))
    j = jm.start("run", {"project": "p", "mode": "dry"})
    with pytest.raises(JobError, match="已经有"):
        jm.start("merge", {"project": "p"})
    jm.start("integration", {"project": "p"})           # read-only: allowed alongside
    for _ in range(50):
        if j.total:
            break
        time.sleep(0.05)
    assert j.view()["lines"][0].startswith("start -m ai_dev_team run p --dry-run")
    jm.stop(j.id, grace=0.5)
    for _ in range(60):
        if j.finished:
            break
        time.sleep(0.05)
    assert j.status == "stopped"
    jm.start("merge", {"project": "p"})                 # free again
    jm.stop_all()


def test_start_maps_popen_failure_to_job_error(monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("no interpreter")

    monkeypatch.setattr("ai_dev_team.jobs.subprocess.Popen", boom)
    with pytest.raises(JobError, match="无法启动"):
        JobManager().start("init", {})


def test_pump_marks_the_job_finished_when_reading_fails():
    class BrokenStdout:
        def __iter__(self):
            raise OSError("pipe broke")

    class Proc:
        stdout = BrokenStdout()

        def wait(self, timeout=None):
            return 3

    job = Job("j1", "run", ["run", "p"], "p")
    job.proc = Proc()
    JobManager()._pump(job)
    assert job.finished is not None
    assert job.status == "failed"          # never stuck in "running"


def test_job_manager_persists_run_history(tmp_path):
    """The run row is written before the child starts and finished with its status."""
    from ai_dev_team.db import Database
    from ai_dev_team.repository import TaskRepository

    db = tmp_path / "jobs.sqlite3"
    database = Database(db)
    database.initialize()
    TaskRepository(database).create_project("p1", "demo", str(tmp_path))
    fake = tmp_path / "ok"
    fake.write_text("#!/bin/sh\necho done\n")
    fake.chmod(0o755)
    manager = JobManager(python=str(fake), db_path=db)
    job = manager.start("run", {"project": "p1", "mode": "dry"})
    for _ in range(100):
        if job.finished:
            break
        time.sleep(0.02)
    assert job.status == "succeeded"
    stored = TaskRepository(Database(db)).run(job.id)
    assert stored["status"] == "succeeded" and stored["kind"] == "run"
    assert stored["exit_code"] == 0


def call(base, path, body=None):
    req = urllib.request.Request(base + path, headers={"X-Token": TOKEN,
                                                       "Content-Type": "application/json"},
                                 data=None if body is None else json.dumps(body).encode(),
                                 method="GET" if body is None else "POST")
    try:
        with OPEN(req, timeout=60) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw or b"{}")
        except ValueError:
            raise AssertionError(f"{e.code}: {raw[:500]!r}") from None


def test_unified_page_end_to_end(tmp_path, monkeypatch):
    """Add a project, rehearse a run (real states untouched), see the overview, quit."""
    cfg = tmp_path / "agents.yaml"
    shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)
    db = tmp_path / "db.sqlite3"
    monkeypatch.setenv("AI_DEV_TEAM_CONFIG", str(cfg))
    monkeypatch.setenv("AI_DEV_TEAM_DB", str(db))
    monkeypatch.setenv("PYTHONPATH", str(ROOT / "src"))
    subprocess.run([sys.executable, "-m", "ai_dev_team", "init"], check=True, capture_output=True)
    proj = tmp_path / "Mini"
    proj.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(proj)], check=True)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, TOKEN, db))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{srv.server_port}"

    def wait(job_id):
        for _ in range(300):
            _st, j = call(base, f"/api/jobs/{job_id}")
            if j["status"] != "running":
                return j
            time.sleep(0.1)
        raise AssertionError("job did not finish")

    st, j = call(base, "/api/jobs", {"kind": "project_add",
                                     "args": {"id": "mini", "path": str(proj)}})
    assert st == 200
    assert wait(j["id"])["status"] == "succeeded"
    from ai_dev_team.db import Database
    from ai_dev_team.domain import TaskSpec
    from ai_dev_team.repository import TaskRepository
    repo = TaskRepository(Database(db))
    repo.create_task(TaskSpec(id="mini:T1", project_id="mini", title="a", description="d",
                              acceptance_criteria=["c"]))
    repo.promote_ready()
    st, j = call(base, "/api/jobs", {"kind": "run", "args": {"project": "mini", "mode": "dry"}})
    done = wait(j["id"])
    assert done["status"] == "succeeded", done
    assert repo.status_of("mini:T1") == "READY"          # rehearsal used a DB copy
    st, ov = call(base, "/api/overview")
    p = ov["projects"][0]
    assert p["id"] == "mini" and p["counts"] == {"READY": 1} and p["repo_ok"]
    assert any("API Key" in x for x in ov["problems"])
    page = OPEN(f"{base}/?token={TOKEN}").read().decode()
    assert "项目与运行" in page
    st, _ = call(base, "/api/shutdown", {})
    assert st == 200
    t.join(5)
    assert not t.is_alive()


def test_shutdown_closes_desktop_window(tmp_path):
    """The desktop app must close its native window, not leave a dead page behind."""
    cfg = tmp_path / "agents.yaml"
    shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)
    called = threading.Event()
    srv = ThreadingHTTPServer(("127.0.0.1", 0),
                              make_handler(cfg, TOKEN, None, on_shutdown=called.set))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        st, _ = call(base, "/api/shutdown", {})
        assert st == 200
        assert called.wait(5)
        t.join(5)
        assert not t.is_alive()
    finally:
        srv.server_close()


def test_server_start_recovers_dead_workers_tasks(tmp_path, monkeypatch):
    """App restart must show 开发中 tasks back to 就绪 at once, not after lease expiry."""
    cfg = tmp_path / "agents.yaml"
    shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)
    db = tmp_path / "db.sqlite3"
    from ai_dev_team.db import Database
    from ai_dev_team.domain import TaskSpec
    from ai_dev_team.domain import TaskStatus as S
    from ai_dev_team.repository import TaskRepository
    from ai_dev_team.settings_server import start_server

    database = Database(db)
    database.initialize()
    repo = TaskRepository(database)
    repo.create_project("p1", "demo", str(tmp_path))
    repo.register_agent("developer-a", "DEVELOPER")
    repo.create_tasks([TaskSpec(id="p1:T1", project_id="p1", title="t", description="d",
                                acceptance_criteria=["ok"])])
    repo.promote_ready()
    claim = repo.claim_next("developer-a", "m", 3600)   # worker dies holding the lease
    repo.mark_running(claim)

    monkeypatch.setattr("ai_dev_team.repository._pid_alive", lambda pid: False)
    server, _url, _jobs = start_server(cfg, port=0, db_path=db)
    try:
        assert repo.status_of("p1:T1") == S.READY       # recovered on startup
    finally:
        server.server_close()                            # never served: no shutdown() wait


# ------------------------------------------------------- v9: auto acceptance

class _EmptyStdout:
    def __iter__(self):
        return iter(())


class _EmptyProc:
    stdout = _EmptyStdout()

    def wait(self, timeout=None):
        return 0


def test_on_job_done_hook_fires_with_the_finished_job():
    seen = []
    jm = JobManager(on_job_done=seen.append)
    job = Job("j9", "run", ["run", "p"], "p")
    job.proc = _EmptyProc()
    jm._pump(job)
    assert job.status == "succeeded"
    assert seen == [job]                       # hook sees the final status


def test_on_job_done_hook_failure_does_not_break_the_pump():
    def boom(job):
        raise RuntimeError("callback exploded")

    jm = JobManager(on_job_done=boom)
    job = Job("j10", "run", ["run", "p"], "p")
    job.proc = _EmptyProc()
    jm._pump(job)
    assert job.finished is not None and job.status == "succeeded"


class _RecordingJobs:
    def __init__(self):
        self.started = []

    def start(self, kind, args):
        self.started.append((kind, args))


def _done_job(kind="run", project="p1", exit_code=0):
    job = Job("jx", kind, [kind], project)
    job.exit_code = exit_code
    job.finished = time.time()
    return job


def _plan_with_completed_task(repo, complete=True):
    from ai_dev_team.acceptance import integration_sha
    from ai_dev_team.agents.planning import ProjectPlan
    from ai_dev_team.domain import TaskSpec
    from ai_dev_team.tester import TestReport
    from ai_dev_team.worktrees import WorktreeManager, git

    repo.create_tasks([TaskSpec(id="p1:T1", project_id="p1", title="t",
                                description="d", acceptance_criteria=["ok"])])
    plan = ProjectPlan(summary="s", milestones=[{"name": "m", "goal": "g"}],
                       completion_criteria=["ok"])
    repo.save_plan("p1", "do it", plan.model_dump(), ["p1:T1"])
    if complete:
        with repo.db.transaction() as conn:
            conn.execute("UPDATE tasks SET status='COMPLETED' WHERE id='p1:T1'")
    # The auto-acceptance gate refuses to start without a covering
    # full-suite report on the current integration HEAD — so the fixture
    # must provide one, the same way tests/test_acceptance.py does
    # (_store_full_suite): a real git repo, the integration branch created,
    # and a passing full-suite report stamped with its HEAD. The gate
    # itself is never loosened.
    project = Path(repo.db.path).parent / "repo"
    if not (project / ".git").exists():
        project.mkdir(parents=True, exist_ok=True)
        git(project, "init", "-q", "-b", "main")
        (project / "README").write_text("x\n", encoding="utf-8")
        git(project, "add", ".")
        git(project, "commit", "-qm", "base")
        with repo.db.transaction() as conn:
            conn.execute("UPDATE projects SET repo_path=? WHERE id='p1'", (str(project),))
    wt = WorktreeManager(project, "p1", "main")
    wt.ensure_integration()
    repo.add_artifact("p1:T1", "TEST_REPORT",
                      TestReport(passed=True, scope="full",
                                 commit_sha=integration_sha(wt)).model_dump())


def test_auto_acceptance_starts_when_plan_waits_for_manager_check(repo):
    _plan_with_completed_task(repo)
    jobs = _RecordingJobs()
    assert _maybe_start_acceptance(jobs, _done_job(), repo.db.path) is True
    assert jobs.started == [("acceptance", {"project": "p1"})]


def test_auto_acceptance_skips_unfinished_plan_and_wrong_triggers(repo):
    _plan_with_completed_task(repo, complete=False)      # still IN_PROGRESS
    jobs = _RecordingJobs()
    assert _maybe_start_acceptance(jobs, _done_job(), repo.db.path) is False
    assert jobs.started == []

    with repo.db.transaction() as conn:                  # now NEEDS_MANAGER_CHECK
        conn.execute("UPDATE tasks SET status='COMPLETED' WHERE id='p1:T1'")
    for job in (_done_job(kind="acceptance"),            # never self-loops
                _done_job(kind="plan"),
                _done_job(exit_code=1),                  # failed run: no trigger
                _done_job(project=None)):
        assert _maybe_start_acceptance(jobs, job, repo.db.path) is False
    assert jobs.started == []
