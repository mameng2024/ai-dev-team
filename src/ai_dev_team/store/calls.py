"""Model call log: inline previews, external bodies, usage and retention."""
from __future__ import annotations

import gzip
import json
import logging
import os
import uuid
from pathlib import Path

from ..llm_errors import summarize_llm_error
from ..secrets import home_dir

log = logging.getLogger(__name__)

STALE_RUNNING_S: dict[str, int] = {"llm": 900, "opencode": 2100, "direct": 900}
# Larger bodies go to ~/.ai-dev-team/call-text/*.json.gz; the row keeps ~2k chars.
CALL_PAYLOAD_LIMIT = 32_000
CALL_PAYLOAD_PREVIEW = 2_000


class CallStore:
    CALL_TEXT_LIMIT = 200_000  # fallback if the external body cannot be written
    STALE_RUNNING_S = STALE_RUNNING_S

    def record_usage(self, model_id: str, input_tokens: int, output_tokens: int,
                     status: str, task_id: str | None = None, cost: float | None = None,
                     cache_read_tokens: int | None = None,
                     cache_write_tokens: int | None = None) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO model_usage(id,task_id,run_id,model_id,input_tokens,output_tokens,
                   cache_read_tokens,cache_write_tokens,estimated_cost,status)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (str(uuid.uuid4()), task_id, self.run_id, model_id, input_tokens,
                 output_tokens, cache_read_tokens, cache_write_tokens, cost, status))
    def start_call(self, *, role: str, kind: str, model: str | None,
                   task_id: str | None = None, project_id: str | None = None,
                   input_text: str = "") -> int:
        """Write a model call when it starts (status RUNNING); finish it with
        ``record_call(call_id=...)`` or drop it with ``discard_call``."""
        return self._insert_call(role=role, kind=kind, model=model, status="RUNNING",
                                 input_text=input_text, task_id=task_id,
                                 project_id=project_id, finished=False)
    def record_call(self, *, role: str, kind: str, model: str | None, status: str,
                    input_text: str = "", output_text: str = "", input_tokens: int = 0,
                    output_tokens: int = 0, duration_ms: int | None = None,
                    task_id: str | None = None, project_id: str | None = None,
                    call_id: int | None = None,
                    cache_read_tokens: int | None = None,
                    cache_write_tokens: int | None = None) -> int:
        """Keep one model call's full input and output so the board can show it.
        With ``call_id`` the RUNNING row written by ``start_call`` is completed."""
        lim = self.CALL_TEXT_LIMIT
        if call_id is not None:
            with self.db.transaction() as conn:
                row = conn.execute(
                    "SELECT input_text, output_text, payload_ref FROM model_calls "
                    "WHERE id=? AND status='RUNNING'", (call_id,)).fetchone()
                if row is not None:
                    full_in = input_text or row["input_text"]
                    full_out = output_text or ""
                    stored_in, stored_out = full_in[:lim], full_out[-lim:]
                    payload_ref = row["payload_ref"]
                    if len(full_in) + len(full_out) > CALL_PAYLOAD_LIMIT:
                        written = self._write_payload(full_in, full_out)
                        if written:
                            payload_ref = written
                            stored_in = self._preview(full_in)
                            stored_out = self._preview(full_out, tail=True)
                    cur = conn.execute(
                        """UPDATE model_calls SET status=?, model=COALESCE(?, model),
                           input_text=?, output_text=?, payload_ref=?, input_tokens=?,
                           output_tokens=?, cache_read_tokens=?, cache_write_tokens=?,
                           duration_ms=?, finished_at=CURRENT_TIMESTAMP
                           WHERE id=? AND status='RUNNING'""",
                        (status, model, stored_in, stored_out, payload_ref,
                         input_tokens or 0, output_tokens or 0, cache_read_tokens,
                         cache_write_tokens, duration_ms, call_id))
                    if cur.rowcount == 1:
                        return call_id
        return self._insert_call(role=role, kind=kind, model=model, status=status,
                                 input_text=input_text, output_text=output_text,
                                 input_tokens=input_tokens, output_tokens=output_tokens,
                                 duration_ms=duration_ms, task_id=task_id,
                                 project_id=project_id,
                                 cache_read_tokens=cache_read_tokens,
                                 cache_write_tokens=cache_write_tokens)
    def discard_call(self, call_id: int) -> None:
        """Drop a RUNNING placeholder whose real calls were recorded another way."""
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM model_calls WHERE id=? AND status='RUNNING'", (call_id,))
    def _insert_call(self, *, role: str, kind: str, model: str | None, status: str,
                     input_text: str = "", output_text: str = "", input_tokens: int = 0,
                     output_tokens: int = 0, duration_ms: int | None = None,
                     task_id: str | None = None, project_id: str | None = None,
                     finished: bool = True,
                     cache_read_tokens: int | None = None,
                     cache_write_tokens: int | None = None) -> int:
        lim = self.CALL_TEXT_LIMIT
        input_text = input_text or ""
        output_text = output_text or ""
        stored_in, stored_out = input_text[:lim], output_text[-lim:]
        payload_ref = None
        if len(input_text) + len(output_text) > CALL_PAYLOAD_LIMIT:
            payload_ref = self._write_payload(input_text, output_text)
            if payload_ref:
                stored_in = self._preview(input_text)
                stored_out = self._preview(output_text, tail=True)
        if task_id and not project_id:
            try:
                project_id = self.get_task(task_id)["project_id"]
            except KeyError:
                project_id = None
        with self.db.transaction() as conn:
            cur = conn.execute(
                f"""INSERT INTO model_calls(project_id,task_id,run_id,role,kind,model,status,
                   input_text,output_text,payload_ref,input_tokens,output_tokens,
                   cache_read_tokens,cache_write_tokens,duration_ms,
                   finished_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,{"CURRENT_TIMESTAMP" if finished else "NULL"})""",
                (project_id, task_id, self.run_id, role, kind, model, status,
                 stored_in, stored_out, payload_ref, input_tokens or 0,
                 output_tokens or 0, cache_read_tokens, cache_write_tokens,
                 duration_ms))
            return int(cur.lastrowid)
    def stale_running_calls(self, project_id: str | None = None) -> int:
        """Close model calls left RUNNING by a previous app/worker process.

        Called once at server startup.  Without this a killed OpenCode/LLM call
        keeps the board saying "thinking" until the age threshold (up to 35 min).
        """
        with self.db.transaction() as conn:
            q = ("UPDATE model_calls SET status='STALE', finished_at=CURRENT_TIMESTAMP, "
                 "duration_ms=COALESCE(duration_ms, "
                 "CAST((julianday('now') - julianday(created_at)) * 86400000 AS INTEGER)) "
                 "WHERE status='RUNNING'")
            params: tuple = ()
            if project_id:
                q += " AND project_id=?"
                params = (project_id,)
            return conn.execute(q, params).rowcount
    def model_calls(self, project_id: str | None = None, task_id: str | None = None,
                    limit: int = 500, since: str | None = None,
                    until: str | None = None, run_id: str | None = None) -> list[dict]:
        """Newest first, without the full texts (a short preview of each). A RUNNING call
        whose process died long ago is reported as STALE."""
        conds, params = [], []
        if project_id:
            conds.append("project_id=?")
            params.append(project_id)
        if task_id:
            conds.append("task_id=?")
            params.append(task_id)
        if since:
            conds.append("created_at >= ?")
            params.append(since)
        if until:
            conds.append("created_at <= ?")
            params.append(until)
        if run_id:
            conds.append("run_id=?")
            params.append(run_id)
        where = ("WHERE " + " AND ".join(conds)) if conds else ""
        with self.db.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                f"""SELECT id, project_id, task_id, role, kind, model, status, input_tokens,
                    output_tokens, cache_read_tokens, cache_write_tokens,
                    duration_ms, created_at,
                    length(input_text) AS input_chars, length(output_text) AS output_chars,
                    substr(output_text, 1, 160) AS output_preview,
                    CASE WHEN status IN ('FAILED','ERROR')
                         THEN substr(output_text, 1, 1000) ELSE '' END AS error_text,
                    CAST((julianday('now') - julianday(created_at)) * 86400 AS INTEGER)
                        AS age_s
                    FROM model_calls {where} ORDER BY id DESC LIMIT ?""",
                (*params, limit))]
        for r in rows:
            age = r.pop("age_s") or 0
            # A failed call carries a human-readable one-liner (model, HTTP
            # status, reset window, next action) so the board can say what
            # went wrong without opening the call (v10.43).
            r["error_summary"] = (summarize_llm_error(r.pop("error_text") or "",
                                                       r.get("model"))
                                  if r["status"] in ("FAILED", "ERROR") else None)
            if r["status"] == "RUNNING":
                if age > self.STALE_RUNNING_S.get(r["kind"], 900):
                    r["status"] = "STALE"
                else:
                    r["elapsed_s"] = age
        return rows
    def usage_by_model(self, project_id: str | None = None) -> list[dict]:
        """Token totals grouped by model, for display-time cost rollups."""
        where = "WHERE project_id=?" if project_id else ""
        params = (project_id,) if project_id else ()
        with self.db.connect() as conn:
            return [dict(r) for r in conn.execute(
                f"""SELECT model, COUNT(*) AS calls, SUM(input_tokens) AS input_tokens,
                    SUM(output_tokens) AS output_tokens,
                    SUM(COALESCE(cache_read_tokens, 0)) AS cache_read_tokens
                    FROM model_calls {where} GROUP BY model""", params)]

    def usage_by_task(self, task_ids: list[str]) -> list[dict]:
        """Token totals grouped by task and model, for per-task cost rollups."""
        if not task_ids:
            return []
        ph = ",".join("?" * len(task_ids))
        with self.db.connect() as conn:
            return [dict(r) for r in conn.execute(
                f"""SELECT task_id, model, COUNT(*) AS calls,
                    SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens
                    FROM model_calls WHERE task_id IN ({ph}) GROUP BY task_id, model""",
                task_ids)]

    def model_call(self, call_id: int) -> dict | None:
        with self.db.connect() as conn:
            r = conn.execute("SELECT * FROM model_calls WHERE id=?", (call_id,)).fetchone()
            if not r:
                return None
            call = dict(r)
        if call.get("payload_ref"):
            payload = self._read_payload(call["payload_ref"])
            if payload is None:
                call["payload_missing"] = True
            else:
                call["input_text"], call["output_text"] = payload
        return call
    def export_calls(self, project_id: str | None = None, task_id: str | None = None,
                     run_id: str | None = None, since: str | None = None,
                     full_text: bool = False, limit: int = 100_000) -> list[dict]:
        """Rows for ``export-calls``: newest first, full bodies only when asked.

        The row shape matches ``model_call()`` so a dump can be inspected with the same
        tooling as the API; secrets are handled by ``redact_secrets`` in the CLI.
        """
        conds, params = [], []
        for column, value in (("project_id", project_id), ("task_id", task_id),
                              ("run_id", run_id)):
            if value:
                conds.append(f"{column}=?")
                params.append(value)
        if since:
            conds.append("created_at >= ?")
            params.append(since)
        where = ("WHERE " + " AND ".join(conds)) if conds else ""
        with self.db.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                f"SELECT * FROM model_calls {where} ORDER BY id DESC LIMIT ?",
                (*params, limit))]
        out = []
        for row in rows:
            if not full_text:
                row["input_text"] = self._preview(row.get("input_text") or "")
                row["output_text"] = self._preview(row.get("output_text") or "", tail=True)
                row.pop("payload_ref", None)
            elif row.get("payload_ref"):
                payload = self._read_payload(row["payload_ref"])
                if payload is not None:
                    row["input_text"], row["output_text"] = payload
                else:
                    row["payload_missing"] = True
            out.append(row)
        return out

    def prune_history(self, days: int = 30, project_id: str | None = None) -> dict[str, int]:
        """Delete old audit events and model-usage rows (calls are pruned separately).

        ``days <= 0`` disables retention. Events carry a project id; usage rows are
        scoped through their task when a project filter is supplied.
        """
        empty = {"events": 0, "model_usage": 0}
        if days <= 0:
            return empty
        cutoff = f"-{int(days)} days"
        with self.db.transaction() as conn:
            if project_id:
                events = conn.execute(
                    """DELETE FROM events WHERE created_at < datetime('now', ?)
                       AND project_id=?""", (cutoff, project_id)).rowcount
                usage = conn.execute(
                    """DELETE FROM model_usage WHERE created_at < datetime('now', ?)
                       AND task_id IN (SELECT id FROM tasks WHERE project_id=?)""",
                    (cutoff, project_id)).rowcount
            else:
                events = conn.execute(
                    "DELETE FROM events WHERE created_at < datetime('now', ?)",
                    (cutoff,)).rowcount
                usage = conn.execute(
                    "DELETE FROM model_usage WHERE created_at < datetime('now', ?)",
                    (cutoff,)).rowcount
        return {"events": events, "model_usage": usage}

    def prune_calls(self, days: int = 30, project_id: str | None = None) -> int:
        """Delete calls older than ``days`` and their external text files.

        ``days <= 0`` disables retention.  Called on app start and available as the
        ``prune-calls`` CLI command.
        """
        if days <= 0:
            return 0
        q = "SELECT id, payload_ref FROM model_calls WHERE created_at < datetime('now', ?)"
        params: list = [f"-{int(days)} days"]
        if project_id:
            q += " AND project_id=?"
            params.append(project_id)
        with self.db.transaction() as conn:
            rows = conn.execute(q, params).fetchall()
            if not rows:
                return 0
            ids = [r["id"] for r in rows]
            conn.execute(
                f"DELETE FROM model_calls WHERE id IN ({','.join('?' * len(ids))})", ids)
        root = (home_dir() / "call-text").resolve()
        for row in rows:
            ref = row["payload_ref"]
            if not ref:
                continue
            try:
                path = Path(ref).resolve()
                if path.is_relative_to(root):
                    path.unlink(missing_ok=True)
            except (OSError, ValueError):
                pass
        return len(rows)
    @staticmethod
    def _preview(text: str, *, tail: bool = False) -> str:
        if len(text) <= CALL_PAYLOAD_PREVIEW:
            return text
        part = text[-CALL_PAYLOAD_PREVIEW:] if tail else text[:CALL_PAYLOAD_PREVIEW]
        return part + "\n…"
    @staticmethod
    def _write_payload(input_text: str, output_text: str) -> str | None:
        directory = home_dir() / "call-text"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            try:
                directory.chmod(0o700)
            except OSError:
                pass
            path = directory / f"{uuid.uuid4().hex}.json.gz"
            data = json.dumps({"input_text": input_text, "output_text": output_text},
                              ensure_ascii=False).encode("utf-8")
            with gzip.open(path, "wb") as fh:
                fh.write(data)
            try:
                os.chmod(path, 0o600)
            except OSError:
                path.unlink(missing_ok=True)
                return None
            return str(path)
        except OSError:
            log.warning("could not write a model call text file", exc_info=True)
            return None
    @staticmethod
    def _read_payload(ref: str) -> tuple[str, str] | None:
        try:
            with gzip.open(ref, "rt", encoding="utf-8") as fh:
                data = json.load(fh)
            return str(data.get("input_text", "")), str(data.get("output_text", ""))
        except (OSError, ValueError, TypeError):
            return None
