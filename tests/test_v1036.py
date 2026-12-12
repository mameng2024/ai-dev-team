"""v10.36: the Reviewer sees the evidence it asks for (T092 loop).

T092 was rejected three times with the same demands (pytest result, CLI
12.5 + history output, calc_demo.py source) although the Developer had
already delivered a 228-line integration test asserting exactly those
things: the review input only showed exit codes for passing runs, a
passing contract command contributed no stdout, and calc_demo.py was not
in the task's diff. Each of the three evidence channels is proved here.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from ai_dev_team.contract import RequirementContract
from ai_dev_team.contract_verifier import ContractVerifier
from ai_dev_team.domain import TaskSpec
from ai_dev_team.domain import TaskStatus as S
from ai_dev_team.gitdiff import DiffBundle, FileChange
from ai_dev_team.pipeline import ReviewPipeline
from ai_dev_team.reviewer import (
    Reviewer,
    build_input,
    referenced_source,
    render_prompt,
)
from ai_dev_team.tester import CommandResult, Tester, TestReport

CALC_DEMO = '''"""Minimal calc_demo for the v10.36 T092 fixture: percent, History, CLI."""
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

INTEGRATION_TEST = '''"""Integrated validation: CLI prints 12.5, persists, --history matches last(5)."""
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CALC_DEMO_SOURCE = PROJECT_ROOT / "calc_demo.py"


def load_copied_module(workdir):
    spec = importlib.util.spec_from_file_location(
        "calc_demo_integration_validation", workdir / "calc_demo.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_percent_cli_persists_and_history_matches(tmp_path):
    workdir = tmp_path
    shutil.copy2(CALC_DEMO_SOURCE, workdir / "calc_demo.py")
    run = subprocess.run(
        [sys.executable, "-m", "calc_demo", "percent", "25", "200"],
        cwd=str(workdir), capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == "12.5"
    history_path = workdir / "calc_history.json"
    assert history_path.exists(), "percent operation was not persisted"
    persisted = json.loads(history_path.read_text(encoding="utf-8"))
    assert persisted[-1][0] == "percent" and persisted[-1][2] == 12.5
    module = load_copied_module(workdir)
    records = module.History(path=str(history_path)).last(5)
    assert len(records) == 1 and records[0][2] == 12.5
    history = subprocess.run(
        [sys.executable, "-m", "calc_demo", "--history"],
        cwd=str(workdir), capture_output=True, text=True)
    assert history.returncode == 0, history.stderr
    assert "percent (25.0, 200.0) = 12.5" in history.stdout


def test_percent_zero_denominator_message(tmp_path):
    shutil.copy2(CALC_DEMO_SOURCE, tmp_path / "calc_demo.py")
    module = load_copied_module(tmp_path)
    with pytest.raises(ValueError, match="分母不能为 0"):
        module.percent(10, 0)
'''


@pytest.fixture
def calc_ws(tmp_path):
    ws = tmp_path / "calc-demo"
    (ws / "tests").mkdir(parents=True)
    (ws / "calc_demo.py").write_text(CALC_DEMO, encoding="utf-8")
    (ws / "tests" / "test_integration_validation.py").write_text(
        INTEGRATION_TEST, encoding="utf-8")
    return ws


def t092_contract():
    return RequirementContract(
        request="Run integrated validation for percent, History and the CLI",
        artifacts=["calc_demo.py"],
        symbols={"calc_demo.py": ["percent", "History", "main"]},
        commands=[["python", "-m", "calc_demo", "percent", "25", "200"]],
    )


def t092_task():
    return TaskSpec(
        id="calc-demo:T092", project_id="calc-demo",
        title="Run integrated validation",
        description="Validate percent, History and the CLI end to end",
        acceptance_criteria=[
            "`python -m calc_demo percent 25 200` prints 12.5 and persists the operation",
            "`python -m calc_demo --history` matches History.last(5)",
            "existing symbols in calc_demo.py are preserved",
            "percent rejects a zero denominator with the agreed message",
        ],
        owned_files=["tests/test_integration_validation.py"],
        contract_refs=["calc_demo.py"],
    )


def t092_diff(ws):
    patch = (ws / "tests" / "test_integration_validation.py").read_text(
        encoding="utf-8")
    return DiffBundle(base_ref="main", head_sha="x", files=[
        FileChange(path="tests/test_integration_validation.py", status="A",
                   added=len(patch.splitlines()), removed=0)], patch=patch)


@pytest.fixture
def t092_prompt(calc_ws):
    """Render the review prompt exactly as the pipeline does after v10.36."""
    task, contract = t092_task(), t092_contract()
    diff = t092_diff(calc_ws)
    report = Tester().run_checks(calc_ws)
    assert report.passed, report.summary()
    verifier = ContractVerifier()
    base = verifier.verify_task(calc_ws, task, contract,
                                diff_files=[f.path for f in diff.files])
    assert base.passed, base.failures()
    merged = base.model_dump()
    merged["checks"] = [*merged["checks"],
                        *(c.model_dump() for c in
                          verifier.command_checks(calc_ws, contract))]
    inp = build_input(task, [], diff, report, contract, merged,
                      workspace=calc_ws)
    return render_prompt(inp)


# ---------------------------------------------------------------- summary()


def test_summary_includes_passing_output():
    rep = TestReport(passed=True, commands=[
        CommandResult(command=["python", "-m", "pytest", "-q"], exit_code=0,
                      duration_s=1.2,
                      output_tail="tests/test_x.py .\n5 passed in 1.23s\n")])
    assert "5 passed in 1.23s" in rep.summary()
    assert "exit 0" in rep.summary()


def test_summary_keeps_failure_tail():
    rep = TestReport(passed=False, commands=[
        CommandResult(command=["python", "-m", "pytest", "-q"], exit_code=1,
                      duration_s=1.2,
                      output_tail="FAILED tests/test_x.py::test_y - assert 1 == 2\n")])
    assert "assert 1 == 2" in rep.summary()


# ------------------------------------------------------- contract commands


def test_verify_plan_passing_command_records_stdout(calc_ws):
    contract = RequirementContract(
        request="run the CLI",
        commands=[["python", "-m", "calc_demo", "percent", "25", "200"]])
    report = ContractVerifier().verify_plan(calc_ws, contract)
    assert report.passed
    cmd = [c for c in report.checks if c.kind == "command"]
    assert len(cmd) == 1 and cmd[0].detail == "12.5"


def test_verify_plan_failing_command_keeps_exit_and_tail(calc_ws):
    contract = RequirementContract(
        request="run the CLI",
        commands=[["python", "-m", "calc_demo", "percent", "10", "0"]])
    report = ContractVerifier().verify_plan(calc_ws, contract)
    assert not report.passed
    cmd = next(c for c in report.checks if c.kind == "command")
    assert cmd.detail.startswith("exit 1:")
    assert "ValueError" in cmd.detail and "分母不能为 0" in cmd.detail


# --------------------------------------------------------- referenced source


def test_referenced_source_skips_files_in_the_diff(calc_ws):
    assert referenced_source(calc_ws, t092_contract(), {"calc_demo.py"}) == ""


def test_referenced_source_shows_small_file_whole(calc_ws):
    ref = referenced_source(calc_ws, t092_contract(), set())
    assert "def percent" in ref and "class History" in ref
    assert "分母不能为 0" in ref and "def main" in ref


def test_referenced_source_shows_only_named_bodies_for_big_files(tmp_path):
    big = tmp_path / "big.py"
    filler = "\n".join(f"# filler line {i}" for i in range(250))
    big.write_text(
        f"{filler}\n\ndef target_a(x):\n    return x + 1\n\n\n"
        "def unrelated(y):\n    return y * 2\n\n\n"
        "class Widget:\n    def render(self):\n        return 'w'\n",
        encoding="utf-8")
    contract = RequirementContract(
        request="x", artifacts=["big.py"],
        symbols={"big.py": ["target_a", "Widget.render"]})
    ref = referenced_source(tmp_path, contract, set())
    assert "def target_a" in ref and "def render" in ref
    assert "def unrelated" not in ref
    assert "filler line 249" not in ref


def test_referenced_source_skips_missing_and_unsafe_paths(tmp_path):
    contract = RequirementContract(
        request="x", artifacts=["missing.py", "../evil.py"],
        symbols={"missing.py": ["nope"]})
    assert referenced_source(tmp_path, contract, set()) == ""


# ------------------------------------------------------------- review prompt


def test_review_prompt_contains_passing_test_output_and_cli_stdout(t092_prompt):
    assert "2 passed" in t092_prompt
    assert ("Contract check [PASS] command:python -m calc_demo percent 25 200: 12.5"
            in t092_prompt)
    assert "tests/test_integration_validation.py" in t092_prompt


def test_review_prompt_contains_referenced_calc_demo_source(t092_prompt):
    assert "## Referenced source (not in this diff)" in t092_prompt
    assert "def percent" in t092_prompt and "class History" in t092_prompt
    assert "分母不能为 0" in t092_prompt and "def main" in t092_prompt


def test_t092_loop_evidence_is_in_the_review_prompt(t092_prompt):
    """Regression: every demand the T092 Reviewer repeated is answered here."""
    # pytest result, including the newly added test file
    assert "2 passed" in t092_prompt
    assert "test_integration_validation.py" in t092_prompt
    # CLI output: 12.5 printed, persisted, --history matches History.last(5)
    assert "12.5" in t092_prompt
    assert "calc_history.json" in t092_prompt
    assert "last(5)" in t092_prompt
    # calc_demo.py source evidence for the named symbols
    assert "def percent" in t092_prompt
    assert "class History" in t092_prompt
    assert "分母不能为 0" in t092_prompt


# ---------------------------------------------------------------- pipeline


def _git(ws, *a):
    subprocess.run(["git", "-C", str(ws), "-c", "user.email=t@t",
                    "-c", "user.name=t", *a], check=True, capture_output=True)


@pytest.fixture
def pipe_ws(tmp_path):
    w = tmp_path / "proj"
    w.mkdir()
    _git(w, "init", "-q", "-b", "main")
    (w / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (w / "tests").mkdir()
    (w / "tests" / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    (w / ".ai-dev-team.yaml").write_text(
        f"test_commands:\n  - [{sys.executable!r}, -m, pytest, -q, -p, no:cacheprovider]\n")
    _git(w, "add", "-A")
    _git(w, "commit", "-qm", "init")
    _git(w, "checkout", "-qb", "task/T1")
    return w


def test_review_sees_contract_command_output(repo, pipe_ws, tmp_path, monkeypatch):
    """The pipeline merges contract command checks into the review report."""
    contract = RequirementContract(
        request="Validate calc.py with pytest",
        artifacts=["calc.py"], symbols={"calc.py": ["add"]},
        commands=[["python", "-m", "pytest", "-q", "tests/test_calc.py"]])
    repo.create_task(TaskSpec(
        id="T1", project_id="p1", title="validate calc", description="validate",
        acceptance_criteria=["pytest passes"], owned_files=["calc.py"],
        required_symbols=["add"], contract_refs=["calc.py"]))
    repo.save_plan("p1", "validate calc", {"summary": "s"}, ["T1"],
                   contract=contract.model_dump())
    repo.promote_ready()
    c = repo.claim_next("developer-a", "m", 60)
    repo.mark_running(c)
    repo.finish_execution(c, success=True, exit_code=0)
    assert repo.status_of("T1") == S.TESTING
    (pipe_ws / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    verdict = tmp_path / "verdict.json"
    verdict.write_text(json.dumps(
        {"verdict": "PASS", "score": 90, "criteria_check": ["add works: met"],
         "findings": [], "required_fixes": [], "evidence": ["calc.py:2"]}))
    monkeypatch.setenv("AI_DEV_TEAM_REVIEW_FAKE", str(verdict))
    cfg = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "agents.yaml"
    pipe = ReviewPipeline(repo, Tester(), Reviewer(cfg), lambda _t: pipe_ws,
                          base_ref="main")
    assert pipe.process("T1") == S.MERGE_QUEUED
    art = repo.latest_artifact("T1", "CONTRACT_REPORT")
    assert art is not None
    cmd = [c for c in art["metadata"]["checks"] if c["name"].startswith("command:")]
    assert len(cmd) == 1 and cmd[0]["passed"]
    assert "1 passed" in cmd[0]["detail"]
