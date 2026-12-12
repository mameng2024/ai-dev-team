"""Independent Reviewer (P3).

Independence rules
- The model call runs in a *separate OS process* (`python -m ai_dev_team.review_worker`),
  fresh session, its own model (config `reviewer`), read-only: it gets text, no tools.
- Its input is only: task, acceptance criteria, earlier required fixes, the Git diff,
  the test report, the requirement contract with its check results, and the
  source of contract files the diff does not touch. Never the Developer's
  stdout, reasoning or session id.

Veto power
The Reviewer has two layers. Before the model is called, a deterministic preflight
(including the requirement-contract check) must pass; otherwise the task is sent straight
to REWORK. The model's verdict is then passed through deterministic guardrails that can
only make it stricter, never looser: failing tests, an empty diff, deleted tests,
critical/major findings or a low score all block a PASS.
"""
from __future__ import annotations

import ast
import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from .contract import RequirementContract
from .contract_verifier import ContractReport, ContractVerifier
from .domain import ReviewFinding, ReviewResult, TaskSpec, allowed_files
from .gitdiff import DiffBundle, is_junk
from .tester import TestReport, resolve_command, scrubbed_env, workspace_env

PASS_MIN_SCORE = 70


class ReviewInput(BaseModel):
    task: TaskSpec
    original_request: str = ""
    contract: RequirementContract | None = None
    contract_report: dict | None = None
    previous_fixes: list[str] = Field(default_factory=list)
    diff_files: list[str]
    diff_patch: str
    diff_truncated: bool = False
    test_summary: str
    tests_passed: bool
    # Source of contract artifacts the diff does not touch (see
    # referenced_source). Empty when every artifact is in the diff.
    referenced_source: str = ""
    # Inventory of the tests that already exist for this task's scope, with
    # pass/fail (v10.38). The reviewer judges the task's diff in isolation,
    # so without this it cannot see tests that live in the base (T096: the
    # percent/history/CLI tests existed; the diff only touched calc_demo.py).
    # Empty when no test run was available to map status onto.
    test_inventory: str = ""
    # Lint state after `ruff check --fix` in the attempt worktree (v10.40).
    # The Reviewer previously never saw lint until acceptance; the summary
    # always carries something (clean, fixed, remaining, or the skip reason).
    lint: str = ""
    warnings: list[str] = Field(default_factory=list)


class ModelVerdict(BaseModel):
    """What the reviewer model must return."""
    verdict: Literal["PASS", "REWORK", "BLOCKED"]
    score: int = Field(ge=0, le=100)
    criteria_check: list[str] = Field(
        min_length=1, description="one line per acceptance criterion: met / not met + why")
    findings: list[ReviewFinding] = Field(default_factory=list)
    required_fixes: list[str] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list,
                                description="file:line references or test output quoted")


class ReviewOutput(BaseModel):
    verdict: ModelVerdict
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    calls: list[dict] = []  # each model call's prompt and reply, recorded by the pipeline


# --- Existing-test inventory (v10.38) -------------------------------------
#
# The Reviewer only ever saw the task's own diff plus a "96 passed" line, so
# it kept demanding tests that already existed (T096, attempts 1-2). The
# inventory lists the tests that already exist for the task's scope, with
# their pass/fail, so the Reviewer can IDENTIFY an existing test instead of
# demanding a new one. Cheap by design: pytest --collect-only is fast and
# never runs the tests; pass/fail comes from the test report that already
# ran. Deterministic, bounded (entry cap + character cap), and best-effort:
# any failure to collect returns "" rather than breaking the review.

TEST_INVENTORY_MAX_ENTRIES = 150
TEST_INVENTORY_MAX_CHARS = 8000
TEST_INVENTORY_COLLECT_TIMEOUT_S = 60


def _pytest_scope_paths(command: list[str], workspace: Path) -> list[str]:
    """Path arguments of a pytest command, for a --collect-only run.

    Only tokens that name an existing path under the workspace are kept, so
    option values (e.g. the expression after ``-k``) are never mistaken for
    scope. An empty result means "collect the whole suite".
    """
    if "pytest" not in command:
        return []
    idx = command.index("pytest")
    paths: list[str] = []
    for token in command[idx + 1:]:
        if token.startswith("-"):
            continue
        if (workspace / token).exists():
            paths.append(token)
    return paths


