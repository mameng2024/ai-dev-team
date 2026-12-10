"""Plans, contracts, acceptance records and supersede cancellation."""
from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Iterable
from contextlib import nullcontext

from ..domain import TaskSpec, TaskStatus
from .errors import TransitionError

S = TaskStatus
log = logging.getLogger(__name__)


class PlanStore:
    def save_plan(self, project_id: str, request: str, plan: dict,
                  task_ids: list[str], contract: dict | None = None,
                  worktrees=None, specs: Iterable[TaskSpec] | None = None) -> str:
        """Save a plan, cancelling the tasks it supersedes.

        ``worktrees`` is optional and only used by the CLI: when given, the repository
        lock is held across the DB cancellation and worktree removal, so a merge or
        test run can never race the cancellation.  Without it (tests, programmatic
        use) only the database part is performed.

        ``specs`` inserts the plan's tasks in this same transaction. Callers that used
        to call ``create_tasks`` first left PENDING orphans behind whenever this method
        rejected the save (a running execution, a live model call): those tasks belong
        to no plan, so nothing ever promotes, claims or cleans them up.
        """
        plan_id = str(uuid.uuid4())
        lock = worktrees.lock if worktrees is not None else nullcontext()
        cancelled: list[str] = []
        with lock:
            with self.db.transaction() as conn:
                # A running execution must be stopped first. Cancelling API-visible tasks
                # while a worker still writes to its worktree leaves the two disagreeing.
                busy = conn.execute(
                    """SELECT t.id FROM tasks t JOIN executions e ON e.task_id=t.id
                       WHERE t.project_id=? AND e.status='ACTIVE' LIMIT 1""",
                    (project_id,),
                ).fetchone()
                if busy is not None:
                    raise TransitionError(
                        f"{busy['id']} 正在执行；请先停止运行或等它结束，再保存新计划")
                # A reviewer/manager process can be running without an ACTIVE execution.
                # Refuse while a fresh call is in flight; stale rows from a dead process
                # must not block planning forever.
                busy_call = conn.execute(
                    """SELECT 1 FROM model_calls WHERE project_id=? AND status='RUNNING'
                       AND created_at >= datetime('now','-35 minutes') LIMIT 1""",
                    (project_id,),
                ).fetchone()
                if busy_call is not None:
                    raise TransitionError(
                        "项目还有模型调用正在进行；请先停止运行或等它结束，再保存新计划")
                if specs:
                    self._insert_tasks(conn, specs)
                # A new plan supersedes the previous one.  Close its unfinished tasks so
                # a restart/re-issue starts from zero and old READY/BLOCKED work is never
                # claimed again.  Completed history stays intact.
                keep = set(task_ids)
                superseded = (S.PENDING, S.READY, S.REWORK, S.BLOCKED, S.FAILED,
                              S.TESTING, S.REVIEWING, S.MERGE_QUEUED)
                placeholders = ",".join("?" * len(superseded))
                params: list = [project_id, *(s.value for s in superseded)]
                q = (f"SELECT id FROM tasks WHERE project_id=? AND status IN ({placeholders})")
                if keep:
                    q += f" AND id NOT IN ({','.join('?' * len(keep))})"
                    params.extend(keep)
                for row in conn.execute(q, params).fetchall():
                    self._transition(conn, row["id"], S.CANCELLED,
                                     reason="superseded by a new plan")
                    cancelled.append(row["id"])
                if cancelled:
                    ph = ",".join("?" * len(cancelled))
                    conn.execute(
                        f"""UPDATE model_calls SET status='STALE',
                            finished_at=COALESCE(finished_at, CURRENT_TIMESTAMP)
                            WHERE status='RUNNING' AND task_id IN ({ph})""",
                        cancelled)

                conn.execute(
                    "INSERT INTO plans(id,project_id,run_id,request,plan_json,task_ids_json,"
                    "contract_json) VALUES(?,?,?,?,?,?,?)",
                    (plan_id, project_id, self.run_id, request,
                     json.dumps(plan, ensure_ascii=False), json.dumps(task_ids),
                     json.dumps(contract or {}, ensure_ascii=False)))
                self._tag_run_tasks(conn, self.run_id, task_ids)
                if self.run_id:
                    conn.execute("UPDATE runs SET plan_id=? WHERE id=?", (plan_id, self.run_id))
                self._event(conn, "PLAN_SAVED", project_id=project_id, plan_id=plan_id,
                            tasks=len(task_ids), cancelled=cancelled)
            if worktrees is not None:
                for tid in cancelled:
                    try:
                        worktrees.remove_task(tid)
                    except Exception:
                        log.warning("could not remove cancelled task %s", tid, exc_info=True)
        return plan_id
    # ----- plan drafts: planned tasks wait here until the user approves -----
    def save_plan_draft(self, project_id: str, request: str, plan: dict,
                        specs: list[dict], contract: dict | None = None) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO plan_drafts(project_id,request,plan_json,specs_json,contract_json)"
                " VALUES(?,?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET"
                " request=excluded.request, plan_json=excluded.plan_json,"
                " specs_json=excluded.specs_json, contract_json=excluded.contract_json,"
                " created_at=CURRENT_TIMESTAMP",
                (project_id, request, json.dumps(plan, ensure_ascii=False),
                 json.dumps(specs, ensure_ascii=False),
                 json.dumps(contract or {}, ensure_ascii=False)))

    def plan_draft(self, project_id: str) -> dict | None:
        with self.db.connect() as conn:
            r = conn.execute("SELECT * FROM plan_drafts WHERE project_id=?",
                             (project_id,)).fetchone()
        if r is None:
            return None
        d = dict(r)
        d["plan"] = json.loads(d.pop("plan_json"))
        d["specs"] = json.loads(d.pop("specs_json"))
        d["contract"] = json.loads(d.pop("contract_json", "{}") or "{}")
        return d

    def delete_plan_draft(self, project_id: str) -> bool:
        with self.db.transaction() as conn:
            return conn.execute("DELETE FROM plan_drafts WHERE project_id=?",
                                (project_id,)).rowcount > 0

    def latest_plan(self, project_id: str, before: float | None = None) -> dict | None:
        """Newest saved plan, optionally only plans created before a run started."""
        sql = "SELECT * FROM plans WHERE project_id=?"
        params: list = [project_id]
        if before is not None:
            sql += " AND created_at <= ?"
            params.append(time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(before)))
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT 1"
        with self.db.connect() as conn:
            r = conn.execute(sql, params).fetchone()
        return self._plan_dict(r) if r is not None else None
    def superseded_task_ids(self, project_id: str) -> list[str]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT id FROM tasks WHERE project_id=? AND status='CANCELLED'",
                (project_id,),
            ).fetchall()
        return [r["id"] for r in rows]
    @staticmethod
    def _plan_dict(row) -> dict:
        d = dict(row)
        d["plan"] = json.loads(d.pop("plan_json"))
        d["task_ids"] = json.loads(d.pop("task_ids_json"))
        d["contract"] = json.loads(d.pop("contract_json", "{}") or "{}")
        return d
    def plan_by_id(self, plan_id: str) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone()
        return self._plan_dict(row) if row is not None else None
    def contract_for_task(self, task_id: str) -> dict | None:
        """The immutable contract of the plan that contains this task, if any.

        Searches every plan, not just the newest one: a task that is still TESTING or
        REVIEWING when a new plan supersedes the old one must keep the contract it was
        built against, instead of losing it and skipping the contract preflight.
        """
        task = self.get_task(task_id)
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT task_ids_json, contract_json FROM plans WHERE project_id=? "
                "ORDER BY created_at DESC, rowid DESC", (task["project_id"],)).fetchall()
        for row in rows:
            try:
                ids = json.loads(row["task_ids_json"] or "[]")
            except (TypeError, ValueError):
                continue
            if task_id in ids:
                try:
                    return json.loads(row["contract_json"] or "{}") or None
                except (TypeError, ValueError):
                    return None
        return None
    def add_acceptance(self, project_id: str, plan_id: str | None, stage: str, verdict: str,
                       payload: dict, integration_sha: str | None = None) -> str:
        aid = str(uuid.uuid4())
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO acceptances(id,project_id,plan_id,run_id,stage,verdict,"
                "integration_sha,payload_json) VALUES(?,?,?,?,?,?,?,?)",
                (aid, project_id, plan_id, self.run_id, stage, verdict, integration_sha,
                 json.dumps(payload, ensure_ascii=False)))
            self._event(conn, f"ACCEPTANCE_{stage}", project_id=project_id, verdict=verdict,
                        plan_id=plan_id)
        return aid
    def acceptance_progress(self, project_id: str) -> dict:
        """The running Manager acceptance and its current step, from events.

        Newest first: the first STARTED/ENDED decides whether a check is running; the
        first STEP after it is the phase the worker reported last.
        """
        with self.db.connect() as conn:
            rows = conn.execute(
                """SELECT event_type, payload_json, created_at FROM events
                   WHERE project_id=? AND event_type IN
                   ('ACCEPTANCE_STARTED','ACCEPTANCE_ENDED','ACCEPTANCE_STEP')
                   ORDER BY id DESC LIMIT 20""", (project_id,)).fetchall()
        step = None
        since = None
        running = False
        for row in rows:
            kind = row["event_type"]
            if kind == "ACCEPTANCE_ENDED":
                break
            if kind == "ACCEPTANCE_STARTED":
                running = True
                since = row["created_at"]
                break
            if kind == "ACCEPTANCE_STEP" and step is None:
                try:
                    step = json.loads(row["payload_json"] or "{}").get("step")
                except (TypeError, ValueError):
                    step = None
        return {"running": running, "step": step, "since": since}
    def acceptances(self, project_id: str, plan_id: str | None = None) -> list[dict]:
        q, params = "SELECT * FROM acceptances WHERE project_id=?", [project_id]
        if plan_id:
            q += " AND plan_id=?"
            params.append(plan_id)
        with self.db.connect() as conn:
            rows = [dict(r) for r in conn.execute(q + " ORDER BY created_at, rowid", params)]
        for r in rows:
            r["payload"] = json.loads(r.pop("payload_json"))
        return rows
