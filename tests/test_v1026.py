"""v10.26: systemic fixes for the T070/T071 failure modes.

T070: a test task guessed the return shape of code it could not see, and the
rework loop kept re-dispatching the same underspecified task. T071: the
pipeline's own acceptance run created a data file that the Reviewer's Git
preflight then flagged as outside scope.
"""
from pathlib import Path

from ai_dev_team.agents.prompts import ARCHITECT_SYSTEM
from ai_dev_team.attempts import AttemptManager
from ai_dev_team.baseline import GitBaselineManager
from ai_dev_team.contract import RequirementContract
from ai_dev_team.contract_verifier import ContractVerifier
from ai_dev_team.domain import TaskSpec, TaskStatus, allowed_files
from ai_dev_team.executors.direct import build_direct_prompt
from ai_dev_team.executors.opencode import build_prompt
from ai_dev_team.failures import FailureType
from ai_dev_team.gates import git_state
from ai_dev_team.reviewer import Reviewer
from ai_dev_team.store.reviews import failure_signature
from ai_dev_team.tester import CommandResult, TestReport
from ai_dev_team.worktrees import WorktreeManager, git

# ---------------------------------------------------------------- item 1

def test_task_spec_includes_dependency_files_as_reference(repo):
    repo.create_task(TaskSpec(
        id="impl", project_id="p1", title="impl", description="x",
        acceptance_criteria=["ok"], owned_files=["calc_demo.py"]))
    repo.create_task(TaskSpec(
        id="test", project_id="p1", title="test", description="x",
        acceptance_criteria=["ok"], owned_files=["tests/test_history.py"],
        dependencies=["impl"]))
    spec = repo.task_spec("test")
    assert spec.reference_files == ["calc_demo.py"]
    # The task's own files are never its reference files.
    assert "tests/test_history.py" not in spec.reference_files


def _reference_task(tmp_path: Path) -> tuple[TaskSpec, Path]:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "calc_demo.py").write_text(
        "class History:\n"
        "    def last(self, n):\n"
        "        return [(op, p, r, t) for op, p, r, t in self._records[-n:]]\n",
        encoding="utf-8")
    task = TaskSpec(
        id="T070", project_id="p1", title="test history", description="x",
        acceptance_criteria=["pytest passes"],
        owned_files=["tests/test_history.py"],
        reference_files=["calc_demo.py"])
    return task, ws


def test_direct_prompt_shows_reference_as_read_only(tmp_path):
    task, ws = _reference_task(tmp_path)
    prompt = build_direct_prompt(task, [], ws)
    assert "read-only reference" in prompt
    assert "def last" in prompt
    assert "- tests/test_history.py" in prompt
    # Never listed as a changeable file (the reference header is not a list item).
    assert not any(ln.strip() == "- calc_demo.py" for ln in prompt.splitlines())


def test_agent_prompt_shows_reference_as_read_only(tmp_path):
    task, ws = _reference_task(tmp_path)
    prompt = build_prompt(task, [], ws)
    assert "read-only reference" in prompt
    assert "def last" in prompt
    assert not any(ln.strip() == "- calc_demo.py" for ln in prompt.splitlines())


def test_architect_prompt_requires_observable_contract():
    assert "observable contract" in ARCHITECT_SYSTEM
    assert "return type and shape" in ARCHITECT_SYSTEM


# ---------------------------------------------------------------- item 2

PYTEST_OUTPUT = """\
=========================== FAILURES ===========================
_________________________ test_add_record __________________________
tests/test_history.py:33: in test_add_record
>       assert hist2.last(2) == ["first", "second"]
E       AssertionError: assert [('first', '', '', '2024-01-01T00:00:00')] == ['first', 'second']
E         At index 0 diff: ('first', '', '', '2024-01-01T00:00:00') != 'first'
=================== short test summary info ===================
FAILED tests/test_history.py::test_add_record - AssertionError: assert [('first'...
1 failed, 1 passed in 0.04s
"""


def _report(output: str) -> TestReport:
    return TestReport(passed=False, commands=[
        CommandResult(command=["python", "-m", "pytest", "-q", "tests/test_history.py"],
                      exit_code=1, duration_s=0.1, output_tail=output)])


