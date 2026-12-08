"""v10.40: ruff auto-fix; precise lint locations to the model.

The acceptance gate ran `ruff check` on the integration branch and a
failing lint blocked acceptance — but the Developer never got a chance to
fix it: no auto-fix ran, and the model never saw the exact locations
(calc-demo: I001 unsorted import, RUF059 unused `timestamp`/`value`,
PLW1510 `subprocess.run` without `check` — all blocking a program that
runs fine). Now the review phase runs `ruff check --fix` on the changed
Python files in the attempt worktree before the diff is collected (so the
fixes land in the attempt's diff and get merged), re-checks, and sends any
remaining errors — quoted by ruff with exact file:line:col + rule +
message — back to the Developer as rework notes. Only errors that survive
auto-fix AND a model rework can still block acceptance.
"""
import json
import re
import sys
from pathlib import Path

import pytest

from ai_dev_team.acceptance import ManagerAcceptance
from ai_dev_team.domain import TaskSpec
from ai_dev_team.domain import TaskStatus as S
from ai_dev_team.gitdiff import DiffBundle, FileChange, collect_diff
from ai_dev_team.pipeline import ReviewPipeline
from ai_dev_team.reviewer import Reviewer, build_input, lint_attempt, render_prompt
from ai_dev_team.tester import Tester, TestReport
from ai_dev_team.worktrees import WorktreeManager, git

RUFF_CONFIG = '[tool.ruff.lint]\nselect = ["E", "F", "I", "PLW", "RUF"]\n'

CLEAN_CALC = '''def percent(part, whole):
    if whole == 0:
        raise ValueError("分母不能为 0")
    return part / whole * 100
'''

# Imports are used, only unsorted: --fix must sort them, not delete them.
UNSORTED_CALC = '''import sys
import os


def show():
    return sys.argv[0], os.getcwd()


def percent(part, whole):
    if whole == 0:
        raise ValueError("分母不能为 0")
    return part / whole * 100
'''

# PLW1510 has no safe auto-fix: the error must survive --fix with its exact
# location, so the model can be told precisely what to fix.
PLW_CALC = '''import subprocess


def run_it():
    subprocess.run(["ls"])


def percent(part, whole):
    if whole == 0:
        raise ValueError("分母不能为 0")
    return part / whole * 100
'''

PLW_FIXED_CALC = '''import subprocess


def run_it():
    subprocess.run(["ls"], check=True)


def percent(part, whole):
    if whole == 0:
        raise ValueError("分母不能为 0")
    return part / whole * 100
'''

CALC_CLEAN = "def add(a, b):\n    return a + b\n"
CALC_PLW = '''import subprocess


def add(a, b):
    return a + b


def run_it():
    subprocess.run(["ls"])
'''
TEST_CALC = "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"
CONFTEST = ("import sys\nfrom pathlib import Path\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parent))\n")


def _repo(tmp_path, base_files, name="proj"):
    ws = tmp_path / name
    ws.mkdir()
    git(ws, "init", "-q", "-b", "main")
    for rel, text in base_files.items():
        target = ws / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    git(ws, "add", "-A")
    git(ws, "commit", "-qm", "base")
    return ws


def test_autofix_sorts_imports_and_lands_in_diff(tmp_path):
    """I001: --fix sorts the imports in place and the fix is in the diff."""
    ws = _repo(tmp_path, {"calc_demo.py": CLEAN_CALC, "pyproject.toml": RUFF_CONFIG})
    (ws / "calc_demo.py").write_text(UNSORTED_CALC, encoding="utf-8")
    result = lint_attempt(ws, "main")
    assert result.clean
    assert result.fixed_files == ["calc_demo.py"]
    assert result.failures() == []
    text = (ws / "calc_demo.py").read_text(encoding="utf-8")
    assert text.index("import os") < text.index("import sys")
    assert "sys.argv[0]" in text  # used imports are sorted, not deleted
    diff = collect_diff(ws, "main")
    assert "calc_demo.py" in [f.path for f in diff.files]


