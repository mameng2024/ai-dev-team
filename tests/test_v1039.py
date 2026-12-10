"""v10.39: handoff contracts; single-model fast lane.

Part 1 — every stage transition declares its required input and validates it
before the next model is called. A missing piece fails fast with a structured
error naming the stage, the task and the piece — the model is never called.

Part 2 — a narrow, opt-in single-model fast lane for trivial tasks. The
deterministic program checks still run and still gate the merge; a fast-lane
completion records an honest program-verified row (never a fake reviewer
verdict), and any program-check failure falls back to the normal pipeline.
"""
import asyncio
import json
import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ai_dev_team.acceptance import ManagerAcceptance, ManagerJudgement
from ai_dev_team.agents.planning import (
    AcceptanceCheck,
    PlannedTask,
    ProjectPlan,
    TaskGraph,
    to_task_specs,
    validate_graph,
)
from ai_dev_team.attempts import AttemptManager
from ai_dev_team.baseline import GitBaselineManager
from ai_dev_team.domain import ExecutionResult, ReviewResult, TaskSpec
from ai_dev_team.domain import TaskStatus as S
from ai_dev_team.gitdiff import DiffBundle, FileChange
from ai_dev_team.handoff import (
    HandoffError,
    fast_lane_eligible,
    missing_reviewer_evidence,
    review_evidence_warning,
    validate_developer_input,
    validate_merge_input,
    validate_review_evidence,
    validate_tester_input,
    validate_verification_input,
)
from ai_dev_team.merger import MergeQueue
from ai_dev_team.pipeline import ReviewPipeline
from ai_dev_team.reviewer import Reviewer
from ai_dev_team.scheduler import DurableScheduler, WorkerSpec
from ai_dev_team.tester import CommandResult, Tester, TestReport
from ai_dev_team.worktrees import WorktreeManager, git

PY = sys.executable
SHA = "a" * 40


def _spec(**kw):
    base = {"id": "T1", "project_id": "p1", "title": "fix add",
                "description": "add must add", "acceptance_criteria": ["add(2, 3) == 5"]}
    base.update(kw)
    return TaskSpec(**base)


def _diff():
    return DiffBundle(base_ref="main", head_sha="x", files=[
        FileChange(path="calc.py", status="M", added=1, removed=1)],
        patch="diff --git a/calc.py b/calc.py\n+def add(a, b):\n+    return a + b\n")


def _report(**kw):
    base = {"passed": True, "commands": [CommandResult(
        command=[sys.executable, "-m", "pytest", "-q"], exit_code=0,
        duration_s=0.1, output_tail="1 passed")]}
    base.update(kw)
    return TestReport(**base)


# ------------------------------------------------------------------ Part 1: validators


def test_handoff_error_names_stage_task_and_missing():
    err = HandoffError("plan->developer", "T1", ["task title", "base_commit"])
    assert str(err) == ("handoff plan->developer for task T1 is incomplete: "
                        "missing task title, base_commit")
    assert err.stage == "plan->developer" and err.task_id == "T1"
    assert err.missing == ["task title", "base_commit"]


def test_validate_developer_input_complete_passes(tmp_path):
    validate_developer_input(_spec(contract_refs=["calc.py"]), tmp_path,
                             object(), SHA)


def test_validate_developer_input_names_each_missing_piece(tmp_path):
    with pytest.raises(HandoffError, match="task title"):
        validate_developer_input(_spec(title="  "), tmp_path, None, SHA)
    with pytest.raises(HandoffError, match="task description"):
        validate_developer_input(_spec(description=""), tmp_path, None, SHA)
    with pytest.raises(HandoffError, match="acceptance criteria"):
        validate_developer_input(_spec(acceptance_criteria=[]), tmp_path, None, SHA)
    with pytest.raises(HandoffError, match="workspace"):
        validate_developer_input(_spec(), tmp_path / "no-such-dir", None, SHA)
    with pytest.raises(HandoffError, match="contract"):
        validate_developer_input(_spec(contract_refs=["calc.py"]), tmp_path, None, SHA)
    with pytest.raises(HandoffError, match="base_commit"):
        validate_developer_input(_spec(), tmp_path, None, "abc123")
    with pytest.raises(HandoffError, match="base_commit"):
        validate_developer_input(_spec(), tmp_path, None, None)
    # No attempt worktree: the base-commit check is skipped, the rest stands.
    validate_developer_input(_spec(), tmp_path, None, None,
                             require_base_commit=False)


