"""Test gate: run the project's own checks inside the task workspace.

Commands come from `.ai-dev-team.yaml` in the repo (`test_commands:`), else are detected
(pytest / npm test / cargo test / go test / swift test). Commands are argument lists run
without a shell, with a timeout and a scrubbed environment (no API keys reach tests).
"""
from __future__ import annotations

import hashlib
import importlib.util
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

PROJECT_CONFIG = ".ai-dev-team.yaml"
SECRET_ENV_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")


class CommandResult(BaseModel):
    command: list[str]
    exit_code: int
    duration_s: float
    timed_out: bool = False
    output_tail: str = ""


class TestReport(BaseModel):
    __test__ = False  # not a pytest test class
    passed: bool
    commands: list[CommandResult] = Field(default_factory=list)
    detected: bool = False      # commands were auto-detected, not configured
    note: str | None = None
    # "targeted": only the tests covering one task's files. "full": the project's whole
    # suite. A targeted run must never be reported as a full-project pass.
    scope: Literal["targeted", "full"] = "full"
    # The workspace HEAD the commands actually ran against. A later consumer may reuse
    # this report only while the code still has this commit; otherwise it must re-run.
    commit_sha: str | None = None
    # HEAD plus a hash of the uncommitted content. Developers do not commit, so this is
    # what actually distinguishes two attempts that share a baseline commit.
    content_stamp: str | None = None

    @property
    def is_full_run(self) -> bool:
        return self.scope == "full"

    def is_stale_for(self, commit_sha: str | None) -> bool:
        """True when this report cannot vouch for ``commit_sha`` any more."""
        return not self.commit_sha or not commit_sha or self.commit_sha != commit_sha

    def is_stale_for_workspace(self, stamp: str | None) -> bool:
        """True unless this report was produced from exactly this workspace content.

        Unlike ``is_stale_for`` this also notices uncommitted edits, which is the normal
        state of a task worktree.
        """
        if not self.content_stamp or not stamp:
            return True
        return self.content_stamp != stamp

    def summary(self) -> str:
        # A narrowed run must never read as a whole-project pass: the header states the
        # scope, so stored TEST_REPORT artifacts and the Reviewer see it.
        # T092: on a passing run the summary printed only `$ cmd -> exit 0`, so the
        # Reviewer kept demanding the Developer "provide the result" of commands
        # whose output the pipeline never showed it. A passing command now
        # contributes the last 40 lines of its output (<=3000 chars, the same
        # cap as the failure tail). Failure output is unchanged.
        header = ("overall: " + ("PASS" if self.passed else "FAIL")
                  + (" (targeted: task's own tests only)" if self.scope == "targeted" else ""))
        lines = [header]
        if self.note:
            lines.append(f"note: {self.note}")
        for c in self.commands:
            lines.append(f"$ {shlex.join(c.command)} -> exit {c.exit_code}"
                         f"{' (timeout)' if c.timed_out else ''} in {c.duration_s:.1f}s")
            if c.exit_code != 0:
                lines.append(c.output_tail[-3000:])
            elif c.output_tail.strip():
                tail = "\n".join(c.output_tail.strip().splitlines()[-40:])
                lines.append(tail[-3000:])
        return "\n".join(lines)

    def failures(self) -> list[str]:
        # The rework note used to carry only the last 15 lines, which cut the
        # assertion diff a Developer needs to see which side is wrong. Take
        # the FAILURES section itself (first 40 lines: the first failures'
        # full diffs, including expected-vs-actual) instead of the tail, and
        # fall back to the last 40 lines when there is no such section.
        out = []
        for c in self.commands:
            if c.exit_code != 0:
                lines = c.output_tail.strip().splitlines()
                fail_start = next(
                    (i for i, ln in enumerate(lines)
                     if "FAILURES" in ln and "===" in ln), None)
                body = (lines[fail_start:fail_start + 40]
                        if fail_start is not None else lines[-40:])
                text = (f"Test command `{shlex.join(c.command)}` failed "
                        f"(exit {c.exit_code}{', timeout' if c.timed_out else ''}). "
                        "Last output:\n" + "\n".join(body))
                if any("AssertionError" in ln or ln.lstrip().startswith("assert ")
                       for ln in lines):
                    text += ("\n判断口径：如果失败是测试期望与实现返回值不一致，先对照验收标准："
                             "验收标准有明确规定的以验收标准为准；否则以已合入的实现为准，修正测试；"
                             "不要反过来改实现来迎合测试。")
                out.append(text)
        if not self.commands and not self.passed:
            out.append(self.note or "no test command could be run")
        return out