def _collect_test_ids(command: list[str], workspace: Path) -> list[str]:
    """Test IDs collected by ``pytest --collect-only -q`` for one command's scope."""
    paths = _pytest_scope_paths(command, workspace)
    try:
        argv = resolve_command(
            ["python", "-m", "pytest", "--collect-only", "-q", *paths], workspace)
    except Exception:  # noqa: BLE001 - inventory is best-effort; never break the review
        return []
    try:
        result = subprocess.run(argv, cwd=workspace, capture_output=True, text=True,
                                check=False,
                                timeout=TEST_INVENTORY_COLLECT_TIMEOUT_S,
                                env={**scrubbed_env(), **workspace_env(workspace)})
    except Exception:  # noqa: BLE001 - inventory is best-effort; never break the review
        return []
    ids: list[str] = []
    for line in result.stdout.splitlines():
        token = line.split()[0] if line.split() else ""
        if "::" in token and token not in ids:
            ids.append(token)
    return ids


def _failed_test_ids(output_tail: str) -> set[str]:
    """Test IDs a pytest run reported as FAILED/ERROR in its output tail."""
    return set(re.findall(r"^(?:FAILED|ERROR)\s+(\S+)", output_tail, re.MULTILINE))


def test_inventory(workspace: Path, report: TestReport) -> str:
    """The tests that already exist for this task's scope, with pass/fail.

    Each of the task's test commands contributes its collected test IDs; the
    status comes from the report of the run that already happened (exit 0 ->
    all PASS, exit 1 -> FAILED/ERROR lines are FAIL, the rest PASS, anything
    else -> "?"). ``""`` when no inventory could be built.
    """
    if not report.commands:
        return ""
    seen: dict[str, str] = {}
    for run in report.commands:
        if not run.command or "pytest" not in run.command:
            continue
        failed = _failed_test_ids(run.output_tail)
        for test_id in _collect_test_ids(run.command, workspace):
            if run.exit_code == 0:
                status = "PASS"
            elif run.exit_code == 1:
                status = "FAIL" if test_id in failed else "PASS"
            else:
                status = "?"
            if test_id not in seen or status == "FAIL":
                seen[test_id] = status
    if not seen:
        return ""
    lines = [f"{status} {test_id}" for test_id, status in seen.items()]
    total = len(lines)
    if total > TEST_INVENTORY_MAX_ENTRIES:
        lines = lines[:TEST_INVENTORY_MAX_ENTRIES]
    body = "\n".join(lines)
    if len(body) > TEST_INVENTORY_MAX_CHARS:
        # Cut at the last complete line so no test ID is ever half-printed.
        body = body[:TEST_INVENTORY_MAX_CHARS]
        cut = body.rfind("\n")
        body = (body[:cut] if cut > 0 else body) + "\n(... truncated)"
    if total > TEST_INVENTORY_MAX_ENTRIES:
        body += f"\n(... and {total - TEST_INVENTORY_MAX_ENTRIES} more tests)"
    return body


# --- Lint auto-fix (v10.40) -------------------------------------------------
#
# The acceptance gate runs `ruff check` on the integration branch and a
# failing lint blocks acceptance — but the Developer never got a chance to
# fix it: no auto-fix ran, and the model never saw the exact locations.
# So lint is fixed where the attempt still lives: in _review, before the
# diff is collected, `ruff check --fix` runs on the changed Python files in
# the attempt worktree (safe fixes only — no --unsafe-fixes, so the test
# report that already ran stays valid), the files it touches land in the
# attempt's diff and get merged like any other change, and the remaining
# errors — quoted by ruff with exact file:line:col + rule + message — go
# back to the Developer as rework notes. Only errors that survive auto-fix
# AND a model rework can still block acceptance: the acceptance lint stays
# a check-only final gate on the integration branch, because fixing there
# would write to integration with no attempt, review or merge record.

LINT_MAX_CHARS = 3000
LINT_TIMEOUT_S = 120


