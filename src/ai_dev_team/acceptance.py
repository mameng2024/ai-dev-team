"""Final acceptance (v0.7.0): program checks -> Manager review -> human sign-off.

Why three layers
- A model only reads text; it cannot run the app. So whatever a program can check, a
  program checks: the plan's command checks and the full test suite run on the
  integration branch, and their exit codes decide those criteria. The Manager cannot
  overrule them.
- The Manager then lines the evidence up against every completion criterion. It may only
  say "met" with evidence; a "manual" criterion (looks, wording, feel) is never met by the
  model, it goes to the person.
- The person has the last word: approve, or reject with a note that becomes the request
  for the next round of planning. ai-dev-team still never merges into main.
"""
from __future__ import annotations

import logging
import re
import shlex
import subprocess
import time
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

from .agents.planning import AcceptanceCheck, ProjectPlan
from .agents.prompts import MANAGER_ACCEPT_SYSTEM
from .domain import TaskStatus
from .llm import LLMError
from .repository import TaskRepository
from .tester import PROJECT_CONFIG, Tester, TestReport, resolve_command, scrubbed_env, workspace_env
from .worktrees import GitError, WorktreeManager, git

log = logging.getLogger(__name__)

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
DEFAULT_ARTIFACT_DIR = ".ai-dev-team/acceptance"
# Acceptance checks are model-written; use an allowlist of test/build/inspection programs
# and reject dangerous arguments inside those programs. This is deliberately narrower
# than the old blacklist: an unknown tool must be added explicitly (or wrapped in a
# project test script) after review.
ALLOWED_PROGRAMS = {
    "python", "pytest", "uv", "npx", "npm", "pnpm", "yarn", "bun", "node", "git", "go",
    "cargo", "swift", "xcodebuild", "make", "just", "ruff", "mypy", "tsc", "eslint",
    "playwright", "vitest", "jest", "cat", "grep", "head", "tail", "wc", "ls", "find",
    "jq", "ruby", "bundle", "dotnet", "mvn", "gradle", "gradlew", "php", "composer",
}
ALLOWED_GIT = {"status", "diff", "log", "show", "rev-parse", "ls-files", "grep", "blame",
               "describe", "cat-file", "merge-base"}
ALLOWED_PYTHON_MODULES = {"pytest", "unittest", "compileall", "mypy", "ruff"}
ALLOWED_NPX_TOOLS = {"playwright", "tsc", "eslint", "vitest", "jest", "prettier", "vite",
                     "next"}
PACKAGE_TEST_COMMANDS = {"test", "run"}
INLINE_CODE_FLAGS = {
    "python": {"-c"}, "node": {"-e", "--eval", "-p", "--print"}, "deno": {"eval"},
    "bun": {"-e", "--eval", "-p", "--print"}, "ruby": {"-e"}, "perl": {"-e", "-E"},
}
FIND_MUTATORS = {"-delete", "-exec", "-execdir", "-ok", "-okdir"}
SECRET_ARG = re.compile(r"\.env\b|\.ssh\b|id_rsa|Keychain|secrets\.env", re.IGNORECASE)


def _program_name(arg: str) -> str:
    """Normalize `python3.12`, `python3`, `pytest.exe` to a stable allowlist key."""
    name = Path(arg).name.lower().removesuffix(".exe")
    return re.sub(r"(?:\d+(?:\.\d+)*)$", "", name)