def test_validate_verification_input(tmp_path):
    validate_verification_input(_spec(), tmp_path, None)
    with pytest.raises(HandoffError, match="contract"):
        validate_verification_input(_spec(contract_refs=["calc.py"]), tmp_path, None)
    with pytest.raises(HandoffError, match="workspace"):
        validate_verification_input(_spec(), tmp_path / "missing", None)


def test_validate_tester_input(tmp_path):
    validate_tester_input(_spec(), tmp_path)
    # Empty acceptance criteria do not block testing: spec completeness is
    # the plan->developer gate's job, not the tester's.
    validate_tester_input(_spec(acceptance_criteria=[]), tmp_path)
    with pytest.raises(HandoffError, match="workspace"):
        validate_tester_input(_spec(), tmp_path / "missing")


def test_validate_review_evidence_complete_passes():
    validate_review_evidence("T1", _diff(), _report(), None, None)
    validate_review_evidence("T1", _diff(), _report(), object(),
                             {"passed": True, "checks": []})


def test_validate_review_evidence_missing_report_fails():
    with pytest.raises(HandoffError, match="test report"):
        validate_review_evidence("T1", _diff(), None, None, None)


def test_validate_review_evidence_empty_commands_fails():
    with pytest.raises(HandoffError, match="test report commands"):
        validate_review_evidence("T1", _diff(), _report(commands=[]), None, None)


def test_validate_review_evidence_declared_absence_passes():
    # A project with no test_commands configured says so in the report note;
    # that absence is declared, not a handoff loss.
    validate_review_evidence(
        "T1", _diff(),
        _report(commands=[], note="no test commands found; add `test_commands:`"),
        None, None)


def test_validate_review_evidence_missing_diff_fails():
    empty = DiffBundle(base_ref="main", head_sha="x", files=[], patch="")
    with pytest.raises(HandoffError, match="diff"):
        validate_review_evidence("T1", empty, _report(), None, None)


def test_validate_review_evidence_declared_contract_refs_need_a_contract():
    """A task that names its artifacts cannot be reviewed without the contract."""
    with pytest.raises(HandoffError, match="contract_refs"):
        validate_review_evidence("T1", _diff(), _report(), None, None,
                                 contract_refs=["docs/requirements.md"])
    # Only a task that declares none may be reviewed contract-less (legacy plans).
    validate_review_evidence("T1", _diff(), _report(), None, None, contract_refs=[])


def test_validate_review_evidence_missing_contract_report_fails():
    with pytest.raises(HandoffError, match="contract report"):
        validate_review_evidence("T1", _diff(), _report(), object(), None)
    with pytest.raises(HandoffError, match="contract report checks"):
        validate_review_evidence("T1", _diff(), _report(), object(), {"passed": True})


def test_validate_merge_input():
    validate_merge_input("T1", ReviewResult(
        task_id="T1", verdict="PASS", score=90, reviewer_model="m"))
    validate_merge_input("T1", {"verdict": "PASS", "findings_json": "[]",
                                "required_fixes_json": "[]"})
    with pytest.raises(HandoffError, match="review verdict"):
        validate_merge_input("T1", None)
    with pytest.raises(HandoffError, match="review verdict"):
        validate_merge_input("T1", {"verdict": None, "findings_json": "[]",
                                    "required_fixes_json": "[]"})
    with pytest.raises(HandoffError, match="review findings"):
        validate_merge_input("T1", {"verdict": "PASS", "findings_json": None,
                                    "required_fixes_json": "[]"})


def test_missing_reviewer_evidence_and_warning():
    assert missing_reviewer_evidence(["a", "b"], {"a": True, "b": False}) == ["b"]
    assert review_evidence_warning(["a", "b"], {"a": True, "b": True}) is None
    partial = review_evidence_warning(["a", "b"], {"a": True, "b": False})
    assert partial is not None and "for: b" in partial and "for: a" not in partial
    all_missing = review_evidence_warning(["a", "b"], {"a": False, "b": False})
    assert all_missing is not None and "No reviewer evidence is stored for any" in all_missing
    assert "a, b" in all_missing


# ------------------------------------------------------------------ fast-lane eligibility


