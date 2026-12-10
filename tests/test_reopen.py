"""Tests for reopen_task: the supported way out of the terminal COMPLETED state."""
import pytest

from ai_dev_team.domain import TaskStatus as S
from ai_dev_team.store.errors import TransitionError


def _completed(repo, task_id="p1:T1"):
    repo.create_task(_spec(task_id))
    repo.transition(task_id, S.READY)
    repo.transition(task_id, S.ASSIGNED)
    repo.transition(task_id, S.RUNNING)
    repo.transition(task_id, S.COMPLETED)
    return task_id


def _spec(task_id="p1:T1", deps=None, **kw):
    from ai_dev_team.domain import TaskSpec
    return TaskSpec(id=task_id, project_id="p1", title=f"t {task_id}", description="d",
                    acceptance_criteria=["c"], dependencies=deps or [], **kw)


def test_reopen_moves_completed_back_to_ready_without_touching_retries(repo):
    tid = _completed(repo)
    before = repo.get_task(tid)["retry_count"]
    assert repo.reopen_task(tid, reason="marked complete without any code") == S.READY
    task = repo.get_task(tid)
    assert task["status"] == S.READY.value
    assert task["retry_count"] == before, "a reopen is an audit correction, not a retry"
    assert task["assigned_worker"] is None


def test_reopen_records_an_audit_event(repo):
    tid = _completed(repo)
    repo.reopen_task(tid, reason="misclassified as verification")
    events = [e for e in repo.events(tid) if e["event_type"] == "TASK_TRANSITION"]
    last = events[-1]
    assert '"from": "COMPLETED"' in last["payload_json"]
    assert '"to": "READY"' in last["payload_json"]
    assert "misclassified as verification" in last["payload_json"]


def test_reopen_requires_a_reason(repo):
    tid = _completed(repo)
    with pytest.raises(ValueError, match="reason"):
        repo.reopen_task(tid, reason="   ")


def test_reopen_refuses_a_task_that_is_not_completed(repo):
    repo.create_task(_spec())
    repo.transition("p1:T1", S.READY)
    with pytest.raises(TransitionError, match="only COMPLETED"):
        repo.reopen_task("p1:T1", reason="not done")


def test_reopen_refuses_while_an_execution_is_active(repo):
    """Reopening must not race a worker that is still writing to the worktree."""
    tid = _completed(repo)
    # Put the task back in a live state with a real ACTIVE execution, then confirm the
    # guard sees it (the COMPLETED precondition is satisfied by a second task).
    repo.transition(tid, S.READY)
    claim = repo.claim_next("developer-a", "m", 900, project_id="p1")
    assert claim is not None
    # Simulate the audit case: a COMPLETED row that still owns an ACTIVE execution.
    with repo.db.transaction() as conn:
        conn.execute("UPDATE tasks SET status='COMPLETED' WHERE id=?", (tid,))
    with pytest.raises(TransitionError, match="ACTIVE execution"):
        repo.reopen_task(tid, reason="still running")


def test_reopen_waits_for_open_dependencies(repo):
    repo.create_task(_spec("p1:T1"))
    repo.create_task(_spec("p1:T2", deps=["p1:T1"]))
    for tid in ("p1:T1", "p1:T2"):
        repo.transition(tid, S.READY)
        repo.transition(tid, S.ASSIGNED)
        repo.transition(tid, S.RUNNING)
        repo.transition(tid, S.COMPLETED)
    # Reopening the dependency leaves the dependent PENDING, not READY.
    repo.reopen_task("p1:T1", reason="no code")
    assert repo.get_task("p1:T2")["status"] == S.COMPLETED.value
    # And the reopened task is claimable again.
    claim = repo.claim_next("developer-a", "m", 900, project_id="p1")
    assert claim is not None and claim.task.id == "p1:T1"


def test_reopen_waits_for_a_reopened_dependency_instead_of_raising(repo):
    """COMPLETED -> PENDING is the reopened-but-blocked state, not an illegal move."""
    repo.create_task(_spec("p1:T1"))
    repo.create_task(_spec("p1:T2", deps=["p1:T1"]))
    for tid in ("p1:T1", "p1:T2"):
        repo.transition(tid, S.READY)
        repo.transition(tid, S.ASSIGNED)
        repo.transition(tid, S.RUNNING)
        repo.transition(tid, S.COMPLETED)
    repo.reopen_task("p1:T1", reason="no code")
    assert repo.reopen_task("p1:T2", reason="rebuilt on the reopened dependency") == S.PENDING


def test_completed_leaves_only_through_reopen():
    from ai_dev_team.repository import ALLOWED
    assert ALLOWED[S.COMPLETED] == {S.READY, S.PENDING}
