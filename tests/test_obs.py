"""Structured logs, the in-memory error ring and GET /api/errors."""
import json
import logging
import shutil
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from ai_dev_team.obs import RING, JsonFormatter, _RunId
from ai_dev_team.settings_server import make_handler

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "obs-token"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def test_json_formatter_carries_the_run_id(monkeypatch):
    monkeypatch.setenv("AI_DEV_TEAM_RUN_ID", "job-42")
    record = logging.LogRecord("scheduler", logging.ERROR, __file__, 1, "boom %s", ("x",), None)
    _RunId().filter(record)
    row = json.loads(JsonFormatter().format(record))
    assert row["level"] == "ERROR" and row["msg"] == "boom x" and row["run_id"] == "job-42"


def test_error_ring_keeps_the_newest_warning_first():
    RING.rows.clear()
    RING.emit(logging.makeLogRecord({"name": "a", "levelno": logging.WARNING,
                                     "levelname": "WARNING", "msg": "first"}))
    RING.emit(logging.makeLogRecord({"name": "b", "levelno": logging.ERROR,
                                     "levelname": "ERROR", "msg": "second"}))
    assert [r["message"] for r in RING.rows][:2] == ["second", "first"]
    assert RING.rows[0]["level"] == "ERROR" and RING.rows[0]["logger"] == "b"


def test_api_errors_returns_the_ring(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_DEV_TEAM_HOME", str(tmp_path / "home"))
    cfg = tmp_path / "agents.yaml"
    shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)
    RING.rows.clear()
    RING.emit(logging.makeLogRecord({"name": "server", "levelno": logging.ERROR,
                                     "levelname": "ERROR", "msg": "disk full"}))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, TOKEN))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{srv.server_port}/api/errors",
            headers={"X-Token": TOKEN})
        with OPENER.open(req) as r:
            body = json.loads(r.read())
    finally:
        srv.shutdown()
        srv.server_close()
    assert body["errors"][0]["message"] == "disk full"
    assert body["failed_jobs"] == []