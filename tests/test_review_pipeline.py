import asyncio
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ai_dev_team.contract import extract_contract
from ai_dev_team.domain import ReviewResult, TaskSpec
from ai_dev_team.domain import TaskStatus as S
from ai_dev_team.gitdiff import collect_diff
from ai_dev_team.pipeline import ReviewPipeline
from ai_dev_team.repository import TransitionError
from ai_dev_team.reviewer import (
    ModelVerdict,
    Reviewer,
    apply_guardrails,
    build_input,
    render_prompt,
)
from ai_dev_team.scheduler import DurableScheduler, WorkerSpec
from ai_dev_team.tester import Tester, TestReport


def git(ws, *a):
    subprocess.run(["git", "-C", str(ws), "-c", "user.email=t@t", "-c", "user.name=t", *a],
                   check=True, capture_output=True)


@pytest.fixture
def ws(tmp_path):
    w = tmp_path / "proj"
    w.mkdir()
    git(w, "init", "-q", "-b", "main")
    (w / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (w / "tests").mkdir()
    (w / "tests" / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n")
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


def make_contract_task(repo, tid="T1", owned=("calc.py",)):
    request = "修改 `calc.py`：提供 add(a, b)"
    contract = extract_contract(request)
    repo.create_task(TaskSpec(
        id=tid, project_id="p1", title="fix add", description="add must add",
        acceptance_criteria=["add(2,3)==5"], owned_files=list(owned),
        required_symbols=["add"] if "calc.py" in owned else [],
        contract_refs=list(owned)))
    repo.save_plan("p1", request, {"summary": "s"}, [tid],
                   contract=contract.model_dump())
    repo.promote_ready()
    c = repo.claim_next("developer-a", "m", 60)
    repo.mark_running(c)
    repo.finish_execution(c, success=True, exit_code=0)
    assert repo.status_of(tid) == S.TESTING


def pipeline(repo, ws, tmp_path):
    cfg = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "agents.yaml"
    return ReviewPipeline(repo, Tester(), Reviewer(cfg), lambda _t: ws, base_ref="main")


def test_tester_runs_project_commands(ws):
    report = Tester().run_checks(ws)
    assert not report.passed and "test_add" in report.failures()[0]
    (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    assert Tester().run_checks(ws).passed


def test_tester_scrubs_secrets(ws, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-secret")
    (ws / ".ai-dev-team.yaml").write_text(
        f"test_commands:\n  - [{sys.executable!r}, -c, \"import os,sys; "
        "sys.exit(1 if 'DEEPSEEK_API_KEY' in os.environ else 0)\"]\n")
    assert Tester().run_checks(ws).passed


def test_failing_tests_go_to_rework_with_output(repo, ws, tmp_path):
    make_task(repo)
    (ws / "README.md").write_text("changed\n")        # a change, but the bug remains
    assert pipeline(repo, ws, tmp_path).process("T1") == S.READY
    notes = repo.rework_notes("T1")
    assert "failed" in notes[0] and "test_add" in notes[0]
    assert "[测试未通过]" in notes[0]                # source tag: distinguishable from review REWORK
    assert repo.reviews("T1") == []                    # reviewer never called


def test_empty_diff_is_rework(repo, ws, tmp_path, monkeypatch):
    (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    git(ws, "commit", "-qam", "fix on base")          # diff vs main is non-empty...
    git(ws, "checkout", "-q", "main")
    git(ws, "merge", "-q", "task/T1")                  # ...until main has it too
    git(ws, "checkout", "-q", "task/T1")
    make_task(repo)
    assert pipeline(repo, ws, tmp_path).process("T1") == S.READY
    note = repo.rework_notes("T1")[0]
    assert "No code changes" in note
    assert "[空改动]" in note                  # not mislabeled as 测试未通过


def test_pass_in_separate_process_enters_merge_queue(repo, ws, tmp_path, monkeypatch):
    make_task(repo)
    (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    monkeypatch.setenv("AI_DEV_TEAM_REVIEW_FAKE", str(verdict_file(tmp_path)))
    assert pipeline(repo, ws, tmp_path).process("T1") == S.MERGE_QUEUED
    r = repo.reviews("T1")[0]
    assert r["verdict"] == "PASS" and r["reviewer_model"] == "fake/reviewer"


def test_contract_failure_goes_to_rework_without_review(repo, ws, tmp_path):
    make_contract_task(repo, owned=("missing.py",))
    (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    assert pipeline(repo, ws, tmp_path).process("T1") == S.READY
    notes = repo.rework_notes("T1")
    assert notes and "[Reviewer · 契约检查]" in notes[0] and "missing.py" in notes[0]
    assert repo.reviews("T1") == []


def test_contract_pass_reaches_merge_queue(repo, ws, tmp_path, monkeypatch):
    make_contract_task(repo)
    (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    monkeypatch.setenv("AI_DEV_TEAM_REVIEW_FAKE", str(verdict_file(tmp_path)))
    assert pipeline(repo, ws, tmp_path).process("T1") == S.MERGE_QUEUED
    report = repo.latest_artifact("T1", "CONTRACT_REPORT")
    assert report and report["metadata"]["passed"]


def test_reviewer_preflight_runs_before_llm(repo, ws, tmp_path, monkeypatch):
    make_contract_task(repo)
    (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    monkeypatch.setenv("AI_DEV_TEAM_REVIEW_FAKE", str(verdict_file(tmp_path)))
    calls = []
    real_preflight, real_review = Reviewer.preflight, Reviewer.review

    def preflight(self, *args, **kwargs):
        calls.append("preflight")
        return real_preflight(self, *args, **kwargs)

    def review(self, *args, **kwargs):
        calls.append("llm")
        return real_review(self, *args, **kwargs)

    monkeypatch.setattr(Reviewer, "preflight", preflight)
    monkeypatch.setattr(Reviewer, "review", review)
    assert pipeline(repo, ws, tmp_path).process("T1") == S.MERGE_QUEUED
    assert calls == ["preflight", "llm"]


def test_reviewer_rework_then_fix_then_pass(repo, ws, tmp_path, monkeypatch):
    make_task(repo)
    (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    monkeypatch.setenv("AI_DEV_TEAM_REVIEW_FAKE", str(verdict_file(
        tmp_path, verdict="REWORK", score=50, required_fixes=["add type hints"])))
    p = pipeline(repo, ws, tmp_path)
    assert p.process("T1") == S.READY
    assert repo.rework_notes("T1") == ["[attempt 1][审核打回] add type hints"]
    c = repo.claim_next("developer-b", "m", 60)
    assert c.rework_notes == ["[attempt 1][审核打回] add type hints"]
    repo.mark_running(c)
    repo.finish_execution(c, success=True, exit_code=0)
    monkeypatch.setenv("AI_DEV_TEAM_REVIEW_FAKE", str(verdict_file(tmp_path)))
    assert p.process("T1") == S.MERGE_QUEUED


def test_review_worker_failure_escalates_to_blocked_and_retry_blocked_recovers(repo, ws, tmp_path, monkeypatch):
    make_task(repo)
    (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    monkeypatch.setenv("AI_DEV_TEAM_REVIEW_FAKE", str(tmp_path / "missing.json"))
    p = pipeline(repo, ws, tmp_path)
    assert p.process("T1") == S.BLOCKED
    assert repo.get_task("T1")["last_error"].startswith("需裁决：审核失败")
    assert repo.latest_artifact("T1", "REVIEW_ERROR") is not None
    # Fix the reviewer, then retry blocked tasks: the task re-queues and the
    # review runs again on the same code.
    assert repo.retry_blocked("p1") == ["T1"]
    assert repo.status_of("T1") == S.READY
    c = repo.claim_next("developer-a", "m", 60)
    repo.mark_running(c)
    repo.finish_execution(c, success=True, exit_code=0)
    assert repo.status_of("T1") == S.TESTING
    monkeypatch.setenv("AI_DEV_TEAM_REVIEW_FAKE", str(verdict_file(tmp_path)))
    assert p.process("T1") == S.MERGE_QUEUED


def test_a_verdict_the_state_machine_rejects_escalates(tmp_path, monkeypatch):
    """An unstorable PASS must BLOCK the task, not leave it REVIEWING forever.

    Regression: apply_review raises TransitionError when the task has contract_refs
    but no passing CONTRACT_REPORT (a legacy plan, or one whose request produced no
    contract). The exception used to escape `_review`, roll the review back and leave
    the task REVIEWING — where nothing re-triggers it except a restart, which re-runs
    the Reviewer model and fails identically.
    """
    finished, errors = [], []

    class Repo:
        def task_spec(self, tid):
            return TaskSpec(id=tid, project_id="p", title="t", description="d",
                            acceptance_criteria=["ok"], owned_files=["calc.py"])

        def contract_for_task(self, tid):
            return None

        def latest_artifact(self, tid, name):
            return None

        def add_artifact(self, *a, **k):
            return None

        def rework_notes(self, tid):
            return []

        def record_usage(self, *a, **k):
            return None

        def record_call(self, **k):
            return None

        def latest_execution(self, tid):
            return {"id": "e"}

        def apply_review(self, *a, **k):
            raise TransitionError("T1: contract verification has not run")

        def fail_review_error(self, tid, error):
            errors.append(error)
            return S.BLOCKED

    class Reviewer:
        def preflight_git(self, ws, task, attempt, pipeline_created=()):
            return {"passed": True, "problems": []}

        def review(self, inp, **kw):
            return ReviewResult(task_id="T1", verdict="PASS", score=95,
                                reviewer_model="m", summary="ok"), SimpleNamespace(
                model="m", input_tokens=1, output_tokens=1, calls=[])

    monkeypatch.setattr("ai_dev_team.pipeline.lint_attempt", lambda ws, base: _lint([]))
    monkeypatch.setattr("ai_dev_team.pipeline.git_state",
                        lambda ws, owned: {"untracked": []})
    pipeline = _review_harness(tmp_path, Repo(), finished, Reviewer())
    assert pipeline._review("T1", report=_REPORT, diff=_diff()) == S.BLOCKED
    assert finished == [("FAILED", "review_error")]
    assert errors and "审核结论无法写入" in errors[0]


def test_rate_limited_review_waits_and_retries_once(repo, ws, tmp_path, monkeypatch):
    make_task(repo)
    (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    monkeypatch.setenv("AI_DEV_TEAM_REVIEW_FAKE", str(verdict_file(tmp_path)))
    p = pipeline(repo, ws, tmp_path)
    sleeps, real = [], p.reviewer.review
    p.sleep = sleeps.append
    attempts = []

    def flaky(inp, diff_empty, **kw):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("review worker failed (exit 1): litellm.RateLimitError: 429")
        return real(inp, diff_empty=diff_empty, **kw)

    p.reviewer.review = flaky
    assert p.process("T1") == S.MERGE_QUEUED
    assert sleeps == [60.0] and len(attempts) == 2


def test_non_transient_review_error_escalates_to_blocked(repo, ws, tmp_path):
    make_task(repo)
    (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    p = pipeline(repo, ws, tmp_path)
    sleeps, attempts = [], []
    p.sleep = sleeps.append

    def broken(inp, diff_empty, **kw):
        attempts.append(1)
        raise RuntimeError("review worker failed (exit 1): ValidationError")

    p.reviewer.review = broken
    assert p.process("T1") == S.BLOCKED
    assert sleeps == [] and len(attempts) == 1
    assert repo.get_task("T1")["last_error"].startswith("需裁决：审核失败")


def test_transient_review_error_escalates_after_attempts_exhausted(repo, ws, tmp_path):
    make_task(repo)
    (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    p = pipeline(repo, ws, tmp_path)
    sleeps, attempts = [], []
    p.sleep = sleeps.append

    def flaky(inp, diff_empty, **kw):
        attempts.append(1)
        raise RuntimeError("review worker failed (exit 1): litellm.RateLimitError: 429")

    p.reviewer.review = flaky
    assert p.process("T1") == S.BLOCKED
    assert sleeps == [60.0] and len(attempts) == 2
    assert repo.get_task("T1")["last_error"].startswith("需裁决：审核失败")


def _inp(ws, tests_passed=True):
    task = TaskSpec(id="T", project_id="p", title="t", description="d",
                    acceptance_criteria=["c"])
    rep = TestReport(passed=tests_passed)
    return build_input(task, [], collect_diff(ws, "main"), rep)


@pytest.mark.parametrize("change,kw,reason", [
    ("tests_fail", {}, "tests failed"),
    ("major", {"findings": [{"severity": "major", "description": "race"}]}, "critical/major"),
    ("low", {"score": 40}, "score 40"),
])
def test_guardrails_override_pass(ws, change, kw, reason):
    (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    inp = _inp(ws, tests_passed=change != "tests_fail")
    v = ModelVerdict.model_validate({"verdict": "PASS", "score": 90,
                                     "criteria_check": ["c: met"]} | kw)
    res = apply_guardrails("T", v, inp, "m", diff_empty=False)
    assert res.verdict == "REWORK" and res.required_fixes
    assert any(reason in f.description for f in res.findings)


def test_deleted_tests_detected_and_block_pass(ws):
    (ws / "tests" / "test_calc.py").unlink()
    inp = _inp(ws)
    assert any("test files deleted" in w for w in inp.warnings)
    v = ModelVerdict(verdict="PASS", score=95, criteria_check=["c: met"])
    assert apply_guardrails("T", v, inp, "m", diff_empty=False).verdict == "REWORK"


def test_removed_assertions_and_untracked_files_in_diff(ws):
    (ws / "tests" / "test_calc.py").write_text("from calc import add\n\ndef test_add():\n"
                                               "    pass\n")
    (ws / "new_mod.py").write_text("X = 1\n")
    d = collect_diff(ws, "main")
    assert d.removed_assertions == 1
    assert {f.path for f in d.files} == {"tests/test_calc.py", "new_mod.py"}
    assert "+X = 1" in d.patch


def test_prompt_excludes_developer_output(ws):
    inp = _inp(ws)
    text = render_prompt(inp)
    assert "Acceptance criteria" in text and "stdout" not in inp.model_dump_json()


def test_scheduler_runs_pipeline_outside_developer_slots(repo, ws, tmp_path, monkeypatch):
    from ai_dev_team.executors import DryRunExecutor

    class FixingExecutor(DryRunExecutor):
        async def execute(self, task, workspace, *a, **k):
            (workspace / "calc.py").write_text("def add(a, b):\n    return a + b\n")
            return await super().execute(task, workspace, *a, **k)

    repo.create_task(TaskSpec(id="T1", project_id="p1", title="fix add", description="d",
                              acceptance_criteria=["add(2,3)==5"]))
    monkeypatch.setenv("AI_DEV_TEAM_REVIEW_FAKE", str(verdict_file(tmp_path)))
    sched = DurableScheduler(repo, FixingExecutor(0.01),
                             [WorkerSpec("developer-a", "m")], lambda c: ws,
                             poll_seconds=0.01, on_testing=pipeline(repo, ws, tmp_path))
    report = asyncio.run(sched.run_until_idle())
    assert report.outcomes["T1"] == "MERGE_QUEUED"


def test_swift_test_paths_and_xcode_junk(ws):
    from ai_dev_team.gitdiff import DiffBundle, is_junk
    d = DiffBundle(base_ref="main", head_sha=None)
    assert d.is_test_path("MiniTotTests/FeedingStoreTests.swift")
    assert d.is_test_path("Tests/MiniTotCoreTests/TimerTests.swift")
    assert not d.is_test_path("MiniTot/Views/FeedingView.swift")
    assert is_junk(".build/debug/x.o") and is_junk("DerivedData/Logs/a.log")
    assert is_junk("MiniTot.xcodeproj/xcuserdata/me.xcuserdatad/a.plist")
    # Secrets are junk too: they must never reach a diff, prompt or commit.
    assert is_junk(".env") and is_junk("keys/id_rsa") and is_junk("certs/server.pem")
    assert not is_junk("src/env_config.py") and not is_junk("docs/readme.md")


class _Attempt:
    base_commit = "abc"


def _review_harness(tmp_path, repo, finished, reviewer=None):
    """A ReviewPipeline wired for `_review` alone, with a live attempt row."""
    class Attempts:
        def latest(self, tid):
            return _Attempt()

        def finish(self, attempt, *, status, failure_type=None):
            finished.append((status, failure_type))

    pipeline = ReviewPipeline.__new__(ReviewPipeline)
    pipeline.repo, pipeline.attempt_manager = repo, Attempts()
    pipeline.workspace_fn = lambda tid: tmp_path
    pipeline.base_ref = "abc"
    pipeline.review_attempts = 1
    pipeline.review_pause_s = 0
    pipeline.sleep = lambda s: None
    pipeline._start_live = lambda tid: None
    pipeline._end_live = lambda live, note=None: None
    pipeline.reviewer = reviewer
    return pipeline


class _File:
    path, status, added, removed = "calc.py", "M", 1, 0

    def model_dump(self):
        return {"path": self.path, "status": self.status, "added": self.added,
                "removed": self.removed}


def _diff():
    return SimpleNamespace(
        files=[_File()],
        patch="diff", empty=False, truncated=False, head_sha="abc",
        conflict_markers=[], deleted_tests=[], removed_assertions=0)


def _lint(remaining):
    return SimpleNamespace(fixed_files=[], remaining=remaining,
                           failures=lambda: remaining, summary=lambda: "")


_REPORT = TestReport(passed=True, commands=[])
_REPORT.note = "no test_commands configured"


def test_a_lint_rejection_closes_the_attempt(tmp_path, monkeypatch):
    """A preflight rejection must finish the REVIEWING attempt, not park it.

    `aidt review` (CLI) and the post-merge regression re-review call process()
    without the scheduler's `finally` that would close the attempt, so `_review`
    itself owns that closure: otherwise retention can never prune the task and the
    merger's newest-first scan sees the dead attempt as a merge source.
    """
    finished = []

    class Repo:
        def task_spec(self, tid):
            return TaskSpec(id=tid, project_id="p", title="t", description="d",
                            acceptance_criteria=["ok"], owned_files=["calc.py"])

        def contract_for_task(self, tid):
            return None

        def latest_artifact(self, tid, name):
            return None

        def add_artifact(self, *a, **k):
            return None

        def rework_notes(self, tid):
            return []

        def fail_review(self, tid, problems, **kw):
            return S.REWORK

    class Reviewer:
        def preflight_git(self, ws, task, attempt, pipeline_created=()):
            return {"passed": True, "problems": []}

    monkeypatch.setattr("ai_dev_team.pipeline.lint_attempt",
                        lambda ws, base: _lint(["calc.py:1:1 F401 unused import"]))
    monkeypatch.setattr("ai_dev_team.pipeline.git_state",
                        lambda ws, owned: {"untracked": []})
    pipeline = _review_harness(tmp_path, Repo(), finished, Reviewer())
    assert pipeline._review("T1", report=_REPORT, diff=_diff()) == S.REWORK
    assert finished == [("FAILED", "review_preflight")]


def test_a_reviewer_error_closes_the_attempt(tmp_path, monkeypatch):
    """"Reviewer could not run" escalates to BLOCKED; the attempt must not stay REVIEWING."""
    finished = []

    class Repo:
        def task_spec(self, tid):
            return TaskSpec(id=tid, project_id="p", title="t", description="d",
                            acceptance_criteria=["ok"], owned_files=["calc.py"])

        def contract_for_task(self, tid):
            return None

        def latest_artifact(self, tid, name):
            return None

        def add_artifact(self, *a, **k):
            return None

        def rework_notes(self, tid):
            return []

        def fail_review_error(self, tid, error):
            return S.BLOCKED

    class Reviewer:
        def preflight_git(self, ws, task, attempt, pipeline_created=()):
            return {"passed": True, "problems": []}

        def review(self, *a, **k):
            raise RuntimeError("provider exploded")

    monkeypatch.setattr("ai_dev_team.pipeline.lint_attempt",
                        lambda ws, base: _lint([]))
    monkeypatch.setattr("ai_dev_team.pipeline.git_state",
                        lambda ws, owned: {"untracked": []})
    pipeline = _review_harness(tmp_path, Repo(), finished, Reviewer())
    assert pipeline._review("T1", report=_REPORT, diff=_diff()) == S.BLOCKED
    assert finished == [("FAILED", "review_error")]


def test_a_secret_in_the_diff_is_rejected_before_any_model_sees_it(tmp_path, monkeypatch):
    """Key material must not reach the Reviewer prompt or the attempt branch."""
    from ai_dev_team.gitdiff import FileChange

    finished = []
    rejected = []

    class Repo:
        def task_spec(self, tid):
            return TaskSpec(id=tid, project_id="p", title="t", description="d",
                            acceptance_criteria=["ok"], owned_files=["calc.py"])

        def contract_for_task(self, tid):
            return None

        def latest_artifact(self, tid, name):
            return None

        def add_artifact(self, *a, **k):
            return None

        def rework_notes(self, tid):
            return []

        def fail_review(self, tid, problems, **kw):
            rejected.append((problems, kw.get("source")))
            return S.REWORK

    class Reviewer:
        def preflight_git(self, ws, task, attempt, pipeline_created=()):
            raise AssertionError("the reviewer must not run on a leaked secret")

    monkeypatch.setattr("ai_dev_team.pipeline.lint_attempt", lambda ws, base: _lint([]))
    pipeline = _review_harness(tmp_path, Repo(), finished, Reviewer())
    diff = _diff()
    diff.files = [*diff.files, FileChange(path=".env", status="??", added=2)]
    assert pipeline._review("T1", report=_REPORT, diff=diff) == S.REWORK
    assert finished == [("FAILED", "secret_in_diff")]
    assert rejected and rejected[0][1] == "敏感文件"
    assert ".env" in rejected[0][0][0]


def test_a_handoff_failure_closes_the_attempt(tmp_path):
    """Every early exit must finish its attempt; a RUNNING row leaks into the history."""
    finished: list[tuple[str, str | None]] = []

    class Repo:
        def status_of(self, tid):
            return S.TESTING

        def task_spec(self, tid):
            return TaskSpec(id=tid, project_id="p", title="t", description="d",
                            acceptance_criteria=["ok"], owned_files=["a.py"])

        def fail_tests(self, tid, problems, **kw):
            return S.REWORK

    class Attempts:
        def latest(self, tid):
            return object()

        def finish(self, attempt, *, status, failure_type=None):
            finished.append((status, failure_type))

    pipeline = ReviewPipeline.__new__(ReviewPipeline)
    pipeline.repo, pipeline.attempt_manager = Repo(), Attempts()
    pipeline.workspace_fn = lambda tid: tmp_path / "missing"
    assert pipeline.process("p:T1") == S.REWORK
    assert finished == [("FAILED", "handoff")]


def test_a_crashing_pretest_validator_is_not_silently_ignored(tmp_path):
    """A bug in the validator must not switch the gate off without a trace."""
    class Repo:
        def task_spec(self, tid):
            return TaskSpec(id=tid, project_id="p", title="t", description="d",
                            acceptance_criteria=["ok"])

    pipeline = ReviewPipeline.__new__(ReviewPipeline)
    pipeline.repo, pipeline.attempt_manager = Repo(), None
    pipeline.pretest = SimpleNamespace(baseline=None, validate=_boom(TypeError("bug")))
    with pytest.raises(TypeError, match="bug"):
        pipeline._pretest("T1", tmp_path)
    # An environment problem stays best effort: the test gate still runs.
    pipeline.pretest = SimpleNamespace(baseline=None, validate=_boom(ValueError("no repo")))
    assert pipeline._pretest("T1", tmp_path) is None


def _boom(exc):
    def validate(*a, **k):
        raise exc
    return validate


def test_resume_stuck_merges_the_source_the_completion_chose(tmp_path):
    """A crash after MERGE_QUEUED must not make the restart pick another attempt."""
    from ai_dev_team.pipeline import resume_stuck, stored_merge_source

    work = tmp_path / "attempt-1"
    work.mkdir()
    seen = []

    class Repo:
        def list_tasks(self, pid):
            return [{"id": "T1", "status": S.MERGE_QUEUED.value}]

        def latest_artifact(self, tid, kind):
            assert kind == "MERGE_SOURCE"
            return {"metadata": {"worktree": str(work), "branch": "aidt/attempt-1",
                                 "attempt_id": "a1"}}

    class Merger:
        attempt_manager = SimpleNamespace(get=lambda aid: f"attempt:{aid}")

        def process(self, tid, source=None):
            seen.append(source)
            return S.MERGED

    out = resume_stuck(Repo(), "p1", pipeline=None, merger=Merger())
    assert out == {"T1": S.MERGED.value}
    assert seen == [(work, "aidt/attempt-1", "attempt:a1")]
    # Nothing stored (or a vanished worktree): fall back to the default source.
    assert stored_merge_source(_NoArtifacts(), "T1") is None


class _NoArtifacts:
    def latest_artifact(self, tid, kind):
        return None
