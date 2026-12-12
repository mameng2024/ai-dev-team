import asyncio
from pathlib import Path

import pytest

from ai_dev_team.attempts import AttemptManager
from ai_dev_team.baseline import BaselineError, GitBaselineManager
from ai_dev_team.db import Database
from ai_dev_team.domain import TaskSpec
from ai_dev_team.executors import DryRunExecutor
from ai_dev_team.failures import FailureType
from ai_dev_team.repository import TaskRepository
from ai_dev_team.scheduler import DurableScheduler, WorkerSpec
from ai_dev_team.worktrees import WorktreeManager, git


def commit_file(repo: Path, name: str, text: str, message: str) -> str:
    (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def git_repo(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "origin"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    c1 = commit_file(repo, "calc_demo.py", "def add(a, b):\n    return a + b\n", "base")
    git(repo, "checkout", "-b", "aidt/p1/integration")
    c2 = commit_file(repo, "calc_demo.py",
                     "def add(a, b):\n    return a + b\n\ndef power(a, b):\n    return a ** b\n",
                     "add power")
    git(repo, "checkout", "main")
    return repo, c1, c2


def managers(repo, origin):
    wt = WorktreeManager(origin, "p1")
    baseline = GitBaselineManager(repo, origin, "p1")
    return wt, AttemptManager(repo, wt, baseline)


def test_first_attempt_records_full_base_and_unique_worktree(repo, tmp_path):
    origin, _c1, c2 = git_repo(tmp_path)
    repo.create_task(TaskSpec(id="b", project_id="p1", title="b", description="x",
                              acceptance_criteria=["ok"]))
    wt, attempts = managers(repo, origin)
    a1 = attempts.open("b")
    assert a1.attempt_no == 1
    assert a1.base_commit == c2 and len(a1.base_commit) == 40
    assert a1.worktree_path == wt.path_for_attempt("b", a1.id)
    assert a1.worktree_path.is_dir()
    assert a1.branch_name == wt.branch_for_attempt("b", a1.id)
    assert git(a1.worktree_path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() \
        == a1.branch_name
    assert a1.status == "CREATED"


def test_a_generated_env_file_is_never_committed(repo, tmp_path):
    """A `.env` the Developer writes must not enter the attempt branch.

    collect_diff hides untracked junk, but the commit path stages the whole worktree
    (`git add -A`): without the secret filter the credentials land in the branch that
    is later merged into integration.
    """
    origin, _c1, _c2 = git_repo(tmp_path)
    repo.create_task(TaskSpec(id="b", project_id="p1", title="b", description="x",
                              acceptance_criteria=["ok"]))
    wt, attempts = managers(repo, origin)
    a1 = attempts.open("b")
    work = a1.worktree_path
    (work / ".env").write_text("API_KEY=sk-live-secret\n")
    (work / "calc_demo.py").write_text("def add(a, b):\n    return a + b\n")
    wt.commit_workspace(work, "task b")
    tracked = git(work, "ls-tree", "-r", "--name-only", "HEAD").stdout.split()
    assert "calc_demo.py" in tracked
    assert ".env" not in tracked
    assert ".env" in git(work, "status", "--porcelain", "-uall").stdout


def test_retry_gets_new_worktree_branch_and_preserves_old_files(repo, tmp_path):
    origin, _c1, _c2 = git_repo(tmp_path)
    repo.create_task(TaskSpec(id="b", project_id="p1", title="b", description="x",
                              acceptance_criteria=["ok"]))
    _wt, attempts = managers(repo, origin)
    a1 = attempts.begin(attempts.open("b"))
    (a1.worktree_path / "untracked.txt").write_text("keep me", encoding="utf-8")
    (a1.worktree_path / "calc_demo.py").write_text("edited\n", encoding="utf-8")
    attempts.finish(a1, status="FAILED",
                    failure_type=FailureType.IMPLEMENTATION_ERROR.value)

    a2 = attempts.open("b", reason="retry:implementation_error")
    assert a2.attempt_no == 2
    assert a2.id != a1.id
    assert a2.worktree_path != a1.worktree_path
    assert a2.branch_name != a1.branch_name
    assert a1.worktree_path.is_dir() and a2.worktree_path.is_dir()      # both kept
    assert (a1.worktree_path / "untracked.txt").read_text() == "keep me"
    assert (a1.worktree_path / "calc_demo.py").read_text() == "edited\n"


def test_history_survives_restart(repo, tmp_path):
    origin, _c1, _c2 = git_repo(tmp_path)
    repo.create_task(TaskSpec(id="b", project_id="p1", title="b", description="x",
                              acceptance_criteria=["ok"]))
    _wt, attempts = managers(repo, origin)
    a1 = attempts.open("b")
    attempts.finish(a1, status="FAILED", failure_type="implementation_error")
    a2 = attempts.open("b", reason="retry")

    fresh_repo = TaskRepository(Database(repo.db.path))
    fresh_wt = WorktreeManager(origin, "p1")
    fresh = AttemptManager(fresh_repo, fresh_wt,
                           GitBaselineManager(fresh_repo, origin, "p1"))
    history = fresh.history("b")
    assert [a.attempt_no for a in history] == [1, 2]
    assert [a.id for a in history] == [a1.id, a2.id]
    assert history[0].failure_type == "implementation_error"
    assert history[0].status == "FAILED"
    assert history[1].base_commit == history[0].base_commit


def test_baseline_error_does_not_create_an_attempt(repo, tmp_path):
    origin, _c1, _c2 = git_repo(tmp_path)
    repo.create_tasks([
        TaskSpec(id="a", project_id="p1", title="a", description="x", acceptance_criteria=["ok"]),
        TaskSpec(id="b", project_id="p1", title="b", description="x", acceptance_criteria=["ok"],
                 dependencies=["a"]),
    ])
    _wt, attempts = managers(repo, origin)
    with pytest.raises(BaselineError):
        attempts.open("b")
    assert attempts.history("b") == []


def test_scheduler_opens_an_attempt_and_links_the_execution(repo, tmp_path):
    origin, _c1, c2 = git_repo(tmp_path)
    repo.create_task(TaskSpec(id="b", project_id="p1", title="b", description="x",
                              acceptance_criteria=["ok"]))
    _wt, attempts = managers(repo, origin)
    sched = DurableScheduler(
        repo, DryRunExecutor(0.01), [WorkerSpec("developer-a", "m")],
        lambda claim: Path("."), poll_seconds=0.01, attempt_manager=attempts)
    report = asyncio.run(sched.run_until_idle())
    assert report.outcomes["b"] == "TESTING"
    attempt = attempts.latest("b")
    assert attempt is not None
    assert attempt.base_commit == c2
    assert attempt.status == "TESTING"
    assert attempt.worktree_path.is_dir()
    execution = repo.latest_execution("b")
    assert execution["attempt_id"] == attempt.id


def test_attempt_number_never_reuses_an_old_id(repo, tmp_path):
    origin, _c1, _c2 = git_repo(tmp_path)
    repo.create_task(TaskSpec(id="b", project_id="p1", title="b", description="x",
                              acceptance_criteria=["ok"]))
    _wt, attempts = managers(repo, origin)
    ids = [attempts.open("b").id for _ in range(3)]
    assert len(set(ids)) == 3
    assert [a.attempt_no for a in attempts.history("b")] == [1, 2, 3]


def test_attempt_branch_cannot_collide_with_a_task_branch(tmp_path):
    """git cannot hold both `aidt/p/T1` and `aidt/p/T1/<attempt>`.

    The legacy per-task branch must live in a different namespace, or every retry of a
    task that once had a legacy worktree fails with "cannot lock ref".
    """
    project = tmp_path / "proj"
    project.mkdir()
    git(project, "init", "-q", "-b", "main")
    (project / "a.txt").write_text("x")
    git(project, "add", ".")
    git(project, "commit", "-qm", "base")
    wt = WorktreeManager(project, "p1", "main")
    base = git(project, "rev-parse", "HEAD").stdout.strip()

    wt.ensure_task("p1:T1")                       # legacy per-task branch
    assert wt.branch_exists("aidt/p1/T1")

    attempt = "11111111-1111-1111-1111-111111111111"
    path = wt.ensure_attempt("p1:T1", attempt, base)
    assert path.is_dir()
    assert wt.branch_exists(wt.branch_for_attempt("p1:T1", attempt))