def unsafe_command(cmd: list[str]) -> str | None:
    """Why a model-written check command must not run, or None when it may.

    The program allowlist is the first gate; each runner also gets a small argument
    schema (`git` read-only subcommands, `python -m` test modules, package test/run,
    known `npx` tools). Paths and secrets are checked last.
    """
    if not cmd or not all(isinstance(a, str) and a for a in cmd):
        return "empty command"
    prog = _program_name(cmd[0])
    args = cmd[1:]
    if prog not in ALLOWED_PROGRAMS:
        return f"`{cmd[0]}` is not allowed in an acceptance check (program allowlist)"

    if prog == "git":
        if not args or args[0] not in ALLOWED_GIT:
            return f"`git {args[0] if args else ''}` is not a read-only acceptance command"
    elif prog == "python":
        if "-c" in args:
            return "inline code is not allowed; put the check in a test file"
        if "-m" in args:
            i = args.index("-m")
            if i + 1 >= len(args) or args[i + 1] not in ALLOWED_PYTHON_MODULES:
                return "python -m may only run pytest/unittest/compileall/mypy/ruff"
        else:
            scripts = [a for a in args if not a.startswith("-")]
            if scripts and not scripts[0].endswith(".py"):
                return "python may only run a repository .py check script"
    elif prog == "npx":
        tools = [a for a in args if not a.startswith("-")]
        if not tools or tools[0] not in ALLOWED_NPX_TOOLS:
            return f"npx tool `{tools[0] if tools else ''}` is not in the allowlist"
    elif prog in {"npm", "pnpm", "yarn", "bun"}:
        sub = args[0] if args else ""
        if sub not in PACKAGE_TEST_COMMANDS and not (prog == "bun" and sub == "test"):
            return f"`{prog} {sub}` may only run test/run scripts"
    elif prog == "uv":
        sub = args[0] if args else ""
        if sub not in {"run", "pip", "sync", "build"}:
            return f"`uv {sub}` is not an allowed acceptance command"
    elif prog == "cargo":
        sub = args[0] if args else ""
        if sub not in {"test", "check", "clippy", "build", "fmt"}:
            return f"`cargo {sub}` may only test/check/build/format"
    elif prog == "go":
        sub = args[0] if args else ""
        if sub not in {"test", "vet", "build"}:
            return f"`go {sub}` may only test/vet/build"
    elif prog == "swift":
        sub = args[0] if args else ""
        if sub not in {"test", "build"}:
            return f"`swift {sub}` may only test/build"
    elif prog == "xcodebuild":
        if not any(a in {"test", "build", "-list", "-showBuildSettings"} for a in args):
            return "xcodebuild may only test/build/list settings"
    elif prog == "find" and any(a in FIND_MUTATORS for a in args):
        return "find may not delete or execute commands"

    inline = INLINE_CODE_FLAGS.get(prog, set())
    if any(a in inline for a in args):
        return "inline code is not allowed; put the check in a test file"
    for a in cmd:
        if a.startswith(("/", "~")) or "../" in a or a == "..":
            return f"path outside the repository: {a}"
        if SECRET_ARG.search(a):
            return f"touches secrets: {a}"
    return None


class CheckOutcome(BaseModel):
    criterion: str
    command: list[str]
    exit_code: int | None = None
    timed_out: bool = False
    duration_s: float = 0.0
    output_tail: str = ""
    refused: str | None = None

    @property
    def passed(self) -> bool:
        return self.refused is None and self.exit_code == 0


class CriterionJudgement(BaseModel):
    criterion: str
    status: Literal["met", "unmet", "needs_human"]
    evidence: str = ""


class ManagerJudgement(BaseModel):
    criteria: list[CriterionJudgement] = Field(default_factory=list)
    summary: str = ""
    follow_ups: list[str] = Field(default_factory=list,
                                  description="one planner request per unmet criterion")
    human_focus: list[str] = Field(default_factory=list,
                                   description="what the person should look at")


class CriterionResult(BaseModel):
    criterion: str
    kind: Literal["command", "manual"]
    status: Literal["met", "unmet", "needs_human"]
    evidence: str = ""
    decided_by: Literal["program", "manager", "guardrail"] = "manager"
    how_to_verify: str = ""


class AcceptanceReport(BaseModel):
    verdict: Literal["READY_FOR_HUMAN", "GAPS"]
    contract_report: dict | None = None
    criteria: list[CriterionResult]
    tests_passed: bool
    test_summary: str
    checks: list[CheckOutcome]
    summary: str
    follow_ups: list[str] = Field(default_factory=list)
    human_focus: list[str] = Field(default_factory=list)
    screenshots: list[str] = Field(default_factory=list)
    manager_model_ok: bool = True


class AcceptanceError(RuntimeError):
    pass


