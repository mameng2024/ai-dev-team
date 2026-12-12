"""Task Dependency Manager: read-only readiness checks plus failure propagation.

The repository already owns the ``task_dependencies`` table and refuses illegal
transitions. This module gives the scheduler and the UI one explicit place to ask:

- which PENDING tasks are ready (all *required* dependencies COMPLETED),
- why a task is blocked (which upstream tasks are open),
- which downstream tasks an upstream failure affects.

It never mutates task status; only the scheduler/repository transition methods do.
"""
from __future__ import annotations

from collections.abc import Iterable

from .domain import TaskStatus
from .repository import TaskRepository


class DependencyManager:
    def __init__(self, repo: TaskRepository):
        self.repo = repo

    # ------------------------------------------------------------------ queries
    def blocked_by(self, task_id: str) -> list[dict]:
        """Open required dependencies (not COMPLETED), with their status."""
        return [d for d in self.repo.dependencies_of(task_id, required_only=True)
                if d["status"] != TaskStatus.COMPLETED.value]

    def is_ready(self, task_id: str) -> bool:
        task = self.repo.get_task(task_id)
        return (task["status"] == TaskStatus.PENDING.value
                and not self.blocked_by(task_id))

    def ready_tasks(self, project_id: str | None = None,
                    task_ids: Iterable[str] | None = None) -> list[str]:
        """PENDING tasks whose required dependencies are all COMPLETED."""
        scope = set(task_ids) if task_ids is not None else None
        out: list[str] = []
        for task in self.repo.list_tasks(project_id):
            if task["status"] != TaskStatus.PENDING.value:
                continue
            if scope is not None and task["id"] not in scope:
                continue
            if not self.blocked_by(task["id"]):
                out.append(task["id"])
        return out

    def explain(self, task_id: str) -> str:
        blocked = self.blocked_by(task_id)
        if not blocked:
            return f"{task_id}: all required dependencies are satisfied"
        parts = [f"{d['id']} ({d['status']})" for d in blocked]
        return f"{task_id}: waiting for " + ", ".join(parts)

    # ---------------------------------------------------------------- failure
    def mark_dependency_failure(self, task_id: str,
                                cause: str = "dependency failed") -> list[str]:
        """Record the downstream tasks affected by a failed/blocked upstream task."""
        return self.repo.propagate_dependency_failure(task_id, cause=cause)

    def downstream(self, task_id: str, *, transitive: bool = True) -> list[str]:
        return self.repo.dependents_of(task_id, transitive=transitive)
