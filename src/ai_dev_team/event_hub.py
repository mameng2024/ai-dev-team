"""Server-sent events for the local board.

Jobs run in child processes, so an in-process publish would miss most events.  One
small tailer thread polls SQLite's append-only ``events`` table (0.5 s) and fans new
rows out to connected browsers.  SSE is only a wake-up signal: the page still fetches
its normal JSON snapshot, which keeps reconnects simple and avoids a second data path.
"""
from __future__ import annotations

import json
import queue
import sqlite3
import threading
from pathlib import Path


class EventHub:
    def __init__(self, db_path: Path | None = None, poll_s: float = 0.5,
                 max_subscribers: int = 8):
        self.db_path = Path(db_path) if db_path is not None else None
        self.poll_s = poll_s
        self.max_subscribers = max_subscribers
        self._lock = threading.Lock()
        self._queues: set[queue.Queue] = set()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_id = 0
        self._call_state: tuple[int, int, str] | None = None

    def start(self) -> None:
        if self._thread is not None or self.db_path is None:
            return
        self._last_id = self._max_id()
        self._call_state = self._call_watermark()
        self._thread = threading.Thread(target=self._tail, name="event-hub", daemon=True)
        self._thread.start()

    def _max_id(self) -> int:
        try:
            with sqlite3.connect(self.db_path, timeout=2.0) as conn:
                return int(conn.execute(
                    "SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0])
        except (sqlite3.Error, OSError):
            return 0

    def _call_watermark(self) -> tuple[int, int, str] | None:
        try:
            with sqlite3.connect(self.db_path, timeout=2.0) as conn:
                r = conn.execute(
                    """SELECT COALESCE(MAX(id), 0),
                              COALESCE(SUM(CASE WHEN status='RUNNING' THEN 1 ELSE 0 END), 0),
                              COALESCE(MAX(finished_at), '')
                       FROM model_calls""").fetchone()
                return (int(r[0]), int(r[1]), str(r[2])) if r else (0, 0, "")
        except (sqlite3.Error, OSError):
            return None
    @staticmethod
    def _event(row) -> dict:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (TypeError, ValueError):
            payload = {}
        return {"id": row["id"], "project_id": row["project_id"],
                "task_id": row["task_id"], "event_type": row["event_type"],
                "created_at": row["created_at"], "payload": payload}

    def _tail(self) -> None:
        while not self._stop.wait(self.poll_s):
            try:
                with sqlite3.connect(self.db_path, timeout=2.0) as conn:
                    conn.row_factory = sqlite3.Row
                    rows = conn.execute(
                        """SELECT id,project_id,task_id,event_type,payload_json,created_at
                           FROM events WHERE id > ? ORDER BY id LIMIT 200""",
                        (self._last_id,)).fetchall()
            except (sqlite3.Error, OSError):
                continue
            for row in rows:
                self._last_id = row["id"]
                self.publish(self._event(row))
            call_state = self._call_watermark()
            if call_state is not None and call_state != self._call_state:
                self._call_state = call_state
                self.publish({"id": 0, "project_id": None, "task_id": None,
                              "event_type": "CALL_STATE", "created_at": "", "payload": {}})
    def replay(self, after_id: int, limit: int = 200) -> list[dict]:
        """Events after ``after_id`` for an EventSource reconnect (Last-Event-ID)."""
        if self.db_path is None:
            return []
        try:
            with sqlite3.connect(self.db_path, timeout=2.0) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    """SELECT id,project_id,task_id,event_type,payload_json,created_at
                       FROM events WHERE id > ? ORDER BY id LIMIT ?""",
                    (after_id, limit)).fetchall()
        except (sqlite3.Error, OSError):
            return []
        return [self._event(row) for row in rows]

    def subscribe(self) -> queue.Queue | None:
        with self._lock:
            if len(self._queues) >= self.max_subscribers:
                return None
            q: queue.Queue = queue.Queue(maxsize=200)
            self._queues.add(q)
            return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            self._queues.discard(q)

    def publish(self, event: dict) -> None:
        with self._lock:
            queues = list(self._queues)
        for q in queues:
            try:
                q.put_nowait(event)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(event)
                except queue.Full:
                    pass

    def close(self) -> None:
        self._stop.set()
        with self._lock:
            queues = list(self._queues)
            self._queues.clear()
        for q in queues:
            try:
                q.put_nowait(None)
            except queue.Full:
                pass
