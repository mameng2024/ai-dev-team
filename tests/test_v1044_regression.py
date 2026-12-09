"""v10.44: v10.43 regression fix (not a Fable P1 item).

The user reported (2026-12-09, screenshot) that on a flow card the blue
"工作中 6 分 41 秒 · 已重试 1 次" text covered the role name "经理" —
only "经" was visible. Root cause: the status capsule was absolutely
positioned at the card's top right with no max-width, so a long
elapsed/retry string grew left over the title; the name only reserved
56px of clearance. The fix puts the name and the capsule in one flex
row (.top-row): the capsule shrinks with an ellipsis, the name wraps
instead, and nothing can cover the title. All four cards share the
layout (role cards are static HTML, developer cards are built in JS),
so all four are asserted here.

The long string comes through the real path: four RUNNING calls
backdated 401s (elapsed "6 分 41 秒") with one RETRY each.

Same browser convention as tests/test_v1042.py: real Chromium if
available, installed Chrome next, skip (not fail) when neither exists.
"""
import re
import shutil
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright

from ai_dev_team.agents.planning import ProjectPlan
from ai_dev_team.db import Database
from ai_dev_team.domain import TaskSpec, TaskStatus
from ai_dev_team.repository import TaskRepository
from ai_dev_team.settings_server import make_handler

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "v1044-test"


def _launch(p):
    try:
        return p.chromium.launch(headless=True)
    except Exception:  # noqa: BLE001 - try the installed Chrome next
        try:
            return p.chromium.launch(channel="chrome", headless=True)
        except Exception as exc:  # noqa: BLE001 - no browser on this machine
            pytest.skip(f"Chrome/Chromium unavailable: {exc}")


def _server(base, seed=None):
    base.mkdir(parents=True, exist_ok=True)
    cfg = base / "agents.yaml"
    shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)
    db = Database(base / "ui.sqlite3")
    db.initialize()
    repo = TaskRepository(db)
    repo_path = base / "repo"
    repo_path.mkdir(exist_ok=True)
    (repo_path / ".git").mkdir(exist_ok=True)
    repo.create_project("p1", "Demo", str(repo_path))
    repo.create_tasks([
        TaskSpec(id="p1:T1", project_id="p1",
                 title="Implement percent(part, whole) in calc_demo.py",
                 description="x", acceptance_criteria=["ok"]),
        TaskSpec(id="p1:T2", project_id="p1", title="Add tests",
                 description="x", acceptance_criteria=["ok"],
                 dependencies=["p1:T1"]),
    ])
    repo.promote_ready("p1")
    for st in (TaskStatus.ASSIGNED, TaskStatus.RUNNING, TaskStatus.TESTING,
               TaskStatus.REVIEWING, TaskStatus.REWORK):
        repo.transition("p1:T1", st)
    repo.save_plan("p1", "smoke", ProjectPlan(
        summary="smoke", milestones=[{"name": "m", "goal": "g"}],
        completion_criteria=["ok"]).model_dump(), ["p1:T1", "p1:T2"])
    repo.start_run("run-1", "run", project_id="p1", label="seed")
    repo.add_run_tasks("run-1", ["p1:T1", "p1:T2"])
    repo.finish_run("run-1", "succeeded", 0)
    if seed:
        seed(repo)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, TOKEN, db.path))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def _seed_long_running_all_roles(repo):
    """One RUNNING call per role, started 401s ago (elapsed "6 分 41 秒")
    with one transient retry each — the exact string the user saw."""
    for role, model in (("manager", "m/manager-1"), ("architect", "m/architect-1"),
                        ("reviewer", "m/reviewer-1"),
                        ("developer-a", "m/developer-1")):
        cid = repo.start_call(role=role, kind="llm", model=model, project_id="p1")
        with repo.db.transaction() as conn:
            conn.execute(
                "UPDATE model_calls SET created_at = datetime('now', '-401 seconds')"
                " WHERE id=?", (cid,))
        repo.record_usage(model, 0, 0, "RETRY", task_id=None)


def test_long_status_never_covers_role_name(tmp_path):
    """The user's screenshot: "工作中 6 分 41 秒 · 已重试 1 次" covered
    "经理". With the fix the capsule truncates and the name stays fully
    visible on all four cards (static role cards + JS-built dev cards)."""
    srv, url = _server(tmp_path / "regr", _seed_long_running_all_roles)
    try:
        with sync_playwright() as p:
            browser = _launch(p)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"{url}/?token={TOKEN}")
            page.wait_for_selector("#flow .agent", timeout=20000)
            # Elapsed time keeps ticking (401s at seed + load time), so
            # match the shape, not the exact seconds: "6 分 NN 秒".
            page.wait_for_function(
                "/工作中 6 分 \\d+ 秒 · 已重试 1 次/.test("
                "document.querySelector('#ag-manager .state').textContent)",
                timeout=20000)
            boxes = page.evaluate("""() => {
              const out = {};
              for (const [id, name] of [['ag-manager', '经理'],
                                        ['ag-architect', '架构师'],
                                        ['ag-reviewer', '审核'],
                                        ['ag-developer-a', '开发 developer-a']]) {
                const card = document.querySelector('#' + id);
                const n = card.querySelector('.name').getBoundingClientRect();
                const s = card.querySelector('.state').getBoundingClientRect();
                out[id] = { name: card.querySelector('.name').innerText,
                            state: card.querySelector('.state').textContent,
                            nameRight: n.right, stateLeft: s.left,
                            stateTitle: card.querySelector('.state').title };
              }
              return out; }""")
            for cid, expect in {
                    "ag-manager": "经理", "ag-architect": "架构师",
                    "ag-reviewer": "审核",
                    "ag-developer-a": "开发 developer-a"}.items():
                got = boxes[cid]
                assert re.search(r"工作中 6 分 \d+ 秒 · 已重试 1 次",
                                 got["state"]), got
                assert expect in got["name"], got
                assert got["nameRight"] <= got["stateLeft"] + 1, (
                    f"{cid}: name box overlaps the status capsule: {got}")
                assert "已重试 1 次" in got["stateTitle"], got
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
