"""Durable run history (runs / run_tasks)."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable


class RunStore:
    def start_run(self, run_id: str, kind: str, *, project_id: str | None = None,
                  label: str | None = None, argv: list[str] | None = None) -> None:
        """Create (or reopen) the durable record of one background job."""
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO runs(id,project_id,kind,label,status,argv_json)
                   VALUES(?,?,?,?,'running',?)
                   ON CONFLICT(id) DO UPDATE SET status='running', finished_at=NULL,
                     exit_code=NULL, project_id=excluded.project_id, kind=excluded.kind,
                     label=excluded.label, argv_json=excluded.argv_json""",
                (run_id, project_id, kind, label,
                 json.dumps(argv or [], ensure_ascii=False)),
            )
    def finish_run(self, run_id: str, status: str, exit_code: int | None = None) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                """UPDATE runs SET status=?, exit_code=?,
                   finished_at=COALESCE(finished_at, CURRENT_TIMESTAMP) WHERE id=?""",
                (status, exit_code, run_id),
            )
    def set_run_plan(self, run_id: str, plan_id: str) -> None:
        with self.db.transaction() as conn:
            conn.execute("UPDATE runs SET plan_id=? WHERE id=?", (plan_id, run_id))
    def add_run_tasks(self, run_id: str, task_ids: Iterable[str]) -> None:
        ids = list(dict.fromkeys(task_ids))
        if not ids:
            return
        with self.db.transaction() as conn:
            self._tag_run_tasks(conn, run_id, ids)
    def _tag_run_tasks(self, conn: sqlite3.Connection, run_id: str | None,
                       task_ids: Iterable[str]) -> None:
        """Link tasks to a run. The run may not exist (manual repo / older database)."""
        if not run_id:
            return
        exists = conn.execute("SELECT 1 FROM runs WHERE id=?", (run_id,)).fetchone()
        if exists is None:
            return
        for task_id in dict.fromkeys(task_ids):
            conn.execute(
                """INSERT INTO run_tasks(run_id,task_id) VALUES(?,?)
                   ON CONFLICT(run_id,task_id) DO NOTHING""", (run_id, task_id))
    def close_orphan_runs(self) -> int:
        """Mark runs left 'running' by a dead app process as stopped.

        Called once at server startup, like lease recovery: no in-process job
        survived the restart, so the board must not show an eternal "进行中".
        """
        with self.db.transaction() as conn:
            return conn.execute(
                """UPDATE runs SET status='stopped',
                   finished_at=COALESCE(finished_at, CURRENT_TIMESTAMP)
                   WHERE status='running'"""
            ).rowcount
    def run(self, run_id: str) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                return None
            out = dict(row)
            out["task_ids"] = [r[0] for r in conn.execute(
                "SELECT task_id FROM run_tasks WHERE run_id=? ORDER BY added_at, task_id",
                (run_id,))]
            out["argv"] = json.loads(out.pop("argv_json") or "[]")
            return out
    def runs(self, project_id: str | None = None, kinds: Iterable[str] | None = None,
             limit: int = 30) -> list[dict]:
        """Durable run history, newest first (no task ids; call ``run`` for one)."""
        where: list[str] = []
        params: list = []
        if project_id:
            where.append("project_id=?")
            params.append(project_id)
        if kinds:
            selected = list(dict.fromkeys(kinds))
            where.append(f"kind IN ({','.join('?' * len(selected))})")
            params.extend(selected)
        sql = "SELECT * FROM runs"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY started_at DESC, rowid DESC LIMIT ?"
        params.append(limit)
        with self.db.connect() as conn:
            rows = [dict(r) for r in conn.execute(sql, params)]
        for row in rows:
            row["argv"] = json.loads(row.pop("argv_json") or "[]")
        return rows