class LintResult(BaseModel):
    """Outcome of the review-phase lint step for one attempt."""
    clean: bool
    skipped: str = ""        # non-empty when lint did not run at all
    fixed_files: list[str] = Field(default_factory=list)
    remaining: str = ""      # concise ruff output of the re-check, bounded

    def failures(self) -> list[str]:
        """One entry per remaining error, each carrying its exact location.

        Only ruff's `path:line:col: CODE message` lines count — the trailing
        "Found N errors." summary line is not a location and is dropped, so
        a rework note never carries a bare count as a fix.
        """
        return [ln for ln in self.remaining.splitlines()
                if re.match(r"^[^:\s]+:\d+:\d+: [A-Z]+\d+ ", ln)]

    def summary(self) -> str:
        """The lint section of the review prompt."""
        if self.skipped:
            return self.skipped
        lines = []
        if self.fixed_files:
            lines.append(
                f"ruff check --fix auto-fixed {len(self.fixed_files)} file(s) in the "
                f"attempt worktree (safe fixes only): {', '.join(self.fixed_files)}")
        if self.clean:
            lines.append("ruff check: clean")
        else:
            lines.append("ruff check found problems (after auto-fix):\n" + self.remaining)
        return "\n".join(lines)


def _git_out(workspace: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(workspace), *args], capture_output=True,
                       text=True, check=False, timeout=60)
    return r.stdout if r.returncode == 0 else ""


def _changed_py_files(workspace: Path, base_ref: str) -> list[str]:
    """Changed Python files in the attempt worktree, tracked + untracked.

    Mirrors collect_diff's file collection (merge-base, diff --name-status,
    ls-files --others) so the auto-fix scopes to exactly the files the
    Reviewer will judge — never the whole tree, so a pre-existing lint
    problem in an untouched file cannot leak into this task's diff.
    Deleted files do not exist in the worktree and are excluded.
    """
    try:
        merge_base = _git_out(workspace, "merge-base", base_ref, "HEAD").strip() or base_ref
        paths: list[str] = []
        for line in _git_out(workspace, "diff", "--name-only", "-M", merge_base).splitlines():
            path = line.strip()
            if path.endswith(".py") and (workspace / path).is_file():
                paths.append(path)
        for line in _git_out(workspace, "ls-files", "--others",
                             "--exclude-standard").splitlines():
            path = line.strip()
            if (path.endswith(".py") and not is_junk(path)
                    and (workspace / path).is_file()):
                paths.append(path)
        return sorted(set(paths))
    except Exception:  # noqa: BLE001 - lint is best-effort; never break the review
        return []


