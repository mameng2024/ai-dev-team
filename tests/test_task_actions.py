"""Package 7: retry-with-model, model override plumbing, steering notes."""
import pytest

from ai_dev_team.domain import TaskSpec
from ai_dev_team.scheduler import DurableScheduler
from ai_dev_team.store.errors import TransitionError


def _task(repo, tid, deps=()):
    repo.create_tasks([TaskSpec(id=tid, project_id="p1", title=tid,
                                description="d", acceptance_criteria=["ok"],
                                dependencies=list(deps))])


def _force(repo, tid, status):
    with repo.db.transaction() as conn:
        conn.execute("UPDATE tasks SET status=? WHERE id=?", (status, tid))


def test_retry_blocked_task_with_model(repo):
    _task(repo, "p1:t1")
    _force(repo, "p1:t1", "BLOCKED")
    assert repo.retry_task("p1:t1", "other/model-x") == "READY"
    row = repo.get_task("p1:t1")
    assert row["status"] == "READY"
    assert row["model_override"] == "other/model-x"
    assert row["retry_count"] == 0


def test_retry_failed_task_with_open_dep_detours_to_pending(repo):
    _task(repo, "p1:t1")
    _task(repo, "p1:t2", deps=["p1:t1"])
    _force(repo, "p1:t2", "FAILED")
    assert repo.retry_task("p1:t2", "m2") == "PENDING"
    assert repo.get_task("p1:t2")["model_override"] == "m2"


def test_retry_rejects_running_states(repo):
    _task(repo, "p1:t1")
    _force(repo, "p1:t1", "READY")
    with pytest.raises(TransitionError):
        repo.retry_task("p1:t1", "m")


def test_override_reaches_claim_and_model_choice(repo):
    _task(repo, "p1:t1")
    _force(repo, "p1:t1", "BLOCKED")
    repo.retry_task("p1:t1", "other/model-x")
    claim = repo.claim_next("developer-a", None, 60, project_id="p1")
    assert claim is not None
    assert claim.task.model_override == "other/model-x"
    sched = DurableScheduler.__new__(DurableScheduler)
    sched.routing = {}
    worker = type("W", (), {"model": "worker/default"})()
    assert sched.model_for(claim.task, worker) == "other/model-x"


def test_steering_notes_consumed_once(repo):
    _task(repo, "p1:t1")
    repo.add_steering_note("p1:t1", "只改 src/")
    repo.add_steering_note("p1:t1", "不要动测试")
    pending = repo.steering_notes("p1:t1", pending_only=True)
    assert [n["text"] for n in pending] == ["只改 src/", "不要动测试"]
    assert repo.consume_steering_notes("p1:t1") == ["只改 src/", "不要动测试"]
    assert repo.steering_notes("p1:t1", pending_only=True) == []
    assert repo.consume_steering_notes("p1:t1") == []
    assert len(repo.steering_notes("p1:t1")) == 2  # history kept
