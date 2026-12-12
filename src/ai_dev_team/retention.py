"""Attempt-evidence cleanup, riding along on the history cleanup.

Attempts are evidence: each one keeps its branch and worktree after its task
closes, so a merge can still be inspected or undone (the post-merge
regression flow depends on it). But evidence is not kept forever — it is
pruned by the same 「保留最近 N 天」 history cleanup that deletes old events,
model-usage rows and call bodies: whenever that cleanup runs (the settings
page's 「清理历史」 button, and the startup retention pass), it is handed the
cleanup's own ``days`` value, and tasks closed longer ago than that lose
their attempt branches and worktrees. Database rows (tasks, task_attempts,
runs) are never touched: the history stays, only the git refs and checkout
directories go. ``days <= 0`` disables the history cleanup, and the attempt
cleanup is disabled with it.

The selection half is a pure function over plain records so it can be unit
tested without a database or a git repository; the execution half applies
the selection through WorktreeManager, one task at a time, best effort.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from .domain import TERMINAL_STATUSES
from .worktrees import WorktreeManager

log = logging.getLogger(__name__)

# Attempt statuses in which the attempt will never run again.
ATTEMPT_FINISHED_STATUSES = frozenset({"SUCCEEDED", "FAILED", "ABANDONED"})

_TERMINAL = frozenset(s.value for s in TERMINAL_STATUSES)


@dataclass(frozen=True)
class AttemptEvidence:
    """One attempt row joined with its task's status, for selection."""

    task_id: str
    attempt_id: str
    task_status: str
    attempt_status: str
    finished_at: datetime | None


def parse_db_timestamp(value) -> datetime | None:
    """Parse a SQLite CURRENT_TIMESTAMP / datetime('now') value as UTC.

    Returns None for missing or unparseable values — the selection treats an
    unknown finish time as "not provably old" and keeps the evidence.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            try:
                dt = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def select_tasks_to_prune(records: list[AttemptEvidence], *, now: datetime,
                          days: int) -> list[str]:
    """Task ids whose attempt evidence the history cleanup should delete.

    ``days`` is the history cleanup's own 「保留最近 N 天」 value. A task
    qualifies only when *all* of these hold:

    - the task itself is in a terminal status (COMPLETED / CANCELLED) —
      live tasks are never touched;
    - every attempt of the task has finished (SUCCEEDED / FAILED /
      ABANDONED) with a known finish time — a task whose latest attempt is
      recent, still running, or of unknown age keeps *all* its evidence, so
      the post-merge undo window is measured from when the task closed
      (its last attempt's ``finished_at``; the tasks table has no dedicated
      closed-at column), not from some early failed try;
    - that closing time is strictly more than ``days`` before ``now``.
    """
    cutoff = now - timedelta(days=days)
    by_task: dict[str, list[AttemptEvidence]] = {}
    for rec in records:
        by_task.setdefault(rec.task_id, []).append(rec)
    selected: list[str] = []
    for task_id, attempts in by_task.items():
        if attempts[0].task_status not in _TERMINAL:
            continue
        if any(a.attempt_status not in ATTEMPT_FINISHED_STATUSES for a in attempts):
            continue
        if any(a.finished_at is None for a in attempts):
            continue
        if max(a.finished_at for a in attempts) < cutoff:
            selected.append(task_id)
    return sorted(selected)


def collect_attempt_evidence(repo, project_id: str) -> list[AttemptEvidence]:
    """All attempt rows of one project, joined with their task's status."""
    with repo.db.connect() as conn:
        rows = conn.execute(
            """SELECT t.id AS task_id, t.status AS task_status,
                      a.id AS attempt_id, a.status AS attempt_status,
                      a.finished_at AS finished_at
               FROM tasks t JOIN task_attempts a ON a.task_id = t.id
               WHERE t.project_id = ?""",
            (project_id,)).fetchall()
    return [AttemptEvidence(
        task_id=r["task_id"], attempt_id=r["attempt_id"],
        task_status=r["task_status"], attempt_status=r["attempt_status"],
        finished_at=parse_db_timestamp(r["finished_at"])) for r in rows]


def prune_expired_attempts(repo, wt: WorktreeManager, *, days: int,
                           now: datetime | None = None) -> list[str]:
    """Delete the attempt evidence of one project that the history cleanup
    (``days`` = its 「保留最近 N 天」 value) has aged out.

    ``days <= 0`` disables the history cleanup, so it disables this too.
    Returns the task ids whose evidence was pruned. Per-task best effort: a
    failure on one task is logged and never stops the sweep (and a sweep
    failure must never undo or block real work).
    """
    if days <= 0:
        return []
    now = now or datetime.now(UTC)
    records = collect_attempt_evidence(repo, wt.project)
    selected = select_tasks_to_prune(records, now=now, days=days)
    by_task: dict[str, list[AttemptEvidence]] = {}
    for rec in records:
        by_task.setdefault(rec.task_id, []).append(rec)
    pruned: list[str] = []
    for task_id in selected:
        try:
            removed = False
            for rec in by_task.get(task_id, []):
                if wt.attempt_evidence_exists(task_id, rec.attempt_id):
                    wt.remove_attempt(task_id, rec.attempt_id)
                    removed = True
            # Legacy per-task leftovers of the same closed task go too — but
            # never the integration branch itself (a task id whose safe key
            # collapses onto it is pathological, and cheap to guard).
            if wt.branch_for(task_id) != wt.integration_branch and (
                    wt.path_for(task_id).exists()
                    or wt.branch_exists(wt.branch_for(task_id))):
                wt.remove_task(task_id, delete_branch=True, force_branch=True)
                removed = True
            if removed:
                log.info("history cleanup: pruned attempt evidence of closed "
                         "task %s (project %s, keep %d d)",
                         task_id, wt.project, days)
            pruned.append(task_id)
        except Exception:  # one bad task must not stop the sweep
            log.warning("history cleanup: pruning attempts of task %s failed",
                        task_id, exc_info=True)
    return pruned
