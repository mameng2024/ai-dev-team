"""Handoff contracts: what each stage transition must carry, validated before the next model is called.

v10.35-v10.38 each fixed one handoff loss (reviewer evidence, reviewer verdicts,
test inventory, verification merge). This module generalizes the lesson: every
stage transition declares its required input, and the pipeline validates it
programmatically before any model is invoked. A missing piece fails fast with a
structured error naming the stage, the task and the missing field — it never lets
a model guess around the gap downstream.

The checks are cheap presence/shape checks. They never re-run tests or call a
model; the stage that owns the input is responsible for producing it.
"""

from __future__ import annotations

from pathlib import Path

from .baseline import is_full_sha
from .contract_verifier import is_verification_task


class HandoffError(RuntimeError):
    """A stage transition was attempted with a required piece missing.

    ``missing`` names each absent piece so the board can surface it instead of
    a bare "input incomplete". The caller escalates (BLOCKED with a decision
    question, or a rework note) — it never calls the model anyway.
    """

    def __init__(self, stage: str, task_id: str, missing: list[str]):
        self.stage = stage
        self.task_id = task_id
        self.missing = list(missing)
        super().__init__(
            f"handoff {stage} for task {task_id} is incomplete: "
            f"missing {', '.join(self.missing)}")


def _spec_missing(task) -> list[str]:
    """The pieces every stage needs from the task spec itself."""
    missing = []
    if not (getattr(task, "title", "") or "").strip():
        missing.append("task title")
    if not (getattr(task, "description", "") or "").strip():
        missing.append("task description")
    if not getattr(task, "acceptance_criteria", None):
        missing.append("acceptance criteria")
    return missing


def _workspace_missing(workspace) -> list[str]:
    if workspace is None or not Path(workspace).is_dir():
        return ["workspace (a directory the stage can read)"]
    return []


def validate_developer_input(task, workspace, contract, base_commit,
                             *, require_base_commit: bool = True) -> None:
    """plan -> developer: the spec, the contract, the worktree and its base.

    ``base_commit`` must be a full SHA when ``require_base_commit`` is set
    (an attempt worktree always has one); callers without an attempt worktree
    pass ``require_base_commit=False``.
    """
    missing = _spec_missing(task)
    missing += _workspace_missing(workspace)
    if getattr(task, "contract_refs", None) and contract is None:
        missing.append("contract (the task lists contract_refs but no contract was loaded)")
    if require_base_commit and not (base_commit and is_full_sha(base_commit)):
        missing.append("base_commit (a full commit SHA, so the developer's diff has a base)")
    if missing:
        raise HandoffError("plan->developer", task.id, missing)


def validate_verification_input(task, workspace, contract) -> None:
    """plan -> verifier: the spec, the workspace and the contract to verify against."""
    missing = _spec_missing(task)
    missing += _workspace_missing(workspace)
    if getattr(task, "contract_refs", None) and contract is None:
        missing.append("contract (the task lists contract_refs but no contract was loaded)")
    if missing:
        raise HandoffError("plan->verifier", task.id, missing)


def validate_tester_input(task, workspace) -> None:
    """developer -> tester: the workspace the attempt produced.

    The spec's completeness was already validated at plan->developer; the
    tester only needs a workspace to run in (and the task id, so a failure
    can name it). A task with empty acceptance criteria still gets its tests
    run — that gap is the planner's to flag, not a reason to skip testing.
    """
    missing = []
    if task is None or not (getattr(task, "id", "") or "").strip():
        missing.append("task id")
    missing += _workspace_missing(workspace)
    if missing:
        raise HandoffError("developer->tester",
                           getattr(task, "id", "?") or "?", missing)