def test_fast_lane_eligible_trivial_task():
    ok, why = fast_lane_eligible(_spec(
        fast_lane=True, required_capabilities=["simple"], owned_files=["calc.py"]))
    assert ok, why


@pytest.mark.parametrize("kw,reason", [
    ({"fast_lane": False}, "fast_lane is not set"),
    ({"fast_lane": True, "required_capabilities": ["complex"]}, "complexity 'simple'"),
    ({"fast_lane": True, "required_capabilities": []}, "complexity 'simple'"),
    ({"fast_lane": True, "required_capabilities": ["simple"],
          "owned_files": ["a.py", "b.py"]}, "exactly one owned file"),
    ({"fast_lane": True, "required_capabilities": ["simple"],
          "owned_files": ["calc.py"], "dependencies": ["p1:T0"]}, "no dependencies"),
    ({"fast_lane": True, "required_capabilities": ["simple"],
          "owned_files": ["calc.py"], "acceptance_criteria": []}, "acceptance criteria"),
    ({"fast_lane": True, "required_capabilities": ["simple"],
      "owned_files": ["calc.py"], "title": "Run integrated validation",
      "description": "Validate percent, History and the CLI",
      "acceptance_criteria": ["validation passes"]},
     "verification tasks cannot use the fast lane"),
])
def test_fast_lane_eligible_rejects(kw, reason):
    ok, why = fast_lane_eligible(_spec(**kw))
    assert not ok and reason in why


def test_planner_flags_bad_fast_lane_and_carries_good_one():
    good = PlannedTask(key="T1", title="Fix add", description="d",
                       acceptance_criteria=["ok"], files=["calc.py"],
                       complexity="simple", fast_lane=True)
    assert validate_graph(TaskGraph(tasks=[good])) == []
    assert to_task_specs(TaskGraph(tasks=[good]), "p1")[0].fast_lane is True
    bad_complex = PlannedTask(key="T1", title="Fix add", description="d",
                              acceptance_criteria=["ok"], files=["calc.py"],
                              complexity="complex", fast_lane=True)
    assert any("fast_lane" in p for p in validate_graph(TaskGraph(tasks=[bad_complex])))
    bad_files = PlannedTask(key="T1", title="Fix add", description="d",
                            acceptance_criteria=["ok"], files=["a.py", "b.py"],
                            complexity="simple", fast_lane=True)
    assert any("fast_lane" in p for p in validate_graph(TaskGraph(tasks=[bad_files])))
    t2 = PlannedTask(key="T2", title="Other", description="d",
                     acceptance_criteria=["ok"], files=["other.py"])
    bad_deps = PlannedTask(key="T1", title="Fix add", description="d",
                           acceptance_criteria=["ok"], files=["calc.py"],
                           complexity="simple", fast_lane=True, dependencies=["T2"])
    assert any("fast_lane" in p
               for p in validate_graph(TaskGraph(tasks=[bad_deps, t2])))
    bad_verify = PlannedTask(key="T1", title="Run integrated validation",
                             description="Validate the integration",
                             acceptance_criteria=["validation passes"],
                             files=["calc.py"], complexity="simple", fast_lane=True)
    assert any("fast_lane" in p for p in validate_graph(TaskGraph(tasks=[bad_verify])))


def test_fast_lane_survives_db_round_trip(repo):
    repo.create_task(_spec(id="p1:FL", fast_lane=True))
    repo.create_task(_spec(id="p1:NF"))
    assert repo.task_spec("p1:FL").fast_lane is True
    assert repo.task_spec("p1:NF").fast_lane is False
    assert repo.get_task("p1:FL")["fast_lane"] == 1


# ------------------------------------------------------------------ Part 1: pipeline


CALC = "def add(a, b):\n    return a - b\n"
CALC_FIXED = "def add(a, b):\n    return a + b\n"
CALC_WRONG = "def add(a, b):\n    return a * b\n"
TEST_CALC = "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"
CONFTEST = ("import sys\nfrom pathlib import Path\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parent))\n")


@pytest.fixture
def ws(tmp_path):
    w = tmp_path / "proj"
    w.mkdir()
    git(w, "init", "-q", "-b", "main")
    (w / "calc.py").write_text(CALC)
    (w / "tests").mkdir()
    (w / "tests" / "test_calc.py").write_text(TEST_CALC)
    (w / ".ai-dev-team.yaml").write_text(
        f"test_commands:\n  - [{sys.executable!r}, -m, pytest, -q, -p, no:cacheprovider]\n")
    git(w, "add", "-A")
    git(w, "commit", "-qm", "init")
    git(w, "checkout", "-qb", "task/T1")
    return w


