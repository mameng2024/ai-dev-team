"""R1/R4 data layer: executor usage parsing + per-role cost rollup in /api/flow."""
import json
import shutil
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from ai_dev_team.domain import TaskSpec, TaskStatus as S
from ai_dev_team.executors.opencode import parse_json_output
from ai_dev_team.flow import flow_state
from ai_dev_team.settings_server import make_handler

ROOT = Path(__file__).resolve().parents[1]
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def test_parse_json_output_sums_steps_and_cache():
    raw = "\n".join([
        '{"type":"text","part":{"text":"working"}}',
        '{"type":"step_finish","part":{"tokens":{"input":100,"output":40,'
        '"reasoning":10,"cache":{"read":900,"write":0}}}}',
        '{"type":"step_finish","part":{"tokens":{"input":50,"output":20,'
        '"reasoning":0,"cache":{"read":1000,"write":5}}}}',
    ])
    text, in_t, out_t, errors = parse_json_output(raw)
    assert text == "working"
    assert in_t == 100 + 900 + 50 + 1000 + 5
    assert out_t == 40 + 10 + 20
    assert errors == []


def test_parse_json_output_plain_text_is_unmetered():
    text, in_t, out_t, errors = parse_json_output("plain transcript")
    assert text == "plain transcript"
    assert in_t is None and out_t is None and errors == []


def test_parse_json_output_surfaces_error_events():
    raw = '{"type":"error","error":{"name":"APIError","data":{"message":"rate limited"}}}'
    _, in_t, _, errors = parse_json_output(raw)
    assert in_t is None and errors == ["rate limited"]


def _call(repo, role, kind, model, run_id, in_t, out_t, status="OK"):
    repo.run_id = run_id  # record_call stamps the repository's current run
    repo.record_call(role=role, kind=kind, model=model, status=status,
                     input_tokens=in_t, output_tokens=out_t, project_id="p1")


def test_flow_usage_rollup_run_and_total(repo):
    _call(repo, "manager", "llm", "m1", "run-old", 100, 50)
    _call(repo, "manager", "llm", "m1", "run-new", 200, 80)
    _call(repo, "developer-a", "opencode", "dev-model", "run-new", 0, 0)  # unmetered
    state = flow_state(repo.db.path, "p1",
                       role_map={"manager": "manager", "developer-a": "developer"},
                       developers=[{"id": "developer-a", "name": "A", "provider": "",
                                    "model": "dev-model", "executor": "opencode"}])
    mgr = state["roles"]["manager"]["usage"]
    assert mgr["run_tokens"] == 280 and mgr["total_tokens"] == 430
    assert mgr["run_unmetered"] == 0
    assert mgr["run_parts"] == [{"model": "m1", "input_tokens": 200, "output_tokens": 80}]
    dev = state["developers"][0]["usage"]
    assert dev["run_tokens"] == 0 and dev["run_unmetered"] == 1
    assert dev["total_unmetered"] == 1
    agg = state["roles"]["developer"]["usage"]
    assert agg["run_unmetered"] == 1 and agg["total_tokens"] == 0


def test_task_reopen_route(tmp_path, repo):
    """R2's send path: POST /api/task/reopen mirrors the CLI reopen command."""
    repo.create_task(TaskSpec(id="p1:T1", project_id="p1", title="t", description="d",
                              acceptance_criteria=["c"]))
    for st in (S.READY, S.ASSIGNED, S.RUNNING, S.COMPLETED):
        repo.transition("p1:T1", st)
    cfg = tmp_path / "agents.yaml"
    shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, "tk", repo.db.path))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        def post(path, body):
            req = urllib.request.Request(
                base + path, data=json.dumps(body).encode(), method="POST",
                headers={"X-Token": "tk", "Content-Type": "application/json"})
            with OPENER.open(req, timeout=5) as r:
                return json.loads(r.read())

        out = post("/api/task/reopen", {"task": "p1:T1", "reason": "人工 diff 评论返工"})
        assert out["status"] == "READY"
        assert repo.get_task("p1:T1")["status"] == "READY"
    finally:
        srv.shutdown()
