"""Live team view: RUNNING model calls, stale handling and GET /api/flow."""
import asyncio
import json
import shutil
import sqlite3
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from ai_dev_team.agents.planning import ProjectPlan
from ai_dev_team.config import ModelRegistry
from ai_dev_team.db import SCHEMA_VERSION, Database
from ai_dev_team.domain import TaskSpec, TaskStatus
from ai_dev_team.executors import DryRunExecutor
from ai_dev_team.flow import flow_state
from ai_dev_team.llm import LiteLLMClient
from ai_dev_team.scheduler import DurableScheduler, WorkerSpec
from ai_dev_team.settings_server import make_handler

ROOT = Path(__file__).resolve().parents[1]
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
PLAN = '{"summary":"s","milestones":[{"name":"m","goal":"g"}],"completion_criteria":["c"]}'


def age(repo, table, row_id, seconds):
    """Pretend a row was written `seconds` ago."""
    with repo.db.connect() as conn:
        conn.execute(f"UPDATE {table} SET created_at=datetime('now', ?) WHERE id=?",
                     (f"-{seconds} seconds", row_id))


def task(repo, tid="p1:T1"):
    repo.create_tasks([TaskSpec(id=tid, project_id="p1", title="t", description="x",
                                acceptance_criteria=["ok"])])


def test_running_call_is_finished_in_place(repo):
    cid = repo.start_call(role="architect", kind="llm", model="m1", project_id="p1",
                          input_text="IN")
    [row] = repo.model_calls("p1")
    assert row["status"] == "RUNNING" and row["elapsed_s"] >= 0
    assert repo.model_call(cid)["finished_at"] is None
    assert repo.record_call(role="architect", kind="llm", model="m1", status="OK",
                            input_text="", output_text="OUT", input_tokens=3,
                            duration_ms=10, call_id=cid) == cid
    [row] = repo.model_calls("p1")
    assert row["id"] == cid and row["status"] == "OK"
    full = repo.model_call(cid)
    assert full["input_text"] == "IN" and full["output_text"] == "OUT"  # input kept
    assert full["finished_at"] is not None


def test_finishing_an_unknown_call_inserts_a_new_row(repo):
    cid = repo.record_call(role="manager", kind="llm", model="m", status="OK", call_id=999,
                           project_id="p1")
    assert cid != 999 and repo.model_call(cid)["status"] == "OK"


def test_discard_only_drops_running_rows(repo):
    cid = repo.start_call(role="reviewer", kind="llm", model="r", project_id="p1")
    repo.discard_call(cid)
    assert repo.model_call(cid) is None
    done = repo.record_call(role="reviewer", kind="llm", model="r", status="OK",
                            project_id="p1")
    repo.discard_call(done)
    assert repo.model_call(done) is not None


def test_stale_running_call_is_not_thinking(repo):
    cid = repo.start_call(role="architect", kind="llm", model="m", project_id="p1")
    age(repo, "model_calls", cid, 3600)
    assert repo.model_calls("p1")[0]["status"] == "STALE"
    assert flow_state(repo.db.path, "p1")["roles"]["architect"]["thinking"] is False
    # an OpenCode run may legitimately take 30 minutes
    dev = repo.start_call(role="developer-a", kind="opencode", model="d", project_id="p1")
    age(repo, "model_calls", dev, 1500)
    assert flow_state(repo.db.path, "p1")["roles"]["developer"]["thinking"] is True


def test_llm_client_writes_running_then_ok(monkeypatch, config_path, repo):
    import litellm
    monkeypatch.setenv("DASHSCOPE_API_KEY", "x")
    seen = []

    def completion(model, **kw):
        seen.append([c["status"] for c in repo.model_calls("p1")])
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=PLAN))],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1))

    monkeypatch.setattr(litellm, "completion", completion)
    client = LiteLLMClient(ModelRegistry.load(config_path), trace_sink=repo.record_call,
                           start_sink=repo.start_call, project_id="p1")
    client.complete_json("manager", "s", "u", ProjectPlan)
    assert seen == [["RUNNING"]]  # thinking while the model call is in flight
    [row] = repo.model_calls("p1")
    assert row["status"] == "OK" and repo.model_call(row["id"])["output_text"] == PLAN