def verdict_file(tmp_path, **kw):
    data = {"verdict": "PASS", "score": 90, "criteria_check": ["add works: met"],
            "findings": [], "required_fixes": [], "evidence": ["calc.py:2"]} | kw
    p = tmp_path / f"verdict-{len(list(tmp_path.glob('verdict-*')))}.json"
    p.write_text(json.dumps(data))
    return p


def make_task(repo, tid="T1"):
    repo.create_task(TaskSpec(id=tid, project_id="p1", title="fix add",
                              description="add must add", acceptance_criteria=["add(2,3)==5"]))
    repo.promote_ready()
    c = repo.claim_next("developer-a", "m", 60)
    repo.mark_running(c)
    repo.finish_execution(c, success=True, exit_code=0)
    assert repo.status_of(tid) == S.TESTING


def pipeline(repo, ws, tmp_path, tester=None):
    cfg = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "agents.yaml"
    return ReviewPipeline(repo, tester or Tester(), Reviewer(cfg),
                          lambda _t: ws, base_ref="main")


class _EmptyReportTester:
    """A tester whose report ran no commands and says nothing about why."""

    def run_checks(self, workspace, scope_files=None, acceptance_criteria=None):
        return TestReport(passed=True, commands=[])


def test_review_refused_when_test_report_has_no_commands(repo, ws, tmp_path, monkeypatch):
    """T092 shape, reviewer side: the test report carries no evidence, so the
    Reviewer model is never called and the task escalates with a named error."""
    make_task(repo)
    (ws / "calc.py").write_text(CALC_FIXED)  # a real diff, so the refusal is about the report
    calls = []

    def spy_review(self, *args, **kwargs):
        calls.append(1)
        raise AssertionError("reviewer must not be called")

    monkeypatch.setattr(Reviewer, "review", spy_review)
    assert pipeline(repo, ws, tmp_path, tester=_EmptyReportTester()).process("T1") == S.BLOCKED
    assert calls == []
    assert "test report commands" in repo.get_task("T1")["last_error"]
    assert repo.reviews("T1") == []


def test_review_proceeds_with_complete_input(repo, ws, tmp_path, monkeypatch):
    """The same shape with a real test report: validation passes and the
    Reviewer runs to MERGE_QUEUED."""
    make_task(repo)
    (ws / "calc.py").write_text(CALC_FIXED)
    monkeypatch.setenv("AI_DEV_TEAM_REVIEW_FAKE", str(verdict_file(tmp_path)))
    assert pipeline(repo, ws, tmp_path).process("T1") == S.MERGE_QUEUED


# ------------------------------------------------------------------ Part 1: acceptance


def sh(cwd, *a):
    return git(Path(cwd), *a).stdout.strip()


class FakeLLM:
    def __init__(self, judgement=None, fail=False):
        self.judgement, self.fail, self.calls = judgement, fail, []

    def complete_json(self, agent_id, system, user, schema, task_id=None):
        self.calls.append((agent_id, user))
        if self.fail:
            from ai_dev_team.llm import LLMError
            raise LLMError("all models failed")
        return self.judgement


def plan_with(checks, extra_criteria=()):
    return ProjectPlan(summary="dark mode", milestones=[{"name": "m", "goal": "g"}],
                       completion_criteria=[c.criterion for c in checks] + list(extra_criteria),
                       acceptance_checks=checks)


PASS = AcceptanceCheck(criterion="greets", kind="command",
                       command=["python", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                "tests/test_app.py"])
# A subjective manual criterion, so the Manager model is called and a prompt
# exists to inspect. (v10.41 skips the model call when a plan has no
# subjective manual criterion — a command-only plan has no prompt at all.)
LOOK = AcceptanceCheck(criterion="dark mode looks right", kind="manual",
                       how_to_verify="open Settings, switch theme")


