import json
from contextlib import nullcontext

import pytest

from ai_dev_team.domain import ReviewResult, TaskSpec
from ai_dev_team.domain import TaskStatus as S
from ai_dev_team.repository import DependencyError, TransitionError


def spec(i, deps=(), **kw):
    return TaskSpec(id=i, project_id="p1", title=i, description="x",
                    acceptance_criteria=["works"], dependencies=list(deps), **kw)


def to_reviewing(repo, tid, worker="developer-a"):
    repo.promote_ready()
    c = repo.claim_next(worker, "m", 60)
    assert c and c.task.id == tid
    repo.mark_running(c)
    assert repo.finish_execution(c, success=True, exit_code=0, commit_sha="abc") == S.TESTING
    repo.start_review(tid)
    return c


def review(tid, verdict, fixes=()):
    return ReviewResult(task_id=tid, verdict=verdict, score=80 if verdict == "PASS" else 40,
                        required_fixes=list(fixes), reviewer_model="deepseek/deepseek-v4-pro")


def test_valid_transition(repo):
    repo.create_task(spec("t1"))
    repo.transition("t1", S.READY)
    assert repo.status_of("t1") == S.READY


def test_invalid_transition_rejected(repo):
    repo.create_task(spec("t1"))
    with pytest.raises(TransitionError, match="Next:"):
        repo.transition("t1", S.COMPLETED)
    with pytest.raises(TransitionError, match="Allowed from PENDING"):
        repo.transition("t1", S.COMPLETED)


def test_cycle_rejected(repo):
    repo.create_task(spec("a"))
    with pytest.raises(DependencyError, match="cycle"):
        repo.create_tasks([spec("b", ["c"]), spec("c", ["b"])])
    assert [t["id"] for t in repo.list_tasks()] == ["a"]  # batch rolled back


def test_unknown_dependency_rejected(repo):
    with pytest.raises(DependencyError):
        repo.create_task(spec("b", ["missing"]))


def test_ready_requires_completed_dependencies(repo):
    repo.create_tasks([spec("a"), spec("b", ["a"])])
    assert repo.promote_ready() == ["a"]
    with pytest.raises(DependencyError):
        repo.transition("b", S.READY)


def test_save_plan_cancels_review_and_cleans_up(repo):
    repo.create_task(spec("t1"))
    to_reviewing(repo, "t1")
    cid = repo.start_call(role="reviewer", kind="llm", model="m", task_id="t1",
                          project_id="p1")
    with pytest.raises(TransitionError, match="模型调用"):
        repo.save_plan("p1", "new", {}, [])
    with repo.db.transaction() as conn:
        conn.execute("UPDATE model_calls SET created_at=datetime('now','-1 day') "
                     "WHERE id=?", (cid,))

    class FakeWorktrees:
        lock = nullcontext()

        def __init__(self):
            self.removed = []

        def remove_task(self, tid):
            self.removed.append(tid)

    wt = FakeWorktrees()
    repo.save_plan("p1", "new", {}, [], worktrees=wt)
    assert repo.status_of("t1") == S.CANCELLED
    assert repo.model_call(cid)["status"] == "STALE"
    assert wt.removed == ["t1"]
    saved = [e for e in repo.events() if e["event_type"] == "PLAN_SAVED"][-1]
    assert json.loads(saved["payload_json"])["cancelled"] == ["t1"]


def test_merge_queue_requires_pass(repo):
    repo.create_task(spec("t1"))
    to_reviewing(repo, "t1")
    with pytest.raises(TransitionError):
        repo.transition("t1", S.MERGE_QUEUED)
    assert repo.apply_review(review("t1", "PASS")) == S.MERGE_QUEUED


def test_rework_carries_fixes_and_is_bounded(repo):
    repo.create_task(spec("t1"))
    for attempt in range(3):
        to_reviewing(repo, "t1")
        assert repo.apply_review(review("t1", "REWORK", [f"fix {attempt}"])) == S.READY
    claim = to_reviewing(repo, "t1")
    assert claim.rework_notes == ["[attempt 1][审核打回] fix 0", "[attempt 2][审核打回] fix 1",
                                  "[attempt 3][审核打回] fix 2"]
    assert claim.attempt == 4
    assert repo.apply_review(review("t1", "REWORK", ["fix 3"])) == S.BLOCKED
    assert any(e["event_type"] == "MANAGER_REPLAN" for e in repo.events("t1"))
    assert repo.get_task("t1")["retry_count"] == 3


def test_save_plan_is_atomic_with_the_tasks_it_creates(repo):
    """A rejected plan must not leave PENDING tasks that no plan owns.

    Regression: the settings page called create_tasks() and then save_plan();
    save_plan's busy check raises while an execution is ACTIVE, but create_tasks had
    already committed. The orphans are absent from every plan's task_ids, so
    promote_ready never touches them and no cleanup path exists.
    """
    repo.create_task(spec("p1:T0"))
    repo.promote_ready()
    c = repo.claim_next("developer-a", "m", 60)
    repo.mark_running(c)                       # an ACTIVE execution: save_plan refuses
    with pytest.raises(TransitionError):
        repo.save_plan("p1", "req", {"summary": "s"}, ["p1:T9"],
                       specs=[spec("p1:T9")])
    assert "p1:T9" not in {t["id"] for t in repo.list_tasks("p1")}
    assert not [e for e in repo.events() if e["event_type"] == "PLAN_SAVED"]


def test_save_plan_creates_the_tasks_in_the_same_transaction(repo):
    assert repo.save_plan("p1", "req", {"summary": "s"}, ["p1:T9"],
                          specs=[spec("p1:T9")])
    assert repo.status_of("p1:T9") == S.PENDING
    assert any(e["event_type"] == "PLAN_SAVED" for e in repo.events())


