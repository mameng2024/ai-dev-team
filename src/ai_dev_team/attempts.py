"""Attempt Manager: one immutable identity per Developer execution.

A task is long-lived. Every time the scheduler picks it up (first try, retry,
rework, or after a crash) it gets a new ``task_attempts`` row with:

- a unique attempt id and number,
- the full base commit / branch / integration commit,
- the commits of its dependencies,
- its own worktree and branch (never shared with another attempt),
- a status and a classified failure type.

Old attempts are never deleted or overwritten; their worktrees, branches and
commits stay as evidence.
"""
from __future__ import annotations

import json
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path

from .baseline import Baseline, BaselineError, GitBaselineManager
from .domain import Claim
from .failures import FailureType
from .repository import TaskRepository
from .worktrees import WorktreeManager


@dataclass
class Attempt:
    id: str
    task_id: str
    attempt_no: int
    base_commit: str
    base_branch: str
    base_integration_commit: str
    dependency_commits: tuple[str, ...] = ()
    worktree_path: Path | None = None
    branch_name: str | None = None
    status: str = "CREATED"
    failure_type: str | None = None
    final_commit: str | None = None
    reason: str | None = None
    created_at: str | None = None

    @classmethod
    def from_row(cls, row) -> Attempt:
        return cls(
            id=row["id"], task_id=row["task_id"], attempt_no=row["attempt_no"],
            base_commit=row["base_commit"], base_branch=row["base_branch"],
            base_integration_commit=row["base_integration_commit"],
            dependency_commits=tuple(json.loads(row["dependency_commits_json"] or "[]")),
            worktree_path=Path(row["worktree_path"]) if row["worktree_path"] else None,
            branch_name=row["branch_name"], status=row["status"],
            failure_type=row["failure_type"], final_commit=row["final_commit"],
            reason=row["reason"], created_at=row["created_at"],
        )

    def as_dict(self) -> dict:
        return {
            "id": self.id, "task_id": self.task_id, "attempt_no": self.attempt_no,
            "base_commit": self.base_commit, "base_branch": self.base_branch,
            "base_integration_commit": self.base_integration_commit,
            "dependency_commits": list(self.dependency_commits),
            "worktree_path": str(self.worktree_path) if self.worktree_path else None,
            "branch_name": self.branch_name, "status": self.status,
            "failure_type": self.failure_type, "final_commit": self.final_commit,
            "reason": self.reason, "created_at": self.created_at,
        }


