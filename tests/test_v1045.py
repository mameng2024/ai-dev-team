"""v10.45 (T110): verification tasks must not be blocked by the empty-diff gate.

T110 "Run full regression suite" is a verification task whose tests already
passed (206 passed), yet it was blocked twice: attempt 1 added a test file
and was sent back for modifying the worktree; attempt 2 left the worktree
clean and was rejected as an "empty change". Root causes, both fixed here:

1. Misrouting: `_VERIFY_TASK` only knew "run ... test suite", so the title
   "Run full regression suite" did not classify as a verification task and
   `_run_claim` sent it down the Developer path, whose empty-diff gate
   rejects a clean worktree by design (see verification.py docstring).
2. No exemption: the empty-diff gate, the tester->reviewer handoff check
   and the review guardrail all treated "no code changes" as a failure,
   with no carve-out for verification tasks whose evidence is the passing
   test report, not a diff.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from ai_dev_team.contract_verifier import is_verification_task
from ai_dev_team.domain import TaskSpec
from ai_dev_team.domain import TaskStatus as S
from ai_dev_team.gitdiff import DiffBundle, collect_diff
from ai_dev_team.handoff import HandoffError, validate_review_evidence
from ai_dev_team.pipeline import ReviewPipeline
from ai_dev_team.reviewer import (
    ModelVerdict,
    Reviewer,
    apply_guardrails,
    build_input,
)
from ai_dev_team.tester import CommandResult, Tester, TestReport


def _task(title, description=""):
    return TaskSpec(id="t", project_id="p", title=title, description=description,
                    acceptance_criteria=[], owned_files=["calc.py"],
                    required_symbols=["add"])


# --------------------------------------------------------------- Part 1: classification


def test_regression_suite_titles_classify_as_verification():
    """T110's title and its siblings must route to VerificationRunner."""
    for title in [
        "Run full regression suite",          # T110, the title that was misrouted
        "Run the full regression suite",
        "Execute the regression suite",
        "Run the regression suite nightly",
        "Run the test suite",
        "Run full test suite and confirm all tests pass",
        "Verify the login flow",
        "Reviewer independent verification and sign-off",
    ]:
        assert is_verification_task(_task(title)), title


def test_edit_verbs_still_veto_verification_classification():
    """Widening the suite wording must not swallow implementation tasks."""
    for title in [
        "Run tests and fix failures",
        "Verify and fix readability functions",
        "Reviewer fixes readability functions",
        "Add a regression suite for auth",
        "Create a regression suite",
        "Implement readability functions",
        "Run the suite and update the docs",
    ]:
        assert not is_verification_task(_task(title)), title


def test_chinese_regression_suite_titles():
    assert is_verification_task(_task("运行全量回归套件"))
    assert is_verification_task(_task("运行回归测试"))
    assert not is_verification_task(_task("新增回归测试"))


# ------------------------------------------- Part 2: handoff + review guardrail


def _report(**kw):
    base = {"passed": True, "commands": [CommandResult(
        command=[sys.executable, "-m", "pytest", "-q"], exit_code=0,
        duration_s=0.1, output_tail="1 passed")]}
    base.update(kw)
    return TestReport(**base)


def test_validate_review_evidence_empty_diff_allowed_for_verification():
    empty = DiffBundle(base_ref="main", head_sha="x", files=[], patch="")
    validate_review_evidence("T1", empty, _report(), None, None,
                             allow_empty_diff=True)
    with pytest.raises(HandoffError, match="diff"):
        validate_review_evidence("T1", empty, _report(), None, None)


def _inp(ws, tests_passed=True):
    task = TaskSpec(id="T", project_id="p", title="t", description="d",
                    acceptance_criteria=["c"])
    return build_input(task, [], collect_diff(ws, "main"),
                       TestReport(passed=tests_passed))


def test_guardrails_keep_pass_for_verification_empty_diff(ws):
    v = ModelVerdict.model_validate({"verdict": "PASS", "score": 90,
                                     "criteria_check": ["c: met"]})
    res = apply_guardrails("T", v, _inp(ws), "m", diff_empty=True,
                           allow_empty_diff=True)
    assert res.verdict == "PASS"
    # The exemption is verification-only: an implementation task with no
    # changes is still rework, exactly as before.
    res = apply_guardrails("T", v, _inp(ws), "m", diff_empty=True)
    assert res.verdict == "REWORK"
    assert any("no code changes" in f.description for f in res.findings)


# ------------------------------------------------- Part 3: pipeline end to end


def git(ws, *a):
    subprocess.run(["git", "-C", str(ws), "-c", "user.email=t@t", "-c", "user.name=t",
                    *a], check=True, capture_output=True)


@pytest.fixture
def ws(tmp_path):
    """A repo whose tests already pass with zero changes (T110's situation)."""
    w = tmp_path / "proj"
    w.mkdir()
    git(w, "init", "-q", "-b", "main")
    (w / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (w / "tests").mkdir()
    (w / "tests" / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    (w / ".ai-dev-team.yaml").write_text(
        f"test_commands:\n  - [{sys.executable!r}, -m, pytest, -q, -p, no:cacheprovider]\n")
    git(w, "add", "-A")
    git(w, "commit", "-qm", "init")
    git(w, "checkout", "-qb", "task/T1")
    return w


def _verdict_file(tmp_path, **kw):
    data = {"verdict": "PASS", "score": 90, "criteria_check": ["suite passes: met"],
            "findings": [], "required_fixes": [], "evidence": ["206 passed"]} | kw
    p = tmp_path / "verdict.json"
    p.write_text(json.dumps(data))
    return p


def _pipeline(repo, ws, tmp_path):
    cfg = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "agents.yaml"
    return ReviewPipeline(repo, Tester(), Reviewer(cfg), lambda _t: ws, base_ref="main")


def test_verification_task_empty_diff_reaches_review(repo, ws, tmp_path, monkeypatch):
    """T110 replay: verification task + passing tests + clean worktree must
    reach review and merge, not bounce as an empty change."""
    repo.create_task(TaskSpec(
        id="T1", project_id="p1", title="Run full regression suite",
        description="Do not modify files as part of this verification task",
        acceptance_criteria=["pytest reports all passing"]))
    repo.promote_ready()
    c = repo.claim_next("developer-a", "m", 60)
    repo.mark_running(c)
    repo.finish_execution(c, success=True, exit_code=0)
    assert repo.status_of("T1") == S.TESTING
    monkeypatch.setenv("AI_DEV_TEAM_REVIEW_FAKE", str(_verdict_file(tmp_path)))
    assert _pipeline(repo, ws, tmp_path).process("T1") == S.MERGE_QUEUED
    assert not any("空改动" in n for n in repo.rework_notes("T1"))