def load_project_commands(workspace: Path) -> tuple[list[list[str]], bool, int]:
    """Return (commands, detected, timeout_s)."""
    cfg_path = workspace / PROJECT_CONFIG
    if cfg_path.exists():
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        cmds = [shlex.split(c) if isinstance(c, str) else list(c)
                for c in cfg.get("test_commands", [])]
        return cmds, False, int(cfg.get("test_timeout_s", 900))
    detected: list[list[str]] = []
    if (workspace / "pyproject.toml").exists() or (workspace / "pytest.ini").exists() \
            or (workspace / "tests").is_dir():
        detected.append(["python", "-m", "pytest", "-q"])
    if (workspace / "package.json").exists():
        detected.append(["npm", "test", "--silent"])
    if (workspace / "Cargo.toml").exists():
        detected.append(["cargo", "test", "--quiet"])
    if (workspace / "go.mod").exists():
        detected.append(["go", "test", "./..."])
    if (workspace / "Package.swift").exists():
        detected.append(["swift", "test"])
    # Xcode projects (.xcodeproj / .xcworkspace) need a scheme and destination, so they are
    # never auto-detected: configure `xcodebuild test ...` in .ai-dev-team.yaml.
    return detected, True, 900


PYTHON_NAMES = {"python", "python3"}


def _venv_python(root: Path) -> Path | None:
    for exe in (root / "bin" / "python", root / "Scripts" / "python.exe"):
        if exe.is_file() and os.access(exe, os.X_OK):
            return exe
    return None


def _venv_has_pytest(root: Path) -> bool:
    """True when the environment actually contains the test runner.

    An interrupted `uv sync` leaves a `.venv/bin/python` with (almost) no packages.
    Treating such a shell as a real environment hides the working project interpreter
    and makes every test probe fail with "missing imports: pytest".
    """
    if (root / "bin" / "pytest").exists():
        return True
    for pattern in ("lib/python3*/site-packages/pytest", "Lib/site-packages/pytest",
                    "lib/python3*/site-packages/pytest-*"):
        if next(iter(root.glob(pattern)), None) is not None:
            return True
    return False


_PYTEST_PROBE_CACHE: dict[str, bool] = {}


def _can_run_pytest(exe: str) -> bool:
    """Probe an interpreter by actually importing pytest with it (cached per path).

    A filesystem guess is not enough for a PATH interpreter: a bare system `python3`
    without pytest used to win the fallback and every targeted gate then failed with
    "No module named pytest", misread downstream as a dependency error in the task's
    own code. Stub scripts in tests ignore the probe arguments and exit 0, which is
    fine — the probe only rejects interpreters that genuinely cannot import pytest.
    """
    if exe not in _PYTEST_PROBE_CACHE:
        try:
            r = subprocess.run([exe, "-c", "import pytest"], capture_output=True,
                               timeout=15, check=False)
            _PYTEST_PROBE_CACHE[exe] = r.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            _PYTEST_PROBE_CACHE[exe] = False
    return _PYTEST_PROBE_CACHE[exe]


def resolve_command(cmd: list[str], workspace: Path,
                    env: dict[str, str] | None = None) -> list[str]:
    """Point a bare `python`/`python3` at a real interpreter.

    macOS ships `python3` but no `python`, and a project usually keeps its own venv. Order:
    the workspace's .venv/venv, the active $VIRTUAL_ENV, then `python`, then `python3` on PATH.
    Anything else, or an explicit path, is left alone.

    A workspace environment is only used when it can run the requested tool: a worktree
    left with a half-built `.venv` must not shadow the host project's interpreter.

    For pytest commands the PATH fallback is verified with the same strictness as the
    venv candidates: a PATH interpreter that cannot import pytest is passed over, and
    the interpreter running this app is used instead when it has pytest. Only when no
    candidate can run pytest does the first PATH hit win, exactly as before.
    """
    if not cmd or cmd[0] not in PYTHON_NAMES:
        return cmd
    env = os.environ if env is None else env
    needs_pytest = any("pytest" in part for part in cmd)
    roots = [workspace / ".venv", workspace / "venv"]
    if env.get("VIRTUAL_ENV"):
        roots.append(Path(env["VIRTUAL_ENV"]))
    for root in roots:
        exe = _venv_python(root)
        if exe is None or (needs_pytest and not _venv_has_pytest(root)):
            continue
        return [str(exe), *cmd[1:]]
    path = env.get("PATH")
    candidates: list[str] = []
    for name in (cmd[0], "python3", "python"):
        found = shutil.which(name, path=path)
        if found and found not in candidates:
            candidates.append(found)
    if not candidates:
        return cmd
    if not needs_pytest:
        return [candidates[0], *cmd[1:]]
    for found in candidates:
        if _can_run_pytest(found):
            return [found, *cmd[1:]]
    own = sys.executable
    if own and importlib.util.find_spec("pytest") is not None:
        return [own, *cmd[1:]]
    return [candidates[0], *cmd[1:]]


