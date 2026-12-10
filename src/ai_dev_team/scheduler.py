"""Deterministic scheduler.

- ``Scheduler``: the bounded semaphore primitive (kept from v0.1.0).
- ``DurableScheduler``: P1. SQLite-backed dispatch loop. Each Developer claims tasks
  through ``TaskRepository.claim_next`` (atomic lease), heartbeats the lease while the
  executor runs, and records the result. On start it recovers leases left behind by a
  crash, so a restart never loses or double-runs a task.

The scheduler stops a successful task at TESTING: the test gate and Reviewer (P3) and
the merge queue (P4) take over from there. ``on_testing`` lets tests or a later phase
plug that pipeline in.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from .baseline import BaselineError
from .contract import RequirementContract
from .contract_verifier import is_verification_task, obsolete_reason
from .domain import Claim, TaskSpec, TaskStatus, read_dispute
from .errors import classify, describe, is_programming
from .executors import CodeExecutor
from .failures import (
    FailureType,
    attempt_status_for_task,
    classify_execution,
    permanent_provider_marker,
)
from .gitdiff import collect_diff
from .handoff import (
    HandoffError,
    fast_lane_eligible,
    validate_developer_input,
    validate_verification_input,
)
from .repository import TaskRepository, TransitionError
from .verification import VerificationResult, VerificationRunner

if False:  # pragma: no cover - typing only, avoids a runtime import cycle
    from .attempts import AttemptManager

__all__ = ["DurableScheduler", "RunReport", "Scheduler", "WorkerSpec"]

log = logging.getLogger(__name__)
WorkerFn = Callable[[TaskSpec, str], Awaitable[None]]
WorkspaceFn = Callable[[Claim], Path]
OnTesting = Callable[[str], Awaitable[None]]
# Merges a task whose verification/obsolete completion found unmerged work
# (v10.38): (task_id, source) -> final status. ``source`` is the
# (worktree, branch, attempt) triple from find_unmerged_source.
OnMergeQueued = Callable[[str, tuple], Awaitable[TaskStatus]]


class Scheduler:
    """Small bounded dispatcher."""

    def __init__(self, max_parallel_tasks: int = 2):
        if max_parallel_tasks < 1:
            raise ValueError("max_parallel_tasks must be >= 1")
        self.semaphore = asyncio.Semaphore(max_parallel_tasks)

    async def run_one(self, task: TaskSpec, worker_id: str, worker_fn: WorkerFn) -> None:
        async with self.semaphore:
            await worker_fn(task, worker_id)

    async def run_batch(self, assignments: list[tuple[TaskSpec, str]], worker_fn: WorkerFn):
        await asyncio.gather(
            *(self.run_one(task, worker_id, worker_fn) for task, worker_id in assignments)
        )


@dataclass
class WorkerSpec:
    id: str
    model: str | None


@dataclass
class RunReport:
    claimed: list[tuple[str, str]] = field(default_factory=list)   # (task_id, worker)
    outcomes: dict[str, str] = field(default_factory=dict)        # task_id -> final status
    recovered: list[str] = field(default_factory=list)
    peak_concurrency: int = 0
    fatal: dict[str, dict] = field(default_factory=dict)          # task_id -> error dict


class DurableScheduler:
    def __init__(self, repo: TaskRepository, executor: CodeExecutor,
                 workers: list[WorkerSpec], workspace_fn: WorkspaceFn, *,
                 max_concurrency: int = 2, lease_seconds: int = 900,
                 heartbeat_seconds: float | None = None, timeout_seconds: int = 1800,
                 poll_seconds: float = 0.2, on_testing: OnTesting | None = None,
                 project_id: str | None = None, routing: dict[str, str] | None = None,
                 task_ids: list[str] | None = None,
                 verifier: VerificationRunner | None = None,
                 attempt_manager: AttemptManager | None = None,
                 on_merge_queued: OnMergeQueued | None = None):
        if not workers:
            raise ValueError("at least one developer worker is required")
        self.repo = repo
        self.executor = executor
        self.workers = workers
        self.workspace_fn = workspace_fn
        self.semaphore = asyncio.Semaphore(max_concurrency)
        self.lease_seconds = lease_seconds
        self.heartbeat_seconds = heartbeat_seconds or max(lease_seconds / 3, 1)
        self.timeout_seconds = timeout_seconds
        self.poll_seconds = poll_seconds
        self.on_testing = on_testing
        self.on_merge_queued = on_merge_queued
        self.project_id = project_id
        self.routing = routing or {}
        # Only run the task batch from the latest plan.  Without this, reopening a
        # project re-claims every old READY task, whose code is often already merged.
        self.task_ids = list(dict.fromkeys(task_ids)) if task_ids is not None else None
        self.verifier = verifier or VerificationRunner()
        self.attempt_manager = attempt_manager
        self._active = 0      # executions currently holding a semaphore slot
        self._inflight = 0    # claims not yet fully handled (incl. post-execution pipeline)
        self._wakeup: asyncio.Condition | None = None
        self.report = RunReport()

    async def _notify_wakeup(self) -> None:
        if self._wakeup is not None:
            async with self._wakeup:
                self._wakeup.notify_all()

    async def _wait_inflight(self) -> None:
        timeout = (max(self.poll_seconds * 10, 2.0)
                   if self.poll_seconds >= 0.1 else max(self.poll_seconds * 5, 0.05))
        if self._wakeup is None:
            await asyncio.sleep(timeout)
            return
        async with self._wakeup:
            if self._has_inflight():
                try:
                    await asyncio.wait_for(self._wakeup.wait(), timeout=timeout)
                except TimeoutError:
                    pass

    async def run_until_idle(self, max_idle_polls: int = 3) -> RunReport:
        """Run all workers until no task is READY/ASSIGNED/RUNNING for a few polls."""
        self._wakeup = asyncio.Condition()
        self.report.recovered = self.repo.recover_expired_leases(
            project_id=self.project_id)
        await asyncio.gather(*(self._worker_loop(w, max_idle_polls) for w in self.workers))
        return self.report

    async def _worker_loop(self, worker: WorkerSpec, max_idle_polls: int) -> None:
        idle = 0
        while idle < max_idle_polls:
            self.repo.promote_ready(self.project_id, task_ids=self.task_ids)
            claim: Claim | None = None
            try:
                # Claim only once a slot is free. Claiming first and then waiting on the
                # semaphore leaves that task ASSIGNED with a lease but no heartbeat, so a
                # long first task can let the queued task's lease expire and be recovered.
                async with self.semaphore:
                    claim = await asyncio.to_thread(
                        self.repo.claim_next, worker.id, worker.model, self.lease_seconds,
                        self.project_id, self.task_ids)
                    if claim is not None:
                        routed = self.model_for(claim.task, worker)
                        if routed and routed != claim.model_id:
                            self.repo.set_claim_model(claim, routed)
                        self._inflight += 1
                        self._active += 1
                        self.report.peak_concurrency = max(self.report.peak_concurrency,
                                                           self._active)
                        self.report.claimed.append((claim.task.id, worker.id))
                        try:
                            status = await self._run_claim(claim, worker)
                        finally:
                            self._active -= 1
                if claim is None:
                    if self._has_inflight():
                        idle = 0
                        await self._wait_inflight()
                    else:
                        idle += 1
                        await asyncio.sleep(self.poll_seconds)
                    continue
                idle = 0
                self.report.outcomes[claim.task.id] = status.value
                if status == TaskStatus.TESTING and self.on_testing:
                    # The callback runs the test/review/merge pipeline. A failure
                    # there must not take down the whole run: the task stays in
                    # TESTING and resume_stuck can pick it up after a restart.
                    try:
                        await self.on_testing(claim.task.id)
                        self.report.outcomes[claim.task.id] = self.repo.status_of(
                            claim.task.id).value
                    except Exception:
                        log.exception(
                            "on_testing failed for %s; task left in TESTING",
                            claim.task.id)
            finally:
                if claim is not None:
                    self._inflight -= 1
                    self.repo.promote_ready(self.project_id, task_ids=self.task_ids)
                    await self._notify_wakeup()
    def model_for(self, task: TaskSpec, worker: WorkerSpec) -> str:
        """Pick the model for this task.

        A configured complexity route is an explicit override of the Developer's main
        model; an empty route keeps the normal main model. The value is written back to
        the claim, so the execution row and task show the model that actually ran.
        A per-task override (the user's "retry with a different model") beats both.
        """
        if task.model_override:
            return task.model_override
        for level in ("complex", "simple"):
            if level in task.required_capabilities and self.routing.get(level):
                return self.routing[level]
        return worker.model or ""

    def _has_inflight(self) -> bool:
        # Another worker is still executing: its result may unlock dependent tasks.
        return self._inflight > 0

    async def _run_claim(self, claim: Claim, worker: WorkerSpec) -> TaskStatus:
        # The semaphore slot is already held (see _worker_loop) and the heartbeat starts
        # immediately: a claimed task never sits without a lease renewal.
        heartbeat = asyncio.create_task(self._heartbeat(claim))
        call_id = None
        prompt = ""
        attempt = None
        attempt_failure: FailureType | None = None
        final_commit: str | None = None
        status = TaskStatus.FAILED
        try:
            self.repo.mark_running(claim)
            if is_verification_task(claim.task):
                workspace = self.workspace_fn(claim)
                contract = self._contract_for(claim.task)
                if claim.task.contract_refs and contract is None:
                    status = self.repo.fail_verification(
                        claim, "contract data is missing or invalid")
                else:
                    # v10.39: validate the plan->verifier handoff before any
                    # program check runs — a missing spec or workspace fails
                    # fast instead of producing a misleading verification.
                    try:
                        validate_verification_input(claim.task, workspace, contract)
                    except HandoffError as exc:
                        status = self.repo.fail_verification(claim, f"[HANDOFF] {exc}")
                    else:
                        result = await asyncio.to_thread(
                            self.verifier.run, workspace, claim.task, contract)
                        status, source = self._finish_verification(claim, result)
                        if status == TaskStatus.MERGE_QUEUED:
                            status = await self._drain_merge_queue(claim.task.id, source)
            else:
                # One attempt owns one worktree and one branch. The attempt records a
                # full SHA baseline before a Developer is even started.
                if self.attempt_manager is not None:
                    attempt = self.attempt_manager.begin_claim(claim)
                    workspace = attempt.worktree_path
                    if workspace is None:  # defensive: open() always sets it
                        raise BaselineError(f"{claim.task.id}: attempt has no worktree")
                else:
                    workspace = self.workspace_fn(claim)
                # Never block a rework: the worktree may already contain the symbols
                # from an earlier attempt, but the task still has fixes to make. "First
                # attempt" must mean "this task has never actually run": attempt_no counts
                # rows that were merely opened (a carried-forward worktree), while the
                # executions table is exactly the runs — claim.attempt is retry_count + 1
                # and every user retry/reopen resets retry_count, so it cannot be used.
                first_attempt = self.repo.executions_started(claim.task.id) == 1
                obsolete = obsolete_reason(claim.task, workspace) if first_attempt else None
                if obsolete:
                    log.info("%s: task is already done: %s", claim.task.id, obsolete)
                    source = self._unmerged_source(claim.task.id)
                    status = self.repo.complete_obsolete(
                        claim, obsolete, merge_queued=source is not None)
                    if status == TaskStatus.MERGE_QUEUED:
                        status = await self._drain_merge_queue(claim.task.id, source)
                else:
                    # v10.39: validate the plan->developer handoff before any
                    # model call — a missing spec, contract or base commit
                    # fails fast instead of producing a hallucinated demand
                    # downstream.
                    try:
                        validate_developer_input(
                            claim.task, workspace, self._contract_for(claim.task),
                            attempt.base_commit if attempt is not None else None,
                            require_base_commit=attempt is not None)
                    except HandoffError as exc:
                        self.report.fatal[claim.task.id] = {
                            "code": "HANDOFF",
                            "message": str(exc),
                            "hint": "修好计划或尝试工作树后重试该任务。"}
                        status = self.repo.fail_execution_fatal(claim, f"[HANDOFF] {exc}")
                        return status
                    prepare_prompt = getattr(self.executor, "prepare_prompt", None)
                    prompt = (prepare_prompt(claim.task, claim.rework_notes, workspace)
                              if prepare_prompt else None)
                    # Queued user steering notes join this execution exactly once.
                    notes = self.repo.consume_steering_notes(claim.task.id)
                    if notes:
                        block = "\n".join("- " + n for n in notes)
                        if prompt is not None:
                            prompt = (prompt + "\n\n## 用户追加指示（优先遵循）\n"
                                      + block)
                        else:
                            claim = claim.model_copy(update={
                                "rework_notes": list(claim.rework_notes)
                                + ["【用户追加指示】\n" + block]})
                    call_id = self._start_call(claim, worker, input_text=prompt or "")
                    execute_kwargs = {"timeout": self.timeout_seconds,
                                      "rework_notes": claim.rework_notes}
                    if prompt is not None:
                        execute_kwargs["prompt"] = prompt
                    result = await self.executor.execute(
                        claim.task, workspace,
                        claim.model_id or self.model_for(claim.task, worker), worker.id,
                        **execute_kwargs)
                    ok = result.exit_code == 0 and not result.timed_out
                    final_commit = result.commit_sha
                    self._record_call(claim, worker, result, ok, call_id)
                    call_id = None
                    failure = None if ok else classify_execution(
                        timed_out=result.timed_out, exit_code=result.exit_code,
                        stderr=result.stderr)
                    # A contract dispute outranks success and failure alike:
                    # the Developer refused the task as specified, so it goes
                    # straight to a human decision with its retry budget intact.
                    dispute = read_dispute(workspace)
                    if dispute is not None:
                        log.info("%s: developer disputed the contract; blocking "
                                 "for a decision", claim.task.id)
                        status = self.repo.fail_execution_dispute(
                            claim, reason=dispute, exit_code=result.exit_code,
                            timed_out=result.timed_out)
                    elif failure is FailureType.PERMANENT_PROVIDER:
                        # Checked before finish_execution, which would spend a retry on a
                        # provider that cannot recover without a human.
                        marker = permanent_provider_marker(result.stderr) or "provider"
                        log.error("%s: permanent provider error (%s); not retrying",
                                  claim.task.id, marker)
                        self.report.fatal[claim.task.id] = {
                            "code": "PERMANENT_PROVIDER",
                            "message": f"{marker}: {result.stderr[-500:]}",
                            "hint": "账号欠费/额度耗尽/被封禁。恢复额度后执行 "
                                    "`ai-dev-team retry-blocked <project>`。"}
                        status = self.repo.fail_execution_permanent_provider(
                            claim, exit_code=result.exit_code,
                            timed_out=result.timed_out,
                            error=f"[PERMANENT_PROVIDER:{marker}] "
                                  + (result.stderr[-1800:] or "execution failed"))
                        attempt_failure = failure
                    else:
                        status = self.repo.finish_execution(
                            claim, success=ok, exit_code=result.exit_code,
                            timed_out=result.timed_out, commit_sha=result.commit_sha,
                            error=None if ok else (result.stderr[-2000:] or "execution failed"))
                        if status == TaskStatus.TESTING:
                            status = await self._try_fast_lane(claim, attempt, workspace)
                        if status != TaskStatus.TESTING and not ok:
                            attempt_failure = failure or classify_execution(
                                timed_out=result.timed_out, exit_code=result.exit_code,
                                stderr=result.stderr)
        except BaselineError as exc:
            # A missing dependency commit or a broken baseline is not an implementation
            # bug: do not send the Developer to edit business code, and do not burn a retry.
            log.error("baseline error on %s: %s", claim.task.id, exc)
            attempt_failure = FailureType.BASELINE_ERROR
            self.report.fatal[claim.task.id] = {
                "code": "BASELINE", "message": str(exc)[:500],
                "hint": "检查上游任务是否已集成，以及基线是否包含依赖的 commit。"}
            try:
                self.repo.fail_execution_fatal(claim, f"[BASELINE] {exc}"[:2000])
            except TransitionError:
                pass
            status = TaskStatus.BLOCKED
        except TransitionError as exc:
            log.warning("lease lost for %s: %s", claim.task.id, exc)
            status = TaskStatus(self.repo.status_of(claim.task.id))
        except Exception as exc:  # executor crash -> record as failure
            log.exception("executor error on %s", claim.task.id)
            self._fail_call(claim, call_id, f"{type(exc).__name__}: {exc}",
                            input_text=prompt or "")
            code = classify(exc)
            attempt_failure = classify_execution(exit_code=-1, stderr=str(exc))
            if is_programming(code):
                # Retrying a TypeError/KeyError spends model calls and hides a real bug.
                self.report.fatal[claim.task.id] = describe(exc)
                self.repo.fail_execution_fatal(
                    claim, f"[{code}] {type(exc).__name__}: {exc}"[:2000])
                status = TaskStatus.BLOCKED
                return status
            try:
                status = self.repo.finish_execution(
                    claim, success=False, exit_code=-1, error=str(exc)[:2000])
            except TransitionError:
                status = TaskStatus(self.repo.status_of(claim.task.id))
        finally:
            heartbeat.cancel()
            if call_id is not None:  # cancelled mid-run: never leave it "thinking"
                self._fail_call(claim, call_id, "stopped", input_text=prompt or "")
            if attempt is not None and self.attempt_manager is not None:
                self.attempt_manager.finish(
                    attempt, status=attempt_status_for_task(status.value),
                    failure_type=attempt_failure.value if attempt_failure else None,
                    final_commit=final_commit)
        return status

    def _unmerged_source(self, task_id: str) -> tuple | None:
        """The attempt worktree/branch holding files not on integration, if any.

        Best-effort: any failure returns None and the task completes as before,
        so a detection error never blocks completion.
        """
        if self.attempt_manager is None:
            return None
        from .merger import find_unmerged_source

        try:
            owned = list(self.repo.task_spec(task_id).owned_files or [])
        except (KeyError, ValueError):
            owned = []
        try:
            return find_unmerged_source(
                self.attempt_manager.wt, self.attempt_manager, task_id, owned)
        except Exception as exc:  # noqa: BLE001 - detection must never block completion
            log.warning("could not check %s for unmerged work: %s", task_id, exc)
            return None

    async def _drain_merge_queue(self, task_id: str, source: tuple) -> TaskStatus:
        """Route a MERGE_QUEUED completion through the merge queue now.

        Without a callback (no review/merge wiring) the task stays MERGE_QUEUED
        for the next ``merge`` drain instead of silently completing.
        """
        if self.on_merge_queued is None:
            return TaskStatus.MERGE_QUEUED
        if source is not None:
            # Persist the choice: a crash between here and the merge must not make the
            # restart pick "the latest attempt" instead (v10.49).
            path, branch, attempt = source
            self.repo.add_artifact(task_id, "MERGE_SOURCE", {
                "worktree": str(path), "branch": branch,
                "attempt_id": getattr(attempt, "id", None)})
        try:
            return await self.on_merge_queued(task_id, source)
        except Exception:  # a failed merge must not lose the task
            log.exception("merge-queue callback failed for %s; left MERGE_QUEUED", task_id)
            return TaskStatus.MERGE_QUEUED

    def _finish_verification(self, claim: Claim,
                             result: VerificationResult) -> tuple[TaskStatus, tuple | None]:
        contract_report = result.contract.model_dump() if result.contract else None
        test_report = result.tests.model_dump() if result.tests else None
        if result.passed:
            source = self._unmerged_source(claim.task.id)
            status = self.repo.complete_verification(
                claim, contract_report=contract_report, test_report=test_report,
                merge_queued=source is not None)
            return status, source
        return self.repo.fail_verification(
            claim, result.reason, contract_report=contract_report,
            test_report=test_report), None

    async def _try_fast_lane(self, claim: Claim, attempt, workspace: Path) -> TaskStatus:
        """v10.39: single-model fast lane for a trivial task.

        Only when the task opted in and is narrowly eligible, and only on
        attempt 1 (a retry goes through the normal pipeline). The deterministic
        program checks run here and must pass; anything less — ineligibility,
        a failed check, an empty diff, no merge source — falls back to the
        normal TESTING pipeline instead of failing silently.
        """
        eligible, _why = fast_lane_eligible(claim.task)
        # Same rule as the obsolete check: only the attempt's own ordinal says
        # "first try" (a manual retry must not re-earn the fast lane).
        if not eligible or attempt is None or attempt.attempt_no != 1:
            return TaskStatus.TESTING
        try:
            contract = self._contract_for(claim.task)
            result = await asyncio.to_thread(
                self.verifier.run, workspace, claim.task, contract)
            if not result.passed:
                log.info("%s: fast-lane program checks failed (%s); normal pipeline",
                         claim.task.id, result.reason)
                return TaskStatus.TESTING
            if attempt is None or attempt.base_commit is None:
                log.info("%s: fast lane has no attempt baseline; normal pipeline",
                         claim.task.id)
                return TaskStatus.TESTING
            if collect_diff(workspace, attempt.base_commit).empty:
                log.info("%s: fast lane produced no diff; normal pipeline", claim.task.id)
                return TaskStatus.TESTING
            source = self._unmerged_source(claim.task.id)
            if source is None:
                log.info("%s: fast lane found no unmerged source; normal pipeline",
                         claim.task.id)
                return TaskStatus.TESTING
            status = self.repo.complete_fast_lane(
                claim,
                contract_report=result.contract.model_dump() if result.contract else None,
                test_report=result.tests.model_dump() if result.tests else None)
        except Exception as exc:  # noqa: BLE001 - a fast-lane failure must never block the task
            log.warning("%s: fast lane failed (%s); normal pipeline", claim.task.id, exc)
            return TaskStatus.TESTING
        if status == TaskStatus.MERGE_QUEUED:
            status = await self._drain_merge_queue(claim.task.id, source)
        return status

    def _contract_for(self, task: TaskSpec) -> RequirementContract | None:
        data = self.repo.contract_for_task(task.id)
        if not data:
            return None
        try:
            return RequirementContract.model_validate(data)
        except ValueError:
            log.warning("ignoring invalid contract for %s", task.id)
            return None

    def _call_kind(self, worker_id: str) -> str:
        """model_calls kind for a worker's executions.

        A routing executor answers per worker; a plain executor may carry a
        CALL_KIND class attribute; the historical default is "opencode".
        """
        fn = getattr(self.executor, "call_kind_for", None)
        if callable(fn):
            try:
                return fn(worker_id)
            except Exception as exc:  # noqa: BLE001 - logging must never break a run
                log.debug("call_kind_for(%s) failed: %s", worker_id, exc)
        return getattr(self.executor, "CALL_KIND", "opencode")

    def _self_records(self, worker_id: str) -> bool:
        """True when the worker's executor writes its own model_calls rows
        (the direct executor records every round itself); the scheduler then
        writes no summary row, so nothing is double-counted."""
        fn = getattr(self.executor, "self_records_for", None)
        if callable(fn):
            try:
                return bool(fn(worker_id))
            except Exception:  # noqa: BLE001
                return False
        return bool(getattr(self.executor, "SELF_RECORDS", False))

    def _start_call(self, claim: Claim, worker: WorkerSpec,
                    input_text: str = "") -> int | None:
        """Persist the live Developer state and the prompt sent to its executor."""
        if self._self_records(worker.id):
            return None
        start = getattr(self.repo, "start_call", None)
        if start is None:
            return None
        try:
            return start(role=worker.id, kind=self._call_kind(worker.id),
                         model=claim.model_id or self.model_for(claim.task, worker),
                         task_id=claim.task.id, project_id=claim.task.project_id,
                         input_text=input_text)
        except Exception as exc:  # noqa: BLE001 - the live view must never break a run
            log.warning("could not record developer start for %s: %s", claim.task.id, exc)
            return None

    def _fail_call(self, claim: Claim, call_id: int | None, error: str,
                   input_text: str = "") -> None:
        if call_id is None:
            return
        try:
            self.repo.record_call(role=claim.worker_id,
                                  kind=self._call_kind(claim.worker_id), model=None,
                                  status="FAILED", input_text=input_text, output_text=error,
                                  call_id=call_id, task_id=claim.task.id,
                                  project_id=claim.task.project_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("could not close developer call for %s: %s", claim.task.id, exc)

    def _record_call(self, claim: Claim, worker: WorkerSpec, result, ok: bool,
                     call_id: int | None = None) -> None:
        if self._self_records(worker.id):
            return  # the executor already recorded every round itself
        record = getattr(self.repo, "record_call", None)
        if record is None:
            return
        status = "TIMEOUT" if result.timed_out else ("OK" if ok else "FAILED")
        out = result.stdout
        if result.stderr.strip():
            out += "\n\n[stderr]\n" + result.stderr
        try:
            record(role=worker.id, kind=self._call_kind(worker.id),
                   model=claim.model_id or self.model_for(claim.task, worker),
                   status=status, input_text=result.prompt, output_text=out,
                   input_tokens=getattr(result, "input_tokens", None),
                   output_tokens=getattr(result, "output_tokens", None),
                   cache_read_tokens=getattr(result, "cache_read_tokens", None),
                   cache_write_tokens=getattr(result, "cache_write_tokens", None),
                   duration_ms=int((result.finished_at - result.started_at)
                                   .total_seconds() * 1000),
                   task_id=claim.task.id, project_id=claim.task.project_id,
                   **({"call_id": call_id} if call_id is not None else {}))
        except Exception as exc:  # noqa: BLE001 - logging must never break a run
            log.warning("could not record developer output for %s: %s", claim.task.id, exc)

    async def _heartbeat(self, claim: Claim) -> None:
        try:
            while True:
                await asyncio.sleep(self.heartbeat_seconds)
                if not self.repo.renew_lease(claim.task.id, claim.worker_id, self.lease_seconds):
                    log.warning("could not renew lease for %s", claim.task.id)
                    return
        except asyncio.CancelledError:
            pass
