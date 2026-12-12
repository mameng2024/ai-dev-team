"""Test responsibility boundaries: targeted per task, full only at integration/acceptance.

Every stage runs the project's own commands through ``Tester.run_checks``. Only the
per-task gate passes ``scope_files``; the merge regression and the acceptance run must
keep the whole suite. ``TestReport.scope`` records which of the two actually ran so a
targeted pass can never be reported as a full-project pass.
"""
from pathlib import Path

import pytest
from pydantic import ValidationError

from ai_dev_team.domain import TaskSpec
from ai_dev_team.gitdiff import DiffBundle
from ai_dev_team.pipeline import ReviewPipeline
from ai_dev_team.reviewer import build_input
from ai_dev_team.tester import (
    Tester,
    TestReport,
    load_project_commands,
    targeted_test_commands,
)


def _repo(tmp_path: Path) -> Path:
    (tmp_path / "tests").mkdir()
    for name in ("test_ui_smoke.py", "test_flow.py", "test_call_log.py", "test_runs.py"):
        (tmp_path / "tests" / name).write_text("def test_ok():\n    assert True\n")
    (tmp_path / "src" / "ai_dev_team").mkdir(parents=True)
    (tmp_path / "src" / "ai_dev_team" / "app.html").write_text("<html></html>")
    (tmp_path / "src" / "ai_dev_team" / "flow.py").write_text("x = 1\n")
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")
    return tmp_path


def test_targeted_scope_selects_ui_smoke_for_asset_tasks(tmp_path):
    ws = _repo(tmp_path)
    cmds = targeted_test_commands(
        ws, ["src/ai_dev_team/app.html", "tests/test_ui_smoke.py"])
    assert cmds == [["python", "-m", "pytest", "-q", "tests/test_ui_smoke.py"]]


def test_targeted_scope_selects_matching_module_tests(tmp_path):
    ws = _repo(tmp_path)
    assert targeted_test_commands(ws, ["src/ai_dev_team/flow.py"]) == [
        ["python", "-m", "pytest", "-q", "tests/test_flow.py"]]


def test_targeted_scope_keeps_several_related_files(tmp_path):
    ws = _repo(tmp_path)
    cmds = targeted_test_commands(
        ws, ["src/ai_dev_team/flow.py", "tests/test_call_log.py"])
    assert cmds == [["python", "-m", "pytest", "-q",
                     "tests/test_flow.py", "tests/test_call_log.py"]]


def test_unknown_files_fall_back_to_the_full_suite(tmp_path):
    """Never guess a narrow scope: an unmapped change keeps the project's own commands."""
    ws = _repo(tmp_path)
    assert targeted_test_commands(ws, ["docs/readme.md"]) == []
    assert load_project_commands(ws)[0] == [["python", "-m", "pytest", "-q"]]


def test_acceptance_criteria_decide_which_tests_run(tmp_path):
    """A criterion naming three suites must run all three, even if the task owns one.

    Deriving the gate from `owned_files` alone silently dropped test_flow.py and
    test_jobs.py: the Reviewer then rejected the task for a gap no code change could
    close. The criteria are the contract, so they win.
    """
    ws = _repo(tmp_path)
    (ws / "tests" / "test_jobs.py").write_text("def test_ok():\n    assert True\n")
    cmds = targeted_test_commands(
        ws, ["src/ai_dev_team/app.html", "tests/test_ui_smoke.py"],
        acceptance_criteria=[("uv run pytest tests/test_ui_smoke.py tests/test_flow.py "
                             "tests/test_jobs.py -q")])
    assert cmds == [["python", "-m", "pytest", "-q",
                     "tests/test_ui_smoke.py", "tests/test_flow.py", "tests/test_jobs.py"]]


def test_acceptance_criteria_cannot_escape_tests_dir(tmp_path):
    """Criteria are plan input: a traversal or a missing file is ignored, not executed."""
    ws = _repo(tmp_path)
    outside = tmp_path / "evil_test.py"
    outside.write_text("def test_x():\n    assert False\n")
    cmds = targeted_test_commands(
        ws, ["src/ai_dev_team/flow.py"],
        acceptance_criteria=["pytest ../evil_test.py tests/test_flow.py"])
    assert cmds == [["python", "-m", "pytest", "-q", "tests/test_flow.py"]]