def test_developer_is_thinking_while_opencode_runs(repo):
    task(repo)
    seen = []

    class Watching(DryRunExecutor):
        async def execute(self, task, *a, **k):
            seen.append(flow_state(repo.db.path, "p1")["roles"]["developer"])
            r = await super().execute(task, *a, **k)
            r.prompt, r.stdout = "DO IT", "done"
            return r

    sched = DurableScheduler(repo, Watching(0.01), [WorkerSpec("developer-a", "flash")],
                             lambda c: Path("."), poll_seconds=0.01)
    asyncio.run(sched.run_until_idle())
    assert seen[0]["thinking"] and seen[0]["count"] == 1
    assert seen[0]["active"][0]["id"] == "developer-a"
    assert seen[0]["task_id"] == "p1:T1"
    assert seen[0]["task_title"] == "t"
    [call] = repo.model_calls(task_id="p1:T1")  # the RUNNING row was completed, not duplicated
    assert call["status"] == "OK" and repo.model_call(call["id"])["input_text"] == "DO IT"
    assert flow_state(repo.db.path, "p1")["roles"]["developer"]["thinking"] is False


def test_executor_crash_closes_the_running_row(repo):
    task(repo)

    class Crashing(DryRunExecutor):
        async def execute(self, *a, **k):
            raise RuntimeError("boom")

    sched = DurableScheduler(repo, Crashing(0.01), [WorkerSpec("developer-a", "flash")],
                             lambda c: Path("."), poll_seconds=0.01)
    asyncio.run(sched.run_until_idle())
    calls = repo.model_calls(task_id="p1:T1")
    assert calls and all(c["status"] == "FAILED" for c in calls)


def test_flow_last_done_survives_after_the_call_ends(repo):
    repo.record_call(role="architect", kind="llm", model="arch-model", status="OK",
                     project_id="p1", duration_ms=2500)
    f = flow_state(repo.db.path, "p1")
    done = f["roles"]["architect"]["last_done"]
    assert done["status"] == "OK" and done["model"] == "arch-model"
    assert done["finished_at"].endswith("Z") and done["duration_ms"] == 2500
    assert done["age_s"] is not None and done["age_s"] < 60
    assert f["roles"]["architect"]["thinking"] is False
    assert f["roles"]["manager"]["last_done"] is None  # never called: no history
    task(repo)
    repo.record_call(role="developer-a", kind="opencode", model="d", status="FAILED",
                     task_id="p1:T1", project_id="p1")
    dev = flow_state(repo.db.path, "p1")["roles"]["developer"]["last_done"]
    assert dev["status"] == "FAILED" and dev["task_title"] == "t"


def test_flow_edges_from_recent_transitions(repo):
    task(repo)
    repo.promote_ready()  # PENDING -> READY: Architect hands the task to the Developers
    f = flow_state(repo.db.path, "p1")
    edges = {(e["from"], e["to"]): e for e in f["edges"]}
    assert edges[("architect", "developer")]["active"]
    assert edges[("architect", "developer")]["last_at"].endswith("Z")
    assert not edges[("developer", "reviewer")]["active"]
    assert not edges[("reviewer", "developer")]["active"]
    # once the handoff is older than the window, the line goes back to idle
    with repo.db.connect() as conn:
        conn.execute("UPDATE events SET created_at=datetime('now','-60 seconds')")
    edges = {(e["from"], e["to"]): e for e in flow_state(repo.db.path, "p1")["edges"]}
    assert not edges[("architect", "developer")]["active"]
    assert edges[("architect", "developer")]["age_s"] >= 59


def test_flow_review_and_rework_edges(repo):
    task(repo)
    for st in (TaskStatus.READY, TaskStatus.ASSIGNED, TaskStatus.RUNNING,
               TaskStatus.TESTING, TaskStatus.REVIEWING):
        repo.transition("p1:T1", st)
    edges = {(e["from"], e["to"]): e for e in flow_state(repo.db.path, "p1")["edges"]}
    assert edges[("developer", "reviewer")]["active"]
    repo.transition("p1:T1", TaskStatus.REWORK)
    edges = {(e["from"], e["to"]): e for e in flow_state(repo.db.path, "p1")["edges"]}
    assert edges[("reviewer", "developer")]["active"]
    assert not edges[("reviewer", "manager")]["active"]


