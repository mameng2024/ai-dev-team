import json

from ai_dev_team.db import Database
from ai_dev_team.dependencies import DependencyManager
from ai_dev_team.domain import TaskSpec
from ai_dev_team.domain import TaskStatus as S
from ai_dev_team.repository import TaskRepository


def spec(i, deps=(), **kw):
    return TaskSpec(id=i, project_id="p1", title=i, description="x",
                    acceptance_criteria=["works"], dependencies=list(deps), **kw)


def test_required_dependency_blocks_until_completed(repo):
    repo.create_tasks([spec("a"), spec("b", ["a"])])
    dm = DependencyManager(repo)
    assert dm.ready_tasks() == ["a"]
    assert dm.blocked_by("b")[0]["id"] == "a"
    assert "waiting for a" in dm.explain("b")

    repo.promote_ready()
    assert repo.claim_next("developer-a", "m", 60, "p1", ["b"]) is None
    assert repo.status_of("b") == S.PENDING


def test_optional_dependency_does_not_block(repo):
    repo.create_tasks([spec("a"), spec("b", ["a"], dependency_policy="optional")])
    repo.promote_ready()
    assert repo.status_of("a") == S.READY
    assert repo.status_of("b") == S.READY
    with repo.db.connect() as conn:
        row = conn.execute(
            "SELECT dependency_type FROM task_dependencies WHERE task_id='b'").fetchone()
    assert row["dependency_type"] == "optional"


def test_per_dependency_type_override(repo):
    repo.create_tasks([spec("a"), spec("c"), spec("b", ["a", "c"],
                                                 dependency_types={"c": "optional"})])
    repo.promote_ready()
    # a is READY (not COMPLETED), so the required edge a -> b still blocks b.
    assert repo.status_of("b") == S.PENDING

    claim = repo.claim_next("developer-a", "m", 60, "p1", ["a"])
    repo.mark_running(claim)
    repo.finish_execution(claim, success=True, exit_code=0)
    repo.start_review("a")
    from ai_dev_team.domain import ReviewResult
    repo.apply_review(ReviewResult(task_id="a", verdict="PASS", score=90,
                                   reviewer_model="m"))
    repo.record_merge("a", "sha-a")
    # c is still READY, but it was optional, so b can start.
    assert repo.promote_ready("p1") == ["b"]
    assert repo.status_of("c") == S.READY


def test_failure_propagation_records_downstream(repo):
    repo.create_tasks([spec("a"), spec("b", ["a"]), spec("c", ["b"])])
    repo.transition("a", S.BLOCKED, reason="upstream failed")
    events = [e for e in repo.events("a") if e["event_type"] == "DEPENDENCY_BLOCKED"]
    assert events, "a blocked upstream must record its downstream impact"
    payload = json.loads(events[-1]["payload_json"])
    assert set(payload["blocked_tasks"]) == {"b", "c"}
    assert payload["upstream_status"] == "BLOCKED"
    # Downstream tasks must not be promoted.
    assert repo.promote_ready() == []
    assert {repo.status_of(t) for t in ("b", "c")} == {S.PENDING}


def test_completed_upstream_unlocks_downstream_after_restart(repo):
    repo.create_tasks([spec("a"), spec("b", ["a"])])
    repo.promote_ready()
    claim = repo.claim_next("developer-a", "m", 60)
    repo.mark_running(claim)
    repo.finish_execution(claim, success=True, exit_code=0)
    repo.start_review("a")
    from ai_dev_team.domain import ReviewResult
    repo.apply_review(ReviewResult(task_id="a", verdict="PASS", score=90,
                                   reviewer_model="m"))
    repo.record_merge("a", "sha")

    fresh = TaskRepository(Database(repo.db.path))
    assert fresh.promote_ready("p1") == ["b"]
    assert fresh.status_of("b") == S.READY
    assert DependencyManager(fresh).blocked_by("b") == []


def test_dependency_rows_are_idempotent_and_typed(repo):
    repo.create_tasks([spec("a"), spec("b", ["a"])])
    with repo.db.connect() as conn:
        rows = conn.execute(
            "SELECT task_id, depends_on_task_id, dependency_type, created_at "
            "FROM task_dependencies").fetchall()
    assert len(rows) == 1
    assert rows[0]["dependency_type"] == "required"
    assert rows[0]["created_at"]
