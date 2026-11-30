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
import time
import uuid
from collections.abc import Iterable

from .db import Database
from .domain import Claim, ReviewResult, TaskSpec, TaskStatus
from .store.calls import CallStore
from .store.errors import TransitionError
from .store.plans import PlanStore
from .store.runs import RunStore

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
    S.ASSIGNED: {S.RUNNING, S.READY, S.FAILED, S.BLOCKED},
    S.RUNNING: {S.TESTING, S.READY, S.REWORK, S.FAILED, S.BLOCKED, S.COMPLETED},
    S.TESTING: {S.REVIEWING, S.REWORK, S.FAILED, S.CANCELLED},
    S.REVIEWING: {S.MERGE_QUEUED, S.REWORK, S.BLOCKED, S.CANCELLED},
    S.REWORK: {S.READY, S.BLOCKED, S.CANCELLED},
    S.MERGE_QUEUED: {S.MERGED, S.REWORK, S.BLOCKED, S.CANCELLED},
    S.MERGED: {S.COMPLETED},
    S.BLOCKED: {S.READY, S.PENDING, S.CANCELLED},
    S.FAILED: {S.READY, S.BLOCKED, S.CANCELLED},
    S.COMPLETED: set(),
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
    (S.MERGE_QUEUED, S.MERGED): "Next: let the merge queue record_merge() into integration.",
    (S.MERGED, S.COMPLETED): "Next: mark the task COMPLETED after integration verification.",
    (S.BLOCKED, S.READY): "Next: retry_blocked() after fixing the cause (or re-plan).",
    (S.FAILED, S.READY): "Next: retry the task from the scheduler/rework path, not directly.",
    (S.REWORK, S.READY): "Next: apply_review(REWORK) requeues it; do not force READY.",
}


def _transition_hint(current: TaskStatus, new_status: TaskStatus) -> str:
    specific = _TRANSITION_HINTS.get((current, new_status))
    allowed = ", ".join(sorted(s.value for s in ALLOWED[current])) or "none"
    if specific:
        return f"{specific} Allowed from {current.value}: {allowed}."
    return (f"Next: find the owning component (scheduler, test/review pipeline, merge queue, "
            f"or plan supersede). Allowed from {current.value}: {allowed}.")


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