def test_flow_planning_handoff_and_project_filter(repo):
    repo.create_project("p2", "other", "/tmp")
    repo.record_call(role="manager", kind="llm", model="mgr-model", status="OK",
                     project_id="p1")
    cid = repo.start_call(role="architect", kind="llm", model="arch-model", project_id="p1")
    f = flow_state(repo.db.path, "p1")
    assert f["roles"]["manager"]["model"] == "mgr-model"
    arch = f["roles"]["architect"]
    assert arch["thinking"] and arch["model"] == "arch-model" and arch["since"].endswith("Z")
    edges = {(e["from"], e["to"]): e for e in f["edges"]}
    assert edges[("manager", "architect")]["active"]
    assert not flow_state(repo.db.path, "p2")["roles"]["architect"]["thinking"]
    repo.record_call(role="architect", kind="llm", model="arch-model", status="OK",
                     call_id=cid)
    assert not flow_state(repo.db.path, "p1")["roles"]["architect"]["thinking"]


def test_old_database_is_migrated(tmp_path):
    path = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(path)
    conn.executescript("""CREATE TABLE tasks (id TEXT PRIMARY KEY, project_id TEXT,
        title TEXT, description TEXT, acceptance_criteria_json TEXT,
        required_capabilities_json TEXT, status TEXT, priority INTEGER,
        assigned_worker TEXT, assigned_model TEXT, retry_count INTEGER,
        max_retries INTEGER, worktree_path TEXT, branch_name TEXT, commit_sha TEXT,
        created_at TEXT, updated_at TEXT);
        CREATE TABLE plans (id TEXT PRIMARY KEY, project_id TEXT, request TEXT,
        plan_json TEXT, task_ids_json TEXT, created_at TEXT);
        CREATE TABLE model_calls (id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id TEXT, task_id TEXT, role TEXT NOT NULL, kind TEXT NOT NULL, model TEXT,
        status TEXT NOT NULL, input_text TEXT NOT NULL DEFAULT '',
        output_text TEXT NOT NULL DEFAULT '', input_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0, duration_ms INTEGER,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        INSERT INTO model_calls(role,kind,status) VALUES('manager','llm','OK');""")
    conn.commit()
    conn.close()
    db = Database(path)
    db.initialize()
    with db.connect() as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(model_calls)")}
        assert "finished_at" in cols and "payload_ref" in cols
        task_cols = {r[1] for r in c.execute("PRAGMA table_info(tasks)")}
        assert {"owned_files_json", "required_symbols_json", "contract_refs_json"} <= task_cols
        plan_cols = {r[1] for r in c.execute("PRAGMA table_info(plans)")}
        assert "contract_json" in plan_cols
        assert c.execute("SELECT version FROM schema_version").fetchone()[0] == SCHEMA_VERSION
        # schema 10: the rebuilt table accepts the direct executor's kind.
        c.execute("INSERT INTO model_calls(role,kind,status) VALUES('developer-b','direct','OK')")
    assert SCHEMA_VERSION == 10


def test_flow_api(tmp_path, repo):
    repo.start_call(role="developer-a", kind="opencode", model="dev-model", task_id=None,
                    project_id="p1")
    repo.start_call(role="developer-b", kind="opencode", model="dev-model", project_id="p1")
    repo.start_call(role="reviewer", kind="llm", model="rev-model", project_id="p1")
    cfg = tmp_path / "agents.yaml"
    shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, "tk", repo.db.path))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        try:
            OPENER.open(base + "/api/flow?project=p1", timeout=5)
            raise AssertionError("must require the token")
        except urllib.error.HTTPError as e:
            assert e.code == 403
        req = urllib.request.Request(base + "/api/flow?project=p1", headers={"X-Token": "tk"})
        with OPENER.open(req, timeout=5) as r:
            d = json.loads(r.read())
        assert set(d["roles"]) == {"manager", "architect", "developer", "reviewer"}
        dev = d["roles"]["developer"]
        assert dev["thinking"] and dev["count"] == 2
        assert {a["id"] for a in dev["active"]} == {"developer-a", "developer-b"}
        assert d["roles"]["reviewer"]["thinking"]
        # roles with no calls yet show the configured model
        reg = ModelRegistry.load(cfg)
        assert d["roles"]["manager"]["model"] == reg.get("manager").model
        assert not d["roles"]["manager"]["thinking"]
        # The vendor-availability gating reads the currently configured
        # model per role, not the last model a role ran with: /api/flow
        # echoes the configured map the flow layer already computed.
        assert d["configured"] == {
            "manager": reg.get("manager").model,
            "architect": reg.get("architect").model,
            "developer": reg.get("developer-a").model,
            "reviewer": reg.get("reviewer").model}
        edges = {(e["from"], e["to"]): e for e in d["edges"]}
        assert edges[("developer", "reviewer")]["active"]  # reviewer is reviewing
        assert edges[("reviewer", "manager")]["label"]
        def fetch(path):
            req = urllib.request.Request(base + path)
            with OPENER.open(req, timeout=5) as r:
                return r.read().decode()
        page = fetch("/?token=tk")
        # The page ships markup + CSS + JS as separate assets (styles/scripts split).
        assets = page + fetch("/app.css") + fetch("/app.js")
        assert "团队协作" in page and 'id="flow"' in page and "/api/flow" in assets
        for role in ("ag-manager", "ag-architect", "ag-reviewer"):
            assert f'id="{role}"' in page
        # Developer boxes are rendered per configured Developer into #devCol.
        assert 'id="devCol"' in page and "renderDevelopers" in assets
        assert "prefers-reduced-motion" in assets
    finally:
        srv.shutdown()


