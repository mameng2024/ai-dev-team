"""P3 pipeline: TESTING -> test gate -> independent review -> PASS / REWORK / BLOCKED.

Runs after a Developer finishes (DurableScheduler.on_testing) and outside the Developer
semaphore, so reviews never take a Developer slot.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path

from .contract import RequirementContract
from .contract_verifier import ContractVerifier
from .domain import TaskStatus
from .gitdiff import collect_diff
from .repository import TaskRepository
from .reviewer import Reviewer, build_input
from .tester import Tester

log = logging.getLogger(__name__)

TRANSIENT_MARKERS = ("RateLimit", "rate-limited", "429", "Timeout", "timed out",
                     "ServiceUnavailable", "APIConnection", "InternalServerError", "502", "503")


def _transient_text(text: str) -> bool:
    """The reviewer runs in another process, so its exception arrives as text."""
    return any(m in text for m in TRANSIENT_MARKERS)


class ReviewPipeline:
    def __init__(self, repo: TaskRepository, tester: Tester, reviewer: Reviewer,
                 workspace_fn: Callable[[str], Path], base_ref: str | None = None,
                 review_attempts: int = 2, review_pause_s: float = 60.0, sleep=None):
        import time
        self.review_attempts = max(1, review_attempts)
        self.review_pause_s = review_pause_s
        self.sleep = sleep or time.sleep
        self.repo = repo
        self.tester = tester
        self.reviewer = reviewer
        self.workspace_fn = workspace_fn
        self.base_ref = base_ref

    async def __call__(self, task_id: str) -> TaskStatus:
        return await asyncio.to_thread(self.process, task_id)

    def process(self, task_id: str) -> TaskStatus:
        status = self.repo.status_of(task_id)
        if status == TaskStatus.REVIEWING:       # retry a review that errored earlier
            return self._review(task_id)
        if status != TaskStatus.TESTING:
            raise ValueError(f"{task_id} is {status}, expected TESTING or REVIEWING")
        ws = self.workspace_fn(task_id)
        report = self.tester.run_checks(ws)
        self.repo.add_artifact(task_id, "TEST_REPORT", report.model_dump())
        if not report.passed:
            log.info("%s: tests failed -> rework", task_id)
            return self.repo.fail_tests(task_id, report.failures())
        diff = collect_diff(ws, self._base(task_id))
        markers = diff.conflict_markers
        if markers:
            return self.repo.fail_tests(task_id, [
                "Unresolved merge conflict markers remain in: " + ", ".join(markers)],
                source="合并冲突", reason="conflict markers left")
        if diff.empty:
            return self.repo.fail_tests(task_id, [
                ("No code changes were found in the workspace; implement the task."
                 "（没有任何代码改动才被打回。常见原因：模型被限流/报错后会话直接结束，"
                 "或误以为任务已完成——请真正动手写代码）")],
                source="空改动", reason="empty diff")
        contract_data = self.repo.contract_for_task(task_id)
        if contract_data:
            contract = RequirementContract.model_validate(contract_data)
            task = self.repo.task_spec(task_id)
            contract_report = ContractVerifier().verify_task(
                ws, task, contract, diff_files=[f.path for f in diff.files],
                base_ref=self._base(task_id))
            self.repo.add_artifact(task_id, "CONTRACT_REPORT",
                                   contract_report.model_dump())
            if not contract_report.passed:
                return self.repo.fail_tests(
                    task_id, contract_report.failures(), source="需求契约",
                    reason="contract verification failed")
        self.repo.start_review(task_id)
        return self._review(task_id, report=report, diff=diff)

    def _review(self, task_id: str, report=None, diff=None) -> TaskStatus:
        ws = self.workspace_fn(task_id)
        report = report or self.tester.run_checks(ws)
        diff = diff or collect_diff(ws, self._base(task_id))
        contract_data = self.repo.contract_for_task(task_id)
        contract = RequirementContract.model_validate(contract_data) if contract_data else None
        contract_artifact = self.repo.latest_artifact(task_id, "CONTRACT_REPORT")
        contract_report = contract_artifact["metadata"] if contract_artifact else None
        inp = build_input(self.repo.task_spec(task_id), self.repo.rework_notes(task_id),
                          diff, report, contract=contract,
                          contract_report=contract_report)
        for attempt in range(1, self.review_attempts + 1):
            live = self._start_live(task_id)
            try:
                result, out = self.reviewer.review(inp, diff_empty=diff.empty)
                self._end_live(live)
                break
            except Exception as exc:  # noqa: BLE001 - stays REVIEWING; `review` command retries
                self._end_live(live, f"{type(exc).__name__}: {exc}")
                log.error("%s: review failed (attempt %d/%d): %s", task_id, attempt,
                          self.review_attempts, exc)
                self.repo.add_artifact(task_id, "REVIEW_ERROR",
                                       {"error": str(exc)[:2000], "attempt": attempt})
                if attempt == self.review_attempts or not _transient_text(str(exc)):
                    return TaskStatus.REVIEWING
                # Rate limits on shared free pools usually clear within a minute.
                self.sleep(self.review_pause_s)
        self.repo.record_usage(out.model, out.input_tokens, out.output_tokens, "OK",
                               task_id=task_id)
        for call in out.calls:
            try:
                self.repo.record_call(**{**call, "task_id": task_id})
            except Exception as exc:  # noqa: BLE001 - the log must never block a review
                log.warning("%s: could not record reviewer call: %s", task_id, exc)
        execution = self.repo.latest_execution(task_id)
        self.repo.add_artifact(task_id, "DIFF_STATS", {
            "head": diff.head_sha, "files": [f.model_dump() for f in diff.files],
            "truncated": diff.truncated}, commit_sha=diff.head_sha)
        return self.repo.apply_review(result, execution["id"] if execution else None)

    LIVE_NOTE = ("（审核在独立进程中进行，没有数据库访问；结束后这条占位记录会被替换成"
                 "审核模型每次调用的完整输入和输出）")

    def _start_live(self, task_id: str) -> int | None:
        """The reviewer process has no database handle, so the pipeline writes a RUNNING
        placeholder for the board's live view while it waits on that process."""
        start = getattr(self.repo, "start_call", None)
        if start is None:
            return None
        try:
            task = self.repo.get_task(task_id)
            return start(role="reviewer", kind="llm", model=self._reviewer_model(),
                         task_id=task_id, project_id=task.get("project_id"),
                         input_text=self.LIVE_NOTE)
        except Exception as exc:  # noqa: BLE001 - the live view must never block a review
            log.warning("%s: could not record review start: %s", task_id, exc)
            return None

    def _end_live(self, call_id: int | None, error: str | None = None) -> None:
        if call_id is None:
            return
        try:
            if error is None:  # the real calls ride back in ReviewOutput.calls
                self.repo.discard_call(call_id)
            else:
                self.repo.record_call(role="reviewer", kind="llm", model=None, status="ERROR",
                                      output_text=error[-4000:], call_id=call_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("could not close review placeholder %s: %s", call_id, exc)

    def _reviewer_model(self) -> str | None:
        try:
            from .config import ModelRegistry
            return ModelRegistry.load(self.reviewer.config_path).get("reviewer").model
        except Exception:  # noqa: BLE001 - only a label on the live view
            return None

    def _base(self, task_id: str) -> str:
        if self.base_ref:
            return self.base_ref
        project = self.repo.get_project(self.repo.get_task(task_id)["project_id"])
        return project["default_branch"] if project else "main"


def review_then_merge(pipeline: ReviewPipeline, merger) -> Callable:
    """DurableScheduler.on_testing hook: test gate + review, then the serialized merge."""
    async def on_testing(task_id: str) -> None:
        if await pipeline(task_id) == TaskStatus.MERGE_QUEUED:
            await merger(task_id)
    return on_testing


def resume_stuck(repo: TaskRepository, project_id: str, pipeline: ReviewPipeline,
                 merger) -> dict[str, str]:
    """After a crash/restart: finish tasks left in TESTING, REVIEWING or MERGE_QUEUED
    (their Developer work is already in the worktree, so nothing is redone)."""
    out: dict[str, str] = {}
    for t in repo.list_tasks(project_id):
        st = t["status"]
        if st in (TaskStatus.TESTING.value, TaskStatus.REVIEWING.value):
            st = pipeline.process(t["id"]).value
        if st == TaskStatus.MERGE_QUEUED.value:
            st = merger.process(t["id"]).value
        if st != t["status"]:
            out[t["id"]] = st
    return out
