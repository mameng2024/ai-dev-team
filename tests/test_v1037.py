"""v10.37: reviewer-verified items pass without a click (T092 acceptance).

The calc-demo acceptance stuck a manual "Reviewer verifies ..." criterion at
needs_human for two code reasons: apply_guardrails forced EVERY manual
criterion to needs_human, and no reviewer verdict was stored for the plan's
tasks — obsolete and verification-only tasks complete without an LLM review,
so latest_review found nothing. Each fix is proved here, plus the planner
prompt that stops future plans from writing the pattern.
"""
import asyncio

import pytest

from ai_dev_team.acceptance import (
    ManagerAcceptance,
    ManagerJudgement,
    apply_guardrails,
)
from ai_dev_team.agents.planning import (
    AcceptanceCheck,
    PlannedTask,
    ProjectPlan,
    TaskGraph,
    is_reviewer_verification_criterion,
    validate_graph,
)
from ai_dev_team.agents.prompts import MANAGER_SYSTEM
from ai_dev_team.domain import TaskSpec
from ai_dev_team.executors import DryRunExecutor
from ai_dev_team.scheduler import DurableScheduler, WorkerSpec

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


def test_guardrail_exception_reviewer_verified_item_passes():
    p = plan_with([AcceptanceCheck(criterion=REVIEWER_CRITERION, kind="manual")])
    r = {c.criterion: c for c in apply_guardrails(
        p, reviewer_judgement(REVIEWER_CRITERION), [],
        reviewer_all_pass=True, contract_passed=True, tests_passed=True)}
    assert r[REVIEWER_CRITERION].status == "met"
    assert r[REVIEWER_CRITERION].decided_by == "reviewer+program"
    assert "Reviewer verdicts PASS" in r[REVIEWER_CRITERION].evidence
    assert "contract checks passed" in r[REVIEWER_CRITERION].evidence
    assert "tests passed" in r[REVIEWER_CRITERION].evidence


def test_guardrail_exception_no_contract_still_passes():
    """A plan with no requirement contract has no contract evidence to require."""
    p = plan_with([AcceptanceCheck(criterion=REVIEWER_CRITERION, kind="manual")])
    r = {c.criterion: c for c in apply_guardrails(
        p, reviewer_judgement(REVIEWER_CRITERION), [],
        reviewer_all_pass=True, contract_passed=None, tests_passed=True)}
    assert r[REVIEWER_CRITERION].status == "met"
    assert r[REVIEWER_CRITERION].decided_by == "reviewer+program"


@pytest.mark.parametrize("kw", [
    {},  # old callers pass no evidence: behaviour unchanged
    {"reviewer_all_pass": False},  # missing verdict, or REWORK/BLOCKED
    {"reviewer_all_pass": True, "contract_passed": False, "tests_passed": True},
    {"reviewer_all_pass": True, "contract_passed": True, "tests_passed": False},
    {"reviewer_all_pass": True, "contract_passed": True, "tests_passed": None},
])
def test_guardrail_exception_stays_human_without_full_evidence(kw):
    p = plan_with([AcceptanceCheck(criterion=REVIEWER_CRITERION, kind="manual")])
    r = {c.criterion: c for c in apply_guardrails(
        p, reviewer_judgement(REVIEWER_CRITERION), [], **kw)}
    assert r[REVIEWER_CRITERION].status == "needs_human"
    assert r[REVIEWER_CRITERION].decided_by == "guardrail"


def test_guardrail_exception_subjective_criterion_still_needs_human():
    """The exception must never fire for a genuinely subjective criterion,
    even with a reviewer PASS and passing programs behind it."""
    p = plan_with([AcceptanceCheck(criterion="dark mode looks right", kind="manual")])
    r = {c.criterion: c for c in apply_guardrails(
        p, reviewer_judgement("dark mode looks right"), [],
        reviewer_all_pass=True, contract_passed=True, tests_passed=True)}
    assert r["dark mode looks right"].status == "needs_human"
    assert r["dark mode looks right"].decided_by == "guardrail"


