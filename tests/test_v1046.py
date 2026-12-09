"""v10.46: ruling on a Developer contract dispute from the issues page.

Two rulings exist for a BLOCKED task whose last_error starts with 需裁决:
- support: verification task passes on its latest TEST_REPORT (zero diff is
  correct there, not an empty change) -> COMPLETED with a dispute-check
  program review row.
- reject: requeue the single task with a fresh retry budget -> READY/PENDING.

Support refuses honestly when the evidence is missing: no passing
TEST_REPORT, a non-verification task, or contract_refs with no passing
CONTRACT_REPORT (a human ruling never invents a contract pass).
"""
import pytest

from ai_dev_team.domain import TaskSpec, TaskStatus
from ai_dev_team.repository import ALLOWED
from ai_dev_team.store.errors import TransitionError

DISPUTE = "需裁决：开发者异议：This verification task requires the worktree to stay unchanged"


def _task(repo, tid, title="Run full regression suite", deps=(), contract_refs=()):
    repo.create_tasks([TaskSpec(id=tid, project_id="p1", title=title,
                                description="d", acceptance_criteria=["ok"],
                                dependencies=list(deps),
                                contract_refs=list(contract_refs))])


def _dispute(repo, tid, last_error=DISPUTE):
    with repo.db.transaction() as conn:
        conn.execute("UPDATE tasks SET status='BLOCKED', last_error=? WHERE id=?",
                     (last_error, tid))


def _report(repo, tid, passed=True):
    repo.add_artifact(tid, "TEST_REPORT",
                      {"passed": passed, "commands": [], "scope": "full"})


def _reviews(repo, tid):
    with repo.db.connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM reviews WHERE task_id=?", (tid,)).fetchall()]


def test_blocked_may_complete_only_via_dispute_support():
    assert TaskStatus.COMPLETED in ALLOWED[TaskStatus.BLOCKED]


def test_support_verification_task_passes_on_test_report(repo):
    _task(repo, "p1:t1")
    _dispute(repo, "p1:t1")
    _report(repo, "p1:t1", passed=True)
    assert repo.resolve_dispute("p1:t1", "support") == TaskStatus.COMPLETED
    row = repo.get_task("p1:t1")
    assert row["status"] == "COMPLETED"
    assert row["last_error"] is None
    reviews = _reviews(repo, "p1:t1")
    assert len(reviews) == 1
    assert reviews[0]["verdict"] == "PASS"
    assert reviews[0]["reviewer_model"] == "dispute-check"
    assert reviews[0]["score"] == 100
    assert [e["event_type"] for e in repo.events("p1:t1")].count("DISPUTE_RESOLVED") == 1


def test_support_requires_passing_test_report(repo):
    _task(repo, "p1:t1")
    _dispute(repo, "p1:t1")
    with pytest.raises(TransitionError, match="没有通过的测试报告"):
        repo.resolve_dispute("p1:t1", "support")
    _report(repo, "p1:t1", passed=False)
    with pytest.raises(TransitionError, match="没有通过的测试报告"):
        repo.resolve_dispute("p1:t1", "support")
    assert repo.status_of("p1:t1") == TaskStatus.BLOCKED


def test_support_rejects_non_verification_task(repo):
    _task(repo, "p1:t1", title="Implement login")
    _dispute(repo, "p1:t1")
    _report(repo, "p1:t1", passed=True)
    with pytest.raises(TransitionError, match="不是验证任务"):
        repo.resolve_dispute("p1:t1", "support")
    assert repo.status_of("p1:t1") == TaskStatus.BLOCKED


def test_support_rejects_non_dispute_blocked(repo):
    _task(repo, "p1:t1")
    _dispute(repo, "p1:t1", last_error="boom: model 429")
    _report(repo, "p1:t1", passed=True)
    with pytest.raises(TransitionError, match="没有待裁决的开发者异议"):
        repo.resolve_dispute("p1:t1", "support")


def test_support_requires_contract_report_when_refs(repo):
    _task(repo, "p1:t1", contract_refs=["src/calc.py"])
    _dispute(repo, "p1:t1")
    _report(repo, "p1:t1", passed=True)
    with pytest.raises(TransitionError, match="合同检查未跑出通过结果"):
        repo.resolve_dispute("p1:t1", "support")
    repo.add_artifact("p1:t1", "CONTRACT_REPORT",
                      {"passed": True, "source": "verify", "checks": []})
    assert repo.resolve_dispute("p1:t1", "support") == TaskStatus.COMPLETED


def test_reject_requeues_single_task(repo):
    _task(repo, "p1:t1")
    _dispute(repo, "p1:t1")
    with repo.db.transaction() as conn:
        conn.execute("UPDATE tasks SET retry_count=2 WHERE id='p1:t1'")
    assert repo.resolve_dispute("p1:t1", "reject") == TaskStatus.READY
    row = repo.get_task("p1:t1")
    assert row["status"] == "READY"
    assert row["retry_count"] == 0
    assert row["last_error"] is None


def test_reject_with_open_dep_goes_pending(repo):
    _task(repo, "p1:t1")
    _task(repo, "p1:t2", deps=["p1:t1"])
    _dispute(repo, "p1:t2")
    assert repo.resolve_dispute("p1:t2", "reject") == TaskStatus.PENDING


def test_reject_rejects_non_dispute_blocked(repo):
    _task(repo, "p1:t1")
    _dispute(repo, "p1:t1", last_error="boom: model 429")
    with pytest.raises(TransitionError, match="没有待裁决的开发者异议"):
        repo.resolve_dispute("p1:t1", "reject")


def test_resolve_bad_decision_and_unknown_task(repo):
    _task(repo, "p1:t1")
    _dispute(repo, "p1:t1")
    with pytest.raises(ValueError, match="decision 只能是"):
        repo.resolve_dispute("p1:t1", "maybe")
    with pytest.raises(KeyError):
        repo.resolve_dispute("p1:nope", "reject")


def test_support_unblocks_dependents(repo):
    _task(repo, "p1:t1")
    _task(repo, "p1:t2", deps=["p1:t1"])
    _dispute(repo, "p1:t1")
    _report(repo, "p1:t1", passed=True)
    repo.resolve_dispute("p1:t1", "support")
    assert repo.promote_ready("p1") == ["p1:t2"]
    assert repo.status_of("p1:t2") == TaskStatus.READY
