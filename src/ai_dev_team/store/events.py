"""Audit event log: every transition and job outcome lands here."""
from __future__ import annotations

import json
import sqlite3


class EventStore:
    """Mixed into TaskRepository; uses self.db and self.run_id."""
    # ------------------------------------------------------------- acceptance (v3)






    def add_event(self, event_type: str, project_id: str | None = None,
                  task_id: str | None = None, **payload) -> None:
        with self.db.transaction() as conn:
            self._event(conn, event_type, task_id=task_id, project_id=project_id, **payload)


    def events(self, task_id: str | None = None,
               run_id: str | None = None) -> list[dict]:
        where: list[str] = []
        params: list = []
        if task_id:
            where.append("task_id=?")
            params.append(task_id)
        if run_id:
            where.append("run_id=?")
            params.append(run_id)
        sql = "SELECT * FROM events"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id"
        with self.db.connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def recent_events(self, project_id: str, limit: int = 60) -> list[dict]:
        """Newest first, for the activity timeline: payload parsed, task title joined."""
        with self.db.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                """SELECT e.id, e.event_type, e.task_id, e.created_at, e.payload_json,
                          t.title AS task_title
                   FROM events e LEFT JOIN tasks t ON t.id = e.task_id
                   WHERE e.project_id=? OR e.task_id IN
                       (SELECT id FROM tasks WHERE project_id=?)
                   ORDER BY e.id DESC LIMIT ?""",
                (project_id, project_id, limit))]
        for r in rows:
            try:
                r["payload"] = json.loads(r.pop("payload_json") or "{}")
            except (TypeError, ValueError):
                r["payload"] = {}
        return rows

    def _event(self, conn, event_type: str, task_id: str | None = None,
               project_id: str | None = None, **payload) -> None:
        run_id = self.run_id
        if run_id is None:
            run_id = self._fallback_run_id(conn, project_id, task_id)
        conn.execute(
            "INSERT INTO events(project_id,task_id,run_id,event_type,payload_json) "
            "VALUES(?,?,?,?,?)",
            (project_id, task_id, run_id, event_type,
             json.dumps(payload, ensure_ascii=False)))

    def _fallback_run_id(self, conn, project_id: str | None,
                         task_id: str | None) -> str | None:
        """Attribute an event written outside a run (server / CLI / manual use).

        Prefer the project's currently running run; otherwise file the event
        under a per-project ``manual`` pseudo run so the log stays grouped by
        run. Any failure (e.g. a foreign-key clash on the pseudo run) degrades
        to NULL rather than breaking the event write itself.
        """
        try:
            if project_id is None and task_id:
                row = conn.execute("SELECT project_id FROM tasks WHERE id=?",
                                   (task_id,)).fetchone()
                project_id = row[0] if row else None
            if not project_id:
                return None
            row = conn.execute(
                "SELECT id FROM runs WHERE project_id=? AND status='running' "
                "ORDER BY started_at DESC, rowid DESC LIMIT 1",
                (project_id,)).fetchone()
            if row:
                return row[0]
            manual_id = f"manual:{project_id}"
            conn.execute(
                "INSERT OR IGNORE INTO runs(id, project_id, kind, label, status,"
                " finished_at) VALUES(?, ?, 'manual', '手动操作', 'stopped',"
                " CURRENT_TIMESTAMP)",
                (manual_id, project_id))
            return manual_id
        except sqlite3.IntegrityError:
            return None