def _is_test_path(path: str) -> bool:
    name = Path(path).name
    return name.startswith("test_") and name.endswith(".py")


def _safe_workspace_path(workspace: Path, path: str) -> Path | None:
    """The path only when it is a plain file inside this workspace's tests/ dir.

    ``owned_files`` comes from a plan, so it must be treated as untrusted input: an
    absolute path, a ``../`` traversal, or a test living outside ``tests/`` would let a
    task satisfy its gate with code the worktree does not even contain.
    """
    raw = Path(path)
    if raw.is_absolute() or ".." in raw.parts:
        return None
    if raw.parts[:1] != ("tests",):
        return None
    root = (workspace / "tests").resolve()
    target = (workspace / raw).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        return None
    return raw


def _module_test_candidates(workspace: Path, source: str) -> list[str]:
    """Every test file whose name mentions the changed module.

    `src/ai_dev_team/flow.py` covers `test_flow.py` but also `test_flow_integration.py`
    and `test_flow_persistence.py`. Matching the stem anywhere in `test_*.py` keeps the
    narrowed gate from passing a task that broke a related test the stem-only mapping
    would have skipped.
    """
    stem = Path(source).stem
    if not stem or stem.startswith("_"):
        return []
    tests = workspace / "tests"
    if not tests.is_dir():
        return []
    hits = [f"tests/{p.name}" for p in sorted(tests.glob(f"test_*{stem}*.py"))]
    # `test_flows.py` / `test_flow_ui.py` style plurals are covered by the glob above;
    # keep an explicit exact match for stems the glob cannot express.
    exact = tests / f"test_{stem}.py"
    if exact.is_file() and f"tests/{exact.name}" not in hits:
        hits.insert(0, f"tests/{exact.name}")
    return hits


UI_ASSET_SUFFIXES = (".html", ".css", ".js")


def criteria_test_paths(workspace: Path, acceptance_criteria: list[str] | None) -> list[str]:
    """Test files named by a task's own acceptance criteria, in the order given.

    The criteria are the task's contract, so a file they name must actually run: deriving
    the gate's scope from `owned_files` alone can silently skip a suite the criteria
    requires, and the Reviewer then rejects the task for a gap the Developer cannot close.
    Every named path still goes through ``_safe_workspace_path``: criteria are plan input.
    """
    found: list[str] = []
    for line in acceptance_criteria or []:
        tokens = line.replace("`", " ").split()
        if not any(Path(t).name == "pytest" or t.endswith("pytest") for t in tokens):
            continue
        for token in tokens:
            if not token.endswith(".py"):
                continue
            rel = token.removeprefix("./")
            safe = _safe_workspace_path(workspace, rel)
            if safe is not None:
                found.append(safe.as_posix())
    return list(dict.fromkeys(found))


def targeted_test_commands(workspace: Path, owned_files: list[str] | None,
                           acceptance_criteria: list[str] | None = None) -> list[list[str]]:
    """Test commands for just this task's files, or [] when nothing specific is known.

    The per-task gate must not spend the whole suite's time: a UI task only needs the
    tests that drive its pages, while the integration merge still runs everything.

    Files named by the task's acceptance criteria win over files derived from
    ``owned_files``: a criterion like ``uv run pytest tests/test_flow.py`` is a promise
    the gate must keep even when the task does not list that file as its own.
    """
    from_criteria = criteria_test_paths(workspace, acceptance_criteria)
    if from_criteria:
        return [["python", "-m", "pytest", "-q", *from_criteria]]
    owned = [p for p in (owned_files or []) if p]
    if not owned:
        return []
    selected: list[str] = []
    ui_task = False
    for path in owned:
        if _is_test_path(path):
            safe = _safe_workspace_path(workspace, path)
            if safe is not None:
                selected.append(safe.as_posix())
            continue
        if path.endswith(UI_ASSET_SUFFIXES):
            ui_task = True
            continue
        for candidate in _module_test_candidates(workspace, path):
            if (workspace / candidate).is_file():
                selected.append(candidate)
    if ui_task and (workspace / "tests" / "test_ui_smoke.py").is_file():
        selected.append("tests/test_ui_smoke.py")
    selected = list(dict.fromkeys(selected))
    if not selected:
        return []
    return [["python", "-m", "pytest", "-q", *selected]]