class AttemptManager:
    def __init__(self, repo: TaskRepository, worktrees: WorktreeManager,
                 baseline: GitBaselineManager):
        self.repo = repo
        self.wt = worktrees
        self.baseline = baseline

    # ------------------------------------------------------------------ open
    def open(self, task_id: str, *, reason: str = "first_try",
             baseline: Baseline | None = None) -> Attempt:
        """Create a fresh attempt, its unique worktree and its unique branch."""
        base = baseline or self.baseline.resolve(task_id)
        attempt_id = str(uuid.uuid4())
        with self.repo.db.transaction() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(attempt_no), 0) + 1 AS n FROM task_attempts "
                "WHERE task_id=?", (task_id,)).fetchone()
            attempt_no = row["n"]
            conn.execute(
                """INSERT INTO task_attempts(
                       id,task_id,attempt_no,base_commit,base_branch,
                       base_integration_commit,dependency_commits_json,reason,status)
                   VALUES(?,?,?,?,?,?,?,?, 'CREATED')""",
                (attempt_id, task_id, attempt_no, base.base_commit, base.base_branch,
                 base.base_integration_commit,
                 json.dumps(list(base.dependency_commits)), reason),
            )
        try:
            path = self.wt.ensure_attempt(task_id, attempt_id, base.base_commit)
        except Exception as exc:  # keep the failed attempt as evidence
            self.finish_attempt(attempt_id, status="FAILED",
                                failure_type=FailureType.BASELINE_ERROR.value)
            raise BaselineError(
                f"{task_id}: could not create attempt worktree: {exc}") from exc
        branch = self.wt.branch_for_attempt(task_id, attempt_id)
        with self.repo.db.transaction() as conn:
            conn.execute(
                "UPDATE task_attempts SET worktree_path=?, branch_name=? WHERE id=?",
                (str(path), branch, attempt_id))
        self.repo.set_worktree(task_id, str(path), branch)
        self._carry_forward(task_id, attempt_no, path)
        return self.get(attempt_id)

    def _carry_forward(self, task_id: str, attempt_no: int, path: Path) -> None:
        """Seed a retry's worktree with the previous attempt's owned files.

        Retries used to start from a bare baseline, so the same underspecified
        task description deterministically re-produced the same guess. The
        previous attempt's versions of the task's own files are the starting
        point now; the Developer edits them instead of rewriting from scratch.
        Only the task's owned files are copied (never dependency files), and a
        missing or cleaned-up previous worktree is skipped silently.
        """
        if attempt_no <= 1:
            return
        try:
            task = self.repo.get_task(task_id)
        except KeyError:
            return
        owned = json.loads(task.get("owned_files_json") or "[]")
        if not owned:
            return
        with self.repo.db.connect() as conn:
            row = conn.execute(
                "SELECT worktree_path FROM task_attempts WHERE task_id=? AND attempt_no=?",
                (task_id, attempt_no - 1)).fetchone()
        if row is None or not row["worktree_path"]:
            return
        prev = Path(row["worktree_path"])
        if not prev.is_dir():
            return
        for rel in owned:
            src = prev / rel
            if not src.is_file():
                continue
            dst = path / rel
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)
            except OSError:
                continue

    def begin(self, attempt: Attempt) -> Attempt:
        with self.repo.db.transaction() as conn:
            conn.execute(
                """UPDATE task_attempts SET status='RUNNING',
                   started_at=COALESCE(started_at, datetime('now')) WHERE id=?""",
                (attempt.id,))
        return self.get(attempt.id)

    def begin_claim(self, claim: Claim) -> Attempt:
        attempt = self.open(claim.task.id)
        claim.attempt_id = attempt.id
        # The attempt's own number is the only honest ordinal: claim.attempt is
        # retry_count + 1, and every user retry/reopen resets retry_count.
        reason = "first_try" if attempt.attempt_no <= 1 else f"retry_{attempt.attempt_no}"
        with self.repo.db.transaction() as conn:
            conn.execute("UPDATE executions SET attempt_id=? WHERE id=?",
                         (attempt.id, claim.execution_id))
            conn.execute("UPDATE task_attempts SET reason=? WHERE id=?",
                         (reason, attempt.id))
        return self.begin(attempt)

    # ---------------------------------------------------------------- finish
    def finish_attempt(self, attempt_id: str, *, status: str,
                       failure_type: str | None = None,
                       final_commit: str | None = None) -> None:
        if status not in {"CREATED", "RUNNING", "TESTING", "REVIEWING",
                          "SUCCEEDED", "FAILED", "ABANDONED"}:
            status = "FAILED"
        with self.repo.db.transaction() as conn:
            conn.execute(
                """UPDATE task_attempts SET status=?, failure_type=?, final_commit=?,
                   finished_at=datetime('now') WHERE id=?""",
                (status, failure_type, final_commit, attempt_id),
            )

    def finish(self, attempt: Attempt, *, status: str, failure_type: str | None = None,
               final_commit: str | None = None) -> None:
        self.finish_attempt(attempt.id, status=status, failure_type=failure_type,
                           final_commit=final_commit)

    # --------------------------------------------------------------- queries
    def get(self, attempt_id: str) -> Attempt:
        with self.repo.db.connect() as conn:
            row = conn.execute("SELECT * FROM task_attempts WHERE id=?",
                               (attempt_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown attempt: {attempt_id}")
            return Attempt.from_row(row)

    def latest(self, task_id: str) -> Attempt | None:
        with self.repo.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM task_attempts WHERE task_id=? "
                "ORDER BY attempt_no DESC LIMIT 1", (task_id,)).fetchone()
            return Attempt.from_row(row) if row else None

    def history(self, task_id: str) -> list[Attempt]:
        with self.repo.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM task_attempts WHERE task_id=? ORDER BY attempt_no",
                (task_id,)).fetchall()
            return [Attempt.from_row(row) for row in rows]

    def retry(self, task_id: str, failure_type: FailureType | str,
              reason: str | None = None) -> Attempt:
        """Open the next attempt from a freshly resolved baseline.

        The previous attempt is left untouched (worktree, branch, commits, reports).
        """
        kind = str(failure_type)
        return self.open(task_id, reason=reason or f"retry:{kind}")
