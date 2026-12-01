"""Logging: optional JSON lines, a per-job correlation id, and the UI error ring."""
from __future__ import annotations

import errno
import json
import logging
import os
import time
from collections import deque
from pathlib import Path


class _RunId(logging.Filter):
    """Every record carries the run/job id its process was started with."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.run_id = os.getenv("AI_DEV_TEAM_RUN_ID") or ""
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)),
               "level": record.levelname, "logger": record.name,
               "msg": record.getMessage(), "run_id": getattr(record, "run_id", "")}
        if record.exc_info and record.exc_info[0] is not None:
            row["exc"] = self.formatException(record.exc_info)[:2000]
        return json.dumps(row, ensure_ascii=False)


def error_log_path() -> Path | None:
    """File sink shared with child jobs so subprocess WARNING+ rows reach /api/errors."""
    explicit = os.getenv("AI_DEV_TEAM_ERROR_LOG")
    if explicit:
        return Path(explicit)
    if os.getenv("AI_DEV_TEAM_RUN_ID"):
        from .secrets import home_dir

        return home_dir() / "errors.jsonl"
    return None


def read_error_log(path: Path | None = None, limit: int = 50) -> list[dict]:
    target = path or error_log_path()
    if target is None or not target.is_file():
        return []
    try:
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out: list[dict] = []
    for line in reversed(lines[-limit * 2:]):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and "message" in row:
            out.append(row)
        if len(out) >= limit:
            break
    return out


class ErrorRing(logging.Handler):
    """Newest-first WARNING+ records, kept in memory (and JSONL for child jobs)."""

    def __init__(self, capacity: int = 50):
        super().__init__(level=logging.WARNING)
        self.rows: deque[dict] = deque(maxlen=capacity)
        self.addFilter(_RunId())

    def emit(self, record: logging.LogRecord) -> None:
        try:
            row = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)),
                "level": record.levelname, "logger": record.name,
                "message": record.getMessage()[:500],
                "run_id": getattr(record, "run_id", "")}
            self.rows.appendleft(row)
            target = error_log_path()
            if target is not None:
                self._append_file(target, row)
        except Exception:  # noqa: BLE001 - logging must never break the app
            self.handleError(record)

    @staticmethod
    def _append_file(target: Path, row: dict) -> None:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() and target.stat().st_size > 262_144:
                tail = target.read_text(encoding="utf-8", errors="replace").splitlines()[-100:]
                target.write_text("\n".join(tail) + ("\n" if tail else ""), encoding="utf-8")
            with target.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EROFS, errno.ENOENT):
                pass


RING = ErrorRing()


def setup_logging() -> None:
    """Idempotent; called by every entry point (CLI, desktop, reviewer, server)."""
    root = logging.getLogger()
    if any(getattr(h, "_aidt", False) for h in root.handlers):
        return
    stream = logging.StreamHandler()          # stderr: never corrupts review_worker stdout
    stream._aidt = True                       # type: ignore[attr-defined]
    stream.addFilter(_RunId())
    stream.setFormatter(JsonFormatter() if os.getenv("AI_DEV_TEAM_LOG_JSON")
                        else logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    root.addHandler(stream)
    root.addHandler(RING)
    root.setLevel(os.getenv("AI_DEV_TEAM_LOG_LEVEL", "INFO"))
    for noisy in ("LiteLLM", "litellm", "httpx", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)