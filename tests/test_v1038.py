"""v10.38: reviewer sees existing tests; verification work lands.

Part 1 — the Reviewer judges a task's diff in isolation, so it kept
demanding tests that already existed in the base (T096, attempts 1-2:
percent/history/CLI coverage was all there; the diff only touched
calc_demo.py). The review prompt now carries an inventory of the tests
that already exist for the task's scope, with pass/fail, so the Reviewer
can IDENTIFY an existing test instead of demanding a new one.

Part 2 — a verification/obsolete completion finished with "nothing
merged", so files a task legitimately produced (T092's
tests/test_integration_validation.py) were stranded on a dead branch.
Such completions now route through the same merge queue.
"""
import asyncio
import sys

import pytest

from ai_dev_team.attempts import AttemptManager
from ai_dev_team.baseline import GitBaselineManager
from ai_dev_team.domain import TaskSpec
from ai_dev_team.domain import TaskStatus as S
from ai_dev_team.executors import DryRunExecutor
from ai_dev_team.gates import IntegrationGate, IntegrationManager
from ai_dev_team.gitdiff import DiffBundle, FileChange
from ai_dev_team.merger import MergeQueue, find_unmerged_source
from ai_dev_team.reviewer import build_input, render_prompt
from ai_dev_team.reviewer import test_inventory as collect_inventory
from ai_dev_team.scheduler import DurableScheduler, WorkerSpec
from ai_dev_team.tester import CommandResult, Tester, TestReport
from ai_dev_team.worktrees import GitError, WorktreeManager, git

# Minimal calc_demo (same behaviour as the v10.36 T092 fixture).
CALC_DEMO = '''"""Minimal calc_demo for the v10.38 T096 fixture: percent, History, CLI."""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

HISTORY_PATH = Path(__file__).with_name("calc_history.json")


def percent(part, whole):
    if whole == 0:
        raise ValueError("分母不能为 0")
    return part / whole * 100


class History:
    def __init__(self, path=None):
        self.path = Path(path) if path else HISTORY_PATH
        self._records = self._load()

    def _load(self):
        if not self.path.exists():
            return []
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _save(self):
        self.path.write_text(json.dumps(self._records), encoding="utf-8")

    def add_record(self, operation, params, value):
        record = [operation, list(params), value,
                  datetime.now(timezone.utc).isoformat()]
        self._records.append(record)
        self._save()
        return record

    def last(self, n=5):
        return self._records[-n:]

    def clear(self):
        self._records = []
        self._save()


_history = History()


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv == ["--history"]:
        for op, params, value, _ts in _history.last(5):
            print(f"{op} {tuple(params)} = {value}")
        return 0
    if len(argv) == 3 and argv[0] == "percent":
        value = percent(float(argv[1]), float(argv[2]))
        _history.add_record("percent", [float(argv[1]), float(argv[2])], value)
        print(value)
        return 0
    print("usage: calc_demo percent <part> <whole> | calc_demo --history",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
'''

CONFTEST = ("import sys\nfrom pathlib import Path\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parent))\n")

TEST_PERCENT = '''import pytest

from calc_demo import percent


class TestPercentNormal:
    @pytest.mark.parametrize("part,whole,expected", [
        (25, 200, 12.5), (1, 4, 25.0), (0, 5, 0.0),
        (-1, 2, -50.0), (1, 2, 50.0)])
    def test_returns_float(self, part, whole, expected):
        value = percent(part, whole)
        assert value == expected
        assert isinstance(value, float)


class TestPercentZeroDenominator:
    def test_zero_whole_raises_value_error(self):
        with pytest.raises(ValueError, match="分母"):
            percent(10, 0)


class TestPercentNegativeInputs:
    def test_negative_part(self):
        assert percent(-1, 2) == -50.0

    def test_negative_whole(self):
        assert percent(1, -2) == -50.0
'''

