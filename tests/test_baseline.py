from pathlib import Path

import pytest

from ai_dev_team.baseline import BaselineError, GitBaselineManager, is_full_sha
from ai_dev_team.domain import TaskSpec
from ai_dev_team.worktrees import git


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


def mark_completed(repo, task_id: str, commit: str) -> None:
    repo.add_artifact(task_id, "MERGE", {}, commit_sha=commit)
    with repo.db.transaction() as conn:
        conn.execute("UPDATE tasks SET status='COMPLETED', commit_sha=? WHERE id=?",
                     (commit, task_id))


def test_resolve_records_full_sha_and_dependency_commits(repo, tmp_path):
    origin, _c1, c2 = git_repo(tmp_path)
    repo.create_tasks([
        TaskSpec(id="a", project_id="p1", title="a", description="x", acceptance_criteria=["ok"]),
        TaskSpec(id="b", project_id="p1", title="b", description="x", acceptance_criteria=["ok"],
                 dependencies=["a"]),
    ])
    mark_completed(repo, "a", c2)
    dm = GitBaselineManager(repo, origin, "p1")
    base = dm.resolve("b")
    assert base.base_commit == c2
    assert base.base_branch == "aidt/p1/integration"
    assert base.base_integration_commit == c2
    assert base.dependency_commits == (c2,)
    assert is_full_sha(base.base_commit) and len(base.base_commit) == 40


def test_stale_baseline_missing_dependency_commit_is_rejected(repo, tmp_path):
    origin, c1, c2 = git_repo(tmp_path)
    repo.create_tasks([
        TaskSpec(id="a", project_id="p1", title="a", description="x", acceptance_criteria=["ok"]),
        TaskSpec(id="b", project_id="p1", title="b", description="x", acceptance_criteria=["ok"],
                 dependencies=["a"]),
    ])
    mark_completed(repo, "a", c2)
    # Roll the integration branch back before the dependency landed: string equality
    # would pass but ancestry must fail.
    git(origin, "branch", "-f", "aidt/p1/integration", c1)
    dm = GitBaselineManager(repo, origin, "p1")
    with pytest.raises(BaselineError, match="not contained in baseline"):
        dm.resolve("b")


def test_unfinished_dependency_rejected(repo, tmp_path):
    origin, _c1, _c2 = git_repo(tmp_path)
    repo.create_tasks([
        TaskSpec(id="a", project_id="p1", title="a", description="x", acceptance_criteria=["ok"]),
        TaskSpec(id="b", project_id="p1", title="b", description="x", acceptance_criteria=["ok"],
                 dependencies=["a"]),
    ])
    dm = GitBaselineManager(repo, origin, "p1")
    with pytest.raises(BaselineError, match="not COMPLETED"):
        dm.resolve("b")


def test_completed_verification_dependency_adds_no_commit(repo, tmp_path):
    """T036/T037 regression: a verification task completes without a MERGE record."""
    origin, _c1, c2 = git_repo(tmp_path)
    repo.create_tasks([
        TaskSpec(id="a", project_id="p1", title="Run full test suite",
                 description="verify everything", acceptance_criteria=["ok"]),
        TaskSpec(id="b", project_id="p1", title="b", description="x",
                 acceptance_criteria=["ok"], dependencies=["a"]),
    ])
    with repo.db.transaction() as conn:
        conn.execute("UPDATE tasks SET status='COMPLETED' WHERE id='a'")
        repo._event(conn, "VERIFICATION_PASSED", task_id="a")
    dm = GitBaselineManager(repo, origin, "p1")
    base = dm.resolve("b")
    assert base.base_commit == c2
    assert base.dependency_commits == (c2,)


def test_completed_task_without_any_record_is_still_rejected(repo, tmp_path):
    origin, _c1, _c2 = git_repo(tmp_path)
    repo.create_tasks([
        TaskSpec(id="a", project_id="p1", title="a", description="x",
                 acceptance_criteria=["ok"]),
        TaskSpec(id="b", project_id="p1", title="b", description="x",
                 acceptance_criteria=["ok"], dependencies=["a"]),
    ])
    with repo.db.transaction() as conn:
        conn.execute("UPDATE tasks SET status='COMPLETED' WHERE id='a'")
    dm = GitBaselineManager(repo, origin, "p1")
    with pytest.raises(BaselineError, match="no recorded merge commit"):
        dm.resolve("b")


def test_short_or_unknown_commit_is_not_accepted(repo, tmp_path):
    origin, c1, _c2 = git_repo(tmp_path)
    dm = GitBaselineManager(repo, origin, "p1")
    assert dm.contains(c1[:12], c1) is False
    assert dm.contains("0" * 40, c1) is False
    assert dm.commit_exists(c1[:12]) is False
    assert dm.commit_exists(c1) is True


def test_verify_worktree_head_descends_from_base(repo, tmp_path):
    origin, _c1, c2 = git_repo(tmp_path)
    repo.create_task(TaskSpec(id="b", project_id="p1", title="b", description="x",
                              acceptance_criteria=["ok"]))
    dm = GitBaselineManager(repo, origin, "p1")
    base = dm.resolve("b")
    wt = tmp_path / "wt-b"
    git(origin, "worktree", "add", "-b", "aidt/p1/b", str(wt), "aidt/p1/integration")
    report = dm.verify(wt, base, expected_branch="aidt/p1/b")
    assert report.ok, report.problems
    assert report.head_commit == c2

    git(wt, "reset", "--hard", "HEAD~1")
    stale = dm.verify(wt, base, expected_branch="aidt/p1/b")
    assert not stale.ok
    assert any("does not descend" in p for p in stale.problems)


def test_wrong_branch_and_broken_worktree_are_reported(repo, tmp_path):
    origin, _c1, _c2 = git_repo(tmp_path)
    repo.create_task(TaskSpec(id="b", project_id="p1", title="b", description="x",
                              acceptance_criteria=["ok"]))
    dm = GitBaselineManager(repo, origin, "p1")
    base = dm.resolve("b")
    wt = tmp_path / "wt-b"
    git(origin, "worktree", "add", "-b", "aidt/p1/b", str(wt), "aidt/p1/integration")
    report = dm.verify(wt, base, expected_branch="aidt/p1/other")
    assert not report.ok
    assert any("expected aidt/p1/other" in p for p in report.problems)
    missing = dm.verify(tmp_path / "nope", base)
    assert not missing.ok and missing.problems == ["workspace missing"]
