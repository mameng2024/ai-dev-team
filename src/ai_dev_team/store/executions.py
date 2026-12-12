"""Claims, leases, executions and user retries."""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from collections.abc import Iterable

from ..contract_verifier import is_verification_task
from ..domain import Claim, TaskSpec, TaskStatus
from .errors import TransitionError

S = TaskStatus
log = logging.getLogger(__name__)


class ExecutionStore:
    """Mixed into TaskRepository; uses self.db, self.run_id and self._transition."""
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
            owned = json.loads(row["owned_files_json"] or "[]")
            # Read-only context for the Developer: the implementation files
            # this task's dependencies own (what a test task must match).
            refs: list[str] = []
            for dep in deps:
                dep_row = conn.execute(
                    "SELECT owned_files_json FROM tasks WHERE id=?", (dep,)).fetchone()
                if dep_row is None:
                    continue
                for f in json.loads(dep_row["owned_files_json"] or "[]"):
                    if f not in owned and f not in refs:
                        refs.append(f)
            task = TaskSpec(
                id=row["id"], project_id=row["project_id"], title=row["title"],
                description=row["description"],
                acceptance_criteria=json.loads(row["acceptance_criteria_json"]),
                required_capabilities=json.loads(row["required_capabilities_json"]),
                dependencies=deps, priority=row["priority"], max_retries=row["max_retries"],
                owned_files=owned,
                required_symbols=json.loads(row["required_symbols_json"] or "[]"),
                contract_refs=json.loads(row["contract_refs_json"] or "[]"),
                reference_files=refs,
                model_override=(row["model_override"]
                                if "model_override" in row.keys() else None),  # noqa: SIM118 - Row `in` tests values, not keys
                # v10.39: the fast-lane flag must survive the claim, or the
                # scheduler never sees the opt-in (task_spec reads it too).
                fast_lane=(bool(row["fast_lane"])
                           if "fast_lane" in row.keys() else False),  # noqa: SIM118 - Row `in` tests values, not keys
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

    def fail_execution_permanent_provider(self, claim: Claim, *, error: str,
                                          exit_code: int = -1,
                                          timed_out: bool = False) -> TaskStatus:
        """Close an execution whose provider will keep failing until a human acts.

        Billing/account errors (credits exhausted, arrears, access revoked) are not the
        Developer's bug and do not improve with retries, so the task leaves the queue with
        its retry budget untouched — ``retry-blocked`` once the account is restored. Unlike
        ``fail_execution_fatal`` the real exit code and timeout flag are kept, so the
        recorded execution still shows what actually happened.
        """
        with self.db.transaction() as conn:
            self._check_owner(conn, claim)
            conn.execute(
                """UPDATE executions SET finished_at=datetime('now'), exit_code=?,
                   timed_out=?, status='FAILED' WHERE id=?""",
                (exit_code, int(timed_out), claim.execution_id))
            conn.execute("UPDATE agents SET status='IDLE' WHERE id=?", (claim.worker_id,))
            self._transition(
                conn, claim.task.id, S.FAILED, expected=S.RUNNING, reason=error,
                extra_sql=", lease_owner=NULL, lease_expires_at=NULL, lease_pid=NULL, "
                          "last_error=?",
                extra_params=(error,))
            self._transition(conn, claim.task.id, S.BLOCKED,
                             reason="permanent provider error")
            self._event(conn, "MANAGER_REPLAN", task_id=claim.task.id,
                        cause="permanent provider error", error=error)
            return S.BLOCKED

    def fail_execution_dispute(self, claim: Claim, *, reason: str,
                               exit_code: int = 0, timed_out: bool = False) -> TaskStatus:
        """Close an execution whose Developer disputes the contract itself.

        A dispute means the task as specified cannot be done right (criteria
        contradict the reference implementation, a needed file is outside the
        allowed files, ...). It is not an execution failure: the retry budget is
        untouched and the task leaves the queue for a human decision, with the
        reason in ``last_error`` so the issues page surfaces it under 需裁决.
        """
        reason = (reason or "").strip()[:1000] or "contract disputed without a reason"
        error = f"需裁决：开发者异议：{reason}"
        with self.db.transaction() as conn:
            self._check_owner(conn, claim)
            conn.execute(
                """UPDATE executions SET finished_at=datetime('now'), exit_code=?,
                   timed_out=?, status='FAILED' WHERE id=?""",
                (exit_code, int(timed_out), claim.execution_id))
            conn.execute("UPDATE agents SET status='IDLE' WHERE id=?", (claim.worker_id,))
            self._transition(
                conn, claim.task.id, S.FAILED, expected=S.RUNNING, reason=error,
                extra_sql=", lease_owner=NULL, lease_expires_at=NULL, lease_pid=NULL, "
                          "last_error=?",
                extra_params=(error,))
            self._transition(conn, claim.task.id, S.BLOCKED, reason="developer dispute")
            self._event(conn, "MANAGER_REPLAN", task_id=claim.task.id,
                        cause="developer dispute", error=error)
            return S.BLOCKED

    def resolve_dispute(self, task_id: str, decision: str) -> TaskStatus:
        """Rule on a Developer contract dispute (issues page 需裁决, v10.46).

        A dispute means the task as specified cannot be done right; the
        pipeline leaves it BLOCKED with ``last_error`` starting with 需裁决
        and stops retrying. Only a human can rule, and only two rulings exist:

        - ``support`` — the Developer is right. Only for verification tasks:
          the task passes on its latest TEST_REPORT (zero diff is correct
          for a verification task, not an empty change). Records an honest
          program review row (``dispute-check``) and completes the task.
          Refuses when there is no passing TEST_REPORT, and refuses when the
          task carries contract_refs but no passing CONTRACT_REPORT — a human
          ruling never invents a contract pass; reject and requeue instead so
          the verification runner records one.
        - ``reject`` — the Developer is wrong: requeue this one task with a
          fresh retry budget, like retry_task for a single BLOCKED task.

        Non-verification disputes cannot be supported yet: what "the Developer
        is right" means for an implementation task has no agreed semantics,
        so support raises and the UI shows the reason. Reject works for any
        dispute.
        """
        decision = (decision or "").strip()
        if decision not in ("support", "reject"):
            raise ValueError("decision 只能是 support（支持开发者）或 reject（驳回异议）")
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT status, last_error FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown task: {task_id}")
            if TaskStatus(row["status"]) != S.BLOCKED or \
                    not (row["last_error"] or "").startswith("需裁决"):
                raise TransitionError(
                    f"{task_id} 是 {row['status']}，没有待裁决的开发者异议")
            if decision == "reject":
                deps = conn.execute(
                    """SELECT COUNT(*) FROM task_dependencies d JOIN tasks t
                       ON t.id=d.depends_on_task_id
                       WHERE d.task_id=? AND t.status!='COMPLETED'""",
                    (task_id,)).fetchone()[0]
                target = S.PENDING if deps else S.READY
                self._transition(
                    conn, task_id, target, expected=S.BLOCKED,
                    reason="dispute rejected by human: requeued",
                    extra_sql=", retry_count=0, lease_owner=NULL, lease_expires_at=NULL, "
                              "lease_pid=NULL, assigned_worker=NULL, assigned_model=NULL, "
                              "last_error=NULL")
                self._event(conn, "DISPUTE_RESOLVED", task_id=task_id, decision="reject")
                return target
            # --- support: verification tasks only, on the test report ---
            spec = self.task_spec(task_id)
            if not is_verification_task(spec):
                raise TransitionError(
                    f"{task_id} 不是验证任务：支持异议目前只覆盖验证任务"
                    "（按测试报告通过）；其他异议请驳回后重新排队")
            report = self.latest_artifact(task_id, "TEST_REPORT")
            if report is None or not (report.get("metadata") or {}).get("passed"):
                raise TransitionError(
                    f"{task_id} 没有通过的测试报告，不能按测试报告通过；"
                    "请驳回异议重新排队，让验证通道跑一次完整检查")
            if spec.contract_refs:
                contract = conn.execute(
                    """SELECT metadata_json FROM artifacts
                       WHERE task_id=? AND artifact_type='CONTRACT_REPORT'
                       ORDER BY created_at DESC, rowid DESC LIMIT 1""",
                    (task_id,)).fetchone()
                if contract is None or not json.loads(
                        contract["metadata_json"] or "{}").get("passed"):
                    raise TransitionError(
                        f"{task_id} 有合同引用但合同检查未跑出通过结果，"
                        "不能直接按测试报告通过；请驳回异议重新排队，"
                        "让验证通道跑一次完整检查")
            # Same honesty rule as complete_obsolete/complete_verification: the
            # deterministic evidence is the review, so record it as a program
            # review row (reviewer_model names the check, never a model).
            # execution_id is NULL: the dispute was filed after the execution
            # closed, so there is no live claim to attach it to.
            conn.execute(
                """INSERT INTO reviews(id,task_id,execution_id,verdict,score,reviewer_model,
                   findings_json,required_fixes_json) VALUES(?,?,?,?,?,?,?,?)""",
                (str(uuid.uuid4()), task_id, None, "PASS", 100, "dispute-check",
                 json.dumps([{"severity": "info",
                              "description": "human ruled for the developer: verification task "
                                             "passes on its latest TEST_REPORT; "
                                             "zero diff is correct here"}],
                            ensure_ascii=False),
                 "[]"))
            self._transition(
                conn, task_id, S.COMPLETED, expected=S.BLOCKED,
                reason="dispute resolved for developer: verification passed on test report",
                extra_sql=", lease_owner=NULL, lease_expires_at=NULL, lease_pid=NULL, "
                          "commit_sha=NULL, last_error=NULL")
            self._event(conn, "DISPUTE_RESOLVED", task_id=task_id, decision="support")
            return S.COMPLETED

    def _check_owner(self, conn, claim: Claim) -> None:
        row = conn.execute(
            "SELECT lease_owner FROM tasks WHERE id=?", (claim.task.id,)).fetchone()
        ex = conn.execute("SELECT status FROM executions WHERE id=?",
                          (claim.execution_id,)).fetchone()
        if row is None or row["lease_owner"] != claim.worker_id or ex is None \
                or ex["status"] != "ACTIVE":
            raise TransitionError(f"{claim.task.id}: lease lost by {claim.worker_id}")

    def reopen_task(self, task_id: str, *, reason: str) -> TaskStatus:
        """Reopen a COMPLETED task whose work was never really done.

        The only supported way out of the terminal COMPLETED state. It exists because a
        task can be marked complete without a Developer/Reviewer pass ever running (for
        example when it was misclassified as verification-only). Unlike
        ``retry_blocked`` it does **not** reset ``retry_count``: the reopen is an audit
        correction, not a retry the model earned.

        Refuses while the task still holds a live execution or a fresh RUNNING model
        call, so a worker is never writing to a worktree the queue just requeued.
        """
        reason = (reason or "").strip()
        if not reason:
            raise ValueError("reopen_task requires a reason: it is recorded for audit")
        with self.db.transaction() as conn:
            row = conn.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown task: {task_id}")
            if TaskStatus(row["status"]) != S.COMPLETED:
                raise TransitionError(
                    f"{task_id} is {row['status']}, only COMPLETED tasks can be reopened")
            busy = conn.execute(
                "SELECT 1 FROM executions WHERE task_id=? AND status='ACTIVE' LIMIT 1",
                (task_id,)).fetchone()
            if busy is not None:
                raise TransitionError(f"{task_id} still has an ACTIVE execution; stop it first")
            fresh = conn.execute(
                """SELECT 1 FROM model_calls WHERE task_id=? AND status='RUNNING'
                   AND created_at >= datetime('now','-35 minutes') LIMIT 1""",
                (task_id,)).fetchone()
            if fresh is not None:
                raise TransitionError(f"{task_id} still has a running model call; wait it out")
            deps = conn.execute(
                """SELECT COUNT(*) FROM task_dependencies d JOIN tasks t
                   ON t.id=d.depends_on_task_id
                   WHERE d.task_id=? AND d.dependency_type <> 'optional'
                     AND t.status <> 'COMPLETED'""", (task_id,)).fetchone()[0]
            # The reopen invalidates the previous merge. Keep the audit trail but stop
            # calling it MERGE: uq_merge_artifact allows one MERGE per task, and the
            # redo has to record its own commit or the merge queue could never finish.
            conn.execute(
                "UPDATE artifacts SET artifact_type='MERGE_SUPERSEDED' "
                "WHERE task_id=? AND artifact_type='MERGE'", (task_id,))
            self._transition(
                conn, task_id, S.PENDING if deps else S.READY,
                reason=f"reopened: {reason}",
                expected=S.COMPLETED,
                extra_sql=", lease_owner=NULL, lease_expires_at=NULL, lease_pid=NULL, "
                          "assigned_worker=NULL")
            return TaskStatus(conn.execute(
                "SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()["status"])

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

    def retry_task(self, task_id: str, model: str | None = None) -> str:
        """Requeue one BLOCKED/FAILED task, optionally with a model override.

        Returns the new status.  A FAILED task whose dependencies are not all
        COMPLETED detours through BLOCKED (FAILED -> PENDING is not a legal
        transition); the second hop lands it in PENDING like retry_blocked.
        """
        with self.db.transaction() as conn:
            row = conn.execute("SELECT status FROM tasks WHERE id=?",
                               (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown task: {task_id}")
            status = TaskStatus(row["status"])
            if status not in (S.BLOCKED, S.FAILED):
                raise TransitionError(f"{task_id} 是 {status.value}，只有阻塞/失败的任务能重试")
            deps = conn.execute(
                """SELECT COUNT(*) FROM task_dependencies d JOIN tasks t
                   ON t.id=d.depends_on_task_id
                   WHERE d.task_id=? AND t.status!='COMPLETED'""",
                (task_id,)).fetchone()[0]
            extra = (", retry_count=0, lease_owner=NULL, lease_expires_at=NULL, "
                     "lease_pid=NULL, assigned_worker=NULL, assigned_model=NULL")
            if status is S.FAILED and deps:
                self._transition(conn, task_id, S.BLOCKED,
                                 reason="retry with new model: waiting on dependencies")
                status = S.BLOCKED
            target = S.PENDING if deps else S.READY
            self._transition(conn, task_id, target,
                             reason="retried by user"
                             + (f" with model {model}" if model else ""),
                             extra_sql=extra)
            if model:
                conn.execute("UPDATE tasks SET model_override=? WHERE id=?",
                             (model, task_id))
            return target.value

    def executions_started(self, task_id: str) -> int:
        """How many executions this task has ever had.

        The durable "has it run before?" answer: ``retry_count`` is reset by
        retry_blocked/retry_task/resolve_dispute(reject), so it cannot be used to tell
        a first attempt from a retry, while execution rows are never deleted.
        """
        with self.db.connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM executions WHERE task_id=?",
                                (task_id,)).fetchone()[0]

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
        """Hand stale rows back to the queue, one row at a time.

        Per-row try/except: a single unrecoverable row (say its dependency was reopened
        while it ran) must not roll back the whole sweep, or no genuinely crashed lease
        ever comes back. And the caller may be a ``finally`` (cli.run on stop), where a
        raised exception would replace the run's real result.
        """
        recovered: list[str] = []
        for r in rows:
            try:
                conn.execute(
                    """UPDATE executions SET status='ABANDONED',
                       finished_at=datetime('now')
                       WHERE task_id=? AND status='ACTIVE'""", (r["id"],))
                # The attempt row is a separate table: leaving it RUNNING keeps the
                # crashed attempt in the history forever (retention only prunes tasks
                # whose attempts are all finished) and makes merger._workspace_ref pick
                # the half-done worktree as the task's current source.
                conn.execute(
                    """UPDATE task_attempts SET status='ABANDONED',
                       finished_at=COALESCE(finished_at, datetime('now'))
                       WHERE task_id=? AND status IN ('CREATED','RUNNING','TESTING','REVIEWING')""",
                    (r["id"],))
                if r["lease_owner"]:
                    conn.execute("UPDATE agents SET status='IDLE' WHERE id=?",
                                 (r["lease_owner"],))
                # READY would fail the dependency assertion when a dependency was
                # reopened after this task started; PENDING parks it until
                # promote_ready sees the dependency complete again.
                deps_open = conn.execute(
                    """SELECT 1 FROM task_dependencies d
                       JOIN tasks dt ON dt.id=d.depends_on_task_id
                       WHERE d.task_id=? AND d.dependency_type <> 'optional'
                         AND dt.status <> 'COMPLETED' LIMIT 1""", (r["id"],)).fetchone()
                self._transition(
                    conn, r["id"], S.PENDING if deps_open else S.READY,
                    reason=f"{reason} ({r['lease_owner']})",
                    extra_sql=", lease_owner=NULL, lease_expires_at=NULL, lease_pid=NULL, "
                              "assigned_worker=NULL",
                )
                recovered.append(r["id"])
            except Exception:
                log.exception("%s: lease recovery failed; the next sweep retries it",
                              r["id"])
        return recovered
