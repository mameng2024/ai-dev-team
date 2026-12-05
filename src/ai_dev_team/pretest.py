"""Pre-test validation: check code and baseline consistency before running tests.

This runs after the Developer and before the test command. It answers the question
the calc-demo failure exposed: do the modules that the tests import actually exist
in *this* worktree and *this* baseline?

A missing project module is classified as a baseline/dependency problem, not as an
implementation bug, so the Manager can fix the baseline instead of sending the
Developer to edit business code.
"""
from __future__ import annotations

import ast
import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .baseline import Baseline, BaselineReport, GitBaselineManager
from .domain import TaskSpec
from .failures import FailureType
from .tester import resolve_command, scrubbed_env, workspace_env

_TEXT_SUFFIXES = {".py"}


@dataclass
class PreTestReport:
    ok: bool
    failure_type: FailureType | None = None
    problems: list[str] = field(default_factory=list)
    checks: list[dict] = field(default_factory=list)
    missing_modules: list[str] = field(default_factory=list)
    baseline: BaselineReport | None = None

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "failure_type": self.failure_type.value if self.failure_type else None,
            "problems": list(self.problems),
            "checks": list(self.checks),
            "missing_modules": list(self.missing_modules),
            "baseline": self.baseline.as_dict() if self.baseline else None,
        }


def _test_files(workspace: Path, task: TaskSpec) -> list[Path]:
    """Python test files owned by the task, plus the project's tests directory."""
    out: list[Path] = []
    for rel in task.owned_files or task.contract_refs:
        path = workspace / rel
        if path.is_file() and path.suffix in _TEXT_SUFFIXES and Path(rel).name.startswith("test_"):
            out.append(path)
    tests = workspace / "tests"
    if tests.is_dir():
        out.extend(p for p in tests.rglob("test_*.py") if p.is_file())
    return list(dict.fromkeys(out))


def _imports(path: Path) -> tuple[list[str], str | None]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, SyntaxError) as exc:
        return [], str(exc)
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules.append(node.module)
    return sorted(set(modules)), None


def _module_missing(workspace: Path, names: list[str]) -> list[str]:
    if not names:
        return []
    # Resolve project modules against the worktree first.  The old probe put
    # ``src``/``lib`` before the repository root, so a planned file such as
    # ``src/calc.py`` shadowed an existing ``calc/`` package: find_spec("calc.ops")
    # then raised "calc is not a package" and the task was misclassified as a
    # missing upstream commit.  Search each source root explicitly, then fall back
    # to the interpreter's normal environment for third-party modules.
    probe = (
        "import importlib.machinery, importlib.util, json, sys\n"
        f"root = {str(workspace)!r}\n"
        "roots = [root, root + '/src', root + '/lib']\n"
        "def project_spec(name):\n"
        "    parts = name.split('.')\n"
        "    for base in roots:\n"
        "        spec = importlib.machinery.PathFinder.find_spec(parts[0], [base])\n"
        "        if spec is None:\n"
        "            continue\n"
        "        if len(parts) == 1:\n"
        "            return spec\n"
        "        if spec.submodule_search_locations is None:\n"
        "            continue\n"
        "        current = spec\n"
        "        for i in range(1, len(parts)):\n"
        "            qualified = '.'.join(parts[:i + 1])\n"
        "            current = importlib.machinery.PathFinder.find_spec(\n"
        "                qualified, current.submodule_search_locations)\n"
        "            if current is None:\n"
        "                break\n"
        "        else:\n"
        "            return current\n"
        "    return None\n"
        "def exists(name):\n"
        "    if project_spec(name) is not None:\n"
        "        return True\n"
        "    try:\n"
        "        return importlib.util.find_spec(name) is not None\n"
        "    except Exception:\n"
        "        return False\n"
        "print(json.dumps([n for n in sys.argv[1:] if not exists(n)]))\n"
    )
    cmd = resolve_command(["python3", "-c", probe, *names], workspace, scrubbed_env())
    try:
        proc = subprocess.run(cmd, cwd=workspace, env=workspace_env(workspace, scrubbed_env()),
                              capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired):
        # Cannot probe: do not invent a failure; the test gate will report it.
        return []
    if proc.returncode != 0:
        return []
    try:
        return list(json.loads(proc.stdout.strip().splitlines()[-1]))
    except (ValueError, IndexError):
        return []