TEST_HISTORY = '''import json

from calc_demo import History


class TestHistoryAddRecord:
    def test_add_record_stores_correct_tuple(self, tmp_path):
        history = History(tmp_path / "history.json")
        record = history.add_record("percent", [25, 200], 12.5)
        assert record[0] == "percent"
        assert record[1] == [25, 200]
        assert record[2] == 12.5
        assert isinstance(record[3], str) and record[3]

    def test_add_record_persists_immediately(self, tmp_path):
        path = tmp_path / "history.json"
        History(path).add_record("percent", [25, 200], 12.5)
        saved = json.loads(path.read_text(encoding="utf-8"))
        assert saved[0][0] == "percent" and saved[0][1] == [25, 200]
        assert saved[0][2] == 12.5 and isinstance(saved[0][3], str)


class TestHistoryClear:
    def test_clear_empties_history(self, tmp_path):
        history = History(tmp_path / "history.json")
        history.add_record("percent", [25, 200], 12.5)
        history.clear()
        assert history._records == []

    def test_clear_persists_empty_history(self, tmp_path):
        path = tmp_path / "history.json"
        history = History(path)
        history.add_record("percent", [25, 200], 12.5)
        history.clear()
        assert json.loads(path.read_text(encoding="utf-8")) == []
'''

TEST_CLI = '''"""CLI tests run a copied calc_demo.py, so the history lands in tmp_path."""
import json
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _copy(tmp_path):
    shutil.copy2(PROJECT_ROOT / "calc_demo.py", tmp_path / "calc_demo.py")


def test_percent_appends_record_to_temporary_history(tmp_path):
    _copy(tmp_path)
    run = subprocess.run([sys.executable, "-m", "calc_demo", "percent", "25", "200"],
                         cwd=tmp_path, capture_output=True, text=True, check=False)
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == "12.5"
    saved = json.loads((tmp_path / "calc_history.json").read_text(encoding="utf-8"))
    assert saved[0][0] == "percent" and saved[0][1] == [25.0, 200.0]
    assert saved[0][2] == 12.5


def test_history_prints_recorded_operation(tmp_path):
    _copy(tmp_path)
    subprocess.run([sys.executable, "-m", "calc_demo", "percent", "25", "200"],
                   cwd=tmp_path, capture_output=True, text=True, check=True)
    history = subprocess.run([sys.executable, "-m", "calc_demo", "--history"],
                             cwd=tmp_path, capture_output=True, text=True, check=False)
    assert history.returncode == 0, history.stderr
    assert "percent (25.0, 200.0) = 12.5" in history.stdout
    assert len(history.stdout.strip().splitlines()) <= 5
'''

# A validation test a verification task wrote but never merged (the T092 loss).
STRANDED_TEST = '''"""Stranded validation test: written by a verification task, never merged."""
from calc_demo import percent


def test_stranded_percent():
    assert percent(25, 200) == 12.5
'''


@pytest.fixture
def t096_ws(tmp_path):
    """The T096 shape: base already holds the three test classes; the task's
    diff touches only calc_demo.py (+2 lines)."""
    ws = tmp_path / "calc-demo"
    (ws / "tests").mkdir(parents=True)
    (ws / "calc_demo.py").write_text(CALC_DEMO, encoding="utf-8")
    (ws / "conftest.py").write_text(CONFTEST, encoding="utf-8")
    (ws / "tests" / "test_percent.py").write_text(TEST_PERCENT, encoding="utf-8")
    (ws / "tests" / "test_history.py").write_text(TEST_HISTORY, encoding="utf-8")
    (ws / "tests" / "test_cli.py").write_text(TEST_CLI, encoding="utf-8")
    return ws


def t096_task():
    return TaskSpec(
        id="calc-demo:T096", project_id="calc-demo",
        title="补全 calc_demo.py 的百分比、历史与命令行行为",
        description="percent returns a float; History records operations; CLI works",
        acceptance_criteria=[
            ("percent returns a float, zero denominator raises ValueError with "
             "'分母不能为 0', negative inputs work"),
            ("add_record stores operation name, parameters, result and timestamp; "
             "'clear' clears and persists the history"),
            ("the percent CLI invocation records the operation and '--history' "
             "prints the most recent five records"),
        ],
        owned_files=["calc_demo.py"],
        contract_refs=["calc_demo.py"],
    )


def t096_diff():
    """T096's own change: two lines in calc_demo.py, no tests in the diff."""
    patch = ("diff --git a/calc_demo.py b/calc_demo.py\n"
             "--- a/calc_demo.py\n+++ b/calc_demo.py\n"
             "@@ -40,6 +40,8 @@ def percent(part, whole):\n"
             "     if whole == 0:\n         raise ValueError(\"分母不能为 0\")\n"
             "     return part / whole * 100\n+\n+\n"
             "# percent returns a float; see tests/test_percent.py\n")
    return DiffBundle(base_ref="main", head_sha="x", files=[
        FileChange(path="calc_demo.py", status="M", added=2, removed=0)],
        patch=patch)


