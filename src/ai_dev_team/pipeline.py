"""P3 pipeline: TESTING -> test gate -> Reviewer preflight -> review -> PASS / REWORK / BLOCKED.

Runs after a Developer finishes (DurableScheduler.on_testing) and outside the Developer
semaphore, so reviews never take a Developer slot.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path

from .baseline import Baseline, BaselineError
from .contract import RequirementContract
from .contract_verifier import is_verification_task
from .domain import TaskStatus
from .failures import FailureType, classify_test_output
from .gates import git_state
from .gitdiff import collect_diff, is_secret_path
from .handoff import (
    HandoffError,
    validate_merge_input,
    validate_review_evidence,
    validate_tester_input,
)
from .pretest import PreTestReport, PreTestValidator
from .repository import TaskRepository, TransitionError
from .reviewer import Reviewer, build_input, lint_attempt
from .tester import Tester, TestReport, _workspace_stamp

log = logging.getLogger(__name__)

TRANSIENT_MARKERS = ("RateLimit", "rate-limited", "429", "Timeout", "timed out",
                     "ServiceUnavailable", "APIConnection", "InternalServerError", "502", "503")


def _transient_text(text: str) -> bool:
    """The reviewer runs in another process, so its exception arrives as text."""
    return any(m in text for m in TRANSIENT_MARKERS)


class ReviewPipeline:
    def __init__(self, repo: TaskRepository, tester: Tester, reviewer: Reviewer,
                 workspace_fn: Callable[[str], Path], base_ref: str | None = None,
                 review_attempts: int = 2, review_pause_s: float = 60.0, sleep=None,
                 attempt_manager=None, pretest_validator: PreTestValidator | None = None):
        import time
        self.review_attempts = max(1, review_attempts)
        self.review_pause_s = review_pause_s
        self.sleep = sleep or time.sleep
        self.repo = repo
        self.tester = tester
        self.reviewer = reviewer
        self.workspace_fn = workspace_fn
        self.base_ref = base_ref
        self.attempt_manager = attempt_manager
        self.pretest = pretest_validator or PreTestValidator(
            getattr(attempt_manager, "baseline", None))

    async def __call__(self, task_id: str) -> TaskStatus:
        return await asyncio.to_thread(self.process, task_id)

    def process(self, task_id: str) -> TaskStatus:
        status = self.repo.status_of(task_id)
        if status == TaskStatus.REVIEWING:       # retry a review that errored earlier
            return self._review(task_id)
        if status != TaskStatus.TESTING:
            raise ValueError(f"{task_id} is {status}, expected TESTING or REVIEWING")
        ws = self.workspace_fn(task_id)
        # v10.39: validate the developer->tester handoff before any test
        # command runs — a missing spec or workspace fails fast with a named
        # error instead of producing a misleading test report.
        try:
            validate_tester_input(self.repo.task_spec(task_id), ws)
        except HandoffError as exc:
            self._set_attempt(task_id, "FAILED", "handoff")
            return self.repo.fail_tests(task_id, [str(exc)], source="handoff",
                                        reason="developer->tester input incomplete")
        pre = self._pretest(task_id, ws)
        if pre is not None:
            self.repo.add_artifact(task_id, "PRETEST_REPORT", pre.as_dict())
            if not pre.ok:
                log.info("%s: pre-test validation failed (%s)", task_id, pre.failure_type)
                self._set_attempt(task_id, "FAILED", getattr(pre.failure_type, "value", None))
                if pre.failure_type in (FailureType.BASELINE_ERROR,
                                        FailureType.DEPENDENCY_ERROR):
                    return self.repo.fail_dependency(
                        task_id, pre.problems, failure_type=pre.failure_type.value,
                        source="基线校验")
                return self.repo.fail_tests(task_id, pre.problems, source="前置校验",
                                            reason="pre-test validation failed")
        # Snapshot the untracked files before the test gate runs: the
        # acceptance commands themselves can create data files (e.g. a
        # history JSON the CLI writes), and the Reviewer's Git preflight
        # must not blame the Developer for the pipeline's own output.
        # Stored as an artifact so a retried review (REVIEWING re-entry)
        # can reuse the same baseline.
        owned_before = self.repo.task_spec(task_id).owned_files
        self.repo.add_artifact(task_id, "TEST_GATE_GIT_STATE", {
            "untracked_before_test": sorted(
                git_state(ws, owned_before)["untracked"])})
        report = self.tester.run_checks(
            ws, scope_files=self._scope_files(task_id),
            acceptance_criteria=self._acceptance_criteria(task_id))
        self.repo.add_artifact(task_id, "TEST_REPORT", report.model_dump())
        if not report.passed:
            failure_type = classify_test_output(self._test_tail(report))
            self.repo.add_artifact(task_id, "FAILURE_CLASSIFICATION", {
                "failure_type": failure_type.value,
                "fixes": report.failures()[:20],
            })
            log.info("%s: tests failed (%s)", task_id, failure_type.value)
            self._set_attempt(task_id, "FAILED", failure_type.value)
            if failure_type in (FailureType.BASELINE_ERROR, FailureType.DEPENDENCY_ERROR):
                return self.repo.fail_dependency(
                    task_id, report.failures(),
                    failure_type=failure_type.value, source="测试基线校验")
            return self.repo.fail_tests(task_id, report.failures())
        diff = collect_diff(ws, self._base(task_id))
        markers = diff.conflict_markers
        if markers:
            self._set_attempt(task_id, "FAILED", "conflict_markers")
            return self.repo.fail_tests(task_id, [
                "Unresolved merge conflict markers remain in: " + ", ".join(markers)],
                source="合并冲突", reason="conflict markers left")
        # v10.45 (T110): a verification task has no code to change — its evidence
        # is the passing test report, so an empty diff is expected, not a
        # failure. Only implementation tasks are rejected for "no code changes".
        if diff.empty and not is_verification_task(self.repo.task_spec(task_id)):
            self._set_attempt(task_id, "FAILED", "empty_diff")
            return self.repo.fail_tests(task_id, [
                ("No code changes were found in the workspace; implement the task."
                 "（没有任何代码改动才被打回。常见原因：模型被限流/报错后会话直接结束，"
                 "或误以为任务已完成——请真正动手写代码）")],
                source="空改动", reason="empty diff")
        self.repo.start_review(task_id)
        self._set_attempt(task_id, "REVIEWING")
        return self._review(task_id, report=report, diff=diff)

    def _set_attempt(self, task_id: str, status: str,
                     failure_type: str | None = None) -> None:
        if self.attempt_manager is None:
            return
        attempt = self.attempt_manager.latest(task_id)
        if attempt is not None:
            self.attempt_manager.finish(attempt, status=status,
                                        failure_type=failure_type)

    def _fail_review(self, task_id: str, problems: list[str], *,
                     source: str = "Reviewer · 契约检查",
                     failure_type: str = "review_preflight") -> TaskStatus:
        """Close the attempt, then hand the task back as REWORK/BLOCKED.

        ``fail_review`` only writes the task transition; the attempt row lives in
        another table and was set to REVIEWING on entry. Without this, every
        preflight rejection (Git state, contract, lint, handoff) leaves the attempt
        in REVIEWING forever: retention never prunes that task, and the merger's
        newest-first scan treats the abandoned attempt as a merge candidate.
        """
        self._set_attempt(task_id, "FAILED", failure_type)
        return self.repo.fail_review(task_id, problems, source=source)

    def _fail_review_error(self, task_id: str, message: str) -> TaskStatus:
        """Same closure rule for the "review could not run" exits (BLOCKED)."""
        self._set_attempt(task_id, "FAILED", "review_error")
        return self.repo.fail_review_error(task_id, message)

    def _pretest(self, task_id: str, workspace: Path) -> PreTestReport | None:
        """Baseline/import/symbol checks before the test command. Best effort only:
        a missing Git repository in a unit test must not crash the pipeline."""
        baseline = None
        attempt = (self.attempt_manager.latest(task_id)
                   if self.attempt_manager is not None else None)
        if attempt is not None:
            baseline = Baseline(task_id=task_id, base_commit=attempt.base_commit,
                                base_branch=attempt.base_branch,
                                base_integration_commit=attempt.base_integration_commit,
                                dependency_commits=attempt.dependency_commits)
        elif getattr(self, "pretest", None) is not None and self.pretest.baseline is not None:
            try:
                baseline = self.pretest.baseline.resolve(task_id)
            except (BaselineError, KeyError):
                baseline = None
        task = self.repo.task_spec(task_id)
        try:
            return self.pretest.validate(
                Path(workspace), task, baseline,
                expected_branch=attempt.branch_name if attempt else None)
        except (OSError, ValueError, KeyError) as exc:
            # Environment/state trouble (no git repo in a unit test, a vanished
            # worktree): the pre-test is best effort and the test gate still runs.
            log.warning("%s: pre-test validation skipped: %s", task_id, exc)
            return None
        except Exception:
            # A bug in the validator must not silently switch this gate off: log the
            # traceback and let the caller's failure path record a real failure.
            log.exception("%s: pre-test validator crashed", task_id)
            raise

    @staticmethod
    def _test_tail(report) -> str:
        return "\n".join(c.output_tail for c in report.commands if c.exit_code != 0)

    def _review(self, task_id: str, report=None, diff=None) -> TaskStatus:
        """Reviewer stage: deterministic preflight first, then the Reviewer LLM."""
        ws = self.workspace_fn(task_id)
        report = report or self._reusable_report(task_id, ws)
        # v10.40: lint auto-fix runs in the attempt worktree BEFORE the diff
        # is collected, so the fixes land in the attempt's diff and get
        # merged. --fix applies safe fixes only (no --unsafe-fixes), so the
        # test report that already ran stays valid. A diff passed in from
        # process() is re-collected when the fix touched anything.
        lint = lint_attempt(ws, self._base(task_id))
        if lint.fixed_files:
            diff = None
        diff = diff or collect_diff(ws, self._base(task_id))
        # Deterministic guard before any model sees the diff: key material must never
        # reach a reviewer/manager prompt or the attempt branch. collect_diff already
        # drops untracked secrets; this catches ones already tracked or staged.
        leaked = sorted(f.path for f in diff.files if is_secret_path(f.path))
        if leaked:
            return self._fail_review(task_id, [
                ("敏感文件不能进入审核或提交：" + "、".join(leaked) +
                 "。请删除这些文件、把它们加入 .gitignore，需要的配置改用环境变量"
                 "或 .env.example 之类的示例文件。")],
                source="敏感文件", failure_type="secret_in_diff")
        task = self.repo.task_spec(task_id)
        attempt = (self.attempt_manager.latest(task_id)
                   if self.attempt_manager is not None else None)
        if attempt is not None:
            snap = self.repo.latest_artifact(task_id, "TEST_GATE_GIT_STATE") or {}
            before = set((snap.get("metadata") or {}).get("untracked_before_test") or [])
            now = set(git_state(ws, task.owned_files)["untracked"])
            git_check = self.reviewer.preflight_git(
                ws, task, attempt, pipeline_created=now - before)
            self.repo.add_artifact(task_id, "GIT_PREFLIGHT", git_check)
            if not git_check["passed"]:
                log.info("%s: reviewer Git preflight failed -> rework", task_id)
                return self._fail_review(task_id, git_check["problems"],
                                         source="Reviewer · Git 状态")
        contract_data = self.repo.contract_for_task(task_id)
        contract = RequirementContract.model_validate(contract_data) if contract_data else None
        contract_report = None
        if contract:
            checked = self.reviewer.preflight(
                ws, task, contract, diff_files=[f.path for f in diff.files],
                base_ref=self._base(task_id))
            if not checked.passed:
                self.repo.add_artifact(task_id, "CONTRACT_REPORT", checked.model_dump())
                log.info("%s: reviewer contract preflight failed -> rework", task_id)
                return self._fail_review(task_id, checked.failures())
            contract_report = checked.model_dump()
            # The contract's commands are not part of the deterministic
            # preflight (verify_task checks paths/symbols/scope only). Run
            # them here so the Reviewer sees their actual output (T092: it
            # kept demanding the CLI output because a passing check
            # contributed nothing but PASS). Evidence only: this does not
            # change the preflight verdict, so `passed` is left as the
            # preflight decided it — a failing command still shows as a
            # FAIL line in the prompt and, when test-covered, as a test
            # failure. The stored artifact is the merged report, i.e. what
            # the Reviewer actually saw.
            contract_report["checks"] = [
                *(contract_report.get("checks") or []),
                *(c.model_dump() for c in
                  self.reviewer.verifier.command_checks(ws, contract)),
            ]
            self.repo.add_artifact(task_id, "CONTRACT_REPORT", contract_report)
        if lint.remaining:
            # v10.40: the exact ruff lines (file:line:col + rule + message)
            # go back to the Developer as rework notes, so it knows
            # precisely what to fix. The same-failure-twice rule in
            # _requeue_rework still escalates to BLOCKED — a lint error the
            # model cannot fix is a decision for a person, not a loop.
            log.info("%s: lint still failing after auto-fix -> rework", task_id)
            return self._fail_review(task_id, lint.failures(), source="ruff · Lint")
        # v10.39: validate the tester->reviewer handoff before the Reviewer
        # model is called — a missing diff, test report or contract report
        # escalates instead of producing a hallucinated demand downstream.
        try:
            # v10.45 (T110): a verification task carries no diff by design; the
            # passing test report is the evidence, so the handoff must not
            # demand changed files for it.
            validate_review_evidence(task_id, diff, report, contract, contract_report,
                                     allow_empty_diff=is_verification_task(task),
                                     contract_refs=list(task.contract_refs or []))
        except HandoffError as exc:
            log.error("%s: reviewer input incomplete: %s", task_id, exc)
            return self._fail_review_error(task_id, str(exc))
        inp = build_input(task, self.repo.rework_notes(task_id), diff, report,
                          contract=contract, contract_report=contract_report,
                          workspace=ws, lint=lint.summary())
        for review_try in range(1, self.review_attempts + 1):
            live = self._start_live(task_id)
            try:
                result, out = self.reviewer.review(
                    inp, diff_empty=diff.empty,
                    allow_empty_diff=is_verification_task(task))
                self._end_live(live)
                break
            except Exception as exc:  # noqa: BLE001 - give up -> escalate, never park in REVIEWING
                self._end_live(live, f"{type(exc).__name__}: {exc}")
                log.error("%s: review failed (attempt %d/%d): %s", task_id, review_try,
                          self.review_attempts, exc)
                self.repo.add_artifact(task_id, "REVIEW_ERROR",
                                       {"error": str(exc)[:2000], "attempt": review_try})
                if review_try == self.review_attempts or not _transient_text(str(exc)):
                    # Giving up: escalate to BLOCKED with a decision question instead
                    # of parking silently in REVIEWING. Nothing re-triggers a REVIEWING
                    # task (the scheduler only fires on TESTING entry; resume_stuck
                    # only runs on restart), and the board never surfaces the
                    # REVIEW_ERROR artifact, so a parked task waits forever with no
                    # feedback. BLOCKED surfaces under 需裁决; fix the Reviewer
                    # config, then retry blocked tasks.
                    return self._fail_review_error(task_id, str(exc))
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
        # v10.39: the reviewer->merge handoff — validate the verdict before
        # it is stored and the task enters the merge queue.
        try:
            validate_merge_input(task_id, result)
        except HandoffError as exc:
            log.error("%s: merge input incomplete: %s", task_id, exc)
            return self._fail_review_error(task_id, str(exc))
        try:
            status = self.repo.apply_review(result, execution["id"] if execution else None)
        except TransitionError as exc:
            # The verdict cannot be stored (a plan with contract_refs but no
            # CONTRACT_REPORT leaves the completion guard unsatisfiable). Letting the
            # exception escape rolls the review transaction back: the task stays
            # REVIEWING, and every restart re-runs the Reviewer model only to fail the
            # same way — the exact "parked in REVIEWING" loop this stage promises not
            # to create.
            log.error("%s: review verdict rejected by the state machine: %s", task_id, exc)
            return self._fail_review_error(task_id, f"审核结论无法写入：{exc}")
        if result.verdict != "PASS":
            self._set_attempt(task_id, "FAILED", FailureType.REVIEWER_REJECTION.value)
        return status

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

    def _reusable_report(self, task_id: str, ws: Path):
        """Re-run the gate only when the stored result cannot vouch for this code.

        ``process()`` has just run the tests for the current workspace, so the Reviewer
        normally reuses that artifact. It is re-run when the artifact is missing, targets
        a different commit, or is a full-suite result from another scope — the code must
        never be reviewed against evidence computed for different code.
        """
        stored = self.repo.latest_artifact(task_id, "TEST_REPORT")
        stamp = _workspace_stamp(ws)
        if stored is not None:
            try:
                previous = TestReport.model_validate(stored["metadata"])
            except (ValueError, TypeError, KeyError):
                previous = None
            if previous is not None and not previous.is_stale_for_workspace(stamp):
                log.info("%s: reusing the test report for %s",
                         task_id, (previous.commit_sha or "")[:10])
                return previous
            if previous is not None:
                log.info("%s: stored test report does not cover this workspace; re-running",
                         task_id)
        return self.tester.run_checks(
            ws, scope_files=self._scope_files(task_id),
            acceptance_criteria=self._acceptance_criteria(task_id))

    def _acceptance_criteria(self, task_id: str) -> list[str] | None:
        """The task's own acceptance criteria, whose named test files the gate must run."""
        try:
            task = self.repo.task_spec(task_id)
        except (KeyError, ValueError):
            return None
        return list(task.acceptance_criteria) or None

    def _scope_files(self, task_id: str) -> list[str] | None:
        """Files whose covering tests the per-task gate may run.

        Only this task's own files: the task owns its test files, and a changed UI asset
        maps to the UI smoke tests. When nothing maps, the gate keeps the full suite
        rather than guessing — a wrong narrow scope could let a broken task pass.
        """
        try:
            task = self.repo.task_spec(task_id)
        except (KeyError, ValueError):
            return None
        return list(task.owned_files) or list(task.contract_refs) or None

    def _base(self, task_id: str) -> str:
        # Attempt worktrees are pinned to a commit, not to a branch that may not exist
        # yet (the integration branch is created by the first merge).
        if self.attempt_manager is not None:
            attempt = self.attempt_manager.latest(task_id)
            if attempt is not None:
                return attempt.base_commit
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