def test_failures_include_assertion_diff_and_authority():
    failures = _report(PYTEST_OUTPUT).failures()
    assert len(failures) == 1
    assert "At index 0 diff" in failures[0]
    assert "判断口径" in failures[0]
    assert "以已合入的实现为准" in failures[0]


def test_failures_without_assertion_carry_no_authority_note():
    failures = _report("ModuleNotFoundError: No module named 'foo'\n").failures()
    assert "判断口径" not in failures[0]


def test_prompts_allow_correcting_a_wrong_test_expectation(tmp_path):
    task, ws = _reference_task(tmp_path)
    assert "correcting a test expectation" in build_direct_prompt(task, [], ws)
    assert "correcting a test expectation" in build_prompt(task, [], ws)


# ---------------------------------------------------------------- item 3

def _git_repo(tmp_path: Path) -> Path:
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-b", "main")
    (origin / "calc_demo.py").write_text("def add(a, b):\n    return a + b\n",
                                         encoding="utf-8")
    git(origin, "add", "-A")
    git(origin, "commit", "-m", "base")
    git(origin, "checkout", "-b", "aidt/p1/integration")
    git(origin, "checkout", "main")
    return origin


def test_retry_carries_forward_previous_attempt_files(repo, tmp_path):
    origin = _git_repo(tmp_path)
    repo.create_task(TaskSpec(
        id="b", project_id="p1", title="b", description="x",
        acceptance_criteria=["ok"], owned_files=["calc_demo.py"]))
    wt = WorktreeManager(origin, "p1")
    attempts = AttemptManager(repo, wt, GitBaselineManager(repo, origin, "p1"))
    a1 = attempts.begin(attempts.open("b"))
    (a1.worktree_path / "calc_demo.py").write_text("def add(a, b):\n    return a + b\n\ndef percent(p, w):\n    return p / w * 100\n",
                                                  encoding="utf-8")
    (a1.worktree_path / "untracked.txt").write_text("not owned", encoding="utf-8")
    attempts.finish(a1, status="FAILED",
                    failure_type=FailureType.IMPLEMENTATION_ERROR.value)
    a2 = attempts.open("b", reason="retry:implementation_error")
    assert a2.attempt_no == 2
    # The previous attempt's version of the owned file is the new starting point.
    assert "def percent" in (a2.worktree_path / "calc_demo.py").read_text()
    # Files outside the task's ownership are never carried forward.
    assert not (a2.worktree_path / "untracked.txt").exists()


# ------------------------------------------------------------- items 4 + 5

FAIL_A = [("Test command `python -m pytest -q tests/test_history.py` failed (exit 1). "
          "Last output:\nFAILED tests/test_history.py::test_add_record - AssertionError")]
FAIL_A_AGAIN = [("Test command `python -m pytest -q tests/test_history.py` failed (exit 1). "
                "Last output:\nFAILED tests/test_history.py::test_add_record - AssertionError")]
FAIL_B = [("Test command `python -m pytest -q tests/test_history.py` failed (exit 1). "
          "Last output:\nFAILED tests/test_history.py::test_clear - AssertionError")]


def test_failure_signature_stable_across_attempts():
    assert failure_signature(FAIL_A) == failure_signature(FAIL_A_AGAIN)
    assert failure_signature(FAIL_A) != failure_signature(FAIL_B)
    assert failure_signature(["untracked files outside owned files: calc_history.json"]) \
        == failure_signature(["untracked files outside owned files: calc_history.json"])


def _drive_to_testing(repo, task_id: str):
    steps = [TaskStatus.READY, TaskStatus.ASSIGNED, TaskStatus.RUNNING,
             TaskStatus.TESTING]
    current = repo.status_of(task_id)
    if current in steps:
        steps = steps[steps.index(current) + 1:]
    for st in steps:
        repo.transition(task_id, st)


def test_repeat_failure_escalates_to_blocked(repo):
    repo.create_task(TaskSpec(
        id="T1", project_id="p1", title="t", description="x",
        acceptance_criteria=["ok"], owned_files=["tests/test_history.py"],
        max_retries=3))
    _drive_to_testing(repo, "T1")
    assert repo.fail_tests("T1", FAIL_A) is TaskStatus.READY
    _drive_to_testing(repo, "T1")
    assert repo.fail_tests("T1", FAIL_A_AGAIN) is TaskStatus.BLOCKED
    assert repo.get_task("T1")["last_error"].startswith("需裁决")


