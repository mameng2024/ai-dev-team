from pathlib import Path
from types import SimpleNamespace

from ai_dev_team.domain import ReviewResult, TaskSpec
from ai_dev_team.gates import IntegrationGate, IntegrationManager, ReviewGate, git_state
from ai_dev_team.tester import TestReport
from ai_dev_team.worktrees import WorktreeManager, git


def spec(i, deps=(), **kw):
    return TaskSpec(id=i, project_id="p1", title=i, description="x",
                    acceptance_criteria=["works"], dependencies=list(deps), **kw)


def git_repo(tmp_path: Path) -> Path:
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-b", "main")
    (origin / "app.py").write_text("x = 1\n", encoding="utf-8")
    git(origin, "add", "-A")
    git(origin, "commit", "-m", "base")
    return origin


def test_review_gate_requires_dependencies_tests_and_diff(repo):
    repo.create_tasks([spec("a"), spec("b", ["a"])])
    gate = ReviewGate().evaluate(repo, "b", test_report=None, diff=None,
                                 attempt=None, workspace=None)
    assert gate.blocked is True
    assert any(c.name == "dependencies" and not c.passed for c in gate.checks)
    assert any(c.name == "tests" and not c.passed for c in gate.checks)
    assert any(c.name == "diff" and not c.passed for c in gate.checks)


def test_review_gate_rejects_failed_tests_and_empty_diff(repo):
    repo.create_task(spec("a"))
    report = TestReport(passed=False)
    diff = SimpleNamespace(empty=True, deleted_tests=[], conflict_markers=[])
    gate = ReviewGate().evaluate(repo, "a", test_report=report, diff=diff)
    assert not gate.ok
    assert any(c.name == "tests" and not c.passed for c in gate.checks)
    assert any(c.name == "deleted-tests" for c in gate.checks)


def test_review_gate_rejects_deleted_tests_and_conflicts(repo):
    repo.create_task(spec("a"))
    report = TestReport(passed=True)
    diff = SimpleNamespace(empty=False, deleted_tests=["tests/test_x.py"],
                           conflict_markers=["app.py"])
    gate = ReviewGate().evaluate(repo, "a", test_report=report, diff=diff)
    assert not gate.ok
    assert {c.name for c in gate.checks if not c.passed} >= {"deleted-tests",
                                                             "conflict-markers"}


def test_review_gate_requires_full_base_sha(repo):
    repo.create_task(spec("a"))
    report = TestReport(passed=True)
    diff = SimpleNamespace(empty=False, deleted_tests=[], conflict_markers=[])
    short = SimpleNamespace(base_commit="abc123", worktree_path=Path("."), id="x")
    gate = ReviewGate().evaluate(repo, "a", attempt=short, test_report=report, diff=diff)
    assert not gate.ok
    assert any(c.name == "baseline" and not c.passed for c in gate.checks)


def test_integration_gate_requires_a_pass_review_and_target(repo, tmp_path):
    origin = git_repo(tmp_path)
    wt = WorktreeManager(origin, "p1")
    repo.create_task(spec("a"))
    report = TestReport(passed=True)
    diff = SimpleNamespace(empty=False, deleted_tests=[], conflict_markers=[])
    attempt = SimpleNamespace(base_commit="a" * 40, worktree_path=tmp_path, id="att")

    no_target = IntegrationGate().evaluate(repo, "a", attempt=attempt,
                                           test_report=report, diff=diff,
                                           worktrees=None)
    assert not no_target.ok
    assert any(c.name == "integration-target" and not c.passed
               for c in no_target.checks)

    wt.ensure_integration()
    no_review = IntegrationGate().evaluate(repo, "a", attempt=attempt,
                                           test_report=report, diff=diff,
                                           worktrees=wt)
    assert any(c.name == "review-pass" and not c.passed for c in no_review.checks)


def to_reviewing(repo, tid):
    repo.promote_ready()
    claim = repo.claim_next("developer-a", "m", 60)
    repo.mark_running(claim)
    repo.finish_execution(claim, success=True, exit_code=0)
    repo.start_review(tid)


def test_integration_gate_passes_with_tests_and_review(repo, tmp_path):
    origin = git_repo(tmp_path)
    wt = WorktreeManager(origin, "p1")
    wt.ensure_integration()
    repo.create_task(spec("a"))
    to_reviewing(repo, "a")
    repo.apply_review(ReviewResult(task_id="a", verdict="PASS", score=90,
                                   reviewer_model="m"))
    attempt = SimpleNamespace(base_commit=git(origin, "rev-parse", "HEAD").stdout.strip(),
                              worktree_path=tmp_path, id="att")
    gate = IntegrationGate().evaluate(
        repo, "a", attempt=attempt, test_report=TestReport(passed=True),
        diff=SimpleNamespace(empty=False, deleted_tests=[], conflict_markers=[]),
        worktrees=wt)
    assert gate.ok, gate.reasons()
    assert {c.name for c in gate.checks} >= {"dependencies", "tests", "review-pass",
                                            "integration-target"}


def test_git_state_detects_untracked_outside_scope_and_conflicts(tmp_path):
    origin = git_repo(tmp_path)
    (origin / "owned.py").write_text("x\n", encoding="utf-8")
    (origin / "stray.txt").write_text("stray\n", encoding="utf-8")
    state = git_state(origin, owned_files=["owned.py"])
    assert "stray.txt" in state["untracked"]
    assert state["outside_scope"] == ["stray.txt"]

    (origin / "owned.py").write_text("<<<<<<< HEAD\na\n=======\nb\n>>>>>>> x\n",
                                     encoding="utf-8")
    # A dirty tracked file is neither a conflict nor an untracked scope violation.
    assert git_state(origin, owned_files=["owned.py"])["conflicts"] == []


def test_integration_manager_records_history(repo):
    repo.create_task(spec("a"))
    manager = IntegrationManager(repo)
    rid = manager.record("p1", "a", source_commit="b" * 40,
                         integration_before="c" * 40,
                         integration_after="d" * 40)
    assert rid
    history = manager.history("p1")
    assert len(history) == 1
    assert history[0]["integration_before"] == "c" * 40
    assert history[0]["integration_after"] == "d" * 40
    assert any(e["event_type"] == "INTEGRATION_RECORDED" for e in repo.events("a"))
