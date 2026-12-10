"""Final acceptance (v0.7.0): program checks -> Manager review -> human sign-off.

Why three layers
- A model only reads text; it cannot run the app. So whatever a program can check, a
  program checks: the plan's command checks and the full test suite run on the
  integration branch, and their exit codes decide those criteria. The Manager cannot
  overrule them.
- The Manager then lines the evidence up against every completion criterion. It may only
  say "met" with evidence; a "manual" criterion (looks, wording, feel) is never met by the
  model, it goes to the person. Narrow exception: a manual criterion phrased as reviewer
  verification ("Reviewer verifies ...") may stand as met when every plan task has a stored
  PASS reviewer verdict plus passing contract checks and tests — the review stage already
  is the reviewer verification, so re-asking a person for it only duplicates the review
  gate. Since v10.41 the Manager's own vote is no longer required for that exception, and
  the Manager model call is skipped entirely when every manual criterion is a reviewer-
  verification criterion (there is then nothing left for the model to judge).
- The person has the last word: approve, or reject with a note that becomes the request
  for the next round of planning. ai-dev-team still never merges into main.
"""
from __future__ import annotations

import json
import logging
import re
import shlex
import shutil
import subprocess
import sys
import time
import unicodedata
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

from .agents.planning import (
    AcceptanceCheck,
    ProjectPlan,
    is_reviewer_verification_criterion,
)
from .agents.prompts import MANAGER_ACCEPT_SYSTEM
from .domain import TaskStatus
from .handoff import missing_reviewer_evidence, review_evidence_warning
from .llm import LLMError
from .repository import TaskRepository
from .tester import PROJECT_CONFIG, Tester, TestReport, resolve_command, scrubbed_env, workspace_env
from .worktrees import GitError, WorktreeManager, git

log = logging.getLogger(__name__)

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
DEFAULT_ARTIFACT_DIR = ".ai-dev-team/acceptance"
# Full-diff cap for the Manager prompt: enough for a small feature's diff
# (calc-demo's is ~100 lines), small enough that a huge branch cannot
# flood the model's context.
_FULL_DIFF_LIMIT = 12000
# Acceptance checks are model-written; use an allowlist of test/build/inspection programs
# and reject dangerous arguments inside those programs. This is deliberately narrower
# than the old blacklist: an unknown tool must be added explicitly (or wrapped in a
# project test script) after review.
ALLOWED_PROGRAMS = {
    "python", "pytest", "uv", "npx", "npm", "pnpm", "yarn", "bun", "node", "git", "go",
    "cargo", "swift", "xcodebuild", "make", "just", "ruff", "mypy", "tsc", "eslint",
    "playwright", "vitest", "jest", "rspec", "rake", "rubocop", "cat", "grep", "head",
    "tail", "wc", "ls", "find", "jq", "ruby", "bundle", "dotnet", "mvn", "gradle",
    "gradlew", "php", "composer",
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
    "php": {"-r", "-R"}, "uv": {"-c"},
}
# Task-runner targets are the only thing a model may choose: `make deploy` or
# `make -f evil.mk` would run arbitrary recipes, so a plain "test/build/lint" name is
# the gate. `just`/`rake` follow the same rule.
VERIFY_TARGET = re.compile(
    r"(?i)^(?:test|tests|check|lint|build|e2e|unit|integration|type-?check|verify|"
    r"coverage)(?:[-:][\w.-]*)?$")
MAVEN_GOALS = {"test", "verify", "check", "compile", "build", "package", "validate",
               "clean"}
DOTNET_SUBCOMMANDS = {"test", "build", "list", "restore"}
COMPOSER_SUBCOMMANDS = {"test", "check", "lint", "analyse", "analyze", "phpunit",
                        "validate"}
BUNDLE_EXECUTABLES = {"rspec", "rake", "rubocop", "cucumber", "pytest"}
FIND_MUTATORS = {"-delete", "-exec", "-execdir", "-ok", "-okdir"}
SECRET_ARG = re.compile(r"\.env\b|\.ssh\b|id_rsa|Keychain|secrets\.env", re.IGNORECASE)


