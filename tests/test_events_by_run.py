"""Events carry a run id: filterable, and attributed even when written run-less."""
from __future__ import annotations


def test_events_filter_by_run(repo):
    from ai_dev_team.repository import TaskRepository

    TaskRepository(repo.db, run_id="run-1").add_event("FIRST", project_id="p1")
    TaskRepository(repo.db, run_id="run-2").add_event("SECOND", project_id="p1")

    assert [e["event_type"] for e in repo.events(run_id="run-1")] == ["FIRST"]
    assert [e["event_type"] for e in repo.events(run_id="run-2")] == ["SECOND"]
    assert repo.events(run_id="run-1")[0]["run_id"] == "run-1"
    # task and run filters combine
    assert repo.events(task_id="nope", run_id="run-1") == []


def test_runless_event_attaches_to_running_run(repo):
    repo.start_run("live-1", "run", project_id="p1")
    repo.add_event("DURING", project_id="p1")
    ev = [e for e in repo.events() if e["event_type"] == "DURING"]
    assert ev[0]["run_id"] == "live-1"


def test_runless_event_falls_back_to_manual_run(repo):
    repo.add_event("MANUAL_ONE", project_id="p1")
    repo.add_event("MANUAL_TWO", project_id="p1")
    evs = {e["event_type"]: e for e in repo.events()}
    assert evs["MANUAL_ONE"]["run_id"] == "manual:p1"
    assert evs["MANUAL_TWO"]["run_id"] == "manual:p1"
    run = repo.run("manual:p1")
    assert run is not None and run["kind"] == "manual"


def test_runless_event_ignores_other_projects_run(repo):
    repo.create_project("p2", "other", "/tmp")
    repo.start_run("live-p2", "run", project_id="p2")
    repo.add_event("P1_EVENT", project_id="p1")
    ev = [e for e in repo.events() if e["event_type"] == "P1_EVENT"]
    assert ev[0]["run_id"] == "manual:p1"


def test_runless_event_unknown_project_does_not_raise(repo):
    # runs.project_id has a foreign key, so the pseudo run cannot be created;
    # the event must still land, with a NULL run_id.
    repo.add_event("GHOST", project_id="nope")
    ev = [e for e in repo.events() if e["event_type"] == "GHOST"]
    assert len(ev) == 1 and ev[0]["run_id"] is None


def test_cli_events_run_filter(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from ai_dev_team.cli import app
    from ai_dev_team.db import Database
    from ai_dev_team.repository import TaskRepository

    monkeypatch.setenv("AI_DEV_TEAM_DB", str(tmp_path / "db.sqlite3"))
    db = Database(tmp_path / "db.sqlite3")
    db.initialize()
    repo = TaskRepository(db)
    repo.create_project("p1", "demo", str(tmp_path))
    TaskRepository(db, run_id="run-9").add_event("IN_RUN", project_id="p1")
    repo.add_event("OUTSIDE", project_id="p1")

    res = CliRunner().invoke(app, ["events", "--run", "run-9"])
    assert res.exit_code == 0
    assert "IN_RUN" in res.output and "run-9" in res.output
    assert "OUTSIDE" not in res.output

    all_res = CliRunner().invoke(app, ["events"])
    assert all_res.exit_code == 0
    assert "IN_RUN" in all_res.output and "OUTSIDE" in all_res.output