def test_flow_without_database(tmp_path):
    d = flow_state(tmp_path / "missing.sqlite3", "p1")
    assert d["note"] and not any(r["thinking"] for r in d["roles"].values())


def test_review_placeholder_while_reviewer_process_runs(repo, config_path):
    from ai_dev_team.pipeline import ReviewPipeline
    from ai_dev_team.reviewer import Reviewer
    task(repo)
    pipe = ReviewPipeline(repo, None, Reviewer(config_path), lambda _t: Path("."))
    cid = pipe._start_live("p1:T1")
    rev = flow_state(repo.db.path, "p1")["roles"]["reviewer"]
    assert rev["thinking"] and rev["task_id"] == "p1:T1"
    assert rev["model"] == ModelRegistry.load(config_path).get("reviewer").model
    pipe._end_live(cid)  # success: the real calls are recorded from ReviewOutput.calls
    assert repo.model_calls("p1") == []
    cid = pipe._start_live("p1:T1")
    pipe._end_live(cid, "RuntimeError: review worker failed")
    [row] = repo.model_calls("p1")
    assert row["status"] == "ERROR" and "review worker failed" in row["output_preview"]


def test_developers_roster_is_enriched_per_agent(repo):
    task(repo, "p1:T1")
    repo.start_call(role="developer-a", kind="opencode", model="m-a",
                    project_id="p1", task_id="p1:T1", input_text="IN")
    repo.record_call(role="developer-b", kind="opencode", model="m-b", status="OK",
                     project_id="p1", task_id="p1:T1", input_text="", output_text="OUT",
                     duration_ms=5000)
    roster = [{"id": "developer-a", "name": "阿强", "provider": "p9",
               "model": "p9/cfg-a", "executor": "opencode"},
              {"id": "developer-b", "name": "", "provider": "p9",
               "model": "p9/cfg-b", "executor": "opencode"},
              {"id": "developer-c", "name": "", "provider": "p9",
               "model": "p9/cfg-c", "executor": "llm"}]
    f = flow_state(repo.db.path, "p1", developers=roster)
    devs = {d["id"]: d for d in f["developers"]}
    assert devs["developer-a"]["thinking"] is True
    assert devs["developer-a"]["model"] == "m-a"
    assert devs["developer-a"]["task_id"] == "p1:T1"
    assert devs["developer-b"]["thinking"] is False
    assert devs["developer-b"]["last_done"]["status"] == "OK"
    assert devs["developer-b"]["model"] == "m-b"  # last used wins over configured
    assert devs["developer-c"]["thinking"] is False
    assert devs["developer-c"]["last_done"] is None
    assert devs["developer-c"]["model"] == "p9/cfg-c"  # configured label kept
    # The role aggregate still works as before.
    assert f["roles"]["developer"]["thinking"] is True
    assert f["roles"]["developer"]["count"] == 1