@pytest.fixture
def t096_prompt(t096_ws):
    """Render the review prompt exactly as the pipeline does after v10.38."""
    report = Tester().run_checks(t096_ws)
    assert report.passed, report.summary()
    inp = build_input(t096_task(), [], t096_diff(), report, workspace=t096_ws)
    return render_prompt(inp)


# ------------------------------------------------------------------ Part 1


def test_t096_prompt_contains_inventory_section(t096_prompt):
    assert "## Existing tests (already in the codebase" in t096_prompt
    assert "PASS tests/test_percent.py::TestPercentZeroDenominator::" \
           "test_zero_whole_raises_value_error" in t096_prompt


def test_t096_loop_regression_prompt_names_covering_tests(t096_prompt):
    """The T096 loop, named: a reviewer reading this prompt has no basis to
    demand 'add or identify tests' for any of the three demands, because each
    is matched to a named, passing test that already exists."""
    # Demand 1: percent returns a float, zero denominator raises, negatives work.
    assert ("PASS tests/test_percent.py::TestPercentNormal::"
            "test_returns_float[25-200-12.5]" in t096_prompt)
    assert ("PASS tests/test_percent.py::TestPercentZeroDenominator::"
            "test_zero_whole_raises_value_error" in t096_prompt)
    assert ("PASS tests/test_percent.py::TestPercentNegativeInputs::"
            "test_negative_part" in t096_prompt)
    assert ("PASS tests/test_percent.py::TestPercentNegativeInputs::"
            "test_negative_whole" in t096_prompt)
    # Demand 2: add_record stores the four fields and persists; clear persists.
    assert ("PASS tests/test_history.py::TestHistoryAddRecord::"
            "test_add_record_stores_correct_tuple" in t096_prompt)
    assert ("PASS tests/test_history.py::TestHistoryAddRecord::"
            "test_add_record_persists_immediately" in t096_prompt)
    assert ("PASS tests/test_history.py::TestHistoryClear::"
            "test_clear_empties_history" in t096_prompt)
    assert ("PASS tests/test_history.py::TestHistoryClear::"
            "test_clear_persists_empty_history" in t096_prompt)
    # Demand 3: the CLI records the operation and --history prints it.
    assert ("PASS tests/test_cli.py::"
            "test_percent_appends_record_to_temporary_history" in t096_prompt)
    assert ("PASS tests/test_cli.py::"
            "test_history_prints_recorded_operation" in t096_prompt)
    # And the prompt tells the reviewer to identify those tests, not re-demand.
    assert "identify that test" in t096_prompt


def _mini_ws(tmp_path, files):
    ws = tmp_path / "ws"
    ws.mkdir()
    for rel, text in files.items():
        target = ws / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return ws


def _report(exit_code, tail="", command=None):
    return TestReport(passed=exit_code == 0, commands=[
        CommandResult(command=command or [sys.executable, "-m", "pytest", "-q"],
                      exit_code=exit_code, duration_s=0.1, output_tail=tail)])


def test_inventory_passing_run_marks_all_pass(tmp_path):
    ws = _mini_ws(tmp_path, {"tests/test_a.py":
                             "def test_one():\n    assert True\n\n\n"
                             "def test_two():\n    assert True\n"})
    inv = collect_inventory(ws, _report(0))
    assert "PASS tests/test_a.py::test_one" in inv
    assert "PASS tests/test_a.py::test_two" in inv


def test_inventory_failing_run_marks_only_failed(tmp_path):
    ws = _mini_ws(tmp_path, {"tests/test_a.py":
                             "def test_one():\n    assert True\n\n\n"
                             "def test_two():\n    assert True\n"})
    inv = collect_inventory(ws, _report(1, "FAILED tests/test_a.py::test_one - assert False"))
    assert "FAIL tests/test_a.py::test_one" in inv
    assert "PASS tests/test_a.py::test_two" in inv


def test_inventory_unknown_exit_marks_question(tmp_path):
    ws = _mini_ws(tmp_path, {"tests/test_a.py": "def test_one():\n    assert True\n"})
    inv = collect_inventory(ws, _report(2, "ERROR: collection failed"))
    assert "? tests/test_a.py::test_one" in inv