def test_guardrail_exception_manager_unmet_is_not_overridden():
    p = plan_with([AcceptanceCheck(criterion=REVIEWER_CRITERION, kind="manual")])
    r = {c.criterion: c for c in apply_guardrails(
        p, reviewer_judgement(REVIEWER_CRITERION, status="unmet"), [],
        reviewer_all_pass=True, contract_passed=True, tests_passed=True)}
    assert r[REVIEWER_CRITERION].status == "unmet"
    assert r[REVIEWER_CRITERION].decided_by == "manager"


def test_guardrail_exception_no_manager_judgement_passes_with_full_evidence():
    """v10.41 changed this: the Manager's vote is no longer required for the
    exception, so a missing judgement with full reviewer/program evidence
    passes the criterion instead of sending it to the person."""
    p = plan_with([AcceptanceCheck(criterion=REVIEWER_CRITERION, kind="manual")])
    r = {c.criterion: c for c in apply_guardrails(
        p, ManagerJudgement(criteria=[]), [],
        reviewer_all_pass=True, contract_passed=True, tests_passed=True)}
    assert r[REVIEWER_CRITERION].status == "met"
    assert r[REVIEWER_CRITERION].decided_by == "reviewer+program"


@pytest.mark.parametrize("text,expected", [
    ("Reviewer verifies the diff preserves all existing functions", True),
    ("Reviewer confirms code quality", True),
    ("Reviewer checks the error message", True),
    ("The reviewer signs off on the release", True),
    ("Reviewer signed off on the diff", True),
    ("Reviewer sign-off on the diff", True),
    ("existing functions are preserved (add-only)", False),
    ("dark mode looks right", False),
    ("The reviewer should verify the diff", False),
    ("Please have the reviewer verify the diff", False),
    ("", False),
])
def test_reviewer_verification_phrasing(text, expected):
    assert is_reviewer_verification_criterion(text) is expected


def test_planner_prompt_bans_reviewer_verifies_manual():
    flat = " ".join(MANAGER_SYSTEM.split())  # the prompt wraps lines; match words
    assert "review stage itself IS the reviewer verification" in flat
    assert 'never as "reviewer verifies ..."' in flat


def test_validate_graph_flags_reviewer_verification_criteria():
    graph = TaskGraph(tasks=[
        PlannedTask(key="T1", title="t", description="d",
                    acceptance_criteria=["Reviewer verifies the diff preserves functions"]),
        PlannedTask(key="T2", title="t", description="d",
                    acceptance_criteria=["tests pass"]),
    ])
    problems = validate_graph(graph)
    assert any("T1" in p and "Reviewer" in p for p in problems)
    assert not any("T2" in p for p in problems)


def _claim(repo, task_id, worker="developer-a"):
    repo.promote_ready("p1")
    claim = repo.claim_next(worker, "model", 900, project_id="p1")
    assert claim is not None and claim.task.id == task_id
    repo.mark_running(claim)
    return claim


def test_obsolete_completion_records_program_review(repo, tmp_path):
    """A task finishing via complete_obsolete leaves a findable reviewer
    record, so acceptance no longer reports no verdicts stored."""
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
    claim = _claim(repo, "x")
    repo.complete_obsolete(claim, "required functions already exist: sentence_count")
    assert repo.status_of("x").value == "COMPLETED"
    row = repo.latest_review("x")
    assert row is not None and row["verdict"] == "PASS"
    assert row["reviewer_model"] == "obsolete-check"
    assert row["score"] == 100
    summary = ManagerAcceptance(None, repo, None)._review_summary("p1", ["x"])
    assert "PASS" in summary and "obsolete-check" in summary
    assert "(no reviewer verdicts stored yet)" not in summary