def test_owned_test_paths_outside_tests_dir_are_rejected(tmp_path):
    """`owned_files` comes from a plan, so it must not widen the gate to foreign code.

    An absolute path, a `../` traversal, or a test outside `tests/` would otherwise let a
    task satisfy its gate with files the worktree does not even contain.
    """
    ws = _repo(tmp_path)
    (ws / "src" / "test_evil.py").write_text("def test_ok():\n    assert True\n")
    (tmp_path / "test_escape.py").write_text("def test_ok():\n    assert True\n")
    for claimed in ("../test_escape.py", "tests/../../test_escape.py",
                    str(tmp_path / "test_escape.py"), "src/test_evil.py"):
        assert targeted_test_commands(ws, [claimed]) == [], claimed


def test_module_stem_runs_every_related_test_file(tmp_path):
    """A stem-only mapping used to skip `test_flow_integration.py`.

    A task breaking `flow` could then pass its gate on a green `test_flow.py` alone.
    """
    ws = _repo(tmp_path)
    (ws / "tests" / "test_flow_integration.py").write_text("def test_ok():\n    assert True\n")
    cmds = targeted_test_commands(ws, ["src/ai_dev_team/flow.py"])
    assert cmds == [["python", "-m", "pytest", "-q",
                     "tests/test_flow.py", "tests/test_flow_integration.py"]]


def test_report_marks_targeted_runs_and_never_claims_a_full_pass():
    targeted = TestReport(passed=True, scope="targeted")
    full = TestReport(passed=True)
    assert targeted.is_full_run is False
    assert full.is_full_run is True
    # Default must stay "full": an unlabelled report is the conservative reading.
    assert TestReport(passed=True).scope == "full"


def test_targeted_summary_is_distinguishable_from_a_full_pass():
    targeted = TestReport(passed=True, scope="targeted").summary()
    full = TestReport(passed=True, scope="full").summary()
    assert targeted.startswith("overall: PASS (targeted")
    assert full.startswith("overall: PASS") and "targeted" not in full


def _empty_diff() -> DiffBundle:
    return DiffBundle(base_ref="HEAD", head_sha=None)


def test_reviewer_is_told_targeted_tests_are_expected():
    task = TaskSpec(id="t", project_id="p", title="Adjust UI", description="d")
    inp = build_input(task, [], _empty_diff(),
                      TestReport(passed=True, scope="targeted"))
    assert any("targeted run" in w for w in inp.warnings)
    full = build_input(task, [], _empty_diff(),
                       TestReport(passed=True, scope="full"))
    assert not any("targeted run" in w for w in full.warnings)


def test_run_checks_labels_a_narrowed_run_targeted(tmp_path, monkeypatch):
    """The label must be produced by run_checks itself, not by the caller.

    Narrowing `commands` without setting `scope` would report a task-scoped run as a
    whole-project pass; only a test at this boundary can catch that.
    """
    ws = _repo(tmp_path)
    (ws / ".ai-dev-team.yaml").write_text("test_commands:\n  - [python, -c, 'pass']\n")
    monkeypatch.setattr("ai_dev_team.tester.targeted_test_commands",
                        lambda workspace, owned, criteria=None: [["python", "-c", "pass"]])
    report = Tester().run_checks(ws, scope_files=["src/ai_dev_team/flow.py"])
    assert report.scope == "targeted"
    assert report.is_full_run is False
    assert report.summary().startswith("overall: PASS (targeted")


def test_unscoped_run_checks_reports_full(tmp_path):
    ws = _repo(tmp_path)
    (ws / ".ai-dev-team.yaml").write_text("test_commands:\n  - [python, -c, 'pass']\n")
    report = Tester().run_checks(ws)
    assert report.scope == "full"
    assert report.summary().startswith("overall: PASS")
    assert "targeted" not in report.summary()


def test_scope_vocabulary_is_closed():
    with pytest.raises(ValidationError):
        TestReport(passed=True, scope="fullsuite")


def _pipeline(tmp_path, repo):
    pipeline = ReviewPipeline.__new__(ReviewPipeline)
    pipeline.repo = repo
    pipeline.tester = Tester()
    pipeline.workspace_fn = lambda task_id: tmp_path
    pipeline.pretest = _OkPreTest()
    pipeline.attempt_manager = None
    pipeline.base_ref = "HEAD"
    return pipeline


class _Report:
    ok = True

    def as_dict(self):
        return {}


class _OkPreTest:
    baseline = None

    def validate(self, *args, **kwargs):
        return _Report()


