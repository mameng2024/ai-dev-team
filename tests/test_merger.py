"""Merge queue: completing one task unlocks only its own project/plan."""
from types import SimpleNamespace

from ai_dev_team.domain import TaskSpec
from ai_dev_team.merger import MergeQueue
from ai_dev_team.tester import Tester


def test_complete_promotes_only_the_merged_tasks_project(repo):
    repo.create_project("p2", "other", str(repo.db.path.parent / "other"))
    repo.create_tasks([
        TaskSpec(id="p1:M", project_id="p1", title="merged", description="d",
                 acceptance_criteria=["ok"]),
        TaskSpec(id="p1:P", project_id="p1", title="same project", description="d",
                 acceptance_criteria=["ok"]),
        TaskSpec(id="p2:T", project_id="p2", title="other project", description="d",
                 acceptance_criteria=["ok"]),
    ])
    with repo.db.transaction() as conn:
        conn.execute("UPDATE tasks SET status='MERGE_QUEUED' WHERE id='p1:M'")
    mq = MergeQueue(repo, SimpleNamespace(remove_task=lambda task_id: None), Tester())
    assert mq._complete("p1:M", "sha-1").value == "COMPLETED"
    assert repo.status_of("p1:P").value == "READY"
    assert repo.status_of("p2:T").value == "PENDING"


def test_drain_cleans_superseded_unmerged_branches(repo, tmp_path):
    import subprocess

    from ai_dev_team.worktrees import WorktreeManager, git

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo_dir)], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "t@e.com"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "T"], check=True)
    (repo_dir / "a.txt").write_text("hi\n")
    subprocess.run(["git", "-C", str(repo_dir), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-q", "-m", "init"], check=True)

    wt = WorktreeManager(repo_dir, "p1", "main", root=tmp_path / "wt")
    task_ws = wt.ensure_task("p1:OLD")
    (task_ws / "wip.txt").write_text("unmerged\n")
    wt.commit_task("p1:OLD", "unmerged wip")
    assert wt._branch_exists(wt.branch_for("p1:OLD"))

    repo.create_task(TaskSpec(id="p1:OLD", project_id="p1", title="old", description="d",
                              acceptance_criteria=["ok"]))
    repo.save_plan("p1", "new plan", {"summary": "s"}, [], worktrees=wt)
    assert repo.status_of("p1:OLD").value == "CANCELLED"
    assert not wt.path_for("p1:OLD").exists()
    # Unmerged branch survives save_plan, then gets cleaned once the merge queue drains.
    assert wt._branch_exists(wt.branch_for("p1:OLD"))
    mq = MergeQueue(repo, wt, Tester())
    cleaned = mq.cleanup_superseded("p1", async_run=False)
    assert cleaned == ["p1:OLD"]
    assert not wt._branch_exists(wt.branch_for("p1:OLD"))
    assert git(repo_dir, "branch", "--list", wt.branch_for("p1:OLD")).stdout.strip() == ""
