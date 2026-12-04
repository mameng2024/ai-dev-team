"""Read-only board snapshots and run-window helpers."""
from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterable

from ..domain import TaskStatus
from .errors import TransitionError

S = TaskStatus


class ViewStore:
    """Mixed into TaskRepository; read-only except the reporting helpers."""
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
                       (SELECT metadata_json FROM artifacts a
                        WHERE a.task_id=t.id AND a.artifact_type='DIFF_STATS'
                        ORDER BY a.created_at DESC, a.rowid DESC LIMIT 1) AS diff_stats_json,
                       (SELECT commit_sha FROM artifacts a
                        WHERE a.task_id=t.id AND a.artifact_type='MERGE'
                        ORDER BY a.created_at DESC, a.rowid DESC LIMIT 1) AS merge_sha,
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
                try:
                    ds = json.loads(task.pop("diff_stats_json") or "null")
                except (TypeError, ValueError):
                    ds = None
                if ds and ds.get("files"):
                    task["diff"] = {
                        "files": len(ds["files"]),
                        "added": sum(f.get("added", 0) for f in ds["files"]),
                        "removed": sum(f.get("removed", 0) for f in ds["files"]),
                    }
                else:
                    task.pop("diff_stats_json", None)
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
                       SUM(output_tokens) AS output_tokens,
                       SUM(COALESCE(cache_read_tokens, 0)) AS cache_read_tokens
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

    def latest_review(self, task_id: str) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM reviews WHERE task_id=? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1", (task_id,)).fetchone()
            return dict(row) if row else None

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