@pytest.fixture
def proj(tmp_path, repo, monkeypatch):
    monkeypatch.setenv("AI_DEV_TEAM_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.setenv("PATH", str(Path(PY).parent) + os.pathsep + os.environ.get("PATH", ""))
    project = tmp_path / "MiniTot"
    (project / "tests").mkdir(parents=True)
    sh(project, "init", "-q", "-b", "main")
    (project / "app.py").write_text("def greet():\n    return 'hi'\n")
    (project / "tests" / "test_app.py").write_text(
        "from app import greet\n\ndef test_greet():\n    assert greet() == 'hi'\n")
    (project / ".ai-dev-team.yaml").write_text(
        f"test_commands:\n  - [{PY!r}, -m, pytest, -q, -p, no:cacheprovider, tests/test_app.py]\n")
    sh(project, "add", ".")
    sh(project, "commit", "-qm", "base")
    with repo.db.transaction() as conn:
        conn.execute("UPDATE projects SET repo_path=? WHERE id='p1'", (str(project),))
    repo.create_tasks([TaskSpec(id="p1:T1", project_id="p1", title="t", description="d",
                                acceptance_criteria=["ok"])])
    wt = WorktreeManager(project, "p1", "main")
    return repo, wt, project


def _save(repo, checks, extra=(), contract=None):
    return repo.save_plan("p1", "add dark mode", plan_with(checks, extra).model_dump(),
                          ["p1:T1"], contract=contract)


def _store_full_suite(repo, passed=True, commit_sha=None):
    head = commit_sha
    if head is None:
        project = repo.get_project("p1")
        r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=project["repo_path"],
                           capture_output=True, text=True, check=False)
        head = r.stdout.strip() or None
    repo.add_artifact("p1:T1", "TEST_REPORT",
                      TestReport(passed=passed, scope="full", commit_sha=head).model_dump())
    return head


def _complete(repo):
    with repo.db.transaction() as conn:
        conn.execute("UPDATE tasks SET status='COMPLETED' WHERE id='p1:T1'")
    _store_full_suite(repo)


def _pass_review_and_report(repo, task_id="p1:T1"):
    with repo.db.transaction() as conn:
        conn.execute(
            """INSERT INTO reviews(id,task_id,execution_id,verdict,score,reviewer_model,
               findings_json,required_fixes_json) VALUES(?,?,?,?,?,?,?,?)""",
            ("rev-" + task_id, task_id, None, "PASS", 90, "reviewer-model",
             "[]", "[]"))


def test_acceptance_names_missing_reviewer_evidence(proj):
    """T096/T092 shape, acceptance side: no reviewer verdict and no program
    row — the Manager prompt names the task instead of rendering the bare
    '(no reviewer verdicts stored yet)'."""
    repo, wt, _ = proj
    _save(repo, [PASS, LOOK])
    _complete(repo)
    llm = FakeLLM(ManagerJudgement(summary="ok"))
    report = ManagerAcceptance(llm, repo, wt).run("p1")
    prompt = llm.calls[0][1]
    assert "Reviewer evidence gap" in prompt
    assert "p1:T1" in prompt
    assert "(no reviewer verdicts stored yet)" not in prompt
    assert any("reviewer evidence missing for: p1:T1" in h for h in report.human_focus)


def test_acceptance_shows_verdict_when_evidence_exists(proj):
    repo, wt, _ = proj
    _save(repo, [PASS, LOOK])
    _complete(repo)
    _pass_review_and_report(repo)
    llm = FakeLLM(ManagerJudgement(summary="ok"))
    report = ManagerAcceptance(llm, repo, wt).run("p1")
    prompt = llm.calls[0][1]
    assert "p1:T1: PASS" in prompt
    assert "Reviewer evidence gap" not in prompt
    assert not any("reviewer evidence missing" in h for h in report.human_focus)


# ------------------------------------------------------------------ Part 2: fast lane


@pytest.fixture
def git_env(tmp_path, repo):
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-b", "main")
    git(origin, "config", "user.email", "t@e.com")
    git(origin, "config", "user.name", "T")
    (origin / "calc.py").write_text(CALC, encoding="utf-8")
    (origin / "conftest.py").write_text(CONFTEST, encoding="utf-8")
    (origin / "tests").mkdir()
    (origin / "tests" / "test_calc.py").write_text(TEST_CALC, encoding="utf-8")
    git(origin, "add", "-A")
    git(origin, "commit", "-m", "base")
    git(origin, "checkout", "-b", "aidt/p1/integration")
    git(origin, "checkout", "main")
    with repo.db.transaction() as conn:
        conn.execute("UPDATE projects SET repo_path=? WHERE id='p1'", (str(origin),))
    wt = WorktreeManager(origin, "p1", "main", root=tmp_path / "wt")
    wt.ensure_integration()
    attempts = AttemptManager(repo, wt, GitBaselineManager(repo, origin, "p1"))
    return {"repo": repo, "origin": origin, "wt": wt, "attempts": attempts,
            "tmp": tmp_path}