def stored_merge_source(repo: TaskRepository, task_id: str, attempt_manager=None
                        ) -> tuple[Path, str, object] | None:
    """The worktree/branch a completion chose before a crash (``MERGE_SOURCE``).

    Verification and obsolete completions merge a specific attempt — not necessarily
    the latest one — so a restart must reuse that choice instead of ``_workspace_ref``.
    Returns ``(path, branch, attempt)`` or None when nothing usable was stored.
    """
    artifact = repo.latest_artifact(task_id, "MERGE_SOURCE") or {}
    meta = artifact.get("metadata") or {}
    path, branch = meta.get("worktree"), meta.get("branch")
    if not path or not branch or not Path(path).is_dir():
        return None
    attempt = None
    if attempt_manager is not None and meta.get("attempt_id"):
        try:
            attempt = attempt_manager.get(meta["attempt_id"])
        except KeyError:
            attempt = None
    return (Path(path), branch, attempt)


def resume_stuck(repo: TaskRepository, project_id: str, pipeline: ReviewPipeline,
                 merger) -> dict[str, str]:
    """After a crash/restart: finish tasks left in TESTING, REVIEWING or MERGE_QUEUED
    (their Developer work is already in the worktree, so nothing is redone)."""
    out: dict[str, str] = {}
    for t in repo.list_tasks(project_id):
        st = t["status"]
        try:
            if st in (TaskStatus.TESTING.value, TaskStatus.REVIEWING.value):
                st = pipeline.process(t["id"]).value
            if st == TaskStatus.MERGE_QUEUED.value:
                st = merger.process(
                    t["id"],
                    stored_merge_source(repo, t["id"],
                                        getattr(merger, "attempt_manager", None))).value
        except Exception:
            # One unrecoverable task must not strand the rest of the queue.
            log.exception("resume_stuck: could not resume %s; continuing",
                          t["id"])
            continue
        if st != t["status"]:
            out[t["id"]] = st
    return out
