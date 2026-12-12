from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field


def utc_now() -> datetime:
    return datetime.now(UTC)


class TaskStatus(StrEnum):
    PENDING = "PENDING"
    READY = "READY"
    ASSIGNED = "ASSIGNED"
    RUNNING = "RUNNING"
    TESTING = "TESTING"
    REVIEWING = "REVIEWING"
    REWORK = "REWORK"
    MERGE_QUEUED = "MERGE_QUEUED"
    MERGED = "MERGED"
    COMPLETED = "COMPLETED"
    BLOCKED = "BLOCKED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


TERMINAL_STATUSES = {TaskStatus.COMPLETED, TaskStatus.CANCELLED}
ACTIVE_STATUSES = {TaskStatus.ASSIGNED, TaskStatus.RUNNING}


class AgentRole(StrEnum):
    MANAGER = "MANAGER"
    ARCHITECT = "ARCHITECT"
    DEVELOPER = "DEVELOPER"
    REVIEWER = "REVIEWER"


class TaskSpec(BaseModel):
    id: str
    project_id: str
    title: str
    description: str
    acceptance_criteria: list[str] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)
    # How the listed dependencies gate this task. ``required`` means every dependency
    # must be COMPLETED before it may run; ``optional`` records context but does not
    # block dispatch. Per-dependency overrides live in ``dependency_types``.
    dependency_policy: Literal["required", "optional"] = "required"
    dependency_types: dict[str, str] = Field(default_factory=dict)
    required_capabilities: list[str] = Field(default_factory=list)
    owned_files: list[str] = Field(default_factory=list)
    required_symbols: list[str] = Field(default_factory=list)
    contract_refs: list[str] = Field(default_factory=list)
    # Read-only context: files owned by this task's (completed) dependencies,
    # e.g. the implementation a test task covers. Shown to the Developer so a
    # test writer can match the real return shape instead of guessing it; the
    # contract still rejects any change to these files.
    reference_files: list[str] = Field(default_factory=list)
    priority: int = 5
    max_retries: int = 3
    # Set by "retry with a different model": beats routing and the worker default.
    model_override: str | None = None
    # v10.39: opt-in single-model fast lane for a trivial task. Narrow
    # eligibility (complexity simple, one owned file, no dependencies, not a
    # verification task) is enforced by handoff.fast_lane_eligible and by the
    # planner's validate_graph; the flag only skips the Reviewer model call —
    # the program checks still run and still gate the merge.
    fast_lane: bool = False


GITIGNORE = ".gitignore"

# Marker file a Developer writes at the worktree root to dispute the
# contract itself (instead of writing code): its contents are the reason.
# No task would own a file of this name, so its presence unambiguously
# means "this task as specified cannot be done right".
DISPUTE_FILENAME = "DISPUTE.md"


def read_dispute(workspace: Path) -> str | None:
    """The Developer's contract dispute for this worktree, if it raised one.

    Returns the stripped reason, or None when there is no dispute file or it
    is blank. A blank file is not a dispute: the Developer must say what
    conflicts with what, or the task just runs normally.
    """
    try:
        reason = (workspace / DISPUTE_FILENAME).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return reason or None


def allowed_files(task: TaskSpec) -> list[str]:
    """Files a Developer may change: owned files, or contract refs as fallback.

    ``.gitignore`` is always included: a task that produces runtime data
    (history files, caches) must be able to keep that data out of the repo,
    and the Reviewer's Git preflight would otherwise flag the new file as
    outside scope. It is repo hygiene, not business code, and the Reviewer
    still reviews the diff.
    """
    files = list(task.owned_files) or list(task.contract_refs)
    if files and GITIGNORE not in files:
        files = files + [GITIGNORE]
    return files


class Claim(BaseModel):
    """A task leased to one worker; returned by TaskRepository.claim_next()."""
    execution_id: str
    attempt_id: str | None = None
    task: TaskSpec
    worker_id: str
    model_id: str | None
    lease_expires_at: float
    attempt: int
    rework_notes: list[str] = Field(default_factory=list)


class ReviewFinding(BaseModel):
    severity: Literal["critical", "major", "minor", "info"]
    file_path: str | None = None
    line: int | None = None
    description: str
    evidence: str | None = None


class ReviewResult(BaseModel):
    task_id: str
    verdict: Literal["PASS", "REWORK", "BLOCKED"]
    score: int = Field(ge=0, le=100)
    findings: list[ReviewFinding] = Field(default_factory=list)
    required_fixes: list[str] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)
    reviewer_model: str


class ExecutionResult(BaseModel):
    execution_id: str
    task_id: str
    worker_id: str
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    prompt: str = ""  # what the developer was asked, kept for the call log
    started_at: datetime
    finished_at: datetime
    timed_out: bool = False
    commit_sha: str | None = None
    input_tokens: int | None = None   # None = unmetered (executor reported no usage)
    output_tokens: int | None = None
    # Of the input tokens, how many were prompt-cache reads / writes. Kept apart
    # from the totals (input_tokens still includes them) so reports can show how
    # much of the repeated context actually went through the cache (P1).
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