def workspace_env(workspace: Path, env: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for commands run in a task workspace.

    Git worktrees share the object database but not an installed environment, and an
    editable install (`pip install -e .`) of the main checkout resolves to *that* checkout.
    Putting the worktree's `src/` first on PYTHONPATH makes imports come from the code
    under test without building a second virtualenv per worktree.
    """
    out = dict(os.environ if env is None else env)
    out["PYTHONDONTWRITEBYTECODE"] = "1"
    src = (workspace / "src").resolve()
    if src.is_dir():
        existing = [p for p in out.get("PYTHONPATH", "").split(os.pathsep) if p]
        out["PYTHONPATH"] = os.pathsep.join(
            [str(src), *(p for p in existing if Path(p).resolve() != src)])
    return out


def scrubbed_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if not any(m in k.upper() for m in SECRET_ENV_MARKERS)}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _workspace_head(workspace: Path) -> str | None:
    """HEAD of the workspace, or None when it is not a Git checkout.

    Kept as a real commit SHA: acceptance checks ancestry against it.
    """
    return _git_text(workspace, "rev-parse", "HEAD", strip=True)


def _workspace_stamp(workspace: Path) -> str | None:
    """A stamp that changes whenever the workspace content changes.

    HEAD alone is not enough: a Developer works in an uncommitted worktree (the prompt
    forbids committing), so every attempt of a task shares its baseline HEAD while the
    files differ. Reusing a report keyed only on HEAD would vouch for code it never ran.
    """
    head = _workspace_head(workspace)
    if head is None:
        return None
    status = _git_text(workspace, "status", "--porcelain", "-uall") or ""
    diff = _git_text(workspace, "diff", "HEAD", "--binary") or ""
    return f"{head}+{hashlib.sha256((status + diff).encode()).hexdigest()[:16]}"


def _git_text(workspace: Path, *args: str, strip: bool = False) -> str | None:
    try:
        r = subprocess.run(["git", *args], cwd=workspace, capture_output=True,
                           text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.strip() if strip else r.stdout


class Tester:
    __test__ = False
    def __init__(self, require_tests: bool = True, tail_chars: int = 8000):
        self.require_tests = require_tests
        self.tail_chars = tail_chars

    def run_checks(self, workspace: Path, scope_files: list[str] | None = None,
                   commit_sha: str | None = None,
                   acceptance_criteria: list[str] | None = None) -> TestReport:
        """Run the project's checks.

        ``scope_files`` narrows the run to the tests covering one task's files. The
        integration regression and acceptance checks pass no scope, so they always run
        the complete configured suite; only the per-task gate is narrowed.

        ``commit_sha`` stamps what the run actually verified. Callers that later want to
        reuse a report must check ``TestReport.is_stale_for(head)`` first.
        """
        commands, detected, timeout_s = load_project_commands(workspace)
        narrowed = (targeted_test_commands(workspace, scope_files, acceptance_criteria)
                    if (scope_files or acceptance_criteria) else [])
        scope: Literal["targeted", "full"] = "full"
        if narrowed:
            commands = narrowed
            scope = "targeted"
        head = commit_sha or _workspace_head(workspace)
        stamp = _workspace_stamp(workspace)
        if not commands:
            return TestReport(
                passed=not self.require_tests, detected=detected, scope=scope,
                commit_sha=head, content_stamp=stamp,
                note=f"no test commands found; add `test_commands:` to {PROJECT_CONFIG}")
        results: list[CommandResult] = []
        for cmd in commands:
            start = time.monotonic()
            try:
                r = subprocess.run(resolve_command(cmd, workspace), cwd=workspace,
                                   capture_output=True, text=True,
                                   timeout=timeout_s,
                                   env=workspace_env(workspace, scrubbed_env()), check=False)
                out = (r.stdout + "\n" + r.stderr)[-self.tail_chars:]
                results.append(CommandResult(command=cmd, exit_code=r.returncode,
                                             duration_s=time.monotonic() - start,
                                             output_tail=out))
            except subprocess.TimeoutExpired as exc:
                out = ((exc.stdout or "") if isinstance(exc.stdout, str) else "")[-self.tail_chars:]
                results.append(CommandResult(command=cmd, exit_code=-9, timed_out=True,
                                             duration_s=time.monotonic() - start,
                                             output_tail=out))
            except FileNotFoundError:
                results.append(CommandResult(command=cmd, exit_code=127,
                                             duration_s=time.monotonic() - start,
                                             output_tail=f"command not found: {cmd[0]}"))
        return TestReport(passed=all(c.exit_code == 0 for c in results), commands=results,
                          detected=detected, scope=scope, commit_sha=head,
                          content_stamp=stamp)