def test_obsolete_completion_via_scheduler_records_program_review(repo, tmp_path):
    """The live retry path: retry_count reset makes the fresh claim attempt 1,
    the obsolete check fires, and the task still leaves a review row."""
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
    workers = [WorkerSpec("developer-a", "deepseek/deepseek-flash")]
    sched = DurableScheduler(repo, DryRunExecutor(), workers, lambda c: tmp_path,
                             poll_seconds=0.01)
    report = asyncio.run(sched.run_until_idle())
    assert report.outcomes["x"] == "COMPLETED"
    row = repo.latest_review("x")
    assert row is not None and row["verdict"] == "PASS"
    assert row["reviewer_model"] == "obsolete-check"


def test_program_review_backfill_for_pre_v1037_completions(repo, tmp_path):
    """Tasks completed before v10.37 have no program review row; the
    completion event is the backfill — acceptance still finds PASS evidence."""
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
    workers = [WorkerSpec("developer-a", "deepseek/deepseek-flash")]
    sched = DurableScheduler(repo, DryRunExecutor(), workers, lambda c: tmp_path,
                             poll_seconds=0.01)
    report = asyncio.run(sched.run_until_idle())
    assert report.outcomes["x"] == "COMPLETED"
    # Simulate a pre-v10.37 completion: drop the program review row.
    with repo.db.transaction() as conn:
        conn.execute("DELETE FROM reviews WHERE task_id='x'")
    assert repo.latest_review("x") is None
    acc = ManagerAcceptance(None, repo, None)
    assert acc._reviewer_pass("x") is True
    assert repo.program_review_source("x") == "obsolete-check"
    summary = acc._review_summary("p1", ["x"])
    assert "PASS (program: obsolete-check)" in summary
    assert "(no reviewer verdicts stored yet)" not in summary


def test_stale_rework_superseded_by_obsolete_completion(repo, tmp_path):
    """An older REWORK verdict does not block the exception when the task
    later completed via the deterministic obsolete check."""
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
    with repo.db.transaction() as conn:
        conn.execute(
            """INSERT INTO reviews(id,task_id,execution_id,verdict,score,reviewer_model,
               findings_json,required_fixes_json) VALUES(?,?,?,?,?,?,?,?)""",
            ("old-rework", "x", None, "REWORK", 50, "reviewer-model", "[]", "[]"))
    workers = [WorkerSpec("developer-a", "deepseek/deepseek-flash")]
    sched = DurableScheduler(repo, DryRunExecutor(), workers, lambda c: tmp_path,
                             poll_seconds=0.01)
    report = asyncio.run(sched.run_until_idle())
    assert report.outcomes["x"] == "COMPLETED"
    # Drop the new program row: only the stale REWORK row remains.
    with repo.db.transaction() as conn:
        conn.execute(
            "DELETE FROM reviews WHERE task_id='x' AND reviewer_model='obsolete-check'")
    assert repo.latest_review("x")["verdict"] == "REWORK"
    assert ManagerAcceptance(None, repo, None)._reviewer_pass("x") is True


def test_verification_completion_records_program_review(repo, tmp_path):
    """A verification-only task finishes on deterministic evidence; that
    evidence is recorded as the review row acceptance looks for."""
    repo.create_tasks([
        TaskSpec(id="v", project_id="p1", title="Verify readability functions",
                 description="Verify sentence_count", acceptance_criteria=["works"],
                 owned_files=["textstats/readability.py"],
                 required_symbols=["sentence_count"],
                 contract_refs=["textstats/readability.py"]),
    ])
    claim = _claim(repo, "v")
    repo.complete_verification(
        claim,
        contract_report={"passed": True, "checks": []},
        test_report={"passed": True, "commands": []})
    assert repo.status_of("v").value == "COMPLETED"
    row = repo.latest_review("v")
    assert row is not None and row["verdict"] == "PASS"
    assert row["reviewer_model"] == "verification-check"
    assert "contract checks passed" in row["findings_json"]
    assert "test commands passed" in row["findings_json"]
    summary = ManagerAcceptance(None, repo, None)._review_summary("p1", ["v"])
    assert "PASS" in summary and "verification-check" in summary