# ----------------------------------------------------------------------------- helpers
def artifact_dir(workspace: Path) -> Path:
    cfg = workspace / PROJECT_CONFIG
    rel = DEFAULT_ARTIFACT_DIR
    if cfg.exists():
        try:
            rel = (yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}).get(
                "acceptance_artifacts", rel) or rel
        except yaml.YAMLError:
            pass
    path = (workspace / rel).resolve()
    if not path.is_relative_to(workspace.resolve()):
        path = (workspace / DEFAULT_ARTIFACT_DIR).resolve()
    return path


def collect_screenshots(workspace: Path, limit: int = 40) -> list[str]:
    """Images the checks left behind (e.g. Playwright/XCUITest screenshots), repo-relative."""
    root = artifact_dir(workspace)
    if not root.is_dir():
        return []
    files = sorted((p for p in root.rglob("*") if p.suffix.lower() in IMAGE_EXT and p.is_file()),
                   key=lambda p: p.stat().st_mtime, reverse=True)[:limit]
    return [str(p.relative_to(workspace.resolve())) for p in files]


def run_command_checks(workspace: Path, checks: list[AcceptanceCheck], timeout_s: int = 900,
                       tail_chars: int = 4000) -> list[CheckOutcome]:
    out: list[CheckOutcome] = []
    for chk in checks:
        if chk.kind != "command":
            continue
        why = unsafe_command(chk.command)
        if why:
            out.append(CheckOutcome(criterion=chk.criterion, command=chk.command, refused=why))
            continue
        start = time.monotonic()
        try:
            r = subprocess.run(resolve_command(chk.command, workspace), cwd=workspace,
                               capture_output=True, text=True,
                               timeout=timeout_s,
                               env=workspace_env(workspace, scrubbed_env()), check=False)
            out.append(CheckOutcome(criterion=chk.criterion, command=chk.command,
                                    exit_code=r.returncode,
                                    duration_s=time.monotonic() - start,
                                    output_tail=(r.stdout + "\n" + r.stderr)[-tail_chars:]))
        except subprocess.TimeoutExpired:
            out.append(CheckOutcome(criterion=chk.criterion, command=chk.command, exit_code=-9,
                                    timed_out=True, duration_s=time.monotonic() - start))
        except (FileNotFoundError, PermissionError) as exc:
            out.append(CheckOutcome(criterion=chk.criterion, command=chk.command,
                                    exit_code=127, duration_s=time.monotonic() - start,
                                    output_tail=str(exc)))
    return out


def _outcome_text(o: CheckOutcome) -> str:
    cmd = shlex.join(o.command)
    if o.refused:
        return f"`{cmd}` was not run: {o.refused}"
    tail = "\n".join(o.output_tail.strip().splitlines()[-8:])
    state = "passed" if o.passed else f"failed (exit {o.exit_code}{', timeout' if o.timed_out else ''})"
    return f"`{cmd}` {state}" + (f"\n{tail}" if tail and not o.passed else "")


def apply_guardrails(plan: ProjectPlan, judgement: ManagerJudgement | None,
                     outcomes: list[CheckOutcome]) -> list[CriterionResult]:
    """Program results decide command criteria; the model never marks a manual one met."""
    by_text = {j.criterion.strip(): j for j in (judgement.criteria if judgement else [])}
    ordered = judgement.criteria if judgement else []
    results: list[CriterionResult] = []
    for i, chk in enumerate(plan.checks()):
        j = by_text.get(chk.criterion.strip()) or (ordered[i] if i < len(ordered) else None)
        if chk.kind == "command":
            o = next((x for x in outcomes if x.criterion == chk.criterion), None)
            if o is None or o.refused:
                results.append(CriterionResult(
                    criterion=chk.criterion, kind="command", status="needs_human",
                    decided_by="guardrail", how_to_verify=chk.how_to_verify,
                    evidence=_outcome_text(o) if o else "check did not run"))
            else:
                results.append(CriterionResult(
                    criterion=chk.criterion, kind="command",
                    status="met" if o.passed else "unmet", decided_by="program",
                    evidence=_outcome_text(o), how_to_verify=chk.how_to_verify))
            continue
        if j is None:
            results.append(CriterionResult(criterion=chk.criterion, kind="manual",
                                           status="needs_human", decided_by="guardrail",
                                           evidence="the Manager gave no judgement",
                                           how_to_verify=chk.how_to_verify))
        elif j.status == "met":
            results.append(CriterionResult(
                criterion=chk.criterion, kind="manual", status="needs_human",
                decided_by="guardrail", how_to_verify=chk.how_to_verify,
                evidence=f"Manager thinks it is met ({j.evidence}); a person decides."))
        else:
            results.append(CriterionResult(criterion=chk.criterion, kind="manual",
                                           status=j.status, decided_by="manager",
                                           evidence=j.evidence,
                                           how_to_verify=chk.how_to_verify))
    return results