def validate_review_evidence(task_id, diff, report, contract, contract_report,
                             *, allow_empty_diff: bool = False,
                             contract_refs: list[str] | None = None) -> None:
    """tester -> reviewer: the diff, a test report that actually ran commands,
    and (when the task has a contract) the contract report.

    A test report with no commands is only acceptable when it says why — a
    project with no ``test_commands:`` configured declares that absence in the
    report note, and the reviewer then judges from the diff and contract
    alone. An undeclared empty report is a handoff loss, not evidence.

    ``allow_empty_diff`` (v10.45, T110): a verification task carries no diff
    by design — its evidence is the passing test report, so an empty diff is
    not a missing handoff item for it.

    ``contract_refs`` (v10.49): the task's declared artifacts. When they are
    non-empty the contract is required; only a task that declares none may be
    reviewed without one.
    """
    missing = []
    if not allow_empty_diff and (diff is None or (not diff.files and not (diff.patch or "").strip())):
        missing.append("diff (no changed files; nothing to review)")
    if report is None:
        missing.append("test report (no test run was recorded)")
    elif not report.commands and not (report.note or "").strip():
        missing.append("test report commands (the report ran no test commands)")
    if contract is not None:
        if contract_report is None:
            missing.append("contract report (the task has a contract but no contract check ran)")
        elif "checks" not in contract_report:
            missing.append("contract report checks (the contract report has no checks list)")
    elif contract_refs:
        # The task declares explicit artifacts, so a missing contract is a lost
        # handoff item — not a legacy project without one. Without this the review
        # proceeds and only the completion guard (MERGE_QUEUED) refuses the verdict,
        # after the Reviewer model has already been paid for.
        missing.append("requirement contract (the task declares contract_refs but no "
                       "contract was resolved)")
    if missing:
        raise HandoffError("tester->reviewer", task_id, missing)


def validate_merge_input(task_id, review) -> None:
    """reviewer -> merge: a review verdict with findings and required fixes.

    ``review`` is a ReviewResult, or a stored review row (dict). The merge
    queue must never take a task whose verdict was never recorded.
    """
    if review is None:
        raise HandoffError(
            "reviewer->merge", task_id,
            ["review verdict (no review was recorded for this task)"])
    if hasattr(review, "verdict"):
        verdict = review.verdict
        findings = review.findings
        fixes = review.required_fixes
    else:
        verdict = review.get("verdict")
        findings = review.get("findings_json")
        fixes = review.get("required_fixes_json")
    missing = []
    if not verdict:
        missing.append("review verdict")
    if findings is None:
        missing.append("review findings")
    if fixes is None:
        missing.append("review required_fixes")
    if missing:
        raise HandoffError("reviewer->merge", task_id, missing)


def missing_reviewer_evidence(task_ids, has_evidence: dict[str, bool]) -> list[str]:
    """Task ids with no reviewer evidence (no stored verdict, no program row)."""
    return [tid for tid in task_ids if not has_evidence.get(tid, False)]


def review_evidence_warning(task_ids, has_evidence: dict[str, bool]) -> str | None:
    """A named warning for the Manager when reviewer evidence is missing.

    The acceptance prompt must never render the bare
    "(no reviewer verdicts stored yet)" into a Manager judgment: the warning
    names the tasks, so the Manager (and the user) can see exactly which
    verdicts are absent instead of guessing.
    """
    missing = missing_reviewer_evidence(task_ids, has_evidence)
    if not missing:
        return None
    if len(missing) == len(task_ids):
        return ("No reviewer evidence is stored for any of these tasks: "
                + ", ".join(missing) + ". Do not infer a reviewer verdict from the "
                  "diff or the test run alone; ask the user whether to send the tasks "
                  "back for review, or record the gap and continue.")
    return ("Reviewer evidence is missing for: " + ", ".join(missing) + ". "
            "Judge those tasks from the diff and test results only, and flag the "
            "missing reviewer verdict in the report.")


def fast_lane_eligible(task) -> tuple[bool, str]:
    """Narrow eligibility for the single-model fast lane.

    The flag is opt-in per task (``fast_lane=True`` on the task spec), and the
    task must also be trivial: complexity simple, exactly one owned file, no
    dependencies, not a verification task, with acceptance criteria to check
    against. Program checks (tests, contract, lint) still run and still gate
    the merge; the flag only skips the Reviewer model call. Anything else
    takes the normal multi-model pipeline.
    """
    if not getattr(task, "fast_lane", False):
        return False, "fast_lane is not set on this task"
    if is_verification_task(task):
        return False, "verification tasks cannot use the fast lane"
    caps = set(getattr(task, "required_capabilities", []) or [])
    if "complex" in caps or "simple" not in caps:
        return False, "fast lane requires complexity 'simple'"
    if len(getattr(task, "owned_files", []) or []) != 1:
        return False, "fast lane requires exactly one owned file"
    if getattr(task, "dependencies", None):
        return False, "fast lane requires no dependencies"
    if not getattr(task, "acceptance_criteria", None):
        return False, "fast lane requires acceptance criteria"
    return True, "eligible: trivial single-file task with program checks"