class _PipelineRepo:
    """Minimal repository surface used by process()/_review() before the gate."""

    def __init__(self, status=None):
        self._status = status

    def status_of(self, task_id):
        return self._status

    def task_spec(self, task_id):
        return TaskSpec(id=task_id, project_id="p", title="t", description="d",
                        owned_files=["src/ai_dev_team/app.html"])

    def add_artifact(self, *args, **kwargs):
        return None

    def latest_artifact(self, task_id, artifact_type):
        return None

    def rework_notes(self, task_id):
        return []

    def fail_tests(self, task_id, failures, **kwargs):
        from ai_dev_team.domain import TaskStatus
        return TaskStatus.REWORK


def test_process_narrows_the_task_gate(tmp_path, monkeypatch):
    """A regression that drops scope_files from process() must fail this test."""
    from ai_dev_team.domain import TaskStatus

    seen: list[list[str] | None] = []

    def fake_run_checks(self, workspace, scope_files=None, acceptance_criteria=None):
        seen.append(scope_files)
        return TestReport(passed=False, scope="targeted" if scope_files else "full")

    monkeypatch.setattr(Tester, "run_checks", fake_run_checks)
    pipeline = _pipeline(tmp_path, _PipelineRepo(status=TaskStatus.TESTING))
    assert pipeline.process("p:t") == TaskStatus.REWORK
    assert seen == [["src/ai_dev_team/app.html"]]


def test_review_re_run_stays_scoped(tmp_path, monkeypatch):
    """A regression that makes _review() narrow differently must fail this test."""
    seen: list[list[str] | None] = []

    def fake_run_checks(self, workspace, scope_files=None, acceptance_criteria=None):
        seen.append(scope_files)
        return TestReport(passed=True, scope="targeted" if scope_files else "full")

    def stop_after_gate(*args, **kwargs):
        raise RuntimeError("stop after the gate call")

    monkeypatch.setattr(Tester, "run_checks", fake_run_checks)
    monkeypatch.setattr("ai_dev_team.pipeline.collect_diff", stop_after_gate)
    pipeline = _pipeline(tmp_path, _PipelineRepo())
    with pytest.raises(RuntimeError):
        pipeline._review("p:t")
    assert seen == [["src/ai_dev_team/app.html"]]


def test_underscore_stems_are_not_mapped(tmp_path):
    """Private modules have no predictable test file; fall back to the full suite."""
    ws = _repo(tmp_path)
    (ws / "tests" / "test__internal.py").write_text("def test_ok():\n    assert True\n")
    assert targeted_test_commands(ws, ["src/ai_dev_team/_internal.py"]) == []


def test_substring_stem_matching_is_intentionally_broad(tmp_path):
    """`run.py` also selects `test_runs.py`: over-selecting is the safe direction,
    under-selecting could pass a task that broke a related test."""
    ws = _repo(tmp_path)
    assert targeted_test_commands(ws, ["src/ai_dev_team/run.py"]) == [
        ["python", "-m", "pytest", "-q", "tests/test_runs.py"]]


def test_no_gate_module_narrows_its_test_run():
    """Only the merge stage may narrow; verification and acceptance must not.

    `merger.py` runs the tests covering the merge (its scope comes from the merged
    commit's changed files), while the verification task owns the complete suite and
    acceptance consumes that stored full run. Acceptance must therefore not call
    ``run_checks`` at all — it validates a stored report instead.
    """
    import ast
    import inspect

    from ai_dev_team import acceptance, merger, verification

    # Acceptance no longer runs tests: it validates the verification task's report.
    assert "run_checks" not in inspect.getsource(acceptance)

    # Verification and the merge stage both call run_checks; verification must stay
    # unscoped (it is the full-suite owner), the merge stage may pass its own scope.
    allowed_scope = {"ai_dev_team.merger"}
    for module in (merger, verification):
        calls = [n for n in ast.walk(ast.parse(inspect.getsource(module)))
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                 and n.func.attr == "run_checks"]
        assert calls, f"{module.__name__}: no run_checks call found"
        for c in calls:
            # run_checks(workspace) passes the workspace positionally, so at most one
            # positional argument is correct.
            assert len(c.args) <= 1, (
                f"{module.__name__}: extra positional scope at line {c.lineno}")
            if module.__name__ in allowed_scope:
                continue
            assert not any(k.arg == "scope_files" for k in c.keywords), (
                f"{module.__name__}: scope_files at line {c.lineno}")


# ---------------------------------------------------------------- commit binding