# ----------------------------------------------------------------------------- main flow
class ManagerAcceptance:
    def __init__(self, llm, repo: TaskRepository, wt: WorktreeManager,
                 tester: Tester | None = None, manager_id: str = "manager",
                 check_timeout_s: int = 900):
        self.llm = llm
        self.repo = repo
        self.wt = wt
        self.tester = tester or Tester()
        self.manager_id = manager_id
        self.check_timeout_s = check_timeout_s

    def run(self, project_id: str) -> AcceptanceReport:
        """Manager acceptance. ACCEPTANCE_STARTED / ACCEPTANCE_ENDED bracket the whole
        run (tests and contract checks can take minutes before the model is asked), so
        the team board shows the Manager as busy for all of it."""
        self.repo.add_event("ACCEPTANCE_STARTED", project_id=project_id)
        try:
            return self._run(project_id)
        finally:
            self.repo.add_event("ACCEPTANCE_ENDED", project_id=project_id)

    def _run(self, project_id: str) -> AcceptanceReport:
        rec = self.repo.latest_plan(project_id)
        if rec is None:
            raise AcceptanceError("no saved plan for this project; plan (and save) first")
        plan = ProjectPlan.model_validate(rec["plan"])
        open_tasks = [t for t in self.repo.list_tasks(project_id)
                      if t["id"] in rec["task_ids"] and t["status"] != TaskStatus.COMPLETED]
        if open_tasks:
            raise AcceptanceError("tasks not finished yet: " + ", ".join(
                f"{t['id']} ({t['status']})" for t in open_tasks))

        integ = self.wt.ensure_integration()
        sha = git(integ, "rev-parse", "HEAD").stdout.strip()
        self._step(project_id, "tests")
        tests = self._verified_full_suite(rec, sha)
        self._step(project_id, "commands")
        outcomes = run_command_checks(integ, plan.checks(), self.check_timeout_s)
        contract_report = None
        contract_data = rec.get("contract") or {}
        self._step(project_id, "contract")
        if contract_data.get("artifacts") or contract_data.get("symbols") \
                or contract_data.get("commands"):
            from .contract import RequirementContract
            from .contract_verifier import ContractVerifier
            contract = RequirementContract.model_validate(contract_data)
            report = ContractVerifier().verify_plan(integ, contract)
            contract_report = report.model_dump()
        self._step(project_id, "changes")
        shots = collect_screenshots(integ)
        changes = self._changes()

        self._step(project_id, "manager")
        judgement, model_ok = None, True
        model_error = ""
        try:
            judgement = self.llm.complete_json(
                self.manager_id, MANAGER_ACCEPT_SYSTEM,
                self._prompt(plan, rec, project_id, tests, outcomes, changes, shots),
                ManagerJudgement)
        except LLMError as exc:  # program checks still count; the rest goes to the person
            log.warning("manager acceptance model failed: %s", exc)
            model_ok = False
            model_error = str(exc)

        criteria = apply_guardrails(plan, judgement, outcomes)
        follow_ups = list(judgement.follow_ups) if judgement else []
        for c in criteria:
            if c.status == "unmet" and c.decided_by == "program" and not any(
                    c.criterion in f for f in follow_ups):
                follow_ups.append(f"Make this completion criterion pass: {c.criterion}. "
                                  f"Evidence: {c.evidence[:600]}")
        if not tests.passed:
            follow_ups.append("The test suite fails on the integration branch: "
                              + " | ".join(tests.failures())[:1500])
        contract_failed = bool(contract_report and not contract_report.get("passed"))
        if contract_failed:
            failed = [c["name"] for c in contract_report.get("checks", [])
                      if not c.get("passed")]
            follow_ups.append("Requirement contract check failed: " + " | ".join(failed))
        if not model_ok:
            # A check the Manager model never judged is not ready for the
            # person to approve: the verdict is GAPS, and the follow-up
            # carries the provider's own words (e.g. "余额不足，请充值")
            # so the fix is visible without opening a log.
            follow_ups.insert(0, "Manager 模型没有响应"
                              + (f"（{model_error}）" if model_error else "")
                              + "：请先充值或更换 Manager 模型，再重新做 Manager 验收。")
        gaps = (not model_ok) or (not tests.passed) or contract_failed \
            or any(c.status == "unmet" for c in criteria)
        report = AcceptanceReport(
            verdict="GAPS" if gaps else "READY_FOR_HUMAN", criteria=criteria,
            contract_report=contract_report,
            tests_passed=tests.passed, test_summary=tests.summary()[-4000:], checks=outcomes,
            summary=(judgement.summary if judgement else
                     "Manager model unavailable; only the program checks were judged."),
            follow_ups=follow_ups, human_focus=judgement.human_focus if judgement else [],
            screenshots=shots, manager_model_ok=model_ok)
        self._step(project_id, "report")
        self.repo.add_acceptance(project_id, rec["id"], "MANAGER", report.verdict,
                                 report.model_dump(), integration_sha=sha)
        return report

    def _verified_full_suite(self, rec: dict, sha: str) -> TestReport:
        """The full-suite evidence from the verification task, checked against HEAD.

        Acceptance no longer re-runs pytest: the verification task (UI09) owns the
        complete run and stores it as a TEST_REPORT artifact. Reusing it here is only
        allowed while it is (a) a full run, (b) passing, and (c) computed on a commit
        that the current integration HEAD still contains. Anything else is a hard
        failure — a missing report or one computed for different code must never be
        accepted.
        """
        task_ids = rec.get("task_ids") or []
        full: list[tuple[str, TestReport]] = []
        for task_id in task_ids:
            stored = self.repo.latest_artifact(task_id, "TEST_REPORT")
            if stored is None:
                continue
            try:
                report = TestReport.model_validate(stored["metadata"])
            except (ValueError, TypeError, KeyError):
                continue
            if report.is_full_run:
                full.append((task_id, report))
        if not full:
            raise AcceptanceError(
                "no stored full-suite test report; run the verification task (UI09) first. "
                "Acceptance does not re-run pytest.")
        stale: list[str] = []
        for task_id, report in full:
            if not self._covers(report.commit_sha, sha):
                stale.append(f"{task_id}@{report.commit_sha or 'unknown'}")
                continue
            if not report.passed:
                raise AcceptanceError(
                    f"the full suite recorded by {task_id} failed; fix it before accepting")
            return report
        raise AcceptanceError(
            f"the stored full-suite test report does not cover integration {sha[:10]} "
            f"(stored: {', '.join(stale)}); re-run the verification task (UI09)")

    def _covers(self, tested_sha: str | None, integration_sha: str | None) -> bool:
        """True when ``integration_sha`` equals or descends from ``tested_sha``."""
        return _covers_sha(self.wt, tested_sha, integration_sha)

    def _step(self, project_id: str, step: str) -> None:
        """Report progress so the page can say what acceptance is doing right now."""
        self.repo.add_event("ACCEPTANCE_STEP", project_id=project_id, step=step)

    def _changes(self) -> str:
        try:
            rng = f"{self.wt.default_branch}...{self.wt.integration_branch}"
            stat = git(self.wt.repo, "diff", "--stat", rng, check=False).stdout
            return stat[-6000:] or "(no changes)"
        except GitError as exc:
            return f"(could not read changes: {exc})"

    def _prompt(self, plan, rec, project_id, tests, outcomes, changes, shots) -> str:
        tasks = [t for t in self.repo.list_tasks(project_id) if t["id"] in rec["task_ids"]]
        lines = ["Original request:", rec["request"], "", "Approved plan:",
                 plan.model_dump_json(indent=2), "", "Tasks:"]
        lines += [f"- {t['id']} [{t['status']}] {t['title']}" for t in tasks]
        lines += ["", "Integration branch changes (git diff --stat):", changes, "",
                  ("Full test run recorded by the verification task on this integration "
                   f"commit ({tests.commit_sha or 'unknown'}):"),
                  tests.summary()[-3000:], "",
                  "Command checks (exit code decides; you cannot change these):"]
        lines += [f"- {o.criterion}: {_outcome_text(o)}" for o in outcomes] or ["- (none)"]
        if shots:
            lines += ["", "Screenshots saved for the person: " + ", ".join(shots[:20])]
        return "\n".join(lines)


