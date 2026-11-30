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