def test_different_failure_still_requeues(repo):
    repo.create_task(TaskSpec(
        id="T2", project_id="p1", title="t", description="x",
        acceptance_criteria=["ok"], owned_files=["tests/test_history.py"],
        max_retries=3))
    _drive_to_testing(repo, "T2")
    assert repo.fail_tests("T2", FAIL_A) is TaskStatus.READY
    _drive_to_testing(repo, "T2")
    assert repo.fail_tests("T2", FAIL_B) is TaskStatus.READY


# ------------------------------------------------------------- items 6 + 7

def test_git_state_excludes_pipeline_created_files(tmp_path):
    origin = _git_repo(tmp_path)
    (origin / "calc_history.json").write_text("{}", encoding="utf-8")
    (origin / "stray.txt").write_text("stray", encoding="utf-8")
    state = git_state(origin, owned_files=["calc_demo.py"],
                      exclude={"calc_history.json"})
    assert "calc_history.json" in state["untracked"]
    assert state["outside_scope"] == ["stray.txt"]


def test_preflight_git_excuses_pipeline_created(tmp_path, config_path):
    origin = _git_repo(tmp_path)
    (origin / "calc_history.json").write_text("{}", encoding="utf-8")
    task = TaskSpec(id="T", project_id="p1", title="t", description="x",
                    acceptance_criteria=["ok"], owned_files=["calc_demo.py"])
    check = Reviewer(config_path).preflight_git(
        origin, task, pipeline_created={"calc_history.json"})
    assert check["passed"], check["problems"]


def test_preflight_git_names_three_remedies(tmp_path, config_path):
    origin = _git_repo(tmp_path)
    (origin / "calc_history.json").write_text("{}", encoding="utf-8")
    task = TaskSpec(id="T", project_id="p1", title="t", description="x",
                    acceptance_criteria=["ok"], owned_files=["calc_demo.py"])
    check = Reviewer(config_path).preflight_git(origin, task)
    assert not check["passed"]
    problem = check["problems"][0]
    assert "three ways" in problem
    assert ".gitignore" in problem
    assert "does NOT work" in problem  # deleting alone never fixes it


def test_latest_artifact_round_trip(repo):
    assert repo.latest_artifact("T1", "TEST_GATE_GIT_STATE") is None
    repo.create_task(TaskSpec(id="T1", project_id="p1", title="t", description="x",
                              acceptance_criteria=["ok"]))
    repo.add_artifact("T1", "TEST_GATE_GIT_STATE",
                      {"untracked_before_test": ["a.txt"]})
    assert repo.latest_artifact("T1", "TEST_GATE_GIT_STATE")["metadata"] == {
        "untracked_before_test": ["a.txt"]}


# ---------------------------------------------------------------- item 8

def test_gitignore_is_allowed_but_not_required(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "calc_demo.py").write_text("def add(a, b):\n    return a + b\n",
                                     encoding="utf-8")
    task = TaskSpec(id="T", project_id="p1", title="t", description="x",
                    acceptance_criteria=["ok"], owned_files=["calc_demo.py"])
    assert ".gitignore" in allowed_files(task)
    contract = RequirementContract(request="x", artifacts=["calc_demo.py"],
                                   symbols={}, constraints=[])
    report = ContractVerifier().verify_task(ws, task, contract)
    assert report.passed, report.model_dump()  # no .gitignore in the repo: fine
    # A diff that only adds .gitignore is inside the allowed scope.
    report = ContractVerifier().verify_task(
        ws, task, contract, diff_files=["calc_demo.py", ".gitignore"])
    assert report.passed, report.model_dump()
    report = ContractVerifier().verify_task(
        ws, task, contract, diff_files=["calc_demo.py", "stray.txt"])
    assert not report.passed
    detail = next(c.detail for c in report.checks if c.name == "changed-files-scope")
    assert ".gitignore" in detail  # the remedy names it


def test_preflight_git_does_not_flag_new_gitignore(tmp_path, config_path):
    origin = _git_repo(tmp_path)
    (origin / ".gitignore").write_text("calc_history.json\n", encoding="utf-8")
    task = TaskSpec(id="T", project_id="p1", title="t", description="x",
                    acceptance_criteria=["ok"], owned_files=["calc_demo.py"])
    check = Reviewer(config_path).preflight_git(origin, task)
    assert check["passed"], check["problems"]