def test_inventory_empty_without_pytest_commands(tmp_path):
    ws = _mini_ws(tmp_path, {"tests/test_a.py": "def test_one():\n    assert True\n"})
    assert collect_inventory(ws, TestReport(passed=True, commands=[])) == ""
    assert collect_inventory(ws, _report(0, command=["python", "-m", "calc_demo",
                                                   "percent", "25", "200"])) == ""


def test_inventory_collect_failure_is_empty_not_an_error(tmp_path):
    ws = _mini_ws(tmp_path, {"tests/test_broken.py": "def broken(:\n    pass\n"})
    assert collect_inventory(ws, _report(0)) == ""


def test_inventory_caps_long_lists(tmp_path):
    body = "\n".join(f"def test_n{i}():\n    assert True" for i in range(160))
    ws = _mini_ws(tmp_path, {"tests/test_many.py": body})
    inv = collect_inventory(ws, _report(0))
    assert "(... and 10 more tests)" in inv
    assert inv.count("\nPASS ") + 1 == 150


def test_inventory_truncates_long_ids(tmp_path):
    long_names = "\n".join(
        f"def test_{'x' * 100}_{i}():\n    assert True" for i in range(70))
    ws = _mini_ws(tmp_path, {"tests/test_long.py": long_names})
    inv = collect_inventory(ws, _report(0))
    assert "(... truncated)" in inv
    assert inv.count("PASS ") < 70
    # No half-printed ID: every listed line is a complete "PASS <id>".
    assert all(line.startswith("PASS tests/test_long.py::test_")
               for line in inv.splitlines() if line.startswith("PASS "))


def test_build_input_without_workspace_has_no_inventory(t096_ws):
    report = Tester().run_checks(t096_ws)
    assert report.passed, report.summary()
    inp = build_input(t096_task(), [], t096_diff(), report)
    assert inp.test_inventory == ""
    assert "Existing tests" not in render_prompt(inp)


# ------------------------------------------------------------------ Part 2


@pytest.fixture
def git_env(tmp_path, repo):
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-b", "main")
    git(origin, "config", "user.email", "t@e.com")
    git(origin, "config", "user.name", "T")
    (origin / "calc_demo.py").write_text(CALC_DEMO, encoding="utf-8")
    (origin / "conftest.py").write_text(CONFTEST, encoding="utf-8")
    (origin / "tests").mkdir()
    (origin / "tests" / "test_percent.py").write_text(TEST_PERCENT, encoding="utf-8")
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


def _claim(repo, task_id, worker="developer-a"):
    repo.promote_ready("p1")
    claim = repo.claim_next(worker, "model", 900, project_id="p1")
    assert claim is not None and claim.task.id == task_id
    repo.mark_running(claim)
    return claim


def _pass_review_and_report(repo, task_id):
    """A PASS review row plus a passing TEST_REPORT, as the pipeline leaves."""
    with repo.db.transaction() as conn:
        conn.execute(
            """INSERT INTO reviews(id,task_id,execution_id,verdict,score,reviewer_model,
               findings_json,required_fixes_json) VALUES(?,?,?,?,?,?,?,?)""",
            ("rev-" + task_id, task_id, None, "PASS", 90, "reviewer-model",
             "[]", "[]"))
    repo.add_artifact(task_id, "TEST_REPORT", TestReport(
        passed=True, commands=[CommandResult(
            command=[sys.executable, "-m", "pytest", "-q"], exit_code=0,
            duration_s=0.1, output_tail="1 passed")]).model_dump())


def _show(env, ref_path):
    return git(env["origin"], "show", ref_path).stdout


def _integration_file(env, rel):
    return _show(env, f"{env['wt'].integration_branch}:{rel}")


# ------------------------------------------------------- find_unmerged_source


def test_find_unmerged_source_new_test_file(git_env):
    env = git_env
    env["repo"].create_task(TaskSpec(
        id="T1", project_id="p1", title="t", description="d",
        acceptance_criteria=["ok"], owned_files=["tests/test_stranded.py"]))
    attempt = env["attempts"].open("T1")
    (attempt.worktree_path / "tests").mkdir(exist_ok=True)
    (attempt.worktree_path / "tests" / "test_stranded.py").write_text(STRANDED_TEST)
    src = find_unmerged_source(env["wt"], env["attempts"], "T1",
                               ["tests/test_stranded.py"])
    assert src is not None
    assert src[0] == attempt.worktree_path and src[1] == attempt.branch_name
    assert src[2].id == attempt.id


