"""Logging: optional JSON lines, a per-job correlation id, and the UI error ring."""
from __future__ import annotations

import json
import logging
import os
import time
from collections import deque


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


class ErrorRing(logging.Handler):
    """Newest-first WARNING+ records, kept in memory for GET /api/errors."""

    def __init__(self, capacity: int = 50):
        super().__init__(level=logging.WARNING)
        self.rows: deque[dict] = deque(maxlen=capacity)
        self.addFilter(_RunId())

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.rows.appendleft({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)),
                "level": record.levelname, "logger": record.name,
                "message": record.getMessage()[:500],
                "run_id": getattr(record, "run_id", "")})
        except Exception:  # noqa: BLE001 - logging must never break the app
            self.handleError(record)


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