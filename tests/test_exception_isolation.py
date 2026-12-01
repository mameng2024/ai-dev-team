"""L3: a failing callback / a single unrecoverable task must not strand the run."""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from ai_dev_team.domain import ReviewResult, TaskSpec, TaskStatus
from ai_dev_team.executors import DryRunExecutor
from ai_dev_team.pipeline import resume_stuck
from ai_dev_team.scheduler import DurableScheduler, WorkerSpec

WORKERS = [WorkerSpec("developer-a", "deepseek/deepseek-flash"),
           WorkerSpec("developer-b", "deepseek/deepseek-flash")]


def _spec(tid, deps=()):
    return TaskSpec(id=tid, project_id="p1", title=tid, description="x",
                    acceptance_criteria=["ok"], dependencies=list(deps))


def test_on_testing_failure_does_not_kill_the_run(repo, caplog):
    repo.create_tasks([_spec("a"), _spec("b"), _spec("c", ["b"])])

    async def pipeline(tid):
        if tid == "a":
            raise RuntimeError("pipeline exploded")
        repo.start_review(tid)
        repo.apply_review(ReviewResult(task_id=tid, verdict="PASS", score=90,
                                       reviewer_model="deepseek/deepseek-v4-pro"))
        repo.record_merge(tid, f"sha-{tid}")

    sched = DurableScheduler(repo, DryRunExecutor(0.01), WORKERS,
                             lambda c: Path("."), poll_seconds=0.01,
                             on_testing=pipeline)
    with caplog.at_level(logging.ERROR, logger="ai_dev_team.scheduler"):
        report = asyncio.run(sched.run_until_idle())   # must return, not raise

    statuses = {t["id"]: t["status"] for t in repo.list_tasks()}
    assert statuses == {"a": "TESTING", "b": "COMPLETED", "c": "COMPLETED"}
    assert report.outcomes["a"] == "TESTING"
    assert "on_testing failed for a" in caplog.text


class _Pipeline:
    def process(self, task_id):
        if task_id == "p1:T1":
            raise RuntimeError("review exploded")
        if task_id == "p1:T4":
            return TaskStatus.MERGE_QUEUED
        return TaskStatus.COMPLETED


class _Merger:
    def process(self, task_id):
        raise RuntimeError("merge exploded")


def _drive_to_testing(repo, tid):
    repo.promote_ready()
    claim = repo.claim_next("developer-a", "m", 60)
    assert claim is not None and claim.task.id == tid
    repo.mark_running(claim)
    repo.finish_execution(claim, success=True, exit_code=0)
    assert repo.status_of(tid) == TaskStatus.TESTING


def test_resume_stuck_isolates_per_task_failures(repo, caplog):
    for tid in ("p1:T1", "p1:T2", "p1:T3", "p1:T4"):
        repo.create_tasks([_spec(tid)])
        _drive_to_testing(repo, tid)

    with caplog.at_level(logging.ERROR, logger="ai_dev_team.pipeline"):
        out = resume_stuck(repo, "p1", _Pipeline(), _Merger())

    # T1 (pipeline raises) and T4 (merger raises) are skipped; T2/T3 still resume.
    assert out == {"p1:T2": "COMPLETED", "p1:T3": "COMPLETED"}
    assert "could not resume p1:T1" in caplog.text
    assert "could not resume p1:T4" in caplog.text
