"""Final acceptance: program checks decide, the Manager only judges with evidence,
the person has the last word."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ai_dev_team.acceptance import (
    AcceptanceError,
    ManagerAcceptance,
    ManagerJudgement,
    apply_guardrails,
    collect_screenshots,
    decide,
    replan_request,
    state,
    unsafe_command,
)
from ai_dev_team.agents.planning import AcceptanceCheck, ProjectPlan
from ai_dev_team.contract import RequirementContract
from ai_dev_team.domain import TaskSpec
from ai_dev_team.jobs import JobError, build_argv
from ai_dev_team.llm import LLMError
from ai_dev_team.settings_server import acceptance_file
from ai_dev_team.worktrees import WorktreeManager, git

PY = sys.executable


def sh(cwd, *a):
    return git(Path(cwd), *a).stdout.strip()


class FakeLLM:
    def __init__(self, judgement=None, fail=False):
        self.judgement, self.fail, self.calls = judgement, fail, []

    def complete_json(self, agent_id, system, user, schema, task_id=None):
        self.calls.append((agent_id, user))
        if self.fail:
            raise LLMError("all models failed")
        return self.judgement


def plan_with(checks, extra_criteria=()):
    return ProjectPlan(summary="dark mode", milestones=[{"name": "m", "goal": "g"}],
                       completion_criteria=[c.criterion for c in checks] + list(extra_criteria),
                       acceptance_checks=checks)


@pytest.mark.parametrize("cmd,ok", [
    (["python", "-m", "pytest", "-q", "tests/test_x.py"], True),
    (["npx", "playwright", "test", "e2e/settings.spec.ts"], True),
    (["xcodebuild", "test", "-scheme", "App"], True),
    (["rm", "-rf", "build"], False),
    (["curl", "https://example.com"], False),
    (["git", "push"], False),
    (["python", "-c", "import os"], False),
    (["python3.12", "-c", "x"], False),
    (["node", "-e", "x"], False),
    (["cat", "/etc/passwd"], False),
    (["pytest", "../other"], False),
    (["cat", ".env"], False),
    (["npm", "test"], True),
    (["git", "status"], True),
    (["npm", "install"], False),
    (["unknown-tool", "test"], False),
    (["find", ".", "-delete"], False),
    (["go", "test", "./..."], True),
    ([], False),
    # v10.49: launchers must be judged by what they launch, not by their first token.
    (["uv", "run", "pytest", "-q"], True),
    (["uv", "run", "python", "-m", "pytest", "tests"], True),
    (["uv", "run", "python", "-c", "print(1)"], False),
    (["uv", "run", "sh", "-c", "id"], False),
    (["uv", "run", "--with", "requests", "pytest"], False),
    (["uv", "run"], False),
    (["uv", "pip", "install", "requests"], False),
    (["uv", "pip", "list"], True),
    (["uv", "sync"], True),
    (["make", "test"], True),
    (["make", "-j2", "check"], True),
    (["make"], False),
    (["make", "deploy"], False),
    (["just", "test"], True),
    (["just", "release"], False),
    (["rake", "test"], True),
    (["rake", "deploy"], False),
    (["mvn", "test"], True),
    (["mvn", "-q", "verify"], True),
    (["mvn", "exec:java"], False),
    (["gradle", "test"], True),
    (["gradle", "run"], False),
    (["dotnet", "test"], True),
    (["dotnet", "run"], False),
    (["php", "-l", "app.php"], True),
    (["php", "artisan", "test"], True),
    (["php", "-r", "echo 1;"], False),
    (["php", "index.php"], False),
    (["composer", "test"], True),
    (["composer", "install"], False),
    (["bundle", "exec", "rspec"], True),
    (["bundle", "exec", "rake", "test"], True),
    (["bundle", "exec", "rake", "deploy"], False),
    (["bundle", "exec", "sh", "-c", "id"], False),
])
def test_unsafe_command(cmd, ok):
    assert (unsafe_command(cmd) is None) is ok


def test_plan_checks_fill_missing_criteria_as_manual():
    p = plan_with([AcceptanceCheck(criterion="tests", kind="command", command=["pytest"])],
                  extra_criteria=["looks good"])
    kinds = {c.criterion: c.kind for c in p.checks()}
    assert kinds == {"tests": "command", "looks good": "manual"}


def test_guardrails_program_decides_and_manual_never_met():
    from ai_dev_team.acceptance import CheckOutcome
    p = plan_with([
        AcceptanceCheck(criterion="export works", kind="command", command=["pytest"]),
        AcceptanceCheck(criterion="looks nice", kind="manual", how_to_verify="open settings"),
        AcceptanceCheck(criterion="copy is clear", kind="manual"),
    ])
    j = ManagerJudgement(criteria=[
        {"criterion": "export works", "status": "met", "evidence": "trust me"},
        {"criterion": "looks nice", "status": "met", "evidence": "css changed"},
    ])
    out = [CheckOutcome(criterion="export works", command=["pytest"], exit_code=1,
                        output_tail="1 failed")]
    r = {c.criterion: c for c in apply_guardrails(p, j, out)}
    assert r["export works"].status == "unmet" and r["export works"].decided_by == "program"
    assert r["looks nice"].status == "needs_human" and r["looks nice"].decided_by == "guardrail"
    assert r["looks nice"].how_to_verify == "open settings"
    assert r["copy is clear"].status == "needs_human"


def test_guardrails_never_bind_a_judgement_by_position():
    """An uncovered criterion must not inherit the vote at the same index.

    Regression: `by_text.get(...) or ordered[i]` bound plan check #0 to whatever
    judgement the model listed first. When the model drops or reorders a criterion,
    that silently decides an unrelated requirement (decided_by="manager") from
    evidence written for another one.
    """
    p = plan_with([
        AcceptanceCheck(criterion="export works", kind="manual"),
        AcceptanceCheck(criterion="copy is clear", kind="manual"),
    ])
    j = ManagerJudgement(criteria=[
        {"criterion": "copy is clear", "status": "unmet", "evidence": "typos in copy"},
    ])
    r = {c.criterion: c for c in apply_guardrails(p, j, [])}
    assert r["export works"].status == "needs_human"
    assert r["export works"].decided_by == "guardrail"
    assert r["copy is clear"].status == "unmet"
    assert r["copy is clear"].decided_by == "manager"
    assert r["copy is clear"].evidence == "typos in copy"


def test_guardrails_match_a_criterion_despite_formatting_noise():
    """Spacing/punctuation/case differences are not a different requirement."""
    p = plan_with([AcceptanceCheck(criterion="export works", kind="manual"),
                   AcceptanceCheck(criterion="Looks nice.", kind="manual")])
    j = ManagerJudgement(criteria=[
        {"criterion": "  looks   NICE ", "status": "unmet", "evidence": "layout broken"},
    ])
    r = {c.criterion: c for c in apply_guardrails(p, j, [])}
    assert r["Looks nice."].status == "unmet"
    assert r["Looks nice."].decided_by == "manager"
    assert r["export works"].status == "needs_human"


@pytest.fixture
def proj(tmp_path, repo, monkeypatch):
    monkeypatch.setenv("AI_DEV_TEAM_HOME", str(tmp_path / "home"))
    # Checks say `python`; make it the interpreter running the tests, venv or not.
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.setenv("PATH", str(Path(PY).parent) + os.pathsep + os.environ.get("PATH", ""))
    project = tmp_path / "MiniTot"
    (project / "tests").mkdir(parents=True)
    sh(project, "init", "-q", "-b", "main")
    (project / "app.py").write_text("def greet():\n    return 'hi'\n")
    (project / "tests" / "test_app.py").write_text(
        "from app import greet\n\ndef test_greet():\n    assert greet() == 'hi'\n")
    (project / "tests" / "test_fail.py").write_text("def test_no():\n    assert False\n")
    (project / "shot.py").write_text(
        "from pathlib import Path\np = Path('.ai-dev-team/acceptance')\n"
        "p.mkdir(parents=True, exist_ok=True)\n(p / 'settings.png').write_bytes(b'png')\n")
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


def _complete(repo):
    with repo.db.transaction() as conn:
        conn.execute("UPDATE tasks SET status='COMPLETED' WHERE id='p1:T1'")
    _store_full_suite(repo)


def _store_full_suite(repo, passed=True, commit_sha=None):
    """Record the verification task's full-suite evidence.

    Acceptance no longer runs pytest itself: it validates the report the verification
    task (UI09) stored, so every acceptance test must provide one first.
    """
    from ai_dev_team.tester import TestReport

    head = commit_sha
    if head is None:
        project = repo.get_project("p1")
        r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=project["repo_path"],
                           capture_output=True, text=True, check=False)
        head = r.stdout.strip() or None
    repo.add_artifact("p1:T1", "TEST_REPORT",
                      TestReport(passed=passed, scope="full", commit_sha=head).model_dump())
    return head


PASS = AcceptanceCheck(criterion="greets", kind="command",
                       command=["python", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                "tests/test_app.py"])
FAIL = AcceptanceCheck(criterion="never", kind="command",
                       command=["python", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                "tests/test_fail.py"])
SHOT = AcceptanceCheck(criterion="screenshot taken", kind="command", command=["python", "shot.py"])
LOOK = AcceptanceCheck(criterion="dark mode looks right", kind="manual",
                       how_to_verify="open Settings, switch theme")


def test_acceptance_progress_reports_the_running_step(proj):
    repo = proj[0]
    assert repo.acceptance_progress("p1")["running"] is False
    repo.add_event("ACCEPTANCE_STARTED", project_id="p1")
    repo.add_event("ACCEPTANCE_STEP", project_id="p1", step="tests")
    progress = repo.acceptance_progress("p1")
    assert progress["running"] is True
    assert progress["step"] == "tests" and progress["since"]

    repo.add_event("ACCEPTANCE_STEP", project_id="p1", step="manager")
    assert repo.acceptance_progress("p1")["step"] == "manager"
    repo.add_event("ACCEPTANCE_ENDED", project_id="p1")
    assert repo.acceptance_progress("p1")["running"] is False


def test_acceptance_refuses_until_tasks_done(proj):
    repo, wt, _ = proj
    with pytest.raises(AcceptanceError, match="no saved plan"):
        ManagerAcceptance(FakeLLM(), repo, wt).run("p1")
    _save(repo, [PASS])
    assert state(repo, "p1", wt)["status"] == "IN_PROGRESS"
    assert state(repo, "p1", wt)["checks"][0]["criterion"] == "greets"
    with pytest.raises(AcceptanceError, match="not finished"):
        ManagerAcceptance(FakeLLM(), repo, wt).run("p1")


def test_full_flow_ready_then_human_approves(proj):
    repo, wt, _ = proj
    _save(repo, [PASS, SHOT, LOOK])
    _complete(repo)
    assert state(repo, "p1", wt)["status"] == "NEEDS_MANAGER_CHECK"
    llm = FakeLLM(ManagerJudgement(criteria=[
        {"criterion": "dark mode looks right", "status": "met", "evidence": "css"}],
        summary="looks complete", human_focus=["check contrast"]))
    report = ManagerAcceptance(llm, repo, wt).run("p1")
    assert report.verdict == "READY_FOR_HUMAN" and report.tests_passed
    by = {c.criterion: c.status for c in report.criteria}
    assert by == {"greets": "met", "screenshot taken": "met",
                  "dark mode looks right": "needs_human"}
    assert report.screenshots == [".ai-dev-team/acceptance/settings.png"]
    assert "Command checks" in llm.calls[0][1]
    st = state(repo, "p1", wt)
    assert st["status"] == "AWAITING_HUMAN"
    with pytest.raises(AcceptanceError, match="note"):
        decide(repo, "p1", wt, approve=False, note="  ")
    assert decide(repo, "p1", wt, approve=True)["status"] == "APPROVED"
    # new work on integration -> the decision no longer covers it
    integ = wt.ensure_integration()
    (integ / "new.txt").write_text("x")
    sh(integ, "add", "new.txt")
    sh(integ, "commit", "-qm", "more")
    st = state(repo, "p1", wt)
    assert st["status"] == "NEEDS_MANAGER_CHECK" and st["stale"]
    with pytest.raises(AcceptanceError, match="Manager acceptance check first"):
        decide(repo, "p1", wt, approve=True)


def test_gaps_need_force_and_reject_builds_replan_request(proj):
    repo, wt, _ = proj
    _save(repo, [PASS, FAIL])
    _complete(repo)
    report = ManagerAcceptance(FakeLLM(ManagerJudgement(summary="ok")), repo, wt).run("p1")
    assert report.verdict == "GAPS"
    assert any("never" in f for f in report.follow_ups)
    with pytest.raises(AcceptanceError, match="--force"):
        decide(repo, "p1", wt, approve=True)
    st = decide(repo, "p1", wt, approve=False, note="button is too small")
    assert st["status"] == "REJECTED"
    req = replan_request(st, "button is too small")
    assert "add dark mode" in req and "button is too small" in req and "never" in req
    assert decide(repo, "p1", wt, approve=True, force=True)["status"] == "APPROVED"

def test_check_results_keep_the_failing_command_output(proj):
    """The page shows what a failed acceptance command printed, not just its verdict."""
    repo, wt, _ = proj
    _save(repo, [PASS, FAIL])
    _complete(repo)
    ManagerAcceptance(FakeLLM(ManagerJudgement(summary="ok")), repo, wt).run("p1")
    results = {r["criterion"]: r for r in state(repo, "p1", wt)["check_results"]}
    passed, failed = results["greets"], results["never"]
    assert passed["exit_code"] == 0 and failed["exit_code"] not in (0, None)
    assert "test_fail.py" in failed["command"]
    assert failed["output_tail"].strip()      # the failing tail is kept for the page
    assert passed["output_tail"] == "" or "passed" in passed["output_tail"]


def test_acceptance_runs_plan_contract_and_blocks_gaps(proj):
    repo, wt, _ = proj
    good = RequirementContract(request="add dark mode", artifacts=["app.py"]).model_dump()
    _save(repo, [PASS], contract=good)
    _complete(repo)
    report = ManagerAcceptance(FakeLLM(ManagerJudgement()), repo, wt).run("p1")
    assert report.contract_report and report.contract_report["passed"]
    assert report.verdict == "READY_FOR_HUMAN"

    bad = RequirementContract(request="add dark mode", artifacts=["missing.py"]).model_dump()
    _save(repo, [PASS], contract=bad)
    report = ManagerAcceptance(FakeLLM(ManagerJudgement()), repo, wt).run("p1")
    assert report.contract_report and not report.contract_report["passed"]
    assert report.verdict == "GAPS"
    assert any("Requirement contract" in f for f in report.follow_ups)
    assert state(repo, "p1", wt)["contract"]["artifacts"] == ["missing.py"]


def test_model_failure_keeps_program_results(proj):
    repo, wt, _ = proj
    _save(repo, [PASS, LOOK])
    _complete(repo)
    report = ManagerAcceptance(FakeLLM(fail=True), repo, wt).run("p1")
    assert not report.manager_model_ok
    assert {c.criterion: c.status for c in report.criteria} == {
        "greets": "met", "dark mode looks right": "needs_human"}
    # The program checks passed, but the Manager model never judged the
    # rest: the verdict is GAPS, never READY_FOR_HUMAN, so the person
    # cannot approve program checks alone.
    assert report.verdict == "GAPS"
    assert report.follow_ups and "Manager 模型没有响应" in report.follow_ups[0]
    assert "all models failed" in report.follow_ups[0]
    assert state(repo, "p1", wt)["status"] == "GAPS"


def test_model_failure_cannot_be_approved_even_with_force(proj):
    repo, wt, _ = proj
    _save(repo, [PASS, LOOK])
    _complete(repo)
    report = ManagerAcceptance(FakeLLM(fail=True), repo, wt).run("p1")
    assert report.verdict == "GAPS"
    with pytest.raises(AcceptanceError, match="Manager 模型没有响应"):
        decide(repo, "p1", wt, approve=True, force=True)
    st = decide(repo, "p1", wt, approve=False, note="模型挂了，先修模型")
    assert st["status"] == "REJECTED"


def test_refused_command_goes_to_person(proj):
    repo, wt, _ = proj
    _save(repo, [AcceptanceCheck(criterion="deploy", kind="command", command=["rm", "-rf", "x"])])
    _complete(repo)
    report = ManagerAcceptance(FakeLLM(ManagerJudgement()), repo, wt).run("p1")
    c = report.criteria[0]
    assert c.status == "needs_human" and "not allowed" in c.evidence


def test_screenshot_endpoint_only_serves_artifact_images(proj, tmp_path):
    repo, wt, _ = proj
    integ = wt.ensure_integration()
    d = integ / ".ai-dev-team" / "acceptance"
    d.mkdir(parents=True)
    (d / "a.png").write_bytes(b"img")
    (integ / "app.png").write_bytes(b"outside")
    assert collect_screenshots(integ) == [".ai-dev-team/acceptance/a.png"]
    db = repo.db.path
    assert acceptance_file(db, "p1", ".ai-dev-team/acceptance/a.png") == (b"img", "image/png")
    assert acceptance_file(db, "p1", "app.png") is None
    assert acceptance_file(db, "p1", ".ai-dev-team/acceptance/../../app.py") is None


def test_job_argv_for_acceptance():
    assert build_argv("acceptance", {"project": "minitot"}) == (["acceptance", "minitot"],
                                                                "minitot")
    assert build_argv("accept", {"project": "minitot", "force": True})[0] == [
        "accept", "minitot", "--force"]
    assert build_argv("reject", {"project": "minitot", "note": "too dark"})[0] == [
        "reject", "minitot", "--note", "too dark", "--replan"]
    with pytest.raises(JobError):
        build_argv("reject", {"project": "minitot", "note": ""})


def test_resolve_command_prefers_project_venv(tmp_path, monkeypatch):
    from ai_dev_team.tester import resolve_command
    exe = tmp_path / ".venv" / "bin" / "python"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    assert resolve_command(["python", "x.py"], tmp_path) == [str(exe), "x.py"]
    assert resolve_command(["python3", "x.py"], tmp_path)[0] == str(exe)
    assert resolve_command(["npm", "test"], tmp_path) == ["npm", "test"]
    # pytest is only resolved to a workspace venv that really contains pytest
    (tmp_path / ".venv" / "bin" / "pytest").write_text("#!/bin/sh\n")
    assert resolve_command(["python", "-m", "pytest"], tmp_path) == [str(exe), "-m", "pytest"]


def test_resolve_command_ignores_half_built_workspace_venv(tmp_path, monkeypatch):
    """An interrupted `uv sync` leaves .venv/bin/python without pytest.

    The worktree must not shadow the host interpreter for test commands; doing so made
    every pre-test probe fail with "missing imports: pytest".
    """
    from ai_dev_team.tester import resolve_command
    exe = tmp_path / ".venv" / "bin" / "python"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    host = tmp_path / "host" / "python3"
    host.parent.mkdir()
    host.write_text("#!/bin/sh\n")
    host.chmod(0o755)
    env = {"PATH": str(host.parent)}
    resolved = resolve_command(["python", "-m", "pytest"], tmp_path, env)
    assert resolved == [str(host), "-m", "pytest"]
    # Non-test commands may still use the workspace interpreter.
    assert resolve_command(["python", "x.py"], tmp_path, env)[0] == str(exe)


def test_resolve_command_falls_back_to_python3(tmp_path):
    from ai_dev_team.tester import resolve_command
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    py3 = bin_dir / "python3"
    py3.write_text("#!/bin/sh\n")
    py3.chmod(0o755)
    env = {"PATH": str(bin_dir)}  # a Mac: python3 but no python
    assert resolve_command(["python", "-m", "pytest"], tmp_path / "ws", env) == \
        [str(py3), "-m", "pytest"]
    assert resolve_command(["python"], tmp_path / "ws", {"PATH": str(tmp_path / "none")}) == \
        ["python"]


# ---- v10.21: reverify (the unblock for stale test evidence) ----

def test_job_argv_for_reverify():
    assert build_argv("reverify", {"project": "minitot"}) == (["reverify", "minitot"],
                                                              "minitot")
    from ai_dev_team.jobs import LABELS, MUTATING, RUN_KINDS
    assert "reverify" in MUTATING and "reverify" in RUN_KINDS
    assert LABELS["reverify"] == "重新验证"
    with pytest.raises(JobError):
        build_argv("reverify", {"project": ""})


def _complete_without_report(repo):
    with repo.db.transaction() as conn:
        conn.execute("UPDATE tasks SET status='COMPLETED' WHERE id='p1:T1'")


def test_covering_report_probe(proj):
    from ai_dev_team.acceptance import covering_report
    from ai_dev_team.tester import TestReport

    repo, wt, _ = proj
    _save(repo, [PASS])
    wt.ensure_integration()
    # No report at all: nothing covers the integration HEAD.
    assert covering_report(repo, "p1", wt) is None
    # A pre-gate report with no commit (the aidt-demo case): "unknown", never covers.
    repo.add_artifact("p1:T1", "TEST_REPORT",
                      TestReport(passed=True, scope="full", commit_sha=None).model_dump())
    assert covering_report(repo, "p1", wt) is None
    # A full report stamped with the current HEAD covers it.
    head = _store_full_suite(repo)
    found = covering_report(repo, "p1", wt)
    assert found is not None and found.commit_sha == head and found.passed
    # A covering report that failed is not usable evidence either.
    repo.add_artifact("p1:T1", "TEST_REPORT",
                      TestReport(passed=False, scope="full", commit_sha=head).model_dump())
    assert covering_report(repo, "p1", wt) is None
    # A report for an unrelated commit does not cover the HEAD.
    repo.add_artifact("p1:T1", "TEST_REPORT",
                      TestReport(passed=True, scope="full",
                               commit_sha="0" * 40).model_dump())
    assert covering_report(repo, "p1", wt) is None


def test_state_flags_needs_reverify(proj):
    repo, wt, _ = proj
    _save(repo, [PASS])
    wt.ensure_integration()
    _complete_without_report(repo)
    st = state(repo, "p1", wt)
    assert st["status"] == "NEEDS_MANAGER_CHECK" and st["needs_reverify"] is True
    _store_full_suite(repo)
    assert state(repo, "p1", wt)["needs_reverify"] is False


def test_find_verification_task_id(proj):
    from ai_dev_team.acceptance import find_verification_task_id

    repo, _, _ = proj
    repo.create_tasks([TaskSpec(id="p1:T2", project_id="p1",
                                title="Verify the whole thing end to end",
                                description="d", acceptance_criteria=["ok"])])
    repo.save_plan("p1", "smoke", plan_with([PASS]).model_dump(), ["p1:T1", "p1:T2"])
    assert find_verification_task_id(repo, "p1") == "p1:T2"
    repo.save_plan("p1", "smoke", plan_with([PASS]).model_dump(), ["p1:T1"])
    assert find_verification_task_id(repo, "p1") == "p1:T1"


def test_reverify_cli_repairs_stale_evidence(proj, tmp_path, monkeypatch):
    """The aidt-demo unblock: a pre-gate report (commit unknown) refuses acceptance
    until reverify stamps a fresh one on the integration HEAD."""
    from typer.testing import CliRunner

    from ai_dev_team.acceptance import covering_report, state
    from ai_dev_team.cli import app
    from ai_dev_team.tester import TestReport

    repo, wt, _ = proj
    _save(repo, [PASS])
    _complete_without_report(repo)
    repo.add_artifact("p1:T1", "TEST_REPORT",
                      TestReport(passed=True, scope="full", commit_sha=None).model_dump())
    assert state(repo, "p1", wt)["needs_reverify"] is True
    monkeypatch.setenv("AI_DEV_TEAM_DB", str(tmp_path / "test.sqlite3"))
    result = CliRunner().invoke(app, ["reverify", "p1"])
    assert result.exit_code == 0, result.output
    assert "PASS" in result.output
    found = covering_report(repo, "p1", wt)
    assert found is not None and found.passed
    assert found.commit_sha == git(wt.repo, "rev-parse", "--verify", "--quiet",
                                   wt.integration_branch).stdout.strip()
    assert state(repo, "p1", wt)["needs_reverify"] is False


def test_reverify_cli_fails_when_suite_fails(proj, tmp_path, monkeypatch):
    """A failing suite still stores its report (so acceptance can say the suite
    failed instead of complaining about missing evidence), but exits 1."""
    from typer.testing import CliRunner

    from ai_dev_team.acceptance import covering_report
    from ai_dev_team.cli import app

    repo, wt, project = proj
    _save(repo, [PASS])
    _complete_without_report(repo)
    (project / ".ai-dev-team.yaml").write_text(
        f"test_commands:\n  - [{PY!r}, -m, pytest, -q, -p, no:cacheprovider, tests/test_fail.py]\n")
    sh(project, "add", ".ai-dev-team.yaml")
    sh(project, "commit", "-qm", "run the failing test")
    monkeypatch.setenv("AI_DEV_TEAM_DB", str(tmp_path / "test.sqlite3"))
    result = CliRunner().invoke(app, ["reverify", "p1"])
    assert result.exit_code == 1, result.output
    assert "FAIL" in result.output
    stored = repo.latest_artifact("p1:T1", "TEST_REPORT")
    assert stored is not None and stored["metadata"]["passed"] is False
    assert covering_report(repo, "p1", wt) is None


class _FakeJobs:
    def __init__(self):
        self.started = []

    def start(self, kind, args):
        self.started.append((kind, args))


def _db_path(tmp_path):
    return tmp_path / "test.sqlite3"


def test_auto_acceptance_gate(proj, tmp_path):
    """The startup sweep and the completion hook must not auto-start an acceptance
    that is certain to refuse for stale evidence (the ×10 CRASH pile-up)."""
    from ai_dev_team.settings_server import _start_acceptance_if_needed

    repo, wt, _ = proj
    _save(repo, [PASS])
    wt.ensure_integration()
    _complete_without_report(repo)
    db = _db_path(tmp_path)
    jobs = _FakeJobs()
    assert _start_acceptance_if_needed(jobs, "p1", db) is False
    assert jobs.started == []
    _store_full_suite(repo)
    assert _start_acceptance_if_needed(jobs, "p1", db) is True
    assert jobs.started == [("acceptance", {"project": "p1"})]


def test_maybe_start_acceptance_fires_after_reverify(proj, tmp_path):
    from ai_dev_team.settings_server import _maybe_start_acceptance

    repo, wt, _ = proj
    _save(repo, [PASS])
    wt.ensure_integration()
    _complete_without_report(repo)
    _store_full_suite(repo)
    db = _db_path(tmp_path)

    class _Job:
        kind = "reverify"
        status = "succeeded"
        project = "p1"

    jobs = _FakeJobs()
    assert _maybe_start_acceptance(jobs, _Job(), db) is True
    assert jobs.started == [("acceptance", {"project": "p1"})]

    class _AcceptanceJob(_Job):
        kind = "acceptance"

    jobs2 = _FakeJobs()
    assert _maybe_start_acceptance(jobs2, _AcceptanceJob(), db) is False
    assert jobs2.started == []


def test_a_newer_failing_full_run_is_not_masked_by_an_older_pass(proj):
    """Order in the plan must not decide which test evidence wins: newest does."""
    from ai_dev_team.acceptance import covering_report, full_suite_evidence

    repo, wt, _ = proj
    _save(repo, [PASS])
    wt.ensure_integration()
    head = _store_full_suite(repo)                      # older run, passed
    _store_full_suite(repo, passed=False)               # newer run at the same HEAD
    assert covering_report(repo, "p1", wt) is None
    report, reason = full_suite_evidence(repo, wt, repo.latest_plan("p1"), head)
    assert report is None and "failed" in reason


def test_merges_after_the_full_run_need_their_own_regression(proj):
    """A full suite that predates a merge cannot vouch for the code that merge added."""
    from ai_dev_team.acceptance import full_suite_evidence
    from ai_dev_team.tester import TestReport

    repo, wt, _ = proj
    _save(repo, [PASS])
    integ = wt.ensure_integration()
    base = sh(integ, "rev-parse", "HEAD")
    _store_full_suite(repo, commit_sha=base)
    # something merges after the run; the merge queue records a scoped regression
    sh(integ, "checkout", "-q", "-b", "topic")
    (integ / "extra.txt").write_text("x")
    sh(integ, "add", ".")
    sh(integ, "commit", "-qm", "topic work")
    sh(integ, "checkout", "-q", wt.integration_branch)
    sh(integ, "merge", "--no-ff", "-m", "merge topic", "topic")
    head = sh(integ, "rev-parse", "HEAD")
    report, reason = full_suite_evidence(repo, wt, repo.latest_plan("p1"), head)
    assert report is None and "regression" in reason
    repo.add_artifact("p1:T1", "REGRESSION_REPORT",
                      TestReport(passed=True, scope="targeted", commit_sha=head).model_dump(),
                      commit_sha=head)
    report, reason = full_suite_evidence(repo, wt, repo.latest_plan("p1"), head)
    assert report is not None and reason == ""


def test_a_new_manager_check_retires_a_decision_from_the_same_second(proj):
    """Second-resolution timestamps must not let an old APPROVED survive a new check."""
    repo, wt, _ = proj
    _save(repo, [PASS])
    wt.ensure_integration()
    _complete_without_report(repo)
    from ai_dev_team.acceptance import integration_sha

    plan_id = repo.latest_plan("p1")["id"]
    sha = integration_sha(wt)
    repo.add_acceptance("p1", plan_id, "MANAGER", "READY_FOR_HUMAN", {},
                        integration_sha=sha)
    repo.add_acceptance("p1", plan_id, "HUMAN", "APPROVED", {"note": "ok"})
    with repo.db.transaction() as conn:
        conn.execute("UPDATE acceptances SET created_at='2024-01-01 00:00:00'")
    repo.add_acceptance("p1", plan_id, "MANAGER", "GAPS", {"summary": "still missing"},
                        integration_sha=sha)
    with repo.db.transaction() as conn:
        conn.execute("UPDATE acceptances SET created_at='2024-01-01 00:00:00'")
    st = state(repo, "p1", wt)
    assert st["status"] == "GAPS", "the stale APPROVED decision must not outlive the check"
    assert st["human"] is None


def test_acceptance_names_an_unreadable_saved_plan(proj):
    repo, wt, _ = proj
    _save(repo, [PASS])
    _complete(repo)
    with repo.db.transaction() as conn:
        conn.execute("UPDATE plans SET plan_json='[]'")
    with pytest.raises(AcceptanceError, match="无法解析"):
        ManagerAcceptance(FakeLLM(), repo, wt).run("p1")