class WriteExecutor:
    """A one-model Developer: writes the given calc.py into the workspace."""

    def __init__(self, content: str):
        self.content = content
        self.calls: list[str] = []

    async def execute(self, task, workspace, model, worker_id, timeout=None,
                      rework_notes=None, **kwargs):
        started = datetime.now(UTC)
        self.calls.append(task.id)
        (Path(workspace) / "calc.py").write_text(self.content, encoding="utf-8")
        return ExecutionResult(
            execution_id=str(uuid.uuid4()), task_id=task.id, worker_id=worker_id,
            exit_code=0, stdout="[fast-lane] wrote calc.py",
            started_at=started, finished_at=datetime.now(UTC))


def _scheduler(env, executor, on_testing=None, merger=None):
    return DurableScheduler(
        env["repo"], executor,
        [WorkerSpec("developer-a", "deepseek/deepseek-flash")],
        lambda c: env["wt"].ensure_task(c.task.id),
        poll_seconds=0.01, project_id="p1", attempt_manager=env["attempts"],
        on_testing=on_testing,
        on_merge_queued=(lambda tid, src: merger(tid, source=src)) if merger else None)


def _fast_lane_task(**kw):
    base = {"id": "T7", "project_id": "p1", "title": "Fix add", "description": "add must add",
                "acceptance_criteria": ["add(2, 3) == 5"],
                "required_capabilities": ["simple"], "owned_files": ["calc.py"],
                "fast_lane": True}
    base.update(kw)
    return TaskSpec(**base)


def _integration_file(env, rel):
    return git(env["origin"], "show", f"{env['wt'].integration_branch}:{rel}").stdout


def test_fast_lane_trivial_task_completes_with_program_row(git_env):
    """One model, program checks passing: the task lands on integration with
    an honest 'fast-lane-check' program row — never a fake reviewer verdict."""
    env = git_env
    env["repo"].create_task(_fast_lane_task())
    merger = MergeQueue(env["repo"], env["wt"], Tester(),
                        attempt_manager=env["attempts"])
    report = asyncio.run(_scheduler(env, WriteExecutor(CALC_FIXED), merger=merger)
                         .run_until_idle())
    assert report.outcomes["T7"] == "COMPLETED"
    assert env["repo"].status_of("T7") == S.COMPLETED
    assert "return a + b" in _integration_file(env, "calc.py")
    row = env["repo"].latest_review("T7")
    assert row is not None and row["verdict"] == "PASS"
    assert row["reviewer_model"] == "fast-lane-check"
    assert env["repo"].latest_artifact("T7", "TEST_REPORT") is not None


def test_fast_lane_falls_back_when_program_checks_fail(git_env):
    """The program checks fail: the task falls back to the normal TESTING
    pipeline instead of failing silently — no program row is recorded."""
    env = git_env
    env["repo"].create_task(_fast_lane_task())
    testing = []

    async def on_testing(task_id):
        testing.append(task_id)

    asyncio.run(_scheduler(env, WriteExecutor(CALC_WRONG), on_testing=on_testing)
                .run_until_idle())
    assert env["repo"].status_of("T7") == S.TESTING
    assert testing == ["T7"]
    assert env["repo"].reviews("T7") == []


def test_fast_lane_skipped_for_ineligible_task(git_env):
    """Two owned files: the task is not eligible, so it takes the normal
    pipeline even though the program checks would pass."""
    env = git_env
    env["repo"].create_task(_fast_lane_task(
        owned_files=["calc.py", "tests/test_calc.py"]))
    testing = []

    async def on_testing(task_id):
        testing.append(task_id)

    asyncio.run(_scheduler(env, WriteExecutor(CALC_FIXED), on_testing=on_testing)
                .run_until_idle())
    assert env["repo"].status_of("T7") == S.TESTING
    assert testing == ["T7"]
    assert env["repo"].reviews("T7") == []