def test_manager_is_busy_for_the_whole_acceptance(repo):
    repo.record_call(role="manager", kind="llm", model="mgr-model", status="OK",
                     project_id="p1")                     # an earlier plan
    with repo.db.transaction() as conn:
        conn.execute("UPDATE model_calls SET created_at=datetime('now','-1 hour'),"
                     " finished_at=datetime('now','-1 hour')")
    repo.add_event("ACCEPTANCE_STARTED", project_id="p1")
    f = flow_state(repo.db.path, "p1")
    mgr = f["roles"]["manager"]
    assert mgr["thinking"] and mgr["activity"] == "整体验收"    # checks run, no model call yet
    repo.record_call(role="manager", kind="llm", model="mgr-model", status="OK",
                     project_id="p1")                     # the acceptance judgement
    repo.add_event("ACCEPTANCE_ENDED", project_id="p1")
    f = flow_state(repo.db.path, "p1")
    assert not f["roles"]["manager"]["thinking"]
    edges = {(e["from"], e["to"]): e for e in f["edges"]}
    assert not edges[("manager", "architect")]["active"]  # acceptance is not 规划


ROSTER_AB = [{"id": "developer-a"}, {"id": "developer-b"}]


def _block(repo, tid, status="BLOCKED", last_error=None):
    with repo.db.transaction() as conn:
        conn.execute("UPDATE tasks SET status=?, last_error=? WHERE id=?",
                     (status, last_error, tid))


def test_flow_blocked_lists_reason_and_stage(repo):
    repo.create_tasks([
        TaskSpec(id="p1:T0", project_id="p1", title="base", description="x",
                 acceptance_criteria=["ok"]),
        TaskSpec(id="p1:T1", project_id="p1", title="needs base", description="x",
                 acceptance_criteria=["ok"], dependencies=["p1:T0"]),
        TaskSpec(id="p1:T2", project_id="p1", title="review failed", description="x",
                 acceptance_criteria=["ok"]),
        TaskSpec(id="p1:T3", project_id="p1", title="dev failed", description="x",
                 acceptance_criteria=["ok"]),
        TaskSpec(id="p1:T4", project_id="p1", title="no call", description="x",
                 acceptance_criteria=["ok"]),
    ])
    _block(repo, "p1:T1")
    _block(repo, "p1:T2", last_error="boom: contract mismatch")
    _block(repo, "p1:T3", status="FAILED", last_error="dev exploded")
    _block(repo, "p1:T4")
    repo.record_call(role="reviewer", kind="llm", model="m", status="ERROR",
                     task_id="p1:T2", project_id="p1")
    repo.record_call(role="developer-a", kind="opencode", model="m", status="ERROR",
                     task_id="p1:T3", project_id="p1")
    blocked = flow_state(repo.db.path, "p1", developers=ROSTER_AB)["blocked"]
    by_id = {b["id"]: b for b in blocked}
    assert set(by_id) == {"p1:T1", "p1:T2", "p1:T3", "p1:T4"}
    # Unmerged dependency wins over last_error, and has no stage role.
    assert by_id["p1:T1"]["reason"] == "等依赖合并：T0"
    assert by_id["p1:T1"]["stage"] == "等依赖合并"
    assert by_id["p1:T1"]["stage_role"] is None
    # Stage comes from the newest model call for the task.
    assert by_id["p1:T2"]["reason"] == "boom: contract mismatch"
    assert by_id["p1:T2"]["stage"] == "审核"
    assert by_id["p1:T2"]["stage_role"] == "reviewer"
    # A Developer call is pinned to the exact agent id.
    assert by_id["p1:T3"]["stage"] == "开发"
    assert by_id["p1:T3"]["stage_role"] == "developer-a"
    # No call at all: reason falls back to the status, no stage is guessed.
    assert by_id["p1:T4"]["reason"] == "BLOCKED"
    assert by_id["p1:T4"]["stage"] is None
    assert by_id["p1:T4"]["stage_role"] is None


def test_flow_blocked_merged_dependency_uses_last_error(repo):
    repo.create_tasks([
        TaskSpec(id="p1:T0", project_id="p1", title="base", description="x",
                 acceptance_criteria=["ok"]),
        TaskSpec(id="p1:T1", project_id="p1", title="needs base", description="x",
                 acceptance_criteria=["ok"], dependencies=["p1:T0"]),
    ])
    repo.add_artifact("p1:T0", "MERGE", {}, commit_sha="abc")
    _block(repo, "p1:T1", last_error="dep merged but still bad")
    [b] = flow_state(repo.db.path, "p1", developers=ROSTER_AB)["blocked"]
    assert b["id"] == "p1:T1"
    assert b["reason"] == "dep merged but still bad"
    assert b["stage"] is None


def test_flow_blocked_empty_when_nothing_blocked(repo):
    task(repo, "p1:T1")
    assert flow_state(repo.db.path, "p1", developers=ROSTER_AB)["blocked"] == []