def integration_sha(wt: WorktreeManager) -> str | None:
    r = git(wt.repo, "rev-parse", "--verify", "--quiet", wt.integration_branch, check=False)
    return r.stdout.strip() or None


def _covers_sha(wt: WorktreeManager, tested_sha: str | None,
                integration_sha: str | None) -> bool:
    """True when ``integration_sha`` equals or descends from ``tested_sha``."""
    if not tested_sha or not integration_sha:
        return False
    if tested_sha == integration_sha:
        return True
    try:
        r = git(wt.repo, "merge-base", "--is-ancestor", tested_sha,
                integration_sha, check=False)
    except Exception:  # noqa: BLE001 - an unreadable history is not proof
        return False
    return r.returncode == 0


def covering_report(repo: TaskRepository, project_id: str,
                    wt: WorktreeManager | None) -> TestReport | None:
    """Stored full-suite report that covers the current integration HEAD and passed.

    Read-only mirror of ``ManagerAcceptance._verified_full_suite``'s lookup, shared
    by the auto-start gate and the state flag. Returns None when there is no plan,
    no covering report, or the covering report failed; never raises.
    """
    try:
        if wt is None:
            return None
        rec = repo.latest_plan(project_id)
        if rec is None:
            return None
        sha = integration_sha(wt)
        if not sha:
            return None
        for task_id in rec.get("task_ids") or []:
            stored = repo.latest_artifact(task_id, "TEST_REPORT")
            if stored is None:
                continue
            try:
                report = TestReport.model_validate(stored["metadata"])
            except (ValueError, TypeError, KeyError):
                continue
            if not report.is_full_run:
                continue
            if not _covers_sha(wt, report.commit_sha, sha):
                continue
            return report if report.passed else None
        return None
    except Exception:  # noqa: BLE001 - a probe failure must not break callers
        return None