def test_run_checks_stamps_the_workspace_head(tmp_path):
    """A report must say what code it verified, or nothing can safely reuse it."""
    ws = _repo(tmp_path)
    (ws / ".ai-dev-team.yaml").write_text("test_commands:\n  - [python, -c, 'pass']\n")
    import subprocess
    subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
    subprocess.run(["git", "add", "-A"], cwd=ws, check=True)
    subprocess.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=t",
                    "commit", "-qm", "init"], cwd=ws, check=True)
    report = Tester().run_checks(ws)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ws, check=False,
                          capture_output=True, text=True).stdout.strip()
    assert report.commit_sha == head
    assert not report.is_stale_for(head)


def test_report_for_other_code_is_stale():
    before = TestReport(passed=True, commit_sha="a" * 40)
    assert before.is_stale_for("b" * 40)
    assert before.is_stale_for(None)
    assert TestReport(passed=True).is_stale_for("a" * 40), "unstamped results never count"


def test_reviewer_reuses_a_fresh_stored_report(tmp_path, monkeypatch):
    """The Reviewer must not re-run tests that already cover the same code."""
    from ai_dev_team.pipeline import ReviewPipeline

    ws = _repo(tmp_path)
    recorded = TestReport(passed=True, scope="targeted", commit_sha="c" * 40,
                          content_stamp="stamp-1")
    calls: list = []

    class Repo:
        def latest_artifact(self, task_id, kind):
            return {"metadata": recorded.model_dump()}

        def task_spec(self, task_id):
            return TaskSpec(id=task_id, project_id="p", title="t", description="d",
                            owned_files=["src/ai_dev_team/app.html"])

    def fake_checks(self, workspace, scope_files=None, commit_sha=None, acceptance_criteria=None):
        calls.append(scope_files)
        return TestReport(passed=True, scope="targeted", commit_sha="c" * 40)

    monkeypatch.setattr(Tester, "run_checks", fake_checks)
    monkeypatch.setattr("ai_dev_team.pipeline._workspace_stamp", lambda w: "stamp-1")
    pipeline = ReviewPipeline.__new__(ReviewPipeline)
    pipeline.repo = Repo()
    pipeline.tester = Tester()
    reused = pipeline._reusable_report("p:t", ws)
    assert reused.commit_sha == recorded.commit_sha
    assert reused.scope == "targeted"
    assert calls == [], "a fresh stored report must be reused, not re-run"


def test_reviewer_reruns_when_the_stored_report_is_stale(tmp_path, monkeypatch):
    from ai_dev_team.pipeline import ReviewPipeline

    ws = _repo(tmp_path)
    stale = TestReport(passed=True, scope="targeted", commit_sha="d" * 40,
                       content_stamp="stamp-old")
    calls: list = []

    class Repo:
        def latest_artifact(self, task_id, kind):
            return {"metadata": stale.model_dump()}

        def task_spec(self, task_id):
            return TaskSpec(id=task_id, project_id="p", title="t", description="d",
                            owned_files=["src/ai_dev_team/app.html"])

    def fake_checks(self, workspace, scope_files=None, commit_sha=None, acceptance_criteria=None):
        calls.append(scope_files)
        return TestReport(passed=True, scope="targeted", commit_sha="e" * 40)

    monkeypatch.setattr(Tester, "run_checks", fake_checks)
    monkeypatch.setattr("ai_dev_team.pipeline._workspace_stamp", lambda w: "stamp-new")
    pipeline = ReviewPipeline.__new__(ReviewPipeline)
    pipeline.repo = Repo()
    pipeline.tester = Tester()
    fresh = pipeline._reusable_report("p:t", ws)
    assert calls == [["src/ai_dev_team/app.html"]], "stale evidence must be replaced"
    assert fresh.commit_sha == "e" * 40


def test_acceptance_refuses_a_missing_full_report():
    """No stored full-suite report means no acceptance — it must not silently re-run."""
    from ai_dev_team.acceptance import AcceptanceError, ManagerAcceptance

    class Repo:
        def test_reports(self, task_ids):
            return []

    acc = ManagerAcceptance.__new__(ManagerAcceptance)
    acc.repo = Repo()
    acc.wt = type("W", (), {"repo": "nope"})()
    with pytest.raises(AcceptanceError, match="no stored full-suite test report"):
        acc._verified_full_suite({"task_ids": ["p:T1"]}, "f" * 40)


def test_acceptance_refuses_a_targeted_report_as_evidence():
    from ai_dev_team.acceptance import AcceptanceError, ManagerAcceptance

    targeted = TestReport(passed=True, scope="targeted", commit_sha="f" * 40)

    class Repo:
        def test_reports(self, task_ids):
            return [{"seq": 1, "task_id": "p:T1", "commit_sha": targeted.commit_sha,
                     "metadata": targeted.model_dump()}]

    acc = ManagerAcceptance.__new__(ManagerAcceptance)
    acc.repo = Repo()
    acc.wt = type("W", (), {"repo": "nope"})()
    with pytest.raises(AcceptanceError, match="no stored full-suite test report"):
        acc._verified_full_suite({"task_ids": ["p:T1"]}, "f" * 40)