def _file_hash(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def lint_attempt(workspace: Path, base_ref: str) -> LintResult:
    """Auto-fix lint in the attempt worktree, then re-check to judge.

    Runs `ruff check --fix` on the changed Python files (in place, so the
    fixes land in the attempt's diff), then `ruff check` again; the
    re-check's output is the authoritative remaining-error list. A skipped
    lint (no Python files changed, ruff missing, ruff did not run) reports
    clean with the reason — a missing linter must never fail a review.
    """
    py_files = _changed_py_files(workspace, base_ref)
    if not py_files:
        return LintResult(clean=True, skipped="(no Python files changed)")
    binary = shutil.which("ruff")
    base_argv = ([binary, "check"] if binary else
                 [sys.executable, "-m", "ruff", "check"])
    before = {p: _file_hash(workspace / p) for p in py_files}
    try:
        subprocess.run([*base_argv, "--fix", *py_files], cwd=workspace,
                       capture_output=True, text=True, timeout=LINT_TIMEOUT_S,
                       check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return LintResult(clean=True, skipped=f"(ruff --fix did not run: {exc})")
    fixed = sorted(p for p in py_files if _file_hash(workspace / p) != before[p])
    try:
        proc = subprocess.run([*base_argv, "--output-format=concise", *py_files],
                              cwd=workspace, capture_output=True, text=True,
                              timeout=LINT_TIMEOUT_S, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return LintResult(clean=True, skipped=f"(ruff did not run: {exc})",
                          fixed_files=fixed)
    out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    if "No module named ruff" in out or "No module named 'ruff'" in out:
        return LintResult(clean=True,
                          skipped="(ruff is not installed in this environment; lint skipped)",
                          fixed_files=fixed)
    if proc.returncode == 0:
        return LintResult(clean=True, fixed_files=fixed)
    return LintResult(clean=False, fixed_files=fixed, remaining=out[:LINT_MAX_CHARS])


# A contract file the task did not touch is invisible to the Reviewer: the
# diff only carries the task's own change (T092: calc_demo.py was changed by
# earlier tasks, so the Reviewer kept demanding its diff). Show the contract
# artifacts that are absent from the diff, bounded, read-only.
REFERENCED_SOURCE_MAX_CHARS = 6000
REFERENCED_SOURCE_SMALL_FILE_LINES = 200


def _symbol_source(source: str, name: str) -> str | None:
    """Source text of one named symbol: `name`, or `Class.method`."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    wanted = name.split(".")

    def find(nodes, depth: int) -> str | None:
        for node in nodes:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if node.name != wanted[depth]:
                continue
            if depth == len(wanted) - 1:
                return ast.get_source_segment(source, node)
            if isinstance(node, ast.ClassDef):
                return find(node.body, depth + 1)
            return None
        return None

    return find(tree.body, 0)


def referenced_source(workspace: Path | None,
                      contract: RequirementContract | None,
                      diff_paths: set[str]) -> str:
    """Source of contract artifacts absent from the diff, for the Reviewer.

    Read-only: reads files from the workspace, runs nothing. A small file
    (<=200 lines) is shown in full — it contains the named symbols; a larger
    file contributes only the named symbols' bodies; anything else gets a
    headed truncation note. The whole section is capped; the cap is noted
    when hit.
    """
    if workspace is None or contract is None:
        return ""
    paths = list(dict.fromkeys([*contract.artifacts, *contract.symbols]))
    chunks: list[str] = []
    for path in paths:
        if path in diff_paths:
            continue
        if path.startswith(("/", "~", "../")) or ".." in Path(path).parts:
            continue
        target = workspace / path
        if not target.is_file():
            continue
        try:
            text = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            chunks.append(f"### {path}\n(unreadable)")
            continue
        names = contract.symbols.get(path, [])
        lines = text.splitlines()
        if len(lines) <= REFERENCED_SOURCE_SMALL_FILE_LINES:
            chunks.append(f"### {path}\n```\n{text.rstrip()}\n```")
        elif names and path.endswith(".py"):
            bodies = []
            for name in names:
                body = _symbol_source(text, name)
                bodies.append(body if body is not None
                              else f"(symbol {name} not found in {path})")
            chunks.append(f"### {path}\n```python\n" + "\n\n".join(bodies) + "\n```")
        else:
            head = "\n".join(lines[:40])
            chunks.append(f"### {path}\n({len(lines)} lines; first 40 shown)\n```\n{head}\n```")
    if not chunks:
        return ""
    body = "\n\n".join(chunks)
    if len(body) > REFERENCED_SOURCE_MAX_CHARS:
        body = body[:REFERENCED_SOURCE_MAX_CHARS] + "\n(truncated: referenced source exceeds the cap)"
    return body


def build_input(task: TaskSpec, previous_fixes: list[str], diff: DiffBundle,
                tests: TestReport, contract: RequirementContract | None = None,
                contract_report: dict | None = None,
                workspace: Path | None = None, lint: str = "") -> ReviewInput:
    warnings = []
    if diff.deleted_tests:
        warnings.append(f"test files deleted: {diff.deleted_tests}")
    if diff.removed_assertions:
        warnings.append(f"{diff.removed_assertions} assertion line(s) removed from tests")
    if diff.truncated:
        warnings.append("diff truncated; request smaller tasks if you cannot judge")
    if tests.detected:
        warnings.append("test commands were auto-detected (project has no .ai-dev-team.yaml)")
    if not tests.is_full_run:
        warnings.append(
            "tests were scoped to this task's files (targeted run, not the full suite); "
            "the full regression runs at integration/acceptance. Judge this task on its "
            "own change, but do NOT pass a diff that visibly breaks behaviour outside the "
            "tests that ran — request targeted coverage for it instead.")
    if contract_report and not contract_report.get("passed"):
        warnings.append("deterministic contract checks failed: " + "; ".join(
            c.get("name", "") for c in contract_report.get("checks", []) if not c.get("passed")))
    files = [f"{f.status} {f.path} (+{f.added}/-{f.removed})" for f in diff.files]
    ref = referenced_source(workspace, contract, {f.path for f in diff.files})
    inventory = test_inventory(workspace, tests) if workspace is not None else ""
    return ReviewInput(task=task, original_request=contract.request if contract else "",
                       contract=contract, contract_report=contract_report,
                       previous_fixes=previous_fixes, diff_files=files,
                       diff_patch=diff.patch, diff_truncated=diff.truncated,
                       test_summary=tests.summary(), tests_passed=tests.passed,
                       referenced_source=ref, test_inventory=inventory, lint=lint,
                       warnings=warnings)


def render_prompt(inp: ReviewInput) -> str:
    crit = "\n".join(f"{i + 1}. {c}" for i, c in enumerate(inp.task.acceptance_criteria))
    prev = "\n".join(f"- {f}" for f in inp.previous_fixes) or "(first attempt)"
    warn = "\n".join(f"- {w}" for w in inp.warnings) or "(none)"
    contract_lines: list[str] = []
    if inp.contract:
        contract_lines.append("Original request: " + inp.contract.request.strip())
        if inp.contract.artifacts:
            contract_lines.append("Exact files: " + ", ".join(inp.contract.artifacts))
        for art, names in inp.contract.symbols.items():
            contract_lines.append(f"Exact symbols in {art}: " + ", ".join(names))
        for cmd in inp.contract.commands:
            contract_lines.append("Exact command: " + " ".join(cmd))
        if inp.contract.constraints:
            contract_lines.append("Constraints: " + "; ".join(inp.contract.constraints))
    if inp.contract_report:
        for check in inp.contract_report.get("checks", []):
            state = "PASS" if check.get("passed") else "FAIL"
            contract_lines.append(f"Contract check [{state}] {check.get('name', '')}"
                                  + (f": {check.get('detail')}" if check.get("detail") else ""))
    contract_text = "\n".join(contract_lines) or "(no explicit contract)"
    ref = (f"\n## Referenced source (not in this diff)\n{inp.referenced_source}\n"
           if inp.referenced_source else "")
    inventory = (f"\n## Existing tests (already in the codebase, not necessarily in this diff)\n"
                 f"{inp.test_inventory}\n" if inp.test_inventory else "")
    lint_section = (f"\n## Lint (ruff, after auto-fix)\n{inp.lint}\n" if inp.lint else "")
    return f"""# Task {inp.task.id}: {inp.task.title}

{inp.task.description}

## Acceptance criteria
{crit}

## Immutable requirement contract
{contract_text}

## Fixes required in earlier reviews (verify each is resolved)
{prev}

## Automated warnings
{warn}

## Test report
{inp.test_summary}
{inventory}{lint_section}
## Changed files
{chr(10).join(inp.diff_files) or "(none)"}

## Diff
```diff
{inp.diff_patch}
```
{ref}
Check each acceptance criterion against the diff, the test report, the
contract checks and the referenced source above. The test report and
contract checks quote the actual command output — judge against that
evidence instead of asking the Developer to "provide the result" of a
command whose output is already quoted. The existing-tests list above shows
the tests that already cover the behaviour, with their pass/fail — when a
criterion is covered by a named, passing test there, identify that test
instead of demanding the Developer "add or identify tests" for it. The lint
section above already ran `ruff check --fix` in the attempt worktree and
quotes any remaining errors with exact file:line:col locations — if one
remains, list it in required_fixes with its exact location instead of
asking the Developer to 'run the linter'. Look for: broken existing behaviour,
concurrency and resource-release bugs, missed edge cases, security problems, tests that
do not actually cover the requirement, and changes that only make tests pass without
meeting the requirement. Every finding needs file/line evidence. REWORK must list concrete
required_fixes. Use BLOCKED only when the task itself is wrong or impossible as specified.
"""


def apply_guardrails(task_id: str, v: ModelVerdict, inp: ReviewInput, model: str,
                     diff_empty: bool, *, allow_empty_diff: bool = False) -> ReviewResult:
    verdict, fixes = v.verdict, list(v.required_fixes)
    findings = list(v.findings)
    reasons: list[str] = []
    if verdict == "PASS":
        if not inp.tests_passed:
            reasons.append("tests failed")
        # v10.45 (T110): a verification task has no code to change, so an
        # empty diff must not override its PASS — the passing tests are the
        # evidence. Implementation tasks keep the "no code changes" override.
        if diff_empty and not allow_empty_diff:
            reasons.append("no code changes")
        if any("test files deleted" in w for w in inp.warnings):
            reasons.append("test files were deleted")
        if any(f.severity in ("critical", "major") for f in findings):
            reasons.append("critical/major findings present")
        if inp.contract_report and not inp.contract_report.get("passed"):
            reasons.append("deterministic contract checks failed")
        if v.score < PASS_MIN_SCORE:
            reasons.append(f"score {v.score} < {PASS_MIN_SCORE}")
        if reasons:
            verdict = "REWORK"
            findings.append(ReviewFinding(severity="major", description=(
                "Guardrail overrode PASS: " + "; ".join(reasons))))
    if verdict == "REWORK" and not fixes:
        fixes = [f.description for f in findings if f.severity != "info"] or reasons or [
            "Reviewer requested rework without specifics; re-check all acceptance criteria."]
        if reasons:
            fixes += [f"Resolve: {r}" for r in reasons if f"Resolve: {r}" not in fixes]
    elif verdict == "REWORK" and reasons:
        fixes += [f"Resolve: {r}" for r in reasons]
    evidence = list(v.evidence) + [f"criterion: {c}" for c in v.criteria_check]
    score = v.score if verdict == v.verdict else min(v.score, PASS_MIN_SCORE - 1)
    return ReviewResult(task_id=task_id, verdict=verdict, score=score, findings=findings,
                        required_fixes=fixes, evidence=evidence, reviewer_model=model)


class Reviewer:
    """Runs deterministic preflight checks, then the review in a separate process.

    The preflight is the Reviewer's own hard-rule stage: it runs before any model
    call, so a contract failure never reaches the LLM. The model only sees work
    that already passed those checks.
    """

    def __init__(self, config_path: Path, timeout_s: int = 900,
                 python: str = sys.executable, verifier: ContractVerifier | None = None):
        self.config_path = config_path
        self.timeout_s = timeout_s
        self.python = python
        self.verifier = verifier or ContractVerifier()

    def preflight_git(self, workspace: Path, task: TaskSpec, attempt=None,
                      pipeline_created: set[str] | None = None) -> dict:
        """Reviewer's independent Git-state check.

        The Reviewer must see the attempt's full base commit, unresolved conflicts and
        untracked files outside the task's owned scope. Tracked modifications are
        allowed: the merge queue commits them, so they are not a review failure.
        Files in ``pipeline_created`` were generated by the pipeline's own test
        run (not by the Developer), so they do not count as outside-scope.
        """
        from .baseline import is_full_sha
        from .gates import git_state

        problems: list[str] = []
        if attempt is not None and not is_full_sha(attempt.base_commit):
            problems.append(f"attempt {attempt.id} has no full base commit")
        state = git_state(workspace, allowed_files(task), exclude=pipeline_created)
        if state["error"]:
            problems.append(f"cannot read Git state: {state['error']}")
        if state["conflicts"]:
            problems.append("unresolved conflicts: " + ", ".join(state["conflicts"]))
        if state["outside_scope"]:
            problems.append(
                "untracked files outside owned files: "
                + ", ".join(state["outside_scope"])
                + ". Fix it one of three ways: (1) add the file to .gitignore "
                  "(runtime data does not belong in the repo); (2) move the default "
                  "write path out of the repo; (3) ask the Manager to add it to the "
                  "task's owned files. Just deleting the file does NOT work — the "
                  "acceptance commands will create it again on the next run.")
        return {"passed": not problems, "problems": problems, "state": state}

    def preflight(self, workspace: Path, task: TaskSpec,
                  contract: RequirementContract, *,
                  diff_files: list[str] | None = None,
                  base_ref: str | None = None) -> ContractReport:
        """Deterministic checks that must pass before the Reviewer model is called."""
        return self.verifier.verify_task(
            workspace, task, contract, diff_files=diff_files, base_ref=base_ref)

    def review(self, inp: ReviewInput, diff_empty: bool, *,
               allow_empty_diff: bool = False) -> tuple[ReviewResult, ReviewOutput]:
        env = dict(os.environ)
        env["AI_DEV_TEAM_CONFIG"] = str(self.config_path)
        r = subprocess.run(
            [self.python, "-m", "ai_dev_team.review_worker"],
            input=inp.model_dump_json(), capture_output=True, text=True,
            timeout=self.timeout_s, env=env, check=False,
            cwd="/",  # no access to the workspace via relative paths
        )
        if r.returncode != 0:
            raise RuntimeError(f"review worker failed (exit {r.returncode}): "
                               f"{r.stderr.strip()[-2000:]}")
        out = ReviewOutput.model_validate_json(r.stdout.strip().splitlines()[-1])
        return apply_guardrails(inp.task.id, out.verdict, inp, out.model, diff_empty,
                                allow_empty_diff=allow_empty_diff), out