class TaskRepository(RunStore, CallStore, PlanStore):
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
        tasks = list(tasks)
        with self.db.transaction() as conn:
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
                        contract_refs_json,priority,max_retries,status
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        t.id, t.project_id, t.title, t.description,
                        json.dumps(t.acceptance_criteria, ensure_ascii=False),
                        json.dumps(t.required_capabilities, ensure_ascii=False),
                        json.dumps(t.owned_files, ensure_ascii=False),
                        json.dumps(t.required_symbols, ensure_ascii=False),
                        json.dumps(t.contract_refs, ensure_ascii=False),
                        t.priority, min(t.max_retries, 3), S.PENDING.value,
                    ),
                )
                for dep in t.dependencies:
                    conn.execute(
                        "INSERT INTO task_dependencies(task_id,depends_on_task_id) VALUES(?,?)",
                        (t.id, dep),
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
        with self.db.transaction() as conn:
            return self._transition(conn, task_id, new_status, reason=reason, expected=expected)

    def _transition(self, conn: sqlite3.Connection, task_id: str, new_status: TaskStatus, *,
                    reason: str | None = None, expected: TaskStatus | None = None,
                    extra_sql: str = "", extra_params: tuple = ()) -> TaskStatus:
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
        return current

    def _assert_deps_completed(self, conn, task_id: str) -> None:
        open_deps = conn.execute(
            """SELECT d.depends_on_task_id FROM task_dependencies d
               JOIN tasks t ON t.id = d.depends_on_task_id
               WHERE d.task_id=? AND t.status <> 'COMPLETED'""",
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
        if not metadata.get("passed"):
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
                     WHERE d.task_id=t.id AND dt.status <> 'COMPLETED')"""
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

    # --------------------------------------------------------- claim & leases
    def claim_next(self, worker_id: str, model_id: str | None, lease_seconds: int,
                   project_id: str | None = None,
                   task_ids: Iterable[str] | None = None) -> Claim | None:
        """Atomically lease the highest-priority READY task to ``worker_id`` (rule 2).

        task_ids scopes the claim to the current plan/run, so reopening a project
        never resumes old READY tasks whose work is already merged.
        """
        now = time.time()
        with self.db.transaction() as conn:
            busy = conn.execute(
                "SELECT 1 FROM executions WHERE worker_id=? AND status='ACTIVE'", (worker_id,)
            ).fetchone()
            if busy:
                return None
            q = "SELECT * FROM tasks WHERE status='READY'"
            params: tuple = ()
            if project_id:
                q += " AND project_id=?"
                params = (project_id,)
            if task_ids is not None:
                ids = tuple(dict.fromkeys(task_ids))
                if ids:
                    q += f" AND id IN ({','.join('?' * len(ids))})"
                    params += ids
                else:
                    q += " AND 1=0"
            q += " ORDER BY priority DESC, created_at, id LIMIT 1"
            row = conn.execute(q, params).fetchone()
            if row is None:
                return None
            expires = now + lease_seconds
            self._transition(
                conn, row["id"], S.ASSIGNED, reason=f"claimed by {worker_id}",
                extra_sql=", assigned_worker=?, assigned_model=?, lease_owner=?, "
                          "lease_expires_at=?, lease_pid=?",
                extra_params=(worker_id, model_id, worker_id, expires, os.getpid()),
            )
            execution_id = str(uuid.uuid4())
            conn.execute(
                """INSERT INTO executions(id,task_id,run_id,worker_id,model_id,started_at,status)
                   VALUES(?,?,?,?,?,datetime('now'),'ACTIVE')""",
                (execution_id, row["id"], self.run_id, worker_id, model_id),
            )
            self._tag_run_tasks(conn, self.run_id, [row["id"]])
            conn.execute("UPDATE agents SET status='BUSY' WHERE id=?", (worker_id,))
            deps = [r[0] for r in conn.execute(
                "SELECT depends_on_task_id FROM task_dependencies WHERE task_id=?", (row["id"],))]
            task = TaskSpec(
                id=row["id"], project_id=row["project_id"], title=row["title"],
                description=row["description"],
                acceptance_criteria=json.loads(row["acceptance_criteria_json"]),
                required_capabilities=json.loads(row["required_capabilities_json"]),
                dependencies=deps, priority=row["priority"], max_retries=row["max_retries"],
                owned_files=json.loads(row["owned_files_json"] or "[]"),
                required_symbols=json.loads(row["required_symbols_json"] or "[]"),
                contract_refs=json.loads(row["contract_refs_json"] or "[]"),
            )
            return Claim(
                execution_id=execution_id, task=task, worker_id=worker_id, model_id=model_id,
                lease_expires_at=expires, attempt=row["retry_count"] + 1,
                rework_notes=json.loads(row["rework_notes_json"] or "[]"),
            )

    def renew_lease(self, task_id: str, worker_id: str, lease_seconds: int) -> bool:
        with self.db.transaction() as conn:
            cur = conn.execute(
                """UPDATE tasks SET lease_expires_at=? WHERE id=? AND lease_owner=?
                   AND status IN ('ASSIGNED','RUNNING')""",
                (time.time() + lease_seconds, task_id, worker_id),
            )
            return cur.rowcount == 1

    def set_claim_model(self, claim: Claim, model_id: str | None) -> None:
        """Record the routed model before the claim starts running.

        Cases that route on task complexity choose after the task is leased (the
        capability list is only known once the task is picked), so update both the task
        and its ACTIVE execution. The dashboard then shows the model that really ran.
        """
        with self.db.transaction() as conn:
            self._check_owner(conn, claim)
            conn.execute("UPDATE tasks SET assigned_model=? WHERE id=? AND status='ASSIGNED'",
                         (model_id, claim.task.id))
            conn.execute("UPDATE executions SET model_id=? WHERE id=? AND status='ACTIVE'",
                         (model_id, claim.execution_id))
        claim.model_id = model_id

    def mark_running(self, claim: Claim) -> None:
        with self.db.transaction() as conn:
            self._check_owner(conn, claim)
            self._transition(conn, claim.task.id, S.RUNNING, expected=S.ASSIGNED,
                             reason=f"execution {claim.execution_id}")

    def finish_execution(self, claim: Claim, *, success: bool, exit_code: int,
                         timed_out: bool = False, commit_sha: str | None = None,
                         error: str | None = None, stdout_path: str | None = None,
                         stderr_path: str | None = None) -> TaskStatus:
        """Close the execution and release the lease.

        success -> TESTING (P3 test gate picks it up); failure -> FAILED, or back to READY
        while rework attempts remain.
        """
        with self.db.transaction() as conn:
            self._check_owner(conn, claim)
            conn.execute(
                """UPDATE executions SET finished_at=datetime('now'), exit_code=?, timed_out=?,
                   commit_sha=?, stdout_path=?, stderr_path=?, status=? WHERE id=?""",
                (exit_code, int(timed_out), commit_sha, stdout_path, stderr_path,
                 "SUCCEEDED" if success else "FAILED", claim.execution_id),
            )
            conn.execute("UPDATE agents SET status='IDLE' WHERE id=?", (claim.worker_id,))
            release = (", lease_owner=NULL, lease_expires_at=NULL, lease_pid=NULL, "
                       "commit_sha=?, last_error=?")
            if success:
                self._transition(conn, claim.task.id, S.TESTING, expected=S.RUNNING,
                                 reason="execution succeeded", extra_sql=release,
                                 extra_params=(commit_sha, None))
                return S.TESTING
            self._transition(conn, claim.task.id, S.FAILED, expected=S.RUNNING,
                             reason=error or f"exit {exit_code}", extra_sql=release,
                             extra_params=(commit_sha, error))
            row = conn.execute("SELECT retry_count, max_retries FROM tasks WHERE id=?",
                               (claim.task.id,)).fetchone()
            if row["retry_count"] < row["max_retries"]:
                conn.execute("UPDATE tasks SET retry_count=retry_count+1 WHERE id=?",
                             (claim.task.id,))
                self._transition(conn, claim.task.id, S.READY, reason="retry after failure")
                return S.READY
            self._transition(conn, claim.task.id, S.BLOCKED, reason="retries exhausted")
            self._event(conn, "MANAGER_REPLAN", task_id=claim.task.id, cause="execution failed")
            return S.BLOCKED

    def fail_execution_fatal(self, claim: Claim, error: str) -> TaskStatus:
        """Close an execution whose failure is a program bug: no retry, task BLOCKED.

        A programming error would repeat identically, so spending the retry budget (and
        a model call per attempt) only hides it. The task leaves the queue with the code
        written to ``last_error`` and a MANAGER_REPLAN event for the page.
        """
        with self.db.transaction() as conn:
            self._check_owner(conn, claim)
            conn.execute(
                """UPDATE executions SET finished_at=datetime('now'), exit_code=-1,
                   status='FAILED' WHERE id=?""", (claim.execution_id,))
            conn.execute("UPDATE agents SET status='IDLE' WHERE id=?", (claim.worker_id,))
            self._transition(
                conn, claim.task.id, S.FAILED, expected=S.RUNNING, reason=error,
                extra_sql=", lease_owner=NULL, lease_expires_at=NULL, lease_pid=NULL, "
                          "last_error=?",
                extra_params=(error,))
            self._transition(conn, claim.task.id, S.BLOCKED, reason="programming error")
            self._event(conn, "MANAGER_REPLAN", task_id=claim.task.id,
                        cause="programming error", error=error)
            return S.BLOCKED

    def _check_owner(self, conn, claim: Claim) -> None:
        row = conn.execute(
            "SELECT lease_owner FROM tasks WHERE id=?", (claim.task.id,)).fetchone()
        ex = conn.execute("SELECT status FROM executions WHERE id=?",
                          (claim.execution_id,)).fetchone()
        if row is None or row["lease_owner"] != claim.worker_id or ex is None \
                or ex["status"] != "ACTIVE":
            raise TransitionError(f"{claim.task.id}: lease lost by {claim.worker_id}")

    def retry_blocked(self, project_id: str,
                      task_ids: list[str] | None = None) -> list[str]:
        """Give BLOCKED tasks a fresh set of retries (user's 重试).

        ``task_ids`` limits it to one plan: 正式开发 only runs the latest plan, so
        requeueing older tasks would leave them READY but never run.
        """
        done: list[str] = []
        with self.db.transaction() as conn:
            rows = conn.execute("SELECT id FROM tasks WHERE project_id=? AND status='BLOCKED'",
                                (project_id,)).fetchall()
            if task_ids is not None:
                keep = set(task_ids)
                rows = [r for r in rows if r["id"] in keep]
            for r in rows:
                deps = conn.execute(
                    """SELECT COUNT(*) FROM task_dependencies d JOIN tasks t
                       ON t.id=d.depends_on_task_id
                       WHERE d.task_id=? AND t.status!='COMPLETED'""", (r["id"],)).fetchone()[0]
                self._transition(
                    conn, r["id"], S.PENDING if deps else S.READY, reason="retried by user",
                    extra_sql=", retry_count=0, lease_owner=NULL, lease_expires_at=NULL, "
                              "lease_pid=NULL, assigned_worker=NULL")
                done.append(r["id"])
        return done

    def recover_expired_leases(self, now: float | None = None,
                               project_id: str | None = None) -> list[str]:
        """Return tasks whose worker vanished (crash / restart / stop) to READY.

        A lease is stale when it expired **or** when the process that took it is
        gone (``lease_pid``), so a restart never waits out the lease timeout before
        a task looks claimable again. A lost lease is not counted as a rework
        attempt; the abandoned execution is kept.

        ``project_id`` scopes the sweep. Starting a run for one project must not take
        over another project's expired lease: its worker may still be alive (laptop
        sleep, paused process) and writing to that task's worktree.
        """
        now = now or time.time()
        with self.db.transaction() as conn:
            q = ("SELECT id, lease_owner, lease_pid, lease_expires_at FROM tasks "
                 "WHERE status IN ('ASSIGNED','RUNNING')")
            params: tuple = ()
            if project_id:
                q += " AND project_id=?"
                params = (project_id,)
            rows = conn.execute(q, params).fetchall()
            stale = [r for r in rows
                     if r["lease_expires_at"] is None or r["lease_expires_at"] < now
                     or (r["lease_pid"] is not None
                         and self.process_probe.alive(r["lease_pid"]) is False)]
            return self._recover_rows(conn, stale, "lease expired / worker gone")

    def release_process_leases(self, pid: int | None = None) -> list[str]:
        """Hand back every lease held by one process (it is stopping or exiting)."""
        pid = os.getpid() if pid is None else pid
        with self.db.transaction() as conn:
            rows = conn.execute(
                """SELECT id, lease_owner FROM tasks
                   WHERE status IN ('ASSIGNED','RUNNING') AND lease_pid=?""", (pid,)
            ).fetchall()
            return self._recover_rows(conn, rows, f"worker process {pid} stopped")

    def _recover_rows(self, conn, rows, reason: str) -> list[str]:
        recovered: list[str] = []
        for r in rows:
            conn.execute(
                """UPDATE executions SET status='ABANDONED', finished_at=datetime('now')
                   WHERE task_id=? AND status='ACTIVE'""", (r["id"],))
            if r["lease_owner"]:
                conn.execute("UPDATE agents SET status='IDLE' WHERE id=?", (r["lease_owner"],))
            self._transition(
                conn, r["id"], S.READY, reason=f"{reason} ({r['lease_owner']})",
                extra_sql=", lease_owner=NULL, lease_expires_at=NULL, lease_pid=NULL, "
                          "assigned_worker=NULL",
            )
            recovered.append(r["id"])
        return recovered

    # ------------------------------------------------------------ review/merge
    def start_review(self, task_id: str) -> None:
        self.transition(task_id, S.REVIEWING, expected=S.TESTING, reason="tests passed")

    def apply_review(self, result: ReviewResult, execution_id: str | None = None) -> TaskStatus:
        """Record a review and move the task. REWORK keeps history and carries the
        reviewer's required fixes into the next attempt; >max_retries -> BLOCKED (rule 8)."""
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO reviews(id,task_id,execution_id,verdict,score,reviewer_model,
                   findings_json,required_fixes_json) VALUES(?,?,?,?,?,?,?,?)""",
                (str(uuid.uuid4()), result.task_id, execution_id, result.verdict, result.score,
                 result.reviewer_model,
                 json.dumps([f.model_dump() for f in result.findings], ensure_ascii=False),
                 json.dumps(result.required_fixes, ensure_ascii=False)),
            )
            tid = result.task_id
            if result.verdict == "PASS":
                self._transition(conn, tid, S.MERGE_QUEUED, expected=S.REVIEWING,
                                 reason=f"review PASS ({result.score})")
                return S.MERGE_QUEUED
            if result.verdict == "BLOCKED":
                self._transition(conn, tid, S.BLOCKED, expected=S.REVIEWING,
                                 reason="reviewer BLOCKED")
                self._event(conn, "MANAGER_REPLAN", task_id=tid, cause="reviewer blocked")
                return S.BLOCKED
            self._transition(conn, tid, S.REWORK, expected=S.REVIEWING, reason="review REWORK")
            return self._requeue_rework(conn, tid, result.required_fixes, source="审核打回")

    def complete_obsolete(self, claim: Claim, reason: str) -> TaskStatus:
        """Finish a claimed task whose work is already on the integration branch.

        BLOCKED would be wrong here: dependents wait for COMPLETED and would never run,
        and 重试 would just find the same functions again. Nothing is merged; the final
        整体验收 still checks the whole contract.
        """
        with self.db.transaction() as conn:
            self._check_owner(conn, claim)
            conn.execute(
                """UPDATE executions SET status='SUCCEEDED', finished_at=datetime('now'),
                   exit_code=0 WHERE id=?""", (claim.execution_id,))
            conn.execute("UPDATE agents SET status='IDLE' WHERE id=?", (claim.worker_id,))
            if claim.task.contract_refs:
                # Completing a contract task requires a passing CONTRACT_REPORT. The
                # obsolete check already found every required symbol in the worktree,
                # so record that evidence; without it the guard raises, the transaction
                # rolls back and the task is re-claimed forever.
                conn.execute(
                    """INSERT INTO artifacts(id,task_id,artifact_type,metadata_json)
                       VALUES(?,?,?,?)""",
                    (str(uuid.uuid4()), claim.task.id, "CONTRACT_REPORT",
                     json.dumps({
                         "passed": True,
                         "source": "obsolete",
                         "reason": reason,
                         "checks": [
                             {"name": f"symbol:{name}", "kind": "symbol",
                              "passed": True, "detail": reason}
                             for name in claim.task.required_symbols
                         ],
                     }, ensure_ascii=False)),
                )
            self._transition(
                conn, claim.task.id, S.COMPLETED, expected=S.RUNNING,
                reason=f"already done: {reason}",
                extra_sql=", lease_owner=NULL, lease_expires_at=NULL, lease_pid=NULL, "
                          "assigned_worker=NULL, commit_sha=NULL, last_error=NULL",
            )
            self._event(conn, "TASK_ALREADY_DONE", task_id=claim.task.id, cause=reason)
            return S.COMPLETED

    def complete_verification(self, claim: Claim, *, contract_report: dict | None = None,
                              test_report: dict | None = None) -> TaskStatus:
        """Finish a verification-only task without a Developer or a merge.

        There is no code change to review or merge. The deterministic contract check
        and the project's test commands are the evidence; both are stored as artifacts.
        """
        with self.db.transaction() as conn:
            self._check_owner(conn, claim)
            conn.execute(
                """UPDATE executions SET status='SUCCEEDED', exit_code=0,
                   finished_at=datetime('now') WHERE id=?""", (claim.execution_id,))
            conn.execute("UPDATE agents SET status='IDLE' WHERE id=?", (claim.worker_id,))

            def artifact(kind: str, metadata: dict) -> None:
                conn.execute(
                    """INSERT INTO artifacts(id,task_id,artifact_type,metadata_json)
                       VALUES(?,?,?,?)""",
                    (str(uuid.uuid4()), claim.task.id, kind,
                     json.dumps(metadata, ensure_ascii=False)))

            if contract_report is not None:
                artifact("CONTRACT_REPORT", contract_report)
            if test_report is not None:
                artifact("TEST_REPORT", test_report)
            self._transition(
                conn, claim.task.id, S.COMPLETED, expected=S.RUNNING,
                reason="verification passed",
                extra_sql=", lease_owner=NULL, lease_expires_at=NULL, lease_pid=NULL, "
                          "assigned_worker=NULL, commit_sha=NULL, last_error=NULL",
            )
            self._event(conn, "VERIFICATION_PASSED", task_id=claim.task.id)
            return S.COMPLETED

    def fail_verification(self, claim: Claim, reason: str, *,
                          contract_report: dict | None = None,
                          test_report: dict | None = None) -> TaskStatus:
        """A verification task found a real failure; the Manager must decide what to do."""
        reason = reason[:2000]
        with self.db.transaction() as conn:
            self._check_owner(conn, claim)
            conn.execute(
                """UPDATE executions SET status='FAILED', exit_code=1,
                   finished_at=datetime('now') WHERE id=?""", (claim.execution_id,))
            conn.execute("UPDATE agents SET status='IDLE' WHERE id=?", (claim.worker_id,))
            for kind, report in (("CONTRACT_REPORT", contract_report),
                                 ("TEST_REPORT", test_report)):
                if report is None:
                    continue
                conn.execute(
                    """INSERT INTO artifacts(id,task_id,artifact_type,metadata_json)
                       VALUES(?,?,?,?)""",
                    (str(uuid.uuid4()), claim.task.id, kind,
                     json.dumps(report, ensure_ascii=False)))
            self._transition(
                conn, claim.task.id, S.BLOCKED, expected=S.RUNNING,
                reason=f"verification failed: {reason}",
                extra_sql=", lease_owner=NULL, lease_expires_at=NULL, lease_pid=NULL, "
                          "assigned_worker=NULL, last_error=?",
                extra_params=(reason,),
            )
            self._event(conn, "MANAGER_REPLAN", task_id=claim.task.id,
                        cause="verification failed")
            return S.BLOCKED

    def fail_tests(self, task_id: str, failures: list[str], *, source: str = "测试未通过",
                   reason: str = "tests failed") -> TaskStatus:
        """Test gate failed: TESTING -> REWORK -> READY (with failures as fixes) or BLOCKED.

        ``source`` labels the rework note on the board; the empty-diff and conflict
        gates reuse this path but are not test failures.
        """
        with self.db.transaction() as conn:
            self._transition(conn, task_id, S.REWORK, expected=S.TESTING, reason=reason)
            return self._requeue_rework(conn, task_id, failures, source=source)

    def fail_review(self, task_id: str, failures: list[str], *,
                    source: str = "Reviewer · 契约检查",
                    reason: str = "reviewer preflight failed") -> TaskStatus:
        """Reviewer preflight failed: REVIEWING -> REWORK -> READY or BLOCKED.

        The Reviewer owns this gate, but it is deterministic: the model is never
        called when the preflight fails.
        """
        with self.db.transaction() as conn:
            self._transition(conn, task_id, S.REWORK, expected=S.REVIEWING, reason=reason)
            return self._requeue_rework(conn, task_id, failures, source=source)

    def merge_failed(self, task_id: str, fixes: list[str]) -> TaskStatus:
        """Merge conflict or post-merge regression: MERGE_QUEUED -> REWORK -> READY/BLOCKED."""
        with self.db.transaction() as conn:
            self._transition(conn, task_id, S.REWORK, expected=S.MERGE_QUEUED,
                             reason="merge conflict / regression")
            return self._requeue_rework(conn, task_id, fixes, source="合并冲突")

    def _requeue_rework(self, conn, tid: str, fixes: list[str],
                        source: str = "返工") -> TaskStatus:
        row = conn.execute("SELECT retry_count, max_retries, rework_notes_json FROM tasks "
                           "WHERE id=?", (tid,)).fetchone()
        if row["retry_count"] >= row["max_retries"]:
            self._transition(conn, tid, S.BLOCKED, reason="rework limit reached")
            self._event(conn, "MANAGER_REPLAN", task_id=tid, cause="rework limit reached")
            return S.BLOCKED
        attempt = row["retry_count"] + 1
        notes = json.loads(row["rework_notes_json"] or "[]") + [
            f"[attempt {attempt}][{source}] {f}" for f in fixes]
        self._transition(
            conn, tid, S.READY, reason=f"rework {attempt}",
            extra_sql=", retry_count=retry_count+1, rework_notes_json=?",
            extra_params=(json.dumps(notes, ensure_ascii=False),),
        )
        return S.READY

    def latest_execution(self, task_id: str) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM executions WHERE task_id=? ORDER BY started_at DESC, rowid DESC "
                "LIMIT 1", (task_id,)).fetchone()
            return dict(row) if row else None

    def task_spec(self, task_id: str) -> TaskSpec:
        t = self.get_task(task_id)
        with self.db.connect() as conn:
            deps = [r[0] for r in conn.execute(
                "SELECT depends_on_task_id FROM task_dependencies WHERE task_id=?", (task_id,))]
        return TaskSpec(
            id=t["id"], project_id=t["project_id"], title=t["title"],
            description=t["description"],
            acceptance_criteria=json.loads(t["acceptance_criteria_json"]),
            required_capabilities=json.loads(t["required_capabilities_json"]),
            owned_files=json.loads(t["owned_files_json"] or "[]"),
            required_symbols=json.loads(t["required_symbols_json"] or "[]"),
            contract_refs=json.loads(t["contract_refs_json"] or "[]"),
            dependencies=deps, priority=t["priority"], max_retries=t["max_retries"])

    def rework_notes(self, task_id: str) -> list[str]:
        return json.loads(self.get_task(task_id)["rework_notes_json"] or "[]")

    def add_artifact(self, task_id: str, artifact_type: str, metadata: dict,
                     path: str | None = None, commit_sha: str | None = None) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO artifacts(id,task_id,artifact_type,path,commit_sha,metadata_json)
                   VALUES(?,?,?,?,?,?)""",
                (str(uuid.uuid4()), task_id, artifact_type, path, commit_sha,
                 json.dumps(metadata, ensure_ascii=False)))

    def latest_artifact(self, task_id: str, artifact_type: str) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute(
                """SELECT * FROM artifacts WHERE task_id=? AND artifact_type=?
                   ORDER BY created_at DESC, rowid DESC LIMIT 1""",
                (task_id, artifact_type),
            ).fetchone()
            if row is None:
                return None
            item = dict(row)
            item["metadata"] = json.loads(item.pop("metadata_json") or "{}")
            return item

    def set_worktree(self, task_id: str, path: str, branch: str) -> None:
        with self.db.transaction() as conn:
            conn.execute("UPDATE tasks SET worktree_path=?, branch_name=? WHERE id=?",
                         (path, branch, task_id))

    def dashboard(self, project_id: str | None = None, event_limit: int = 60,
                  task_ids: Iterable[str] | None = None,
                  since: str | None = None, until: str | None = None,
                  run_id: str | None = None) -> dict:
        """Read-only snapshot for the local dashboard.

        task_ids limits the board to one run's task batch; since/until
        (UTC "YYYY-MM-DD HH:MM:SS") limit events and usage to that run's window.
        Passing an empty task_ids is the fresh-start state: zero tasks, zero counts.
        """
        task_where: list[str] = []
        task_params: list = []
        selected_ids: list[str] = []
        if project_id:
            task_where.append("t.project_id=?")
            task_params.append(project_id)
        if task_ids is not None:
            selected_ids = list(dict.fromkeys(task_ids))
            if selected_ids:
                task_where.append(f"t.id IN ({','.join('?' * len(selected_ids))})")
                task_params.extend(selected_ids)
            else:
                task_where.append("0")
        where = ("WHERE " + " AND ".join(task_where)) if task_where else ""
        with self.db.connect() as conn:
            tasks = [dict(r) for r in conn.execute(f"""
                SELECT t.id, t.project_id, t.title, t.status, t.priority, t.assigned_worker,
                       t.assigned_model, t.retry_count, t.max_retries, t.branch_name,
                       t.rework_notes_json, t.last_error, t.updated_at, t.lease_expires_at,
                       t.owned_files_json, t.required_symbols_json, t.contract_refs_json,
                       (SELECT metadata_json FROM artifacts a
                        WHERE a.task_id=t.id AND a.artifact_type='CONTRACT_REPORT'
                        ORDER BY a.created_at DESC, a.rowid DESC LIMIT 1) AS contract_report_json,
                       (SELECT verdict || ' ' || score FROM reviews r WHERE r.task_id=t.id
                        ORDER BY r.created_at DESC, r.rowid DESC LIMIT 1) AS last_review,
                       (SELECT group_concat(depends_on_task_id, ', ') FROM task_dependencies d
                        WHERE d.task_id=t.id) AS depends_on
                FROM tasks t {where} ORDER BY t.priority DESC, t.created_at""", task_params)]
            for task in tasks:
                raw = task.pop("rework_notes_json", "[]")
                try:
                    task["rework_notes"] = json.loads(raw or "[]")
                except (TypeError, ValueError):
                    task["rework_notes"] = []
                for key, default in (("owned_files_json", "[]"),
                                     ("required_symbols_json", "[]"),
                                     ("contract_refs_json", "[]")):
                    try:
                        task[key.replace("_json", "")] = json.loads(task.pop(key) or default)
                    except (TypeError, ValueError):
                        task[key.replace("_json", "")] = []
                try:
                    task["contract_report"] = json.loads(
                        task.pop("contract_report_json") or "null")
                except (TypeError, ValueError):
                    task["contract_report"] = None
            ev_where: list[str] = []
            ev_params: list = []
            if project_id:
                ev_where.append("(e.project_id=? OR e.task_id IN (SELECT id FROM tasks "
                                "WHERE project_id=?))")
                ev_params.extend((project_id, project_id))
            if since:
                ev_where.append("e.created_at >= ?")
                ev_params.append(since)
            if until:
                ev_where.append("e.created_at <= ?")
                ev_params.append(until)
            if run_id:
                ev_where.append("e.run_id=?")
                ev_params.append(run_id)
            ev_sql = ("WHERE " + " AND ".join(ev_where)) if ev_where else ""
            events = [dict(r) for r in conn.execute(
                f"SELECT * FROM events e {ev_sql} ORDER BY e.id DESC LIMIT ?",
                (*ev_params, event_limit))]
            usage_where: list[str] = []
            usage_params: list = []
            if since:
                usage_where.append("created_at >= ?")
                usage_params.append(since)
            if until:
                usage_where.append("created_at <= ?")
                usage_params.append(until)
            if run_id:
                usage_where.append("run_id=?")
                usage_params.append(run_id)
            usage_sql = ("WHERE " + " AND ".join(usage_where)) if usage_where else ""
            usage = [dict(r) for r in conn.execute(f"""
                SELECT model_id, status, COUNT(*) AS calls, SUM(input_tokens) AS input_tokens,
                       SUM(output_tokens) AS output_tokens
                FROM model_usage {usage_sql} GROUP BY model_id, status
                ORDER BY calls DESC""", usage_params)]
            active_where = ["status='RUNNING'"]
            active_params: list = []
            if project_id:
                active_where.append("project_id=?")
                active_params.append(project_id)
            if since:
                active_where.append("created_at >= ?")
                active_params.append(since)
            if until:
                active_where.append("created_at <= ?")
                active_params.append(until)
            if run_id:
                active_where.append("run_id=?")
                active_params.append(run_id)
            if selected_ids:
                active_where.append(
                    f"(task_id IS NULL OR task_id IN ({','.join('?' * len(selected_ids))}))")
                active_params.extend(selected_ids)
            active_rows = [dict(r) for r in conn.execute(f"""
                SELECT id, role, kind, model, task_id,
                       CAST((julianday('now') - julianday(created_at)) * 86400 AS INTEGER) AS age_s
                FROM model_calls WHERE {' AND '.join(active_where)}
                ORDER BY id DESC LIMIT 30""", active_params)]
            active: list[dict] = []
            for row in active_rows:
                age = max(0, row.pop("age_s") or 0)
                if age > self.STALE_RUNNING_S.get(row["kind"], 900):
                    continue
                row["elapsed_s"] = age
                active.append(row)
            projects = [dict(r) for r in conn.execute(
                "SELECT id, name, repo_path, default_branch FROM projects ORDER BY created_at")]
        by_task: dict[str, dict] = {}
        for call in active:
            if call.get("task_id"):
                by_task.setdefault(call["task_id"], call)
        for task in tasks:
            live = by_task.get(task["id"])
            task["active_model"] = live["model"] if live else None
            task["active_role"] = live["role"] if live else None
        counts: dict[str, int] = {}
        for t in tasks:
            counts[t["status"]] = counts.get(t["status"], 0) + 1
        return {"projects": projects, "tasks": tasks, "counts": counts, "events": events,
                "usage": usage, "active": active}

    def task_ids_touched(self, project_id: str | None, start: float, end: float) -> list[str]:
        """Task ids whose state changed in a run window (UTC timestamps in SQLite)."""
        fmt = "%Y-%m-%d %H:%M:%S"
        lo = time.strftime(fmt, time.gmtime(min(start, end)))
        hi = time.strftime(fmt, time.gmtime(max(start, end) + 1))
        sql = "SELECT id FROM tasks WHERE updated_at >= ? AND updated_at <= ?"
        params: list = [lo, hi]
        if project_id:
            sql += " AND project_id=?"
            params.append(project_id)
        with self.db.connect() as conn:
            return [r["id"] for r in conn.execute(sql, params)]

    def reviews(self, task_id: str) -> list[dict]:
        with self.db.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM reviews WHERE task_id=? ORDER BY created_at, rowid", (task_id,))]

    def record_merge(self, task_id: str, commit_sha: str) -> bool:
        """Idempotent: a duplicate completion event never merges twice (rule 7).
        Returns True if this call performed the merge record, False if already merged."""
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT commit_sha FROM artifacts WHERE task_id=? AND artifact_type='MERGE'",
                (task_id,)).fetchone()
            if existing:
                if existing["commit_sha"] != commit_sha:
                    raise TransitionError(
                        f"{task_id} already merged at {existing['commit_sha']}, got {commit_sha}")
                return False
            self._transition(conn, task_id, S.MERGED, expected=S.MERGE_QUEUED,
                             reason=f"merged {commit_sha}", extra_sql=", commit_sha=?",
                             extra_params=(commit_sha,))
            conn.execute(
                "INSERT INTO artifacts(id,task_id,artifact_type,commit_sha) VALUES(?,?,'MERGE',?)",
                (str(uuid.uuid4()), task_id, commit_sha))
            # Rule 6: COMPLETED only together with a recorded merge.
            self._transition(conn, task_id, S.COMPLETED, reason="merge recorded")
            return True

    # ------------------------------------------------------------- usage/events
    # ------------------------------------------------------------- acceptance (v3)






    def add_event(self, event_type: str, project_id: str | None = None,
                  task_id: str | None = None, **payload) -> None:
        with self.db.transaction() as conn:
            self._event(conn, event_type, task_id=task_id, project_id=project_id, **payload)


    def events(self, task_id: str | None = None) -> list[dict]:
        with self.db.connect() as conn:
            if task_id:
                rows = conn.execute("SELECT * FROM events WHERE task_id=? ORDER BY id",
                                    (task_id,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM events ORDER BY id").fetchall()
            return [dict(r) for r in rows]

    def _event(self, conn, event_type: str, task_id: str | None = None,
               project_id: str | None = None, **payload) -> None:
        conn.execute(
            "INSERT INTO events(project_id,task_id,run_id,event_type,payload_json) "
            "VALUES(?,?,?,?,?)",
            (project_id, task_id, self.run_id, event_type,
             json.dumps(payload, ensure_ascii=False)))
