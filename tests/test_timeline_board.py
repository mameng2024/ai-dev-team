"""Package 6: activity timeline events, per-task usage, board diff/cost fields."""
from ai_dev_team.domain import TaskSpec


def _task(repo, tid="p1:t1"):
    repo.create_tasks([TaskSpec(id=tid, project_id="p1", title="任务一",
                                description="d", acceptance_criteria=["ok"])])


def test_recent_events_newest_first_with_titles(repo):
    _task(repo)
    repo.add_event("PLAN_SAVED", project_id="p1", tasks=1)
    repo.add_event("CUSTOM_NOTE", project_id="p1", task_id="p1:t1")
    items = repo.recent_events("p1")
    assert [i["event_type"] for i in items][:2] == ["CUSTOM_NOTE", "PLAN_SAVED"]
    assert items[0]["task_title"] == "任务一"
    assert items[0]["payload"] == {}
    assert repo.recent_events("other") == []


def test_usage_by_task_groups_tokens(repo):
    _task(repo)
    repo.record_call(role="developer-a", kind="llm", model="deepseek-chat",
                     status="OK", input_tokens=100, output_tokens=50,
                     task_id="p1:t1", project_id="p1")
    repo.record_call(role="developer-a", kind="llm", model="deepseek-chat",
                     status="OK", input_tokens=10, output_tokens=5,
                     task_id="p1:t1", project_id="p1")
    rows = repo.usage_by_task(["p1:t1"])
    assert len(rows) == 1
    assert rows[0]["calls"] == 2
    assert rows[0]["input_tokens"] == 110 and rows[0]["output_tokens"] == 55
    assert repo.usage_by_task([]) == []


def test_dashboard_attaches_diff_and_merge(repo):
    _task(repo)
    repo.add_artifact("p1:t1", "DIFF_STATS",
                      {"head": "abc", "files": [
                          {"path": "a.py", "status": "M", "added": 10, "removed": 2},
                          {"path": "b.py", "status": "A", "added": 5, "removed": 0}],
                       "truncated": False}, commit_sha="abc")
    snap = repo.dashboard("p1")
    [t] = snap["tasks"]
    assert t["diff"] == {"files": 2, "added": 15, "removed": 2}
    assert "diff_stats_json" not in t
