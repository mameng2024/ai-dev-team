"""SQLite repository: the single source of truth for task state.

All state changes go through short BEGIN IMMEDIATE transactions and conditional
UPDATEs (``WHERE status = <expected>``), so two workers or two processes can never
both win the same transition. LLMs never write here directly; the scheduler does.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from collections.abc import Iterable

from .db import Database
from .domain import TaskSpec, TaskStatus
from .store.calls import CallStore
from .store.errors import TransitionError
from .store.events import EventStore
from .store.executions import ExecutionStore
from .store.plans import PlanStore
from .store.reviews import ReviewStore
from .store.runs import RunStore
from .store.views import ViewStore

log = logging.getLogger(__name__)

S = TaskStatus


def _pid_alive(pid: int | None) -> bool:
    """Best-effort check that the process which took a lease still exists.

    A stale pid can in theory be reused by an unrelated process; then the lease is
    simply recovered later, at expiry. On Windows ``os.kill`` would terminate the
    process, so OpenProcess is used there instead.
    """
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class ProcessProbe:
    """Best-effort process liveness with an explicit "unsupported" state.

    Windows OpenProcess can fail under a packaged app or restricted account. When the
    probe is unavailable, lease recovery must fall back to expiry time instead of
    treating every worker as dead.
    """

    def __init__(self, probe=None):
        self._probe = probe
        self.usable: bool | None = None

    def alive(self, pid: int | None) -> bool | None:
        if not pid or pid <= 0:
            return False
        try:
            raw = (self._probe or _pid_alive)(pid)
            if raw is None:
                self.usable = None
                return None
            self.usable = True
            return bool(raw)
        except (OSError, AttributeError):
            self.usable = False
            return None

    def self_check(self) -> bool:
        self.usable = self.alive(os.getpid()) is True
        return self.usable


# Rule 1: legal transitions only.
ALLOWED: dict[TaskStatus, set[TaskStatus]] = {
    S.PENDING: {S.READY, S.BLOCKED, S.CANCELLED},
    S.READY: {S.ASSIGNED, S.BLOCKED, S.CANCELLED},
    S.ASSIGNED: {S.RUNNING, S.READY, S.PENDING, S.FAILED, S.BLOCKED},
    # PENDING here is lease recovery only: the run died because its worker vanished,
    # and a dependency had been reopened, so the task must wait in the queue again
    # (promote_ready brings it back once the dependency is COMPLETED).
    S.RUNNING: {S.TESTING, S.READY, S.PENDING, S.REWORK, S.FAILED, S.BLOCKED,
                S.COMPLETED,
                # v10.38: a verification/obsolete completion whose attempt branch
                # holds files not on integration routes them through the merge
                # queue instead of stranding them (T092).
                S.MERGE_QUEUED},
    S.TESTING: {S.REVIEWING, S.REWORK, S.FAILED, S.CANCELLED},
    S.REVIEWING: {S.MERGE_QUEUED, S.REWORK, S.BLOCKED, S.CANCELLED},
    S.REWORK: {S.READY, S.BLOCKED, S.CANCELLED},
    S.MERGE_QUEUED: {S.MERGED, S.REWORK, S.BLOCKED, S.CANCELLED},
    S.MERGED: {S.COMPLETED},
    S.BLOCKED: {S.READY, S.PENDING, S.CANCELLED, S.COMPLETED},
    # v10.46: BLOCKED -> COMPLETED only via resolve_dispute(support) — a human
    # ruling the developer is right on a verification task, with a passing
    # TEST_REPORT as evidence. Never a silent transition.
    S.FAILED: {S.READY, S.BLOCKED, S.CANCELLED},
    # only via reopen_task(reason=...), never a silent transition. PENDING is the
    # reopened-but-waiting-for-a-dependency state; the task cannot be claimed there.
    S.COMPLETED: {S.READY, S.PENDING},
    S.CANCELLED: set(),
}


class DependencyError(ValueError):
    pass


_TRANSITION_HINTS = {
    (S.PENDING, S.READY): "Next: run promote_ready() after all dependencies are COMPLETED.",
    (S.READY, S.ASSIGNED): "Next: let scheduler.claim_next() lease the task to a worker.",
    (S.ASSIGNED, S.RUNNING): "Next: scheduler.mark_running() after the worker starts.",
    (S.RUNNING, S.TESTING): "Next: finish_execution(success=True) from the scheduler.",
    (S.TESTING, S.REVIEWING): "Next: start_review() after the test gate passes.",
    (S.REVIEWING, S.MERGE_QUEUED): "Next: apply_review(PASS); a REWORK verdict goes back to READY.",
    (S.RUNNING, S.MERGE_QUEUED): "Next: complete_obsolete/complete_verification with "
                                  "merge_queued=True when the attempt branch holds files "
                                  "not on integration (v10.38).",
    (S.MERGE_QUEUED, S.MERGED): "Next: let the merge queue record_merge() into integration.",
    (S.MERGED, S.COMPLETED): "Next: mark the task COMPLETED after integration verification.",
    (S.BLOCKED, S.READY): "Next: retry_blocked() after fixing the cause (or re-plan).",
    (S.BLOCKED, S.COMPLETED): "Next: resolve_dispute(support) after a human rules the developer "
                              "is right — verification tasks only, with a passing TEST_REPORT. "
                              "A human ruling never invents a contract pass: tasks with "
                              "contract_refs still need a passing CONTRACT_REPORT.",
    (S.FAILED, S.READY): "Next: retry the task from the scheduler/rework path, not directly.",
    (S.REWORK, S.READY): "Next: apply_review(REWORK) requeues it; do not force READY.",
    (S.COMPLETED, S.READY): "Next: reopen_task(task_id, reason=...) for a task that was "
                            "marked complete without real work; it is audited.",
}


def _transition_hint(current: TaskStatus, new_status: TaskStatus) -> str:
    specific = _TRANSITION_HINTS.get((current, new_status))
    allowed = ", ".join(sorted(s.value for s in ALLOWED[current])) or "none"
    if specific:
        return f"{specific} Allowed from {current.value}: {allowed}."
    return (f"Next: find the owning component (scheduler, test/review pipeline, merge queue, "
            f"or plan supersede). Allowed from {current.value}: {allowed}.")


def downstream_tasks(conn: sqlite3.Connection, task_id: str,
                     transitive: bool = True) -> list[str]:
    """Tasks depending on ``task_id`` (optionally transitive), from one connection."""
    rows = conn.execute("SELECT task_id FROM task_dependencies WHERE depends_on_task_id=?",
                        (task_id,)).fetchall()
    found = [r[0] for r in rows]
    if not transitive:
        return found
    seen = set(found)
    queue = list(found)
    while queue:
        current = queue.pop()
        for r in conn.execute(
                "SELECT task_id FROM task_dependencies WHERE depends_on_task_id=?",
                (current,)).fetchall():
            if r[0] not in seen:
                seen.add(r[0])
                found.append(r[0])
                queue.append(r[0])
    return found


def find_cycle(edges: dict[str, set[str]]) -> list[str] | None:
    """Return one cycle (as a list of ids) in task -> depends_on edges, or None."""
    WHITE, GREY, BLACK = 0, 1, 2
    color: dict[str, int] = {}
    stack: list[str] = []

    def visit(n: str) -> list[str] | None:
        color[n] = GREY
        stack.append(n)
        for m in edges.get(n, ()):
            c = color.get(m, WHITE)
            if c == GREY:
                return stack[stack.index(m):] + [m]
            if c == WHITE:
                found = visit(m)
                if found:
                    return found
        stack.pop()
        color[n] = BLACK
        return None

    for node in list(edges):
        if color.get(node, WHITE) == WHITE:
            found = visit(node)
            if found:
                return found
    return None


class TaskRepository(RunStore, CallStore, PlanStore, ExecutionStore, ReviewStore,
                     ViewStore, EventStore):
    def __init__(self, db: Database, run_id: str | None = None):
        self.db = db
        # Set by a job process (via AI_DEV_TEAM_RUN_ID): every write it makes is tagged
        # with that run, so history never has to be reconstructed from timestamps.
        self.run_id = run_id
        self.process_probe = ProcessProbe()
        self.process_probe.self_check()

    # ------------------------------------------------------------------ setup
    def create_project(self, project_id: str, name: str, repo_path: str, branch: str = "main"):
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO projects(id,name,repo_path,default_branch) VALUES(?,?,?,?)",
                (project_id, name, repo_path, branch),
            )
            self._event(conn, "PROJECT_CREATED", project_id=project_id, name=name)

    def get_project(self, project_id: str) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
            return dict(row) if row else None

    def register_agent(self, agent_id: str, role: str, model_id: str | None = None):
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO agents(id,role,model_id,status) VALUES(?,?,?,'IDLE')
                   ON CONFLICT(id) DO UPDATE SET role=excluded.role, model_id=excluded.model_id""",
                (agent_id, role, model_id),
            )

    # ------------------------------------------------------------------- runs








    # ------------------------------------------------------------------ tasks
    def create_task(self, task: TaskSpec) -> None:
        self.create_tasks([task])

    def create_tasks(self, tasks: Iterable[TaskSpec]) -> None:
        """Insert a batch atomically. Rejects unknown dependencies and cycles (rule 3)."""
        with self.db.transaction() as conn:
            self._insert_tasks(conn, tasks)

    def _insert_tasks(self, conn, tasks: Iterable[TaskSpec]) -> None:
        """Validate and insert tasks on the caller's connection (no transaction of its own).

        Shared with ``save_plan(specs=...)``: creating tasks and storing the plan that
        owns them must commit or roll back together, or a rejected plan leaves PENDING
        orphans that no plan, promote_ready sweep or cleanup path will ever touch.
        """
        tasks = list(tasks)
        new_ids = {t.id for t in tasks}
        if len(new_ids) != len(tasks):
            raise DependencyError("duplicate task ids in batch")
        existing = {r[0] for r in conn.execute("SELECT id FROM tasks")}
        clash = new_ids & existing
        if clash:
            raise DependencyError(f"task ids already exist: {sorted(clash)}")
        known = existing | new_ids
        edges: dict[str, set[str]] = {}
        for r in conn.execute("SELECT task_id, depends_on_task_id FROM task_dependencies"):
            edges.setdefault(r[0], set()).add(r[1])
        for t in tasks:
            missing = [d for d in t.dependencies if d not in known]
            if missing:
                raise DependencyError(f"{t.id} depends on unknown tasks {missing}")
            if t.id in t.dependencies:
                raise DependencyError(f"{t.id} depends on itself")
            edges.setdefault(t.id, set()).update(t.dependencies)
        cycle = find_cycle(edges)
        if cycle:
            raise DependencyError("dependency cycle: " + " -> ".join(cycle))
        for t in tasks:
            conn.execute(
                """INSERT INTO tasks(
                    id,project_id,title,description,acceptance_criteria_json,
                    required_capabilities_json,owned_files_json,required_symbols_json,
                    contract_refs_json,priority,max_retries,status,fast_lane
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    t.id, t.project_id, t.title, t.description,
                    json.dumps(t.acceptance_criteria, ensure_ascii=False),
                    json.dumps(t.required_capabilities, ensure_ascii=False),
                    json.dumps(t.owned_files, ensure_ascii=False),
                    json.dumps(t.required_symbols, ensure_ascii=False),
                    json.dumps(t.contract_refs, ensure_ascii=False),
                    t.priority, min(t.max_retries, 3), S.PENDING.value,
                    1 if t.fast_lane else 0,
                ),
            )
            for dep in t.dependencies:
                dep_type = t.dependency_types.get(dep) or (
                    "optional" if t.dependency_policy == "optional" else "required")
                conn.execute(
                    """INSERT INTO task_dependencies(
                           task_id,depends_on_task_id,dependency_type,created_at)
                       VALUES(?,?,?,CURRENT_TIMESTAMP)""",
                    (t.id, dep, dep_type),
                )
            self._event(conn, "TASK_CREATED", task_id=t.id, project_id=t.project_id)

    def list_tasks(self, project_id: str | None = None) -> list[dict]:
        query = ("SELECT id,project_id,title,status,priority,retry_count,max_retries,"
                 "assigned_worker,lease_owner,commit_sha FROM tasks")
        params: tuple = ()
        if project_id:
            query += " WHERE project_id=?"
            params = (project_id,)
        query += " ORDER BY priority DESC, created_at, id"
        with self.db.connect() as conn:
            return [dict(row) for row in conn.execute(query, params).fetchall()]

    def get_task(self, task_id: str) -> dict:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown task: {task_id}")
            return dict(row)

    def status_of(self, task_id: str) -> TaskStatus:
        return TaskStatus(self.get_task(task_id)["status"])

    # ------------------------------------------------------------ transitions
    def transition(self, task_id: str, new_status: TaskStatus, *, reason: str | None = None,
                   expected: TaskStatus | None = None) -> TaskStatus:
        """Move the task and return **new_status** (the status it now has)."""
        with self.db.transaction() as conn:
            return self._transition(conn, task_id, new_status, reason=reason, expected=expected)

    def _transition(self, conn: sqlite3.Connection, task_id: str, new_status: TaskStatus, *,
                    reason: str | None = None, expected: TaskStatus | None = None,
                    extra_sql: str = "", extra_params: tuple = ()) -> TaskStatus:
        """Apply a validated transition on ``conn`` and return the **new** status."""
        row = conn.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown task: {task_id}")
        current = TaskStatus(row["status"])
        if expected is not None and current != expected:
            raise TransitionError(f"{task_id}: expected {expected}, found {current}")
        if new_status not in ALLOWED[current]:
            raise TransitionError(
                f"Illegal task transition: {current.value} -> {new_status.value}. "
                + _transition_hint(current, new_status))
        if new_status == S.READY:
            self._assert_deps_completed(conn, task_id)               # rule 4
        if new_status in (S.MERGE_QUEUED, S.COMPLETED):
            self._assert_contract_passed(conn, task_id)              # immutable request
        if new_status == S.MERGE_QUEUED:
            self._assert_latest_review_pass(conn, task_id)           # rule 5
        cur = conn.execute(
            f"UPDATE tasks SET status=?, updated_at=CURRENT_TIMESTAMP{extra_sql} "
            "WHERE id=? AND status=?",
            (new_status.value, *extra_params, task_id, current.value),
        )
        if cur.rowcount != 1:
            raise TransitionError(f"{task_id}: concurrent modification")
        self._event(conn, "TASK_TRANSITION", task_id=task_id,
                    **{"from": current.value, "to": new_status.value, "reason": reason})
        if new_status in (S.FAILED, S.BLOCKED):
            # Downstream tasks stay PENDING (never READY); record why they are waiting
            # so the Manager and the board can explain it instead of showing a silent stall.
            blocked = downstream_tasks(conn, task_id, transitive=True)
            if blocked:
                self._event(conn, "DEPENDENCY_BLOCKED", task_id=task_id,
                            upstream_status=new_status.value, blocked_tasks=blocked,
                            cause=reason or new_status.value)
        return new_status

    def _assert_deps_completed(self, conn, task_id: str) -> None:
        open_deps = conn.execute(
            """SELECT d.depends_on_task_id FROM task_dependencies d
               JOIN tasks t ON t.id = d.depends_on_task_id
               WHERE d.task_id=? AND d.dependency_type <> 'optional'
                 AND t.status <> 'COMPLETED'""",
            (task_id,),
        ).fetchall()
        if open_deps:
            raise DependencyError(
                f"{task_id} has unfinished dependencies {[r[0] for r in open_deps]}"
            )

    def _assert_contract_passed(self, conn, task_id: str) -> None:
        row = conn.execute(
            "SELECT owned_files_json, contract_refs_json FROM tasks WHERE id=?", (task_id,)
        ).fetchone()
        if row is None:
            return
        if json.loads(row["contract_refs_json"] or "[]") == []:
            return  # legacy task, or a plan whose request had no explicit artifacts
        artifact = conn.execute(
            """SELECT metadata_json FROM artifacts
               WHERE task_id=? AND artifact_type='CONTRACT_REPORT'
               ORDER BY created_at DESC, rowid DESC LIMIT 1""", (task_id,)
        ).fetchone()
        if artifact is None:
            raise TransitionError(f"{task_id}: contract verification has not run")
        metadata = json.loads(artifact["metadata_json"] or "{}")
        if metadata.get("passed"):
            return
        # The obsolete check does not run path/command/unchanged-function checks: the
        # required symbols already exist on the integration branch. Its report says
        # exactly that (``partial`` + ``skipped``), so the exemption is explicit here
        # instead of a fabricated full pass in the artifact.
        if metadata.get("source") == "obsolete" and metadata.get("partial"):
            log.info("%s: contract checks skipped by the obsolete check (%s)",
                     task_id, ", ".join(metadata.get("skipped") or []))
            return
        raise TransitionError(f"{task_id}: contract verification failed")

    def _assert_latest_review_pass(self, conn, task_id: str) -> None:
        row = conn.execute(
            "SELECT verdict FROM reviews WHERE task_id=? ORDER BY created_at DESC, rowid DESC "
            "LIMIT 1", (task_id,)
        ).fetchone()
        if row is None or row["verdict"] != "PASS":
            raise TransitionError(f"{task_id}: only a PASS review may enter the merge queue")

    def promote_ready(self, project_id: str | None = None,
                      task_ids: Iterable[str] | None = None) -> list[str]:
        """Move PENDING tasks whose dependencies are all COMPLETED to READY.

        task_ids scopes this to one plan/run; old tasks from earlier plans must not
        start just because the project is reopened.
        """
        promoted: list[str] = []
        with self.db.transaction() as conn:
            q = """SELECT t.id FROM tasks t WHERE t.status='PENDING'
                   AND NOT EXISTS (
                     SELECT 1 FROM task_dependencies d JOIN tasks dt ON dt.id=d.depends_on_task_id
                     WHERE d.task_id=t.id AND d.dependency_type <> 'optional'
                       AND dt.status <> 'COMPLETED')"""
            params: tuple = ()
            if project_id:
                q += " AND t.project_id=?"
                params = (project_id,)
            if task_ids is not None:
                ids = tuple(dict.fromkeys(task_ids))
                if ids:
                    q += f" AND t.id IN ({','.join('?' * len(ids))})"
                    params += ids
                else:
                    q += " AND 1=0"
            for r in conn.execute(q, params).fetchall():
                self._transition(conn, r["id"], S.READY, reason="dependencies satisfied")
                promoted.append(r["id"])
        return promoted

    # ------------------------------------------------------------ dependencies
    def dependencies_of(self, task_id: str, *, required_only: bool = False) -> list[dict]:
        """Dependency rows for one task, with the upstream status."""
        q = ("SELECT d.depends_on_task_id AS id, d.dependency_type, d.created_at, "
             "t.title, t.status FROM task_dependencies d "
             "JOIN tasks t ON t.id=d.depends_on_task_id WHERE d.task_id=?")
        if required_only:
            q += " AND d.dependency_type <> 'optional'"
        q += " ORDER BY d.depends_on_task_id"
        with self.db.connect() as conn:
            return [dict(r) for r in conn.execute(q, (task_id,)).fetchall()]

    def merged_commit_of(self, task_id: str) -> str | None:
        """The commit that carried this task into the integration branch.

        Prefer the MERGE artifact recorded by the merge queue; older rows fall back
        to the task's last execution commit.
        """
        with self.db.connect() as conn:
            row = conn.execute(
                """SELECT commit_sha FROM artifacts WHERE task_id=? AND artifact_type='MERGE'
                   ORDER BY created_at DESC, rowid DESC LIMIT 1""", (task_id,)).fetchone()
            if row and row["commit_sha"]:
                return row["commit_sha"]
            row = conn.execute("SELECT commit_sha FROM tasks WHERE id=?", (task_id,)).fetchone()
            return row["commit_sha"] if row else None

    def program_review_source(self, task_id: str) -> str | None:
        """Which deterministic check stands in for a review, if any.

        A COMPLETED task with no merge commit finished without the reviewer:
        obsolete (work already on integration, ``TASK_ALREADY_DONE``) or
        verification-only (``VERIFICATION_PASSED``). The returned marker names
        the program check ("obsolete-check" / "verification-check"). This is
        the backfill for tasks completed before v10.37 recorded program
        review rows; new completions write a row, so this only fires for old
        ones. None when the task merged normally or never finished that way.
        """
        with self.db.connect() as conn:
            task = conn.execute(
                "SELECT status, commit_sha FROM tasks WHERE id=?", (task_id,)).fetchone()
            if (task is None or task["status"] != S.COMPLETED.value
                    or task["commit_sha"]):
                return None
            event = conn.execute(
                """SELECT event_type FROM events WHERE task_id=?
                   AND event_type IN ('VERIFICATION_PASSED','TASK_ALREADY_DONE')
                   ORDER BY id DESC LIMIT 1""", (task_id,)).fetchone()
            if event is None:
                return None
            return ("verification-check"
                    if event["event_type"] == "VERIFICATION_PASSED"
                    else "obsolete-check")

    def completed_without_merge(self, task_id: str) -> bool:
        """True for a COMPLETED task that deliberately produced no merge commit.

        Verification-only tasks (``VERIFICATION_PASSED``) and tasks whose work was
        already on integration (``TASK_ALREADY_DONE``) finish without a MERGE
        artifact. They still satisfy dependents; treating them as a missing commit
        blocks every downstream task with a false baseline error.
        """
        return self.program_review_source(task_id) is not None

    def unfinished_dependencies(self, task_id: str) -> list[str]:
        """Required upstream tasks that are not COMPLETED yet."""
        return [r["id"] for r in self.dependencies_of(task_id, required_only=True)
                if r["status"] != S.COMPLETED.value]

    def dependents_of(self, task_id: str, *, transitive: bool = False) -> list[str]:
        """Tasks that depend on ``task_id`` (directly, or transitively)."""
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT task_id FROM task_dependencies WHERE depends_on_task_id=?",
                (task_id,)).fetchall()
            found = [r[0] for r in rows]
            if transitive:
                seen = set(found)
                queue = list(found)
                while queue:
                    current = queue.pop()
                    for r in conn.execute(
                            "SELECT task_id FROM task_dependencies WHERE depends_on_task_id=?",
                            (current,)).fetchall():
                        if r[0] not in seen:
                            seen.add(r[0])
                            found.append(r[0])
                            queue.append(r[0])
        return found

    def propagate_dependency_failure(self, task_id: str, *, cause: str = "dependency failed") -> list[str]:
        """Record that downstream tasks are blocked by a failed upstream task.

        The downstream tasks stay PENDING (never READY), which is what prevents dispatch.
        This method only writes a structured event so the Manager/UI can explain *why*
        they are waiting, instead of showing an unexplained PENDING task.
        """
        downstream = self.dependents_of(task_id, transitive=True)
        if not downstream:
            return []
        with self.db.transaction() as conn:
            status = conn.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
            self._event(
                conn, "DEPENDENCY_BLOCKED", task_id=task_id,
                upstream_status=status["status"] if status else None,
                blocked_tasks=downstream, cause=cause,
            )
        return downstream