def test_find_unmerged_source_ignores_pipeline_history_file(git_env):
    """calc_history.json is pipeline-created, not owned, not under tests/:
    it must never count as unmerged work."""
    env = git_env
    env["repo"].create_task(TaskSpec(
        id="T1", project_id="p1", title="t", description="d",
        acceptance_criteria=["ok"], owned_files=["calc_demo.py"]))
    attempt = env["attempts"].open("T1")
    (attempt.worktree_path / "calc_history.json").write_text("[]")
    assert find_unmerged_source(env["wt"], env["attempts"], "T1",
                                ["calc_demo.py"]) is None


def test_find_unmerged_source_none_when_content_matches_integration(git_env):
    env = git_env
    env["repo"].create_task(TaskSpec(
        id="T1", project_id="p1", title="t", description="d",
        acceptance_criteria=["ok"], owned_files=["tests/test_stranded.py"]))
    attempt = env["attempts"].open("T1")
    (attempt.worktree_path / "tests").mkdir(exist_ok=True)
    (attempt.worktree_path / "tests" / "test_stranded.py").write_text(STRANDED_TEST)
    integ = env["wt"].ensure_integration()
    (integ / "tests" / "test_stranded.py").write_text(STRANDED_TEST)
    git(integ, "add", "-A")
    git(integ, "commit", "-m", "same content already on integration")
    assert find_unmerged_source(env["wt"], env["attempts"], "T1",
                                ["tests/test_stranded.py"]) is None


def test_find_unmerged_source_legacy_worktree(git_env):
    """Verification tasks have no attempt; their file sits in the legacy
    task worktree (the T092 shape)."""
    env = git_env
    env["repo"].create_task(TaskSpec(
        id="T1", project_id="p1", title="t", description="d",
        acceptance_criteria=["ok"], owned_files=["tests/test_stranded.py"]))
    legacy = env["wt"].ensure_task("T1")
    (legacy / "tests").mkdir(exist_ok=True)
    (legacy / "tests" / "test_stranded.py").write_text(STRANDED_TEST)
    src = find_unmerged_source(env["wt"], env["attempts"], "T1",
                               ["tests/test_stranded.py"])
    assert src is not None
    assert src[0] == legacy and src[1] == env["wt"].branch_for("T1")
    assert src[2] is None


# ------------------------------------------------------- store: merge_queued


def test_complete_obsolete_merge_queued(repo, tmp_path):
    repo.create_task(TaskSpec(id="x", project_id="p1", title="t", description="d",
                              acceptance_criteria=["ok"]))
    claim = _claim(repo, "x")
    assert repo.complete_obsolete(claim, "already done", merge_queued=True) \
        == S.MERGE_QUEUED
    assert repo.status_of("x") == S.MERGE_QUEUED
    row = repo.latest_review("x")
    assert row is not None and row["verdict"] == "PASS"
    assert row["reviewer_model"] == "obsolete-check"


def test_complete_obsolete_default_still_completes(repo, tmp_path):
    repo.create_task(TaskSpec(id="x", project_id="p1", title="t", description="d",
                              acceptance_criteria=["ok"]))
    claim = _claim(repo, "x")
    assert repo.complete_obsolete(claim, "already done") == S.COMPLETED
    assert repo.status_of("x") == S.COMPLETED


def test_complete_verification_merge_queued(repo, tmp_path):
    repo.create_task(TaskSpec(id="x", project_id="p1", title="t", description="d",
                              acceptance_criteria=["ok"]))
    claim = _claim(repo, "x")
    assert repo.complete_verification(claim, merge_queued=True) == S.MERGE_QUEUED
    assert repo.status_of("x") == S.MERGE_QUEUED
    row = repo.latest_review("x")
    assert row is not None and row["verdict"] == "PASS"
    assert row["reviewer_model"] == "verification-check"


# ------------------------------------------------------- merge queue: source