def _known_project_modules(task: TaskSpec, all_tasks: list[dict] | None = None) -> set[str]:
    """Names that look like project artifacts, so a missing one means a baseline gap."""
    known: set[str] = set()
    for rel in [*task.owned_files, *task.contract_refs]:
        p = Path(rel)
        known.add(p.stem)
        if p.parent.name and p.parent.name not in {".", "tests", "src"}:
            known.add(p.parent.name)
    for row in all_tasks or []:
        for rel in row.get("owned_files", []):
            known.add(Path(rel).stem)
    return known


class PreTestValidator:
    def __init__(self, baseline: GitBaselineManager | None = None):
        self.baseline = baseline

    def validate(self, workspace: Path, task: TaskSpec, baseline: Baseline | None, *,
                 expected_branch: str | None = None,
                 all_tasks: list[dict] | None = None) -> PreTestReport:
        problems: list[str] = []
        checks: list[dict] = []
        failure: FailureType | None = None

        # 1. The worktree must belong to the task's attempt and descend from its base.
        base_report = None
        if baseline is not None and self.baseline is not None:
            base_report = self.baseline.verify(workspace, baseline,
                                               expected_branch=expected_branch)
            checks.append({"name": "git-baseline", "passed": base_report.ok,
                           "detail": "; ".join(base_report.problems)})
            if not base_report.ok:
                problems.extend(base_report.problems)
                failure = FailureType.BASELINE_ERROR

        # 2. Test files must parse and their project-local imports must resolve here.
        missing: list[str] = []
        for path in _test_files(workspace, task):
            modules, syntax_error = _imports(path)
            rel = path.relative_to(workspace).as_posix()
            if syntax_error:
                problems.append(f"{rel}: cannot parse test file: {syntax_error}")
                failure = failure or FailureType.TEST_ERROR
                checks.append({"name": f"parse:{rel}", "passed": False,
                               "detail": syntax_error})
                continue
            local = [m for m in modules if not m.startswith(("_", "tests."))
                     and m != "tests"]
            missing.extend(m for m in _module_missing(workspace, local) if m in local)
        missing = sorted(dict.fromkeys(missing))
        if missing:
            known = _known_project_modules(task, all_tasks)
            baseline_like = [m for m in missing
                             if m.split(".")[0] in known or m.split(".")[-1] in known]
            detail = "missing imports: " + ", ".join(missing)
            checks.append({"name": "test-imports", "passed": False, "detail": detail})
            problems.append(detail)
            if baseline_like:
                failure = FailureType.BASELINE_ERROR
                problems.append("missing project module(s) suggest the worktree baseline "
                                "does not contain an upstream task's commit, or a planned "
                                "module path shadows an existing package: "
                                + ", ".join(baseline_like))
            else:
                failure = failure or FailureType.DEPENDENCY_ERROR
        else:
            checks.append({"name": "test-imports", "passed": True, "detail": ""})

        # 3. Required symbols must exist in the files the task owns.
        for rel in task.owned_files or task.contract_refs:
            path = workspace / rel
            if not path.is_file() or path.suffix not in _TEXT_SUFFIXES:
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, SyntaxError) as exc:
                problems.append(f"{rel}: cannot parse: {exc}")
                failure = failure or FailureType.IMPLEMENTATION_ERROR
                continue
            names = {n.name for n in tree.body
                     if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
            missing_symbols = [s for s in task.required_symbols if s not in names]
            if missing_symbols:
                # Before the Developer this is normal; after the Developer it is real work.
                problems.append(f"{rel}: missing required symbol(s): "
                                + ", ".join(missing_symbols))
                failure = failure or FailureType.IMPLEMENTATION_ERROR

        if failure is None and problems:
            failure = FailureType.TEST_ERROR
        return PreTestReport(ok=not problems, failure_type=failure, problems=problems,
                             checks=checks, missing_modules=missing,
                             baseline=base_report)


def baseline_for(repo, project: dict, integration_branch: str | None = None
                 ) -> GitBaselineManager:
    from .worktrees import WorktreeManager

    repo_path = Path(project["repo_path"])
    wt = WorktreeManager(repo_path, project["id"], project["default_branch"])
    return GitBaselineManager(repo, repo_path, project["id"],
                              project["default_branch"],
                              integration_branch or wt.integration_branch)