def find_verification_task_id(repo: TaskRepository, project_id: str) -> str | None:
    """Task id that owns the full-suite evidence: the plan's verification task,
    else the first plan task (acceptance reads reports from any plan task)."""
    rec = repo.latest_plan(project_id)
    if rec is None:
        return None
    task_ids = rec.get("task_ids") or []
    if not task_ids:
        return None
    from .contract_verifier import is_verification_task
    from .domain import TaskSpec

    rows = {t["id"]: t for t in repo.list_tasks(project_id)}
    for tid in task_ids:
        row = rows.get(tid)
        if row is None:
            continue
        spec = TaskSpec(id=row["id"], project_id=project_id,
                        title=row.get("title") or "",
                        description=row.get("description") or "")
        if is_verification_task(spec):
            return tid
    return task_ids[0]


def state(repo: TaskRepository, project_id: str, wt: WorktreeManager | None = None) -> dict:
    """Where acceptance stands, for the CLI and the app."""
    rec = repo.latest_plan(project_id)
    if rec is None:
        return {"status": "NO_PLAN"}
    tasks = {t["id"]: t["status"] for t in repo.list_tasks(project_id)}
    pending = [tid for tid in rec["task_ids"] if tasks.get(tid) != TaskStatus.COMPLETED]
    rows = repo.acceptances(project_id, rec["id"])
    manager = next((r for r in reversed(rows) if r["stage"] == "MANAGER"), None)
    human = next((r for r in reversed(rows) if r["stage"] == "HUMAN"), None)
    if human and manager and human["created_at"] < manager["created_at"]:
        human = None                       # a newer Manager check replaces an old decision
    sha = integration_sha(wt) if wt else None
    stale = bool(manager and sha and manager["integration_sha"] != sha)
    if pending:
        status = "IN_PROGRESS"
    elif manager is None or stale:
        status = "NEEDS_MANAGER_CHECK"
    elif human:
        status = human["verdict"]          # APPROVED / REJECTED
    else:
        status = "AWAITING_HUMAN" if manager["verdict"] == "READY_FOR_HUMAN" else "GAPS"
    try:
        checks = [
            {"criterion": c.criterion, "kind": c.kind,
             "display": shlex.join(c.command) if c.kind == "command"
             else (c.how_to_verify or "人工判断")}
            for c in ProjectPlan.model_validate(rec["plan"]).checks()
        ]
    except (TypeError, ValueError):
        checks = []
    results = []
    if manager and not stale:
        payload = manager.get("payload") or {}
        for o in payload.get("checks") or []:
            results.append({
                "criterion": o.get("criterion"), "command": shlex.join(o.get("command") or []),
                "exit_code": o.get("exit_code"), "timed_out": o.get("timed_out"),
                "refused": o.get("refused"), "duration_s": o.get("duration_s"),
                "output_tail": (o.get("output_tail") or "")[-2000:]})
    return {"status": status, "plan_id": rec["id"], "request": rec["request"],
            "plan_summary": rec["plan"].get("summary", ""), "pending": pending,
            "checks": checks, "check_results": results,
            "contract": rec.get("contract") or None,
            "stale": stale, "manager": manager, "human": human,
            "needs_reverify": status == "NEEDS_MANAGER_CHECK"
            and covering_report(repo, project_id, wt) is None,
            "progress": repo.acceptance_progress(project_id)}