def test_merge_queue_with_explicit_source_lands_new_test_file(git_env):
    env = git_env
    env["repo"].create_task(TaskSpec(
        id="T2", project_id="p1", title="t", description="d",
        acceptance_criteria=["ok"], owned_files=["tests/test_stranded.py"]))
    attempt = env["attempts"].open("T2")
    (attempt.worktree_path / "tests").mkdir(exist_ok=True)
    (attempt.worktree_path / "tests" / "test_stranded.py").write_text(STRANDED_TEST)
    _pass_review_and_report(env["repo"], "T2")
    with env["repo"].db.transaction() as conn:
        conn.execute("UPDATE tasks SET status='MERGE_QUEUED' WHERE id='T2'")
    mq = MergeQueue(env["repo"], env["wt"], Tester(), attempt_manager=env["attempts"])
    status = mq.process("T2", source=(attempt.worktree_path, attempt.branch_name,
                                      attempt))
    assert status == S.COMPLETED
    assert env["repo"].status_of("T2") == S.COMPLETED
    assert "def test_stranded_percent" in _integration_file(env, "tests/test_stranded.py")
    assert len(IntegrationManager(env["repo"]).history("p1")) == 1


def test_merge_conflict_is_not_forced_and_is_recorded(git_env):
    env = git_env
    integ = env["wt"].ensure_integration()
    (integ / "tests" / "test_shared.py").write_text(
        "def test_shared():\n    assert 1 == 1\n")
    git(integ, "add", "-A")
    git(integ, "commit", "-m", "base shared test")
    env["repo"].create_task(TaskSpec(
        id="T3", project_id="p1", title="t", description="d",
        acceptance_criteria=["ok"], owned_files=["tests/test_shared.py"]))
    attempt = env["attempts"].open("T3")
    (attempt.worktree_path / "tests" / "test_shared.py").write_text(
        "def test_shared():\n    assert 1 == 1\n\n\ndef test_attempt_side():\n    assert 2 == 2\n")
    # Integration moves the same file the other way, after the attempt branched.
    (integ / "tests" / "test_shared.py").write_text(
        "def test_shared():\n    assert 1 == 1\n\n\ndef test_integration_side():\n    assert 3 == 3\n")
    git(integ, "add", "-A")
    git(integ, "commit", "-m", "integration side")
    _pass_review_and_report(env["repo"], "T3")
    with env["repo"].db.transaction() as conn:
        conn.execute("UPDATE tasks SET status='MERGE_QUEUED' WHERE id='T3'")
    before = git(env["origin"], "rev-parse",
                 env["wt"].integration_branch).stdout.strip()
    mq = MergeQueue(env["repo"], env["wt"], Tester(), attempt_manager=env["attempts"])
    status = mq.process("T3", source=(attempt.worktree_path, attempt.branch_name,
                                      attempt))
    # Not force-merged: the conflict is recorded in the rework notes and the
    # task is requeued (READY) for the Developer to resolve it.
    assert status == S.READY
    assert env["repo"].status_of("T3") == S.READY
    assert git(env["origin"], "rev-parse",
               env["wt"].integration_branch).stdout.strip() == before
    content = _integration_file(env, "tests/test_shared.py")
    assert "test_integration_side" in content
    assert "test_attempt_side" not in content
    assert len(IntegrationManager(env["repo"]).history("p1")) == 0
    notes = env["repo"].rework_notes("T3")
    assert any("test_shared.py" in note and "conflict" in note.lower()
               for note in notes)


# ------------------------------------------------------- gate: obsolete evidence


def test_integration_gate_accepts_obsolete_check_without_test_report(git_env):
    """An obsolete completion never ran the test commands, so there is no
    TEST_REPORT — the deterministic symbol check recorded as the program
    review row is the evidence, and the post-merge regression still runs."""
    env = git_env
    env["repo"].create_task(TaskSpec(
        id="T4", project_id="p1", title="t", description="d",
        acceptance_criteria=["ok"], owned_files=["tests/test_stranded.py"]))
    claim = _claim(env["repo"], "T4")
    env["repo"].complete_obsolete(claim, "already done")
    diff = DiffBundle(base_ref="main", head_sha="x", files=[
        FileChange(path="tests/test_stranded.py", status="A", added=5, removed=0)],
        patch="+def test_stranded_percent():\n")
    gate = IntegrationGate().evaluate(env["repo"], "T4", diff=diff,
                                      worktrees=env["wt"])
    assert gate.ok, gate.reasons()
    tests_check = next(c for c in gate.checks if c.name == "tests")
    assert tests_check.passed and "obsolete check" in tests_check.detail


