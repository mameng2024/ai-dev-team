"""Audit event log: every transition and job outcome lands here."""
from __future__ import annotations

import json


class EventStore:
    """Mixed into TaskRepository; uses self.db and self.run_id."""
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