def decide(repo: TaskRepository, project_id: str, wt: WorktreeManager | None, approve: bool,
           note: str = "", force: bool = False) -> dict:
    """Record the person's decision on the latest Manager check."""
    st = state(repo, project_id, wt)
    if st["status"] in ("NO_PLAN", "IN_PROGRESS", "NEEDS_MANAGER_CHECK"):
        raise AcceptanceError({
            "NO_PLAN": "no saved plan for this project",
            "IN_PROGRESS": "tasks are not finished yet",
            "NEEDS_MANAGER_CHECK": "run the Manager acceptance check first "
                                   "(the integration branch changed or was never checked)",
        }[st["status"]])
    if approve:
        # The Manager model never judged this check: approving it would
        # bless program checks alone. No --force override — fix the model
        # (recharge or switch it) and re-run the acceptance first.
        manager_payload = ((st.get("manager") or {}).get("payload") or {})
        if manager_payload.get("manager_model_ok") is False:
            raise AcceptanceError("Manager 模型没有响应：先充值或更换 Manager 模型，"
                                  "再重新做 Manager 验收")
    if approve and st["status"] == "GAPS" and not force:
        raise AcceptanceError("the Manager check found gaps; fix them or approve with --force")
    if not approve and not note.strip():
        raise AcceptanceError("say what is wrong: the note becomes the next planning request")
    manager = st["manager"]
    payload = {"note": note.strip(), "forced": bool(force and approve and st["status"] == "GAPS"),
               "manager_acceptance_id": manager["id"]}
    repo.add_acceptance(project_id, st["plan_id"], "HUMAN",
                        "APPROVED" if approve else "REJECTED", payload,
                        integration_sha=manager["integration_sha"])
    return state(repo, project_id, wt)


def replan_request(st: dict, note: str) -> str:
    """The request the next planning round starts from after a rejection."""
    parts = [f"Follow-up to: {st.get('request', '')}".strip(), "",
             "The person rejected the result at acceptance:", note.strip()]
    gaps = (st.get("manager") or {}).get("payload", {}).get("follow_ups") or []
    if gaps:
        parts += ["", "Open gaps from the Manager check:", *[f"- {g}" for g in gaps]]
    return "\n".join(parts)