def test_integration_gate_still_requires_report_for_reviewed_tasks(git_env):
    env = git_env
    env["repo"].create_task(TaskSpec(
        id="T4", project_id="p1", title="t", description="d",
        acceptance_criteria=["ok"], owned_files=["tests/test_stranded.py"]))
    _pass_review_and_report(env["repo"], "T4")
    # Drop the TEST_REPORT: a normally reviewed task without one must not pass.
    with env["repo"].db.transaction() as conn:
        conn.execute("DELETE FROM artifacts WHERE task_id='T4' AND artifact_type='TEST_REPORT'")
    diff = DiffBundle(base_ref="main", head_sha="x", files=[
        FileChange(path="tests/test_stranded.py", status="A", added=5, removed=0)],
        patch="+def test_stranded_percent():\n")
    gate = IntegrationGate().evaluate(env["repo"], "T4", diff=diff,
                                      worktrees=env["wt"])
    assert not gate.ok
    assert any(c.name == "tests" and not c.passed for c in gate.checks)


# ------------------------------------------------------- scheduler end to end


def _scheduler(env, merger):
    return DurableScheduler(
        env["repo"], DryRunExecutor(),
        [WorkerSpec("developer-a", "deepseek/deepseek-flash")],
        lambda c: env["wt"].ensure_task(c.task.id),
        poll_seconds=0.01, project_id="p1", attempt_manager=env["attempts"],
        on_merge_queued=lambda tid, src: merger(tid, source=src))


def test_obsolete_completion_merges_stranded_file(git_env):
    """The T096 shape end to end: attempt 1 wrote the test, the retry's
    obsolete check fires, the carried-forward file lands on integration."""
    env = git_env
    env["repo"].create_task(TaskSpec(
        id="T5", project_id="p1", title="Add percent coverage",
        description="Add percent coverage for the demo",
        acceptance_criteria=["percent covered"],
        # The task owns the source file (so the obsolete check can fire) and
        # the stranded validation file (so carry-forward brings it along).
        owned_files=["calc_demo.py", "tests/test_stranded.py"],
        required_symbols=["percent"], contract_refs=["calc_demo.py"]))
    first = env["attempts"].open("T5")
    (first.worktree_path / "tests").mkdir(exist_ok=True)
    (first.worktree_path / "tests" / "test_stranded.py").write_text(STRANDED_TEST)
    merger = MergeQueue(env["repo"], env["wt"], Tester(),
                        attempt_manager=env["attempts"])
    report = asyncio.run(_scheduler(env, merger).run_until_idle())
    assert report.outcomes["T5"] == "COMPLETED"
    assert "def test_stranded_percent" in _integration_file(env, "tests/test_stranded.py")


def test_obsolete_completion_without_new_files_is_noop(git_env):
    env = git_env
    env["repo"].create_task(TaskSpec(
        id="T5", project_id="p1", title="Add percent coverage",
        description="Add percent coverage for the demo",
        acceptance_criteria=["percent covered"],
        # The task owns the source file (so the obsolete check can fire) and
        # the stranded validation file (so carry-forward brings it along).
        owned_files=["calc_demo.py", "tests/test_stranded.py"],
        required_symbols=["percent"], contract_refs=["calc_demo.py"]))
    merger = MergeQueue(env["repo"], env["wt"], Tester(),
                        attempt_manager=env["attempts"])
    report = asyncio.run(_scheduler(env, merger).run_until_idle())
    assert report.outcomes["T5"] == "COMPLETED"
    assert env["repo"].status_of("T5") == S.COMPLETED
    assert len(IntegrationManager(env["repo"]).history("p1")) == 0
    with pytest.raises(GitError):
        _integration_file(env, "tests/test_stranded.py")


def test_verification_completion_merges_stranded_file(git_env):
    """The T092 shape end to end: a verification task wrote the validation
    test into the legacy worktree; it lands on integration instead of being
    stranded on a dead branch."""
    env = git_env
    env["repo"].create_task(TaskSpec(
        id="T6", project_id="p1", title="Run integrated validation",
        description="Validate percent, History and the CLI",
        acceptance_criteria=["validation passes"],
        owned_files=["tests/test_integration_validation.py"], contract_refs=[]))
    legacy = env["wt"].ensure_task("T6")
    (legacy / "tests").mkdir(exist_ok=True)
    (legacy / "tests" / "test_integration_validation.py").write_text(STRANDED_TEST)
    merger = MergeQueue(env["repo"], env["wt"], Tester(),
                        attempt_manager=env["attempts"])
    report = asyncio.run(_scheduler(env, merger).run_until_idle())
    assert report.outcomes["T6"] == "COMPLETED"
    assert "def test_stranded_percent" in _integration_file(
        env, "tests/test_integration_validation.py")