def _program_name(arg: str) -> str:
    """Normalize `python3.12`, `python3`, `pytest.exe` to a stable allowlist key."""
    name = Path(arg).name.lower().removesuffix(".exe")
    return re.sub(r"(?:\d+(?:\.\d+)*)$", "", name)


def _repo_module_path(root: Path, module: str) -> Path | None:
    """File for `python -m <module>` when it lives inside the repo, else None.

    Only dotted identifiers resolve, so `..`, `/` and `-` can never smuggle
    a path out of the repository. Both a plain module file and a package
    with __main__.py count: the check runs the project's own CLI exactly
    the way a developer would.
    """
    parts = module.split(".")
    if not parts or any(not p.isidentifier() for p in parts):
        return None
    base = root.resolve()
    for candidate in (base.joinpath(*parts).with_suffix(".py"),
                      base.joinpath(*parts, "__main__.py")):
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved.is_relative_to(base) and resolved.is_file():
            return resolved
    return None


def unsafe_command(cmd: list[str], root: Path | None = None) -> str | None:
    """Why a model-written check command must not run, or None when it may.

    The program allowlist is the first gate; each runner also gets a small argument
    schema (`git` read-only subcommands, `python -m` test modules, package test/run,
    known `npx` tools). Paths and secrets are checked last.

    `python -m` may run the fixed test modules, or — when `root` is given — a
    module that resolves to a file inside that repository, so an acceptance
    check can run the project's own CLI (`python -m calc_demo percent 25 200`)
    the way a developer would. Anything else (stdlib, third-party, missing
    file, traversal) is still refused, and without `root` the old strict
    rule applies.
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
            if i + 1 >= len(args):
                return "python -m needs a module"
            mod = args[i + 1]
            if mod in ALLOWED_PYTHON_MODULES:
                pass
            elif root is not None and _repo_module_path(root, mod) is not None:
                pass  # the project's own module: running it is the check
            else:
                return ("python -m may only run pytest/unittest/compileall/mypy/ruff "
                        "or a module inside this repository")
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
        if sub == "run":
            # `uv run` is a launcher: judge the program it launches, with the same
            # allowlist and argument schema. Options before the program are refused
            # (`--with pkg` would otherwise hide the real program behind its value).
            inner = args[1:]
            if inner and inner[0] == "--":
                inner = inner[1:]
            if not inner or inner[0].startswith("-"):
                return ("`uv run` must name the program directly; uv options are not "
                        "allowed in an acceptance check")
            return unsafe_command(inner, root=root)
        if sub == "pip":
            action = next((a for a in args[1:] if not a.startswith("-")), "")
            if action not in {"list", "show", "freeze", "check"}:
                return "uv pip may only inspect the environment (list/show/freeze/check)"
        elif sub not in {"sync", "build"}:
            return f"`uv {sub}` is not an allowed acceptance command"
    elif prog in {"make", "just", "rake"}:
        targets = [a for a in args if not a.startswith("-")]
        if not targets:
            return f"`{prog}` needs an explicit test/build target"
        bad = [t for t in targets if not VERIFY_TARGET.match(t)]
        if bad:
            return (f"`{prog} {bad[0]}` is not a known test/build target; name the "
                    "underlying program instead if you need something else")
    elif prog in {"mvn", "gradle", "gradlew"}:
        goals = [a for a in args if not a.startswith("-")]
        if not goals:
            return f"`{prog}` needs an explicit test/build goal"
        bad = [g for g in goals if g.lower() not in MAVEN_GOALS]
        if bad:
            return f"`{prog} {bad[0]}` is not an allowed test/build goal"
    elif prog == "dotnet":
        sub = args[0] if args else ""
        if sub not in DOTNET_SUBCOMMANDS:
            return f"`dotnet {sub}` may only test/build/list/restore"
    elif prog == "composer":
        sub = args[0] if args else ""
        if sub not in COMPOSER_SUBCOMMANDS:
            return f"`composer {sub}` may only run a test/check script"
    elif prog == "php":
        if args[:2] != ["artisan", "test"] and args[:1] != ["-l"]:
            return "php may only lint (`-l file`) or run `artisan test`"
    elif prog == "bundle":
        if args[:1] != ["exec"] or len(args) < 2:
            return ("bundle may only `exec` a test binary ("
                    + ", ".join(sorted(BUNDLE_EXECUTABLES)) + ")")
        if args[1] not in BUNDLE_EXECUTABLES:
            return (f"`bundle exec {args[1]}` is not a test binary ("
                    + ", ".join(sorted(BUNDLE_EXECUTABLES)) + ")")
        return unsafe_command(args[1:], root=root)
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
    decided_by: Literal["program", "manager", "guardrail", "reviewer+program"] = "manager"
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
    # v10.41: True when the Manager model call was skipped by design (every
    # manual criterion was already decided by reviewer/program evidence).
    # Distinct from manager_model_ok=False, which means the model was needed
    # but failed — that still blocks approval, a deliberate skip does not.
    manager_skipped: bool = False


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
        why = unsafe_command(chk.command, root=workspace)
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


def _skipped_summary(criteria: list[CriterionResult], tests_passed: bool,
                     contract_report: dict | None,
                     reviewer_all_pass: bool) -> str:
    """Evidence summary for an acceptance whose Manager model call was skipped.

    Deliberately distinct from the "model unavailable" fallback: the call
    was skipped by design, not lost to an outage, so the summary says so
    and states what the evidence actually showed.
    """
    n_met = sum(1 for c in criteria if c.status == "met")
    bits = [f"{n_met}/{len(criteria)} criteria decided by reviewer/program evidence"]
    bits.append("tests passed" if tests_passed else "tests failed")
    if contract_report is None:
        bits.append("no requirement contract")
    elif contract_report.get("passed"):
        bits.append("requirement contract passed")
    else:
        bits.append("requirement contract failed")
    bits.append("reviewer verdicts PASS for all plan tasks" if reviewer_all_pass
                else "reviewer evidence incomplete for some plan tasks")
    return "Manager model call skipped by design: " + "; ".join(bits) + "."


def _outcome_text(o: CheckOutcome) -> str:
    cmd = shlex.join(o.command)
    if o.refused:
        return f"`{cmd}` was not run: {o.refused}"
    tail = "\n".join(o.output_tail.strip().splitlines()[-8:])
    state = "passed" if o.passed else f"failed (exit {o.exit_code}{', timeout' if o.timed_out else ''})"
    return f"`{cmd}` {state}" + (f"\n{tail}" if tail and not o.passed else "")


def _reviewer_verified(criterion: str, reviewer_all_pass: bool | None,
                       contract_passed: bool | None,
                       tests_passed: bool | None) -> bool:
    """May a manual "Reviewer verifies ..." criterion stand as met?

    All four must hold: the wording asks the Reviewer to verify (not a
    subjective quality), every plan task has PASS reviewer evidence (a stored
    PASS verdict, or a deterministic obsolete/verification completion that
    never had an LLM review), the requirement contract checks passed (or
    there is no contract), and the test suite passed. The Reviewer's own
    PASS is the diff-based corroboration — the reviewer saw the full diff —
    and the reviewer evidence plus the deterministic checks are the
    independent corroboration, so since v10.41 no Manager vote is required.
    Anything unknown or failing keeps the human: the exception is narrow
    by construction.
    """
    if not is_reviewer_verification_criterion(criterion):
        return False
    if reviewer_all_pass is not True:
        return False
    return contract_passed is not False and tests_passed is True


def _reviewer_evidence_gap(reviewer_all_pass: bool | None,
                           contract_passed: bool | None,
                           tests_passed: bool | None) -> str:
    """Name the missing reviewer/program evidence, or "" when it is complete."""
    gaps = []
    if reviewer_all_pass is not True:
        gaps.append("not every plan task has a PASS reviewer verdict")
    if contract_passed is False:
        gaps.append("requirement contract checks failed")
    if tests_passed is not True:
        gaps.append("test suite did not pass")
    return "; ".join(gaps)


def _criterion_key(text: str) -> str:
    """Identity of one acceptance criterion, for matching the model's vote.

    Case, whitespace and punctuation are formatting noise the model varies between
    runs; the words are what identifies the criterion. Position is never identity: a
    reordered or shortened list would otherwise bind a vote to an unrelated
    requirement and silently rewrite the acceptance verdict.
    """
    folded = unicodedata.normalize("NFKC", text or "").casefold()
    return "".join(ch for ch in folded if ch.isalnum())


def apply_guardrails(plan: ProjectPlan, judgement: ManagerJudgement | None,
                     outcomes: list[CheckOutcome], *,
                     reviewer_all_pass: bool | None = None,
                     contract_passed: bool | None = None,
                     tests_passed: bool | None = None,
                     manager_skipped: bool = False) -> list[CriterionResult]:
    """Program results decide command criteria; the model never marks a manual one met.

    Narrow exception (v10.37): a manual criterion phrased as reviewer
    verification stands as met when _reviewer_verified holds — every plan
    task has PASS reviewer evidence, and the contract checks and tests pass.
    It is recorded as decided_by "reviewer+program", never "manager": the
    decision rests on the reviewer's own record and the program evidence,
    not on the Manager's word alone. Since v10.41 the Manager's met vote
    is no longer required for the exception, so it also fires when no
    judgement exists at all (judgement is None because the model call was
    skipped by design, or because the model failed). Genuinely subjective
    criteria never match the phrasing, so they still go to the person.
    Callers that pass no evidence keep the old behaviour (every manual
    criterion needs a human).
    """
    votes: dict[str, CriterionJudgement] = {}
    for vote in (judgement.criteria if judgement else []):
        key = _criterion_key(vote.criterion)
        if key:
            votes.setdefault(key, vote)
    results: list[CriterionResult] = []
    for chk in plan.checks():
        # No positional fallback: an uncovered criterion is reported as such and goes
        # to the person, never decided by whatever vote happened to sit at index i.
        j = votes.get(_criterion_key(chk.criterion))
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
            # v10.41: the reviewer+program exception no longer needs the
            # Manager's met vote — the reviewer verdicts plus the program
            # evidence decide on their own. Only an incomplete evidence
            # set keeps the criterion with the person.
            if _reviewer_verified(chk.criterion, reviewer_all_pass,
                                  contract_passed, tests_passed):
                contract_bit = ("requirement contract checks passed; "
                                if contract_passed is True
                                else "no requirement contract; ")
                results.append(CriterionResult(
                    criterion=chk.criterion, kind="manual", status="met",
                    decided_by="reviewer+program", how_to_verify=chk.how_to_verify,
                    evidence=(f"Reviewer verdicts PASS for all plan tasks; {contract_bit}"
                              f"tests passed; decided by reviewer+program evidence "
                              f"without a Manager vote.")))
            else:
                gap = _reviewer_evidence_gap(reviewer_all_pass, contract_passed,
                                             tests_passed)
                evidence = ("the Manager gave no judgement" if not manager_skipped
                            else "Manager model call skipped by design; "
                                 "reviewer/program evidence is incomplete"
                                 + (f" ({gap})" if gap else ""))
                results.append(CriterionResult(criterion=chk.criterion, kind="manual",
                                               status="needs_human", decided_by="guardrail",
                                               evidence=evidence,
                                               how_to_verify=chk.how_to_verify))
        elif j.status == "met":
            if _reviewer_verified(chk.criterion, reviewer_all_pass,
                                  contract_passed, tests_passed):
                contract_bit = ("requirement contract checks passed; "
                                if contract_passed is True
                                else "no requirement contract; ")
                results.append(CriterionResult(
                    criterion=chk.criterion, kind="manual", status="met",
                    decided_by="reviewer+program", how_to_verify=chk.how_to_verify,
                    evidence=(f"Reviewer verdicts PASS for all plan tasks; {contract_bit}"
                              f"tests passed; Manager judged met "
                              f"from the full diff ({j.evidence}).")))
            else:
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
        try:
            plan = ProjectPlan.model_validate(rec["plan"])
        except ValueError as exc:
            # A saved plan is historical JSON; a schema change must surface as a named
            # refusal, not as a pydantic stack with no acceptance record.
            raise AcceptanceError(f"保存的计划无法解析，请重新规划：{exc}") from exc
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
            try:
                contract = RequirementContract.model_validate(contract_data)
            except ValueError as exc:
                raise AcceptanceError(f"保存的合同无法解析，请重新规划：{exc}") from exc
            report = ContractVerifier().verify_plan(integ, contract)
            contract_report = report.model_dump()
        self._step(project_id, "changes")
        shots = collect_screenshots(integ)
        changes = self._changes()
        lint = self._lint(integ)
        reviews = self._review_summary(project_id, rec.get("task_ids") or [])
        # v10.39: name the tasks with no reviewer evidence instead of letting
        # the bare "(no reviewer verdicts stored yet)" reach the Manager.
        task_ids = rec.get("task_ids") or []
        evidence = {tid: self._reviewer_pass(tid) for tid in task_ids}
        evidence_warning = review_evidence_warning(task_ids, evidence)
        if evidence_warning is not None and not any(evidence.values()):
            reviews = ""

        self._step(project_id, "manager")
        # v10.41: the Manager model has nothing left to judge when every
        # manual criterion is a reviewer-verification criterion — command
        # criteria are program-decided, and those are decided by the
        # reviewer+program evidence in apply_guardrails. Skipping the call
        # also means a Manager outage cannot block an acceptance whose
        # evidence already decides everything.
        manual_checks = [c for c in plan.checks() if c.kind == "manual"]
        model_skipped = all(
            is_reviewer_verification_criterion(c.criterion) for c in manual_checks)
        judgement, model_ok = None, True
        model_error = ""
        if model_skipped:
            log.info("manager acceptance: model call skipped by design — "
                     "every manual criterion is reviewer-verified")
        else:
            try:
                judgement = self.llm.complete_json(
                    self.manager_id, MANAGER_ACCEPT_SYSTEM,
                    self._prompt(plan, rec, project_id, tests, outcomes, changes, shots,
                                 lint=lint, reviews=reviews, contract_report=contract_report,
                                 evidence_warning=evidence_warning),
                    ManagerJudgement)
            except LLMError as exc:  # program checks still count; the rest goes to the person
                log.warning("manager acceptance model failed: %s", exc)
                model_ok = False
                model_error = str(exc)

        # The guardrail's narrow "Reviewer verifies ..." exception needs the
        # stored verdicts as a value, not as the summary string: every plan
        # task must have PASS reviewer evidence, and a task with none at all
        # blocks it. _reviewer_pass also counts the deterministic completions
        # (obsolete / verification-only) that never had an LLM review.
        reviewer_all_pass = bool(task_ids) and all(
            self._reviewer_pass(tid) for tid in task_ids)

        criteria = apply_guardrails(
            plan, judgement, outcomes, reviewer_all_pass=reviewer_all_pass,
            contract_passed=(contract_report.get("passed")
                             if contract_report else None),
            tests_passed=tests.passed, manager_skipped=model_skipped)
        follow_ups = list(judgement.follow_ups) if judgement else []
        for c in criteria:
            if c.status == "unmet" and c.decided_by == "program" and not any(
                    c.criterion in f for f in follow_ups):
                follow_ups.append(f"Make this completion criterion pass: {c.criterion}. "
                                  f"Evidence: {c.evidence[:600]}")
        if model_skipped:
            # No Manager judgement exists to write follow-ups for manual
            # criteria: synthesize them from the evidence so a rework task
            # can still be auto-generated for an unproven criterion.
            for c in criteria:
                if c.kind == "manual" and c.status in ("unmet", "needs_human") \
                        and not any(c.criterion in f for f in follow_ups):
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
        human_focus = list(judgement.human_focus) if judgement else []
        if evidence_warning is not None:
            human_focus.append(
                "reviewer evidence missing for: "
                + ", ".join(missing_reviewer_evidence(task_ids, evidence)))
        if judgement is not None:
            summary = judgement.summary
        elif model_skipped:
            summary = _skipped_summary(criteria, tests.passed, contract_report,
                                       reviewer_all_pass)
        else:
            summary = "Manager model unavailable; only the program checks were judged."
        report = AcceptanceReport(
            verdict="GAPS" if gaps else "READY_FOR_HUMAN", criteria=criteria,
            contract_report=contract_report,
            tests_passed=tests.passed, test_summary=tests.summary()[-4000:], checks=outcomes,
            summary=summary,
            follow_ups=follow_ups, human_focus=human_focus,
            screenshots=shots, manager_model_ok=model_ok,
            manager_skipped=model_skipped)
        self._step(project_id, "report")
        self.repo.add_acceptance(project_id, rec["id"], "MANAGER", report.verdict,
                                 report.model_dump(), integration_sha=sha)
        return report

    def _verified_full_suite(self, rec: dict, sha: str) -> TestReport:
        """The full-suite evidence from the verification task, checked against HEAD.

        Acceptance no longer re-runs pytest: the verification task (UI09) owns the
        complete run and stores it as a TEST_REPORT artifact. See
        ``full_suite_evidence`` for what counts as covering the integration HEAD.
        """
        report, reason = full_suite_evidence(self.repo, self.wt, rec, sha)
        if report is None:
            raise AcceptanceError(reason)
        return report

    def _step(self, project_id: str, step: str) -> None:
        """Report progress so the page can say what acceptance is doing right now."""
        self.repo.add_event("ACCEPTANCE_STEP", project_id=project_id, step=step)

    def _changes(self) -> str:
        """Stat plus the full unified diff of the integration branch.

        The Manager used to get only `git diff --stat`, which says a file
        changed but never whether existing functions kept their signatures
        — so every preservation claim fell back to the person. The diff is
        capped so a huge branch cannot flood the prompt.
        """
        try:
            rng = f"{self.wt.default_branch}...{self.wt.integration_branch}"
            stat = git(self.wt.repo, "diff", "--stat", rng, check=False).stdout
            diff = git(self.wt.repo, "diff", rng, check=False).stdout
        except GitError as exc:
            return f"(could not read changes: {exc})"
        out = stat[-6000:] or "(no changes)"
        if diff.strip():
            shown = diff[:_FULL_DIFF_LIMIT]
            out += "\n\nFull diff:\n" + shown
            if len(diff) > _FULL_DIFF_LIMIT:
                out += (f"\n(diff truncated: showing the first {_FULL_DIFF_LIMIT} "
                        f"of {len(diff)} chars)")
        return out

    def _lint(self, integ: Path) -> str:
        """ruff on the Python files the integration branch changed.

        ruff is in the check allowlist, so a lint check can also be a plan
        command; this runs it here so the Manager judges from its output
        instead of from a claim. When ruff is not installed the step says
        so instead of failing the acceptance.
        """
        try:
            rng = f"{self.wt.default_branch}...{self.wt.integration_branch}"
            names = git(self.wt.repo, "diff", "--name-only", rng,
                        check=False).stdout.splitlines()
        except GitError as exc:
            return f"(could not list changed files: {exc})"
        py_files = sorted({n.strip() for n in names if n.strip().endswith(".py")})
        if not py_files:
            return "(no Python files changed)"
        binary = shutil.which("ruff")
        argv = ([binary, "check", "--output-format=concise", *py_files] if binary else
                [sys.executable, "-m", "ruff", "check", "--output-format=concise", *py_files])
        try:
            proc = subprocess.run(argv, cwd=integ, capture_output=True, text=True,
                                  timeout=120, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return f"(ruff did not run: {exc})"
        out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        if "No module named ruff" in out or "No module named 'ruff'" in out:
            return "(ruff is not installed in this environment; lint skipped)"
        if proc.returncode == 0:
            return "ruff check: clean (" + ", ".join(py_files) + ")"
        return "ruff check found problems:\n" + out[:3000]

    def _safe_latest_review(self, task_id: str) -> dict | None:
        """Latest reviewer verdict for a task; None when the table is missing
        or unreadable. A missing review table must never break acceptance."""
        try:
            return self.repo.latest_review(task_id)
        except Exception:  # noqa: BLE001 - a missing review table must not break acceptance
            return None

    def _reviewer_pass(self, task_id: str) -> bool:
        """Does this task carry reviewer evidence that counts as PASS?

        Either a stored PASS verdict, or a completion that deliberately
        skipped the reviewer: obsolete and verification-only tasks finish on
        deterministic evidence, recognised by program_review_source. A stored
        non-PASS verdict does not block it when the task later completed that
        way — the deterministic completion supersedes the older verdict
        (pre-v10.37 completions have no program review row to supersede
        with). Anything else is not a PASS.
        """
        row = self._safe_latest_review(task_id)
        if row is not None and row.get("verdict") == "PASS":
            return True
        try:
            return self.repo.program_review_source(task_id) is not None
        except Exception:  # noqa: BLE001 - a missing table must not break acceptance
            return False

    def _review_summary(self, project_id: str, task_ids: list[str]) -> str:
        """Latest reviewer verdict per plan task, so the Manager judges code
        quality from the reviewer's own record instead of re-deriving it
        from a --stat. A missing review table never breaks acceptance."""
        lines = []
        for tid in task_ids:
            row = self._safe_latest_review(tid)
            if row is None:
                # Backfill for tasks completed before v10.37 recorded program
                # review rows: their deterministic completion is the verdict.
                try:
                    source = self.repo.program_review_source(tid)
                except Exception:  # noqa: BLE001
                    source = None
                if source is not None:
                    lines.append(
                        f"{tid}: PASS (program: {source}) — completed without an LLM "
                        "review; deterministic contract and test evidence applies")
                continue
            line = f"{tid}: {row.get('verdict') or '?'}"
            if row.get("score") is not None:
                line += f" (score {row['score']})"
            if row.get("reviewer_model"):
                line += f" by {row['reviewer_model']}"
            try:
                findings = json.loads(row.get("findings_json") or "[]")
            except (ValueError, TypeError):
                findings = []
            bits = []
            for f in findings[:3]:
                if not isinstance(f, dict):
                    continue
                text = (f.get("description") or f.get("text") or "").strip()
                where = (f.get("file_path") or "")
                if f.get("line") is not None:
                    where += f":{f['line']}"
                bits.append((f"{where} {text}".strip() or str(f))[:200])
            if bits:
                line += " — " + "; ".join(bits)
            lines.append(line)
        return "\n".join(lines) if lines else "(no reviewer verdicts stored yet)"

    def _prompt(self, plan, rec, project_id, tests, outcomes, changes, shots,
                lint: str = "", reviews: str = "",
                contract_report: dict | None = None,
                evidence_warning: str | None = None) -> str:
        tasks = [t for t in self.repo.list_tasks(project_id) if t["id"] in rec["task_ids"]]
        lines = ["Original request:", rec["request"], "", "Approved plan:",
                 plan.model_dump_json(indent=2), "", "Tasks:"]
        lines += [f"- {t['id']} [{t['status']}] {t['title']}" for t in tasks]
        lines += ["", "Integration branch changes (stat + full diff):", changes, "",
                  "Lint (ruff on the changed Python files):", lint, "",
                  "Reviewer verdicts (latest per task):", reviews, ""]
        if evidence_warning:
            # v10.39: the gap is named, never the bare "(no reviewer verdicts
            # stored yet)" — the Manager must know exactly which verdicts are
            # absent before it judges.
            lines += ["Reviewer evidence gap:", evidence_warning, ""]
        if contract_report is not None:
            lines += ["", "Requirement contract checks:"]
            for c in contract_report.get("checks") or []:
                entry = f"- {c.get('name')}: {'passed' if c.get('passed') else 'FAILED'}"
                if c.get("detail"):
                    entry += f" — {c['detail']}"
                lines.append(entry)
            lines += [""]
        lines += [("Full test run recorded by the verification task on this integration "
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


def _merges_after(wt: WorktreeManager, tested_sha: str | None,
                  head_sha: str | None) -> list[str]:
    """First-parent merge commits that landed after the full run, if any."""
    if not tested_sha or not head_sha or tested_sha == head_sha:
        return []
    try:
        r = git(wt.repo, "rev-list", "--first-parent", "--merges",
                f"{tested_sha}..{head_sha}", check=False)
    except Exception:  # noqa: BLE001 - unreadable history proves nothing either way
        return []
    if r.returncode != 0:
        return []
    return [s for s in (r.stdout or "").split() if s]


def full_suite_evidence(repo: TaskRepository, wt: WorktreeManager | None, rec: dict,
                        sha: str | None) -> tuple[TestReport | None, str]:
    """The newest stored full-suite report that still covers ``sha``.

    A report covers HEAD when it ran on a commit HEAD still contains (ancestry, not
    equality: the verification task's report is stamped with its attempt base). Two
    things a bare ancestry test would miss are enforced here:

    * the **newest** covering run wins. An older passing report must never mask a
      newer failing one, whatever order the tasks are listed in.
    * every merge that landed **after** the run must carry its own passing regression
      report. Otherwise the integration branch contains code the full suite never saw.

    Returns ``(report, reason)``; ``reason`` is empty on success and explains the
    refusal otherwise.
    """
    if wt is None or not sha:
        return None, "integration branch has no commit to check yet"
    reports: list[tuple[int, str, TestReport]] = []
    for row in repo.test_reports(rec.get("task_ids") or []):
        try:
            report = TestReport.model_validate(row["metadata"])
        except (ValueError, TypeError, KeyError):
            continue
        if report.is_full_run:
            reports.append((row["seq"], row["task_id"], report))
    if not reports:
        return None, ("no stored full-suite test report; run the verification task (UI09) "
                      "first. Acceptance does not re-run pytest.")
    covering = [item for item in reports if _covers_sha(wt, item[2].commit_sha, sha)]
    if not covering:
        stored = ", ".join(f"{tid}@{r.commit_sha or 'unknown'}"
                           for _, tid, r in reports[-5:])
        return None, (f"the stored full-suite test report does not cover integration "
                      f"{sha[:10]} (stored: {stored}); re-run the verification task (UI09)")
    _, task_id, report = max(covering, key=lambda item: item[0])
    if not report.passed:
        return None, f"the full suite recorded by {task_id} failed; fix it before accepting"
    merges = _merges_after(wt, report.commit_sha, sha)
    covered_merges = repo.passing_regressions(merges) if merges else set()
    uncovered = [s for s in merges if s not in covered_merges]
    if uncovered:
        return None, ("the integration branch merged "
                      + ", ".join(s[:10] for s in uncovered)
                      + " after the last full run and no passing regression was recorded "
                        "for them; re-run the verification task (UI09)")
    return report, ""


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
        report, _ = full_suite_evidence(repo, wt, rec, integration_sha(wt))
        return report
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
    # acceptances() is ordered by (created_at, rowid); compare positions, never the
    # timestamps: a Manager check recorded in the same second as the decision would
    # otherwise look older and the stale decision would survive it.
    rows = repo.acceptances(project_id, rec["id"])
    manager_idx = next((i for i in range(len(rows) - 1, -1, -1)
                        if rows[i]["stage"] == "MANAGER"), None)
    human_idx = next((i for i in range(len(rows) - 1, -1, -1)
                      if rows[i]["stage"] == "HUMAN"), None)
    manager = rows[manager_idx] if manager_idx is not None else None
    human = rows[human_idx] if human_idx is not None else None
    if manager_idx is not None and human_idx is not None and human_idx < manager_idx:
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