def test_acceptance_refuses_a_stale_full_report():
    from ai_dev_team.acceptance import AcceptanceError, ManagerAcceptance

    old = TestReport(passed=True, commit_sha="1" * 40)

    class Repo:
        def test_reports(self, task_ids):
            return [{"seq": 1, "task_id": "p:T1", "commit_sha": old.commit_sha,
                     "metadata": old.model_dump()}]

    acc = ManagerAcceptance.__new__(ManagerAcceptance)
    acc.repo = Repo()
    acc.wt = type("W", (), {"repo": "nope"})()
    with pytest.raises(AcceptanceError, match="does not cover integration"):
        acc._verified_full_suite({"task_ids": ["p:T1"]}, "2" * 40)


def test_acceptance_refuses_a_failing_full_report():
    from ai_dev_team.acceptance import AcceptanceError, ManagerAcceptance

    failed = TestReport(passed=False, commit_sha="3" * 40)

    class Repo:
        def test_reports(self, task_ids):
            return [{"seq": 1, "task_id": "p:T1", "commit_sha": failed.commit_sha,
                     "metadata": failed.model_dump()}]

        def passing_regressions(self, shas):
            return set(shas)

    acc = ManagerAcceptance.__new__(ManagerAcceptance)
    acc.repo = Repo()
    acc.wt = type("W", (), {"repo": "nope"})()
    with pytest.raises(AcceptanceError, match="failed"):
        acc._verified_full_suite({"task_ids": ["p:T1"]}, "3" * 40)


def test_reviewer_reruns_when_only_uncommitted_content_changed(tmp_path, monkeypatch):
    """Developers never commit, so two attempts share a HEAD but not their files.

    Keying reuse on HEAD alone would hand the Reviewer a pass computed for code that is
    no longer on disk — the exact hole a content stamp closes.
    """
    from ai_dev_team.pipeline import ReviewPipeline

    ws = _repo(tmp_path)
    recorded = TestReport(passed=True, scope="targeted", commit_sha="a" * 40,
                          content_stamp="a" * 40 + "+before")
    calls: list = []

    class Repo:
        def latest_artifact(self, task_id, kind):
            return {"metadata": recorded.model_dump()}

        def task_spec(self, task_id):
            return TaskSpec(id=task_id, project_id="p", title="t", description="d",
                            owned_files=["src/x.py"])

    def fake_checks(self, workspace, scope_files=None, commit_sha=None, acceptance_criteria=None):
        calls.append(scope_files)
        return TestReport(passed=True, scope="targeted", commit_sha="a" * 40,
                          content_stamp="a" * 40 + "+after")

    monkeypatch.setattr(Tester, "run_checks", fake_checks)
    # Same HEAD, different working-tree content.
    monkeypatch.setattr("ai_dev_team.pipeline._workspace_stamp",
                        lambda w: "a" * 40 + "+after")
    pipeline = ReviewPipeline.__new__(ReviewPipeline)
    pipeline.repo = Repo()
    pipeline.tester = Tester()
    fresh = pipeline._reusable_report("p:t", ws)
    assert calls == [["src/x.py"]], "uncommitted changes must force a re-run"
    assert fresh.content_stamp.endswith("+after")


def test_workspace_stamp_tracks_uncommitted_edits(tmp_path):
    """The stamp must change when a file changes, even though HEAD does not."""
    import subprocess

    from ai_dev_team.tester import _workspace_head, _workspace_stamp

    ws = tmp_path
    (ws / "a.txt").write_text("one")
    subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
    subprocess.run(["git", "add", "-A"], cwd=ws, check=True)
    subprocess.run(["git", "-c", "user.email=t@e.com", "-c", "user.name=t",
                    "commit", "-qm", "init"], cwd=ws, check=True)
    before_head, before = _workspace_head(ws), _workspace_stamp(ws)
    (ws / "a.txt").write_text("two")
    after_head, after = _workspace_head(ws), _workspace_stamp(ws)
    assert after_head == before_head, "HEAD is unchanged by an uncommitted edit"
    assert after != before, "the stamp must follow the content"
    assert TestReport(passed=True, commit_sha=before_head,
                      content_stamp=before).is_stale_for_workspace(after)