def test_rework_note_uses_the_attempt_that_really_ran(repo):
    """A manual retry resets retry_count; the note must still say attempt 4.

    Labelling the fourth attempt "[attempt 1]" tells the Developer this is the first
    rework, so it re-reads old fixes as today's and repeats the rejected approach.
    """
    repo.create_task(spec("t1"))
    to_reviewing(repo, "t1")
    with repo.db.transaction() as conn:
        for n in (1, 2, 3):
            conn.execute(
                "INSERT INTO task_attempts(id,task_id,attempt_no,base_commit,base_branch,"
                "base_integration_commit) VALUES(?,?,?,?,?,?)",
                (f"a{n}", "t1", n, "abc", "main", "abc"))
        conn.execute("UPDATE tasks SET retry_count=0 WHERE id='t1'")   # user's 重试
    assert repo.apply_review(review("t1", "REWORK", ["fix it"])) == S.READY
    assert repo.rework_notes("t1") == ["[attempt 3][审核打回] fix it"]


def test_duplicate_merge_event_is_idempotent(repo):
    repo.create_tasks([spec("a"), spec("b", ["a"])])
    to_reviewing(repo, "a")
    repo.apply_review(review("a", "PASS"))
    assert repo.record_merge("a", "sha1") is True
    assert repo.record_merge("a", "sha1") is False        # duplicate event: no second merge
    with pytest.raises(TransitionError):
        repo.record_merge("a", "other-sha")
    assert repo.status_of("a") == S.COMPLETED
    assert repo.promote_ready() == ["b"]                   # dependency now satisfied


def test_failed_execution_retries_then_blocks(repo):
    repo.create_task(spec("t1"))
    repo.promote_ready()
    for _ in range(3):
        c = repo.claim_next("developer-a", "m", 60)
        repo.mark_running(c)
        assert repo.finish_execution(c, success=False, exit_code=1, error="boom") == S.READY
    c = repo.claim_next("developer-a", "m", 60)
    repo.mark_running(c)
    assert repo.finish_execution(c, success=False, exit_code=1) == S.BLOCKED


def test_user_can_retry_blocked_task(repo):
    repo.create_task(spec("t1"))
    repo.promote_ready()
    for _ in range(4):
        c = repo.claim_next("developer-a", "m", 60)
        repo.mark_running(c)
        last = repo.finish_execution(c, success=False, exit_code=1)
    assert last == S.BLOCKED
    assert repo.retry_blocked("p1") == ["t1"]
    c = repo.claim_next("developer-a", "m", 60)
    assert c is not None and c.task.id == "t1"
    repo.mark_running(c)
    assert repo.finish_execution(c, success=False, exit_code=1) == S.READY


def test_retry_blocked_can_be_limited_to_one_plan(repo):
    for tid in ("old", "new"):
        repo.create_task(spec(tid))
    repo.promote_ready()
    for tid in ("old", "new"):
        for _ in range(4):
            c = repo.claim_next("developer-a", "m", 60, None, [tid])
            repo.mark_running(c)
            repo.finish_execution(c, success=False, exit_code=1)
    assert repo.retry_blocked("p1", ["new"]) == ["new"]
    assert repo.status_of("old") == S.BLOCKED


def test_retry_blocked_respects_unfinished_dependencies(repo):
    """A requeued task must not jump ahead of an upstream that has not completed.

    ``retry_blocked`` clears BLOCKED, but its dependency guard still decides between
    READY (upstream done) and PENDING (still waiting). Requeueing everything at once must
    not put a dependent back in the queue ahead of its upstream.
    """
    repo.create_tasks([spec("up"), spec("down", deps=["up"])])
    repo.promote_ready()                       # `up` READY, `down` stays PENDING
    repo.transition("down", S.BLOCKED, reason="upstream failed")

    assert repo.retry_blocked("p1") == ["down"]
    assert repo.status_of("down") == S.PENDING  # `up` is READY, not COMPLETED
    assert repo.status_of("up") == S.READY


def test_reopen_supersedes_the_previous_merge(repo):
    """A reopened task must be able to record its new merge.

    uq_merge_artifact allows one MERGE per task; without superseding the old row the
    merge queue would raise on every retry *after* fast-forwarding integration, which
    left the task stuck in MERGE_QUEUED with a merge nobody could record.
    """
    repo.create_tasks([spec("a")])
    to_reviewing(repo, "a")
    repo.apply_review(review("a", "PASS"))
    assert repo.record_merge("a", "sha1") is True
    repo.reopen_task("a", reason="merged without the real work")
    assert repo.latest_artifact("a", "MERGE") is None
    assert repo.latest_artifact("a", "MERGE_SUPERSEDED")["commit_sha"] == "sha1"
    to_reviewing(repo, "a")
    repo.apply_review(review("a", "PASS"))
    assert repo.record_merge("a", "sha2") is True
    assert repo.status_of("a") == S.COMPLETED
    assert repo.merged_commit_of("a") == "sha2"


def test_transition_returns_the_status_it_just_wrote(repo):
    """`transition()` returns the *new* status, not the one it replaced."""
    repo.create_tasks([spec("a")])
    repo.promote_ready()
    repo.transition("a", S.ASSIGNED)
    assert repo.transition("a", S.RUNNING) == S.RUNNING
    assert repo.status_of("a") == S.RUNNING
    assert repo.transition("a", S.TESTING) == S.TESTING
    assert repo.status_of("a") == S.TESTING
