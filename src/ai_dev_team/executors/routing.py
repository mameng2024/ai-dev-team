"""Per-Developer executor routing.

The scheduler drives ONE executor object, but each Developer may be
configured with a different backend (opencode, omp, ...). RoutingExecutor
presents the single CodeExecutor face the scheduler expects and delegates
each call to the backend configured for that worker. All backends share the
same task prompt builder, so prepare_prompt is backend-independent.
"""
from __future__ import annotations

from pathlib import Path

from ..domain import ExecutionResult, TaskSpec
from . import CodeExecutor
from .opencode import build_prompt


class RoutingExecutor:
    def __init__(self, routes: dict[str, CodeExecutor],
                 worker_executor: dict[str, str], default: str = "opencode"):
        # The default used to be a hard-coded executor name, so a config
        # that never uses it (e.g. developer-a=omp, developer-b=direct)
        # crashed every run with "has no route" before any task started.
        # Fall back to the first route that actually exists instead.
        if default not in routes:
            if not routes:
                raise ValueError("no executor routes configured")
            default = next(iter(routes))
        self.routes = routes
        self.worker_executor = worker_executor
        self.default = default
        self._owners: dict[str, CodeExecutor] = {}

    def _for(self, worker_id: str) -> CodeExecutor:
        return self.routes[self.worker_executor.get(worker_id, self.default)]

    def prepare_prompt(self, task: TaskSpec, rework_notes: list[str] | None = None,
                       workspace: Path | None = None) -> str:
        return build_prompt(task, rework_notes, workspace)

    def call_kind_for(self, worker_id: str) -> str:
        return getattr(self._for(worker_id), "CALL_KIND", "opencode")

    def self_records_for(self, worker_id: str) -> bool:
        return bool(getattr(self._for(worker_id), "SELF_RECORDS", False))

    async def execute(self, task: TaskSpec, workspace: Path, model: str, worker_id: str,
                      timeout: int | None = None, rework_notes: list[str] | None = None,
                      prompt: str | None = None) -> ExecutionResult:
        executor = self._for(worker_id)
        kwargs: dict = {"timeout": timeout, "rework_notes": rework_notes}
        if prompt is not None:  # mirror the scheduler: prompt is opt-in
            kwargs["prompt"] = prompt
        result = await executor.execute(task, workspace, model, worker_id, **kwargs)
        self._owners[result.execution_id] = executor
        return result

    async def cancel(self, execution_id: str) -> None:
        executor = self._owners.get(execution_id)
        if executor is not None:
            await executor.cancel(execution_id)
