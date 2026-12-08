"""v10.41: skip the redundant Manager model call; show the claiming developer.

Two redundancies from the calc-demo run (T101 verification, T102 dev by
developer-b, T103 verification):
1. The Manager acceptance re-judged criteria the Reviewer already passed.
   apply_guardrails already decided command criteria by program; now the
   reviewer+program exception no longer needs the Manager's vote, and the
   model call is skipped entirely when every manual criterion is a
   reviewer-verification criterion (there is then nothing left for the
   model to judge).
2. The board showed no developer name for verification tasks because
   complete_verification / complete_obsolete cleared assigned_worker on
   terminal completion. The worker attribution is now kept; requeue paths
   (retry, reopen) still clear it, since a new claim sets it again.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ai_dev_team.acceptance import (
    ManagerAcceptance,
    ManagerJudgement,
    apply_guardrails,
    decide,
    state,
)
from ai_dev_team.agents.planning import AcceptanceCheck, ProjectPlan
from ai_dev_team.board_service import _with_agent_names
from ai_dev_team.domain import TaskSpec
from ai_dev_team.worktrees import WorktreeManager, git

PY = sys.executable

REVIEWER_CRITERION = (
    "Reviewer verifies the diff preserves all existing functions (add-only), "
    "error message explicitly includes '分母不能为 0', and CLI --history output "
    "aligns clearly with History records"
)


def plan_with(checks, extra_criteria=()):
    return ProjectPlan(summary="calc demo", milestones=[{"name": "m", "goal": "g"}],
                       completion_criteria=[c.criterion for c in checks] + list(extra_criteria),
                       acceptance_checks=checks)


def reviewer_judgement(criterion, status="met"):
    return ManagerJudgement(criteria=[
        {"criterion": criterion, "status": status,
         "evidence": "diff +91/-0; ValueError '分母不能为 0'; --history matches History.last(5)"}])


# --- guardrail unit tests -------------------------------------------------

def test_guardrail_none_judgement_passes_with_full_evidence():
    """v10.41: the reviewer+program exception no longer needs a Manager vote."""
    p = plan_with([AcceptanceCheck(criterion=REVIEWER_CRITERION, kind="manual")])
    r = {c.criterion: c for c in apply_guardrails(
        p, None, [], reviewer_all_pass=True, contract_passed=True, tests_passed=True)}
    assert r[REVIEWER_CRITERION].status == "met"
    assert r[REVIEWER_CRITERION].decided_by == "reviewer+program"
    assert "Reviewer verdicts PASS" in r[REVIEWER_CRITERION].evidence
    assert "without a Manager vote" in r[REVIEWER_CRITERION].evidence


def test_guardrail_none_judgement_subjective_stays_human():
    """A subjective criterion still goes to the person with no judgement."""
    p = plan_with([AcceptanceCheck(criterion="dark mode looks right", kind="manual")])
    r = {c.criterion: c for c in apply_guardrails(
        p, None, [], reviewer_all_pass=True, contract_passed=True, tests_passed=True)}
    assert r["dark mode looks right"].status == "needs_human"
    assert r["dark mode looks right"].decided_by == "guardrail"


@pytest.mark.parametrize("kw", [
    {"reviewer_all_pass": False},
    {"reviewer_all_pass": True, "contract_passed": False, "tests_passed": True},
    {"reviewer_all_pass": True, "contract_passed": True, "tests_passed": False},
])
def test_guardrail_none_judgement_incomplete_evidence_stays_human(kw):
    p = plan_with([AcceptanceCheck(criterion=REVIEWER_CRITERION, kind="manual")])
    r = {c.criterion: c for c in apply_guardrails(p, None, [], **kw)}
    assert r[REVIEWER_CRITERION].status == "needs_human"
    assert r[REVIEWER_CRITERION].decided_by == "guardrail"


def test_guardrail_skipped_names_the_evidence_gap():
    """A skipped call that cannot prove the criterion names what is missing."""
    p = plan_with([AcceptanceCheck(criterion=REVIEWER_CRITERION, kind="manual")])
    r = {c.criterion: c for c in apply_guardrails(
        p, None, [], reviewer_all_pass=False, contract_passed=True, tests_passed=True,
        manager_skipped=True)}
    assert r[REVIEWER_CRITERION].status == "needs_human"
    assert "skipped by design" in r[REVIEWER_CRITERION].evidence
    assert "PASS reviewer verdict" in r[REVIEWER_CRITERION].evidence


def test_guardrail_manager_met_vote_without_evidence_stays_human():
    p = plan_with([AcceptanceCheck(criterion=REVIEWER_CRITERION, kind="manual")])
    r = {c.criterion: c for c in apply_guardrails(
        p, reviewer_judgement(REVIEWER_CRITERION), [],
        reviewer_all_pass=False, contract_passed=True, tests_passed=True)}
    assert r[REVIEWER_CRITERION].status == "needs_human"
    assert r[REVIEWER_CRITERION].decided_by == "guardrail"


# --- acceptance _run tests --------------------------------------------------

def sh(cwd, *a):
    return git(Path(cwd), *a).stdout.strip()


class FakeLLM:
    def __init__(self, judgement=None):
        self.judgement, self.calls = judgement, []

    def complete_json(self, agent_id, system, user, schema, task_id=None):
        self.calls.append((agent_id, user))
        return self.judgement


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
    task stored, so every acceptance test must provide one first.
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


def _store_pass_review(repo, task_id):
    with repo.db.transaction() as conn:
        conn.execute(
            """INSERT INTO reviews(id,task_id,execution_id,verdict,score,reviewer_model,
               findings_json,required_fixes_json) VALUES(?,?,?,?,?,?,?,?)""",
            ("r-pass", task_id, None, "PASS", 100, "reviewer-model", "[]", "[]"))


PASS = AcceptanceCheck(criterion="greets", kind="command",
                       command=["python", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                "tests/test_app.py"])
LOOK = AcceptanceCheck(criterion="dark mode looks right", kind="manual",
                       how_to_verify="open Settings, switch theme")
REVIEW = AcceptanceCheck(criterion=REVIEWER_CRITERION, kind="manual")


def test_acceptance_skips_manager_call_when_all_manual_are_reviewer_verified(proj):
    repo, wt, _ = proj
    _save(repo, [PASS, REVIEW])
    _complete(repo)
    _store_pass_review(repo, "p1:T1")
    llm = FakeLLM(ManagerJudgement(summary="should not be used"))
    report = ManagerAcceptance(llm, repo, wt).run("p1")
    assert llm.calls == []
    assert report.verdict == "READY_FOR_HUMAN"
    assert report.manager_model_ok is True
    assert report.manager_skipped is True
    assert "skipped by design" in report.summary
    assert "Manager model unavailable" not in report.summary
    by = {c.criterion: c for c in report.criteria}
    assert by[REVIEWER_CRITERION].status == "met"
    assert by[REVIEWER_CRITERION].decided_by == "reviewer+program"
    assert by["greets"].status == "met"
    assert state(repo, "p1", wt)["status"] == "AWAITING_HUMAN"
    # A deliberate skip must not block the person's approval (unlike a model failure).
    assert decide(repo, "p1", wt, approve=True)["status"] == "APPROVED"


def test_acceptance_skips_manager_call_when_no_manual_criteria(proj):
    """No manual criteria at all: nothing for the model to judge."""
    repo, wt, _ = proj
    _save(repo, [PASS])
    _complete(repo)
    llm = FakeLLM(ManagerJudgement(summary="should not be used"))
    report = ManagerAcceptance(llm, repo, wt).run("p1")
    assert llm.calls == []
    assert report.manager_skipped is True
    assert report.verdict == "READY_FOR_HUMAN"


def test_acceptance_still_calls_manager_for_subjective_criterion(proj):
    repo, wt, _ = proj
    _save(repo, [PASS, LOOK])
    _complete(repo)
    llm = FakeLLM(ManagerJudgement(
        criteria=[{"criterion": "dark mode looks right", "status": "met",
                   "evidence": "css"}],
        summary="looks complete"))
    report = ManagerAcceptance(llm, repo, wt).run("p1")
    assert len(llm.calls) == 1
    assert report.manager_skipped is False
    assert report.manager_model_ok is True
    assert report.verdict == "READY_FOR_HUMAN"
    by = {c.criterion: c.status for c in report.criteria}
    assert by["dark mode looks right"] == "needs_human"


def test_acceptance_skip_synthesizes_follow_up_when_evidence_missing(proj):
    """Skipped call + unproven criterion: a templated follow-up keeps the
    rework loop working, and the gap is flagged for the person."""
    repo, wt, _ = proj
    _save(repo, [PASS, REVIEW])
    _complete(repo)
    # No review row for p1:T1: reviewer evidence is missing.
    llm = FakeLLM(ManagerJudgement(summary="should not be used"))
    report = ManagerAcceptance(llm, repo, wt).run("p1")
    assert llm.calls == []
    assert report.manager_skipped is True
    by = {c.criterion: c for c in report.criteria}
    assert by[REVIEWER_CRITERION].status == "needs_human"
    assert any(REVIEWER_CRITERION in f and "Make this completion criterion pass" in f
               for f in report.follow_ups)
    assert "reviewer evidence missing for: p1:T1" in report.human_focus
    assert report.verdict == "READY_FOR_HUMAN"


# --- board: claiming developer stays visible ---------------------------------

def _claim(repo, task_id, worker="developer-b"):
    repo.promote_ready("p1")
    claim = repo.claim_next(worker, "model", 900, project_id="p1")
    assert claim is not None and claim.task.id == task_id
    repo.mark_running(claim)
    return claim


def _board_name(repo, task_id, agent_names):
    snap = _with_agent_names(repo.dashboard("p1"), agent_names)
    task = next(t for t in snap["tasks"] if t["id"] == task_id)
    return task.get("assigned_name")


def test_verification_completion_keeps_claiming_developer(repo):
    """T101/T103 showed no role because complete_verification cleared the worker."""
    repo.create_tasks([
        TaskSpec(id="v", project_id="p1", title="Verify readability functions",
                 description="Verify sentence_count", acceptance_criteria=["works"],
                 owned_files=["textstats/readability.py"],
                 required_symbols=["sentence_count"],
                 contract_refs=["textstats/readability.py"]),
    ])
    claim = _claim(repo, "v", worker="developer-b")
    repo.complete_verification(
        claim,
        contract_report={"passed": True, "checks": []},
        test_report={"passed": True, "commands": []})
    assert repo.status_of("v").value == "COMPLETED"
    row = next(t for t in repo.list_tasks("p1") if t["id"] == "v")
    assert row["assigned_worker"] == "developer-b"
    assert _board_name(repo, "v", {"developer-b": "Developer B"}) == "Developer B"


def test_obsolete_completion_keeps_claiming_developer(repo, tmp_path):
    (tmp_path / "textstats").mkdir()
    (tmp_path / "textstats" / "readability.py").write_text(
        "def sentence_count(text):\n    return 1\n")
    repo.create_tasks([
        TaskSpec(id="x", project_id="p1", title="Implement readability",
                 description="Implement sentence_count", acceptance_criteria=["works"],
                 owned_files=["textstats/readability.py"],
                 required_symbols=["sentence_count"],
                 contract_refs=["textstats/readability.py"]),
    ])
    claim = _claim(repo, "x", worker="developer-b")
    repo.complete_obsolete(claim, "required functions already exist: sentence_count")
    assert repo.status_of("x").value == "COMPLETED"
    row = next(t for t in repo.list_tasks("p1") if t["id"] == "x")
    assert row["assigned_worker"] == "developer-b"
    assert _board_name(repo, "x", {"developer-b": "Developer B"}) == "Developer B"


def test_reopen_clears_claiming_developer(repo):
    """Requeue paths still clear the worker: a new claim sets it again."""
    repo.create_tasks([
        TaskSpec(id="v", project_id="p1", title="Verify readability functions",
                 description="Verify sentence_count", acceptance_criteria=["works"],
                 owned_files=["textstats/readability.py"],
                 required_symbols=["sentence_count"],
                 contract_refs=["textstats/readability.py"]),
    ])
    claim = _claim(repo, "v", worker="developer-b")
    repo.complete_verification(
        claim,
        contract_report={"passed": True, "checks": []},
        test_report={"passed": True, "commands": []})
    row = next(t for t in repo.list_tasks("p1") if t["id"] == "v")
    assert row["assigned_worker"] == "developer-b"
    repo.reopen_task("v", reason="work was never really done")
    row = next(t for t in repo.list_tasks("p1") if t["id"] == "v")
    assert row["assigned_worker"] is None