def test_autofix_scopes_to_changed_files_only(tmp_path):
    """A pre-existing lint problem in an untouched file must not leak into
    this task's diff: --fix only touches files the attempt changed."""
    ws = _repo(tmp_path, {"calc_demo.py": CLEAN_CALC,
                          "other.py": "import sys\n",
                          "pyproject.toml": RUFF_CONFIG})
    (ws / "calc_demo.py").write_text(UNSORTED_CALC, encoding="utf-8")
    result = lint_attempt(ws, "main")
    assert result.clean
    assert result.fixed_files == ["calc_demo.py"]
    assert (ws / "other.py").read_text(encoding="utf-8") == "import sys\n"


def test_remaining_error_carries_exact_location(tmp_path):
    """PLW1510 survives --fix and is quoted with file:line:col + rule."""
    ws = _repo(tmp_path, {"calc_demo.py": CLEAN_CALC, "pyproject.toml": RUFF_CONFIG})
    (ws / "calc_demo.py").write_text(PLW_CALC, encoding="utf-8")
    result = lint_attempt(ws, "main")
    assert not result.clean
    assert result.fixed_files == []
    assert len(result.failures()) == 1  # no bare "Found 1 error." count line
    assert re.search(r"calc_demo.py:5:5: PLW1510", result.failures()[0])
    assert "check" in result.failures()[0]


def test_lint_passes_after_applying_reported_fix(tmp_path):
    """The loop, at lint level: the model applies the fix the evidence
    describes (add check=True) and the re-check passes."""
    ws = _repo(tmp_path, {"calc_demo.py": CLEAN_CALC, "pyproject.toml": RUFF_CONFIG})
    (ws / "calc_demo.py").write_text(PLW_CALC, encoding="utf-8")
    first = lint_attempt(ws, "main")
    assert not first.clean
    assert re.search(r"calc_demo.py:5:5: PLW1510", first.failures()[0])
    (ws / "calc_demo.py").write_text(PLW_FIXED_CALC, encoding="utf-8")
    second = lint_attempt(ws, "main")
    assert second.clean
    assert second.fixed_files == []


def test_lint_skipped_when_no_python_changed(tmp_path):
    ws = _repo(tmp_path, {"calc_demo.py": CLEAN_CALC, "pyproject.toml": RUFF_CONFIG})
    result = lint_attempt(ws, "main")
    assert result.clean
    assert result.skipped == "(no Python files changed)"
    assert result.fixed_files == []
    assert result.failures() == []


def test_review_prompt_carries_lint_section():
    """The review prompt shows the lint state with the exact locations."""
    task = TaskSpec(id="T1", project_id="p1", title="t", description="d",
                    acceptance_criteria=["ok"])
    diff = DiffBundle(base_ref="main", head_sha="x", files=[
        FileChange(path="calc_demo.py", status="M", added=1, removed=0)],
        patch="+x\n")
    report = TestReport(passed=True, scope="targeted", commit_sha="x")
    lint = ("ruff check --fix auto-fixed 1 file(s) in the attempt worktree "
            "(safe fixes only): calc_demo.py\n"
            "ruff check found problems (after auto-fix):\n"
            "calc_demo.py:5:5: PLW1510 `subprocess.run` without explicit `check` argument")
    prompt = render_prompt(build_input(task, [], diff, report, lint=lint))
    assert "## Lint (ruff, after auto-fix)" in prompt
    assert "calc_demo.py:5:5: PLW1510" in prompt
    assert "run the linter" in prompt


# ------------------------------------------------------------------ pipeline


