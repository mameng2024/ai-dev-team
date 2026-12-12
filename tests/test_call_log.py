"""Model call log: every LLM call and every OpenCode run keeps its input and output."""
import asyncio
import json
import shutil
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from ai_dev_team.agents.planning import ProjectPlan
from ai_dev_team.config import ModelRegistry
from ai_dev_team.executors import DryRunExecutor
from ai_dev_team.llm import LiteLLMClient
from ai_dev_team.scheduler import DurableScheduler, WorkerSpec
from ai_dev_team.settings_server import make_handler

ROOT = Path(__file__).resolve().parents[1]
PLAN = '{"summary":"s","milestones":[{"name":"m","goal":"g"}],"completion_criteria":["c"]}'
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def resp(text):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
                           usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5))


def test_llm_calls_are_recorded_with_prompt_and_reply(monkeypatch, config_path, repo):
    import litellm
    monkeypatch.setenv("DASHSCOPE_API_KEY", "x")
    replies = iter(["not json", PLAN])
    monkeypatch.setattr(litellm, "completion", lambda model, **kw: resp(next(replies)))
    client = LiteLLMClient(ModelRegistry.load(config_path), trace_sink=repo.record_call,
                           project_id="p1")
    client.complete_json("manager", "SYSTEM-TEXT", "USER-REQUEST", ProjectPlan)
    calls = repo.model_calls("p1")
    assert [c["status"] for c in calls] == ["OK", "INVALID"]  # newest first
    assert all(c["role"] == "manager" and c["kind"] == "llm" for c in calls)
    full = repo.model_call(calls[0]["id"])
    assert "SYSTEM-TEXT" in full["input_text"] and "USER-REQUEST" in full["input_text"]
    assert "previous answer was invalid" in full["input_text"]
    assert full["output_text"] == PLAN and full["input_tokens"] == 10
    assert repo.model_call(calls[1]["id"])["output_text"] == "not json"


def test_large_call_bodies_are_externalized_and_pruned(tmp_path, monkeypatch, repo):
    monkeypatch.setenv("AI_DEV_TEAM_HOME", str(tmp_path / "home"))
    cid = repo.record_call(role="manager", kind="llm", model="m", status="OK",
                           input_text="I" * 40_000, output_text="O" * 40_000,
                           project_id="p1")
    call = repo.model_call(cid)
    assert call["input_text"] == "I" * 40_000
    assert call["output_text"] == "O" * 40_000
    ref = Path(call["payload_ref"])
    assert ref.exists() and (ref.stat().st_mode & 0o777) == 0o600
    with repo.db.connect() as conn:
        sizes = conn.execute(
            "SELECT length(input_text), length(output_text) FROM model_calls WHERE id=?",
            (cid,)).fetchone()
    assert sizes[0] < 40_000 and sizes[1] < 40_000

    with repo.db.transaction() as conn:
        conn.execute("UPDATE model_calls SET created_at=datetime('now','-31 days') "
                     "WHERE id=?", (cid,))
    assert repo.prune_calls(30) == 1
    assert repo.model_call(cid) is None
    assert not ref.exists()


def test_export_calls_previews_filters_and_redaction(repo):
    big = "sk-abcdefghijklmnop1234\n" + ("long " * 7000)
    cid = repo.record_call(role="manager", kind="llm", model="m", status="OK",
                           input_text=big, output_text="done", project_id="p1")
    preview = repo.export_calls(project_id="p1")[0]
    assert preview["id"] == cid and len(preview["input_text"]) < 40_000
    assert "payload_ref" not in preview

    full = repo.export_calls(project_id="p1", full_text=True)[0]
    assert full["input_text"] == big            # the external body is read back

    from ai_dev_team.cli import redact_secrets
    masked = redact_secrets({"input_text": big})["input_text"]
    assert "sk-abcdefghijklmnop1234" not in masked and "REDACTED" in masked

    assert repo.export_calls(task_id="other") == []
    assert repo.export_calls(run_id="no-such-run") == []


def test_history_retention_prunes_events_and_usage(repo):
    repo.add_event("OLD_EVENT", project_id="p1", value=1)
    repo.record_usage("model", 1, 2, "OK")
    with repo.db.transaction() as conn:
        conn.execute("UPDATE events SET created_at=datetime('now','-31 days') "
                     "WHERE event_type='OLD_EVENT'")
        conn.execute("UPDATE model_usage SET created_at=datetime('now','-31 days')")
    counts = repo.prune_history(30)
    assert counts == {"events": 1, "model_usage": 1}
    with repo.db.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM events WHERE event_type='OLD_EVENT'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM model_usage").fetchone()[0] == 0


def test_startup_marks_orphan_running_calls_stale(repo):
    cid = repo.start_call(role="developer-a", kind="opencode", model="m",
                          task_id="p1:T1", project_id="p1")
    assert repo.stale_running_calls("p1") == 1
    call = repo.model_call(cid)
    assert call["status"] == "STALE" and call["finished_at"]


