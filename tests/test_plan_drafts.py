"""Plan drafts: a plan waits in plan_drafts until approved; nothing becomes a task."""
import json
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from ai_dev_team.domain import TaskSpec
from ai_dev_team.settings_server import make_handler

ROOT = Path(__file__).resolve().parents[1]
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _spec(tid, title, deps=()):
    return TaskSpec(id=tid, project_id="p1", title=title, description="d",
                    dependencies=list(deps))


def test_draft_roundtrip_and_replace(repo):
    assert repo.plan_draft("p1") is None
    repo.save_plan_draft("p1", "做 X", {"summary": "s1"},
                         [_spec("p1:t1", "一").model_dump()])
    d = repo.plan_draft("p1")
    assert d["request"] == "做 X"
    assert d["plan"]["summary"] == "s1"
    assert [s["title"] for s in d["specs"]] == ["一"]
    # A re-plan replaces the pending draft.
    repo.save_plan_draft("p1", "做 Y", {"summary": "s2"},
                         [_spec("p1:t1", "改").model_dump(), _spec("p1:t2", "二").model_dump()])
    d = repo.plan_draft("p1")
    assert [s["title"] for s in d["specs"]] == ["改", "二"]
    assert repo.delete_plan_draft("p1") is True
    assert repo.plan_draft("p1") is None
    assert repo.delete_plan_draft("p1") is False


def test_draft_does_not_create_tasks(repo):
    repo.save_plan_draft("p1", "req", {"summary": ""},
                         [_spec("p1:t1", "一").model_dump()])
    assert repo.list_tasks("p1") == []


def test_a_refused_approval_leaves_no_orphan_tasks(tmp_path, repo):
    """Approving is all-or-nothing: a plan save refused mid-run must not create tasks.

    Regression: the route called create_tasks() and then save_plan(); save_plan
    refuses while an execution is ACTIVE, but the task insert had already committed.
    Those PENDING rows belong to no plan, so promote_ready never sees them and the
    UI shows entries that can never run.
    """
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    repo.create_task(TaskSpec(id="p1:busy", project_id="p1", title="busy",
                              description="d", acceptance_criteria=["ok"]))
    repo.promote_ready("p1")
    repo.mark_running(repo.claim_next("developer-a", "m", 60))     # ACTIVE execution
    repo.save_plan_draft("p1", "需求原文", {"summary": "总览"},
                         [_spec("p1:t1", "一").model_dump()])
    cfg = tmp_path / "agents.yaml"
    shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, "tk", repo.db.path))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        req = urllib.request.Request(
            base + "/api/plan/approve", method="POST", headers={"X-Token": "tk"},
            data=json.dumps({"project": "p1"}).encode())
        with pytest.raises(urllib.error.HTTPError) as err:
            OPENER.open(req, timeout=5)
        assert err.value.code == 400
        assert {t["id"] for t in repo.list_tasks("p1")} == {"p1:busy"}
        assert repo.plan_draft("p1") is not None      # the draft survives for a retry
    finally:
        srv.shutdown()


def test_draft_endpoints_and_approve(tmp_path, repo):
    # The approve path builds a WorktreeManager, so p1 must be a real git repo.
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    specs = [_spec("p1:t1", "一"), _spec("p1:t2", "二", deps=["p1:t1"]),
             _spec("p1:t3", "三", deps=["p1:t2"])]
    repo.save_plan_draft("p1", "需求原文", {"summary": "总览"},
                         [s.model_dump() for s in specs])
    cfg = tmp_path / "agents.yaml"
    shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, "tk", repo.db.path))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"

    def call(method, path, body=None):
        req = urllib.request.Request(base + path, method=method,
                                     headers={"X-Token": "tk"},
                                     data=json.dumps(body).encode() if body is not None else None)
        with OPENER.open(req, timeout=5) as r:
            return json.loads(r.read())

    try:
        d = call("GET", "/api/plan/draft?project=p1")["draft"]
        assert d["summary"] == "总览" and len(d["tasks"]) == 3
        # Approve with t3 removed and t1 retitled.
        r = call("POST", "/api/plan/approve",
                 {"project": "p1", "tasks": [{"id": "p1:t1", "title": "改名"},
                                             {"id": "p1:t2", "title": "二"}]})
        assert r["saved"] == 2
        tasks = {t["id"]: t for t in repo.list_tasks("p1")}
        assert set(tasks) == {"p1:t1", "p1:t2"}
        assert tasks["p1:t1"]["title"] == "改名"
        assert repo.plan_draft("p1") is None
        # Discard path.
        repo.save_plan_draft("p1", "req", {"summary": ""},
                             [_spec("p1:t9", "九").model_dump()])
        assert call("POST", "/api/plan/discard", {"project": "p1"})["discarded"] is True
        assert repo.plan_draft("p1") is None
    finally:
        srv.shutdown()