@pytest.fixture
def ws(tmp_path):
    w = tmp_path / "proj"
    w.mkdir()
    git(w, "init", "-q", "-b", "main")
    (w / "calc.py").write_text(CALC_CLEAN)
    (w / "tests").mkdir()
    (w / "tests" / "test_calc.py").write_text(TEST_CALC)
    (w / "tests" / "conftest.py").write_text(CONFTEST)
    (w / ".ai-dev-team.yaml").write_text(
        f"test_commands:\n  - [{sys.executable!r}, -m, pytest, -q, -p, no:cacheprovider]\n")
    (w / "pyproject.toml").write_text(RUFF_CONFIG)
    git(w, "add", "-A")
    git(w, "commit", "-qm", "init")
    git(w, "checkout", "-qb", "task/T1")
    return w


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


def test_lint_failure_becomes_rework_note_with_exact_location(
        repo, ws, tmp_path, monkeypatch):
    """The T096-shaped loop, named for lint: tests pass, but the remaining
    PLW1510 error must reach the Developer as a rework note carrying its
    exact file:line:col — and the Reviewer model must never be called for
    a deterministic lint failure."""
    make_task(repo)
    (ws / "calc.py").write_text(CALC_PLW, encoding="utf-8")
    calls = []

    def spy_review(self, *args, **kwargs):
        calls.append(1)
        raise AssertionError("reviewer must not be called when lint fails")

    monkeypatch.setattr(Reviewer, "review", spy_review)
    assert pipeline(repo, ws, tmp_path).process("T1") == S.READY  # rework queued
    assert calls == []
    notes = repo.rework_notes("T1")
    assert notes, "lint failure must reach the Developer as a rework note"
    joined = "\n".join(notes)
    assert "[ruff · Lint]" in joined
    assert re.search(r"calc\.py:9:5: PLW1510", joined)
    assert "check" in joined


def test_clean_lint_reaches_the_reviewer(repo, ws, tmp_path, monkeypatch):
    """A lint-clean attempt proceeds to the Reviewer as before (the lint
    step must not swallow a good task)."""
    make_task(repo)
    (ws / "calc.py").write_text(CALC_CLEAN.replace(
        "return a + b", "return a + b  # clean"), encoding="utf-8")
    monkeypatch.setenv("AI_DEV_TEAM_REVIEW_FAKE", str(_verdict_file(tmp_path)))
    assert pipeline(repo, ws, tmp_path).process("T1") == S.MERGE_QUEUED


def _verdict_file(tmp_path):
    data = {"verdict": "PASS", "score": 90, "criteria_check": ["add works: met"],
            "findings": [], "required_fixes": [], "evidence": ["calc.py:2"]}
    p = tmp_path / "verdict.json"
    p.write_text(json.dumps(data))
    return p


# ------------------------------------------------------------------ acceptance


class FakeLLM:
    def complete_json(self, *a, **k):
        raise AssertionError("acceptance model must not be called by _lint")


def test_acceptance_lint_still_reports_unfixable_error(tmp_path, repo):
    """The final gate is unchanged: a lint error that survives auto-fix and
    model rework is still reported by acceptance — never silently passed."""
    project = tmp_path / "proj"
    project.mkdir()
    git(project, "init", "-q", "-b", "main")
    (project / "calc_demo.py").write_text(CLEAN_CALC, encoding="utf-8")
    (project / "pyproject.toml").write_text(RUFF_CONFIG, encoding="utf-8")
    git(project, "add", "-A")
    git(project, "commit", "-qm", "base")
    with repo.db.transaction() as conn:
        conn.execute("UPDATE projects SET repo_path=? WHERE id='p1'", (str(project),))
    wt = WorktreeManager(project, "p1", "main")
    integ = wt.ensure_integration()
    (integ / "calc_demo.py").write_text(PLW_CALC, encoding="utf-8")
    git(integ, "add", "calc_demo.py")
    git(integ, "commit", "-qm", "add run_it without check")
    lint = ManagerAcceptance(FakeLLM(), repo, wt)._lint(integ)
    assert "ruff check found problems" in lint
    assert re.search(r"calc_demo.py:5:5: PLW1510", lint)
    assert not lint.startswith("ruff check: clean")