def test_trace_failure_never_breaks_the_call(monkeypatch, config_path):
    import litellm
    monkeypatch.setenv("DASHSCOPE_API_KEY", "x")
    monkeypatch.setattr(litellm, "completion", lambda model, **kw: resp(PLAN))

    def broken(**kw):
        raise RuntimeError("disk full")

    client = LiteLLMClient(ModelRegistry.load(config_path), trace_sink=broken)
    assert client.complete_json("manager", "s", "u", ProjectPlan).summary == "s"


def test_developer_output_is_recorded(repo):
    from ai_dev_team.domain import TaskSpec
    repo.create_tasks([TaskSpec(id="p1:T1", project_id="p1", title="t", description="x",
                                acceptance_criteria=["ok"])])

    class Talkative(DryRunExecutor):
        async def execute(self, task, *a, **k):
            r = await super().execute(task, *a, **k)
            r.prompt, r.stdout, r.stderr = "DO THE TASK", "wrote code", "a warning"
            return r

    sched = DurableScheduler(repo, Talkative(0.01), [WorkerSpec("developer-a", "flash")],
                             lambda c: Path("."), poll_seconds=0.01)
    asyncio.run(sched.run_until_idle())
    calls = repo.model_calls(task_id="p1:T1")
    assert len(calls) == 1 and calls[0]["kind"] == "opencode"
    assert calls[0]["role"] == "developer-a" and calls[0]["status"] == "OK"
    full = repo.model_call(calls[0]["id"])
    assert full["input_text"] == "DO THE TASK"
    assert "wrote code" in full["output_text"] and "a warning" in full["output_text"]
    assert full["project_id"] == "p1"


def test_open_code_failure_keeps_prompt_in_call_log(repo):
    from ai_dev_team.domain import TaskSpec

    repo.create_task(TaskSpec(id="p1:T1", project_id="p1", title="t", description="d",
                              acceptance_criteria=["ok"], max_retries=0))

    class FailsAfterPreparingPrompt:
        def prepare_prompt(self, task, rework_notes, workspace):
            return "actual prompt passed to OpenCode"

        async def execute(self, task, workspace, model, worker_id, timeout=None,
                          rework_notes=None, prompt=None):
            assert prompt == "actual prompt passed to OpenCode"
            raise RuntimeError("OpenCode stopped before returning a result")

        async def cancel(self, execution_id):
            return None

    scheduler = DurableScheduler(
        repo, FailsAfterPreparingPrompt(), [WorkerSpec("developer-a", "agnes/agnes-3.0-flash")],
        lambda claim: Path("."), poll_seconds=0.01)
    asyncio.run(scheduler.run_until_idle())
    call = repo.model_calls(task_id="p1:T1")[0]
    assert repo.model_call(call["id"])["input_text"] == "actual prompt passed to OpenCode"


def test_reviewer_worker_returns_its_calls(monkeypatch, config_path):
    """The reviewer runs in its own process without a database: its calls ride back in
    ReviewOutput.calls and the pipeline records them."""
    import io
    import sys

    import litellm

    from ai_dev_team import review_worker
    from ai_dev_team.reviewer import ReviewOutput
    verdict = '{"verdict":"PASS","score":90,"criteria_check":["ok: met"]}'
    monkeypatch.setenv("AI_DEV_TEAM_CONFIG", str(config_path))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "y")
    monkeypatch.delenv("AI_DEV_TEAM_REVIEW_FAKE", raising=False)
    monkeypatch.setattr(litellm, "completion", lambda model, **kw: resp(verdict))
    monkeypatch.setattr(review_worker, "render_prompt", lambda inp: "REVIEW-PROMPT")
    monkeypatch.setattr(review_worker.ReviewInput, "model_validate_json",
                        classmethod(lambda cls, raw: SimpleNamespace(
                            task=SimpleNamespace(id="p1:T1"))))
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    out_buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_buf)
    assert review_worker.main() == 0
    out = ReviewOutput.model_validate_json(out_buf.getvalue().strip().splitlines()[-1])
    assert len(out.calls) == 1 and out.calls[0]["role"] == "reviewer"
    assert "REVIEW-PROMPT" in out.calls[0]["input_text"]
    assert out.calls[0]["output_text"] == verdict


def test_calls_api(tmp_path, repo):
    cid = repo.record_call(role="architect", kind="llm", model="m", status="OK",
                           input_text="IN", output_text="OUT", project_id="p1")
    cfg = tmp_path / "agents.yaml"
    shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, "tk", repo.db.path))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"

    def get(path):
        req = urllib.request.Request(base + path, headers={"X-Token": "tk"})
        with OPENER.open(req, timeout=5) as r:
            return json.loads(r.read())
    try:
        lst = get("/api/calls?project=p1")["calls"]
        assert lst[0]["id"] == cid and "input_text" not in lst[0]
        assert lst[0]["output_preview"] == "OUT"
        one = get(f"/api/calls/{cid}")
        assert one["input_text"] == "IN" and one["output_text"] == "OUT"
        req = urllib.request.Request(base + "/dashboard?token=tk")
        with OPENER.open(req, timeout=5) as r:
            assert "用量日志" in r.read().decode()
    finally:
        srv.shutdown()
