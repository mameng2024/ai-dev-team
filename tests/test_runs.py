"""Durable run history: membership is explicit, never inferred from updated_at."""
from ai_dev_team.db import Database
from ai_dev_team.domain import TaskSpec
from ai_dev_team.repository import TaskRepository
from ai_dev_team.settings_server import run_dashboard


class NoJobs:
    def list(self):
        return []


def make_repo(tmp_path):
    db_path = tmp_path / "runs.sqlite3"
    database = Database(db_path)
    database.initialize()
    repo = TaskRepository(database)
    repo.create_project("p1", "demo", str(tmp_path))
    repo.create_tasks([
        TaskSpec(id="p1:T1", project_id="p1", title="one", description="d",
                 acceptance_criteria=["c"]),
        TaskSpec(id="p1:T2", project_id="p1", title="two", description="d",
                 acceptance_criteria=["c"]),
    ])
    return db_path, repo


def test_dashboard_tasks_carry_executor_display_name(tmp_path):
    _db_path, repo = make_repo(tmp_path)
    repo.start_run("r1", "run", project_id="p1", label="正式开发")
    repo.add_run_tasks("r1", ["p1:T1", "p1:T2"])
    repo.finish_run("r1", "succeeded", 0)
    with repo.db.transaction() as conn:
        conn.execute("INSERT INTO agents (id, role) VALUES ('developer-a', 'DEVELOPER')")
        conn.execute("INSERT INTO agents (id, role) VALUES ('developer-gone', 'DEVELOPER')")
        conn.execute("UPDATE tasks SET assigned_worker='developer-a' WHERE id='p1:T1'")
        conn.execute("UPDATE tasks SET assigned_worker='developer-gone' WHERE id='p1:T2'")
    snap = run_dashboard(repo, NoJobs(), "p1", agent_names={"developer-a": "阿强"})
    tasks = {t["id"]: t for t in snap["tasks"]}
    assert tasks["p1:T1"]["assigned_name"] == "阿强"
    assert "assigned_name" not in tasks["p1:T2"]  # deleted agent: the bare id remains


def test_run_history_survives_restart_and_ignores_unrelated_updates(tmp_path):
    db_path, repo = make_repo(tmp_path)
    repo.start_run("r1", "run", project_id="p1", label="正式开发")
    repo.add_run_tasks("r1", ["p1:T1"])
    repo.finish_run("r1", "succeeded", 0)

    fresh = TaskRepository(Database(db_path))          # simulate an app restart
    snap = run_dashboard(fresh, NoJobs(), "p1")
    assert snap["run"]["id"] == "r1"
    assert snap["run"]["persisted"] is True
    assert [t["id"] for t in snap["tasks"]] == ["p1:T1"]

    with fresh.db.transaction() as conn:                # a later, unrelated update
        conn.execute("UPDATE tasks SET updated_at=CURRENT_TIMESTAMP WHERE id='p1:T2'")
    assert [t["id"] for t in run_dashboard(fresh, NoJobs(), "p1")["tasks"]] == ["p1:T1"]


def test_old_run_keeps_its_own_tasks_after_a_newer_run(tmp_path):
    _, repo = make_repo(tmp_path)
    repo.start_run("r1", "run", project_id="p1")
    repo.add_run_tasks("r1", ["p1:T1"])
    repo.start_run("r2", "plan", project_id="p1")
    repo.add_run_tasks("r2", ["p1:T2"])

    old = run_dashboard(repo, NoJobs(), "p1", "r1")
    new = run_dashboard(repo, NoJobs(), "p1")
    assert [t["id"] for t in old["tasks"]] == ["p1:T1"]
    assert new["run"]["id"] == "r2"
    assert [t["id"] for t in new["tasks"]] == ["p1:T2"]


def test_orphan_runs_are_closed_on_restart(tmp_path):
    _, repo = make_repo(tmp_path)
    repo.start_run("r1", "run", project_id="p1")
    assert repo.run("r1")["status"] == "running"
    assert repo.close_orphan_runs() == 1
    run = repo.run("r1")
    assert run["status"] == "stopped" and run["finished_at"]


def test_calls_and_usage_are_filtered_by_run(tmp_path):
    _, repo = make_repo(tmp_path)
    repo.start_run("r1", "run", project_id="p1")
    repo.start_run("r2", "run", project_id="p1")
    first = TaskRepository(repo.db, run_id="r1")
    second = TaskRepository(repo.db, run_id="r2")
    first.record_usage("m", 10, 1, "OK", "p1:T1")
    second.record_usage("m", 20, 2, "OK", "p1:T2")
    first.record_call(role="developer-a", kind="opencode", model="m", status="OK",
                      task_id="p1:T1", project_id="p1", output_text="one")
    second.record_call(role="developer-a", kind="opencode", model="m", status="OK",
                       task_id="p1:T2", project_id="p1", output_text="two")

    snap = repo.dashboard("p1", run_id="r1")
    assert sum(u["input_tokens"] for u in snap["usage"]) == 10
    assert [c["task_id"] for c in repo.model_calls("p1", run_id="r1")] == ["p1:T1"]
