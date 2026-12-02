"""Test gate: run the project's own checks inside the task workspace.

Commands come from `.ai-dev-team.yaml` in the repo (`test_commands:`), else are detected
(pytest / npm test / cargo test / go test / swift test). Commands are argument lists run
without a shell, with a timeout and a scrubbed environment (no API keys reach tests).
"""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path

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

    def summary(self) -> str:
        lines = [f"overall: {'PASS' if self.passed else 'FAIL'}"]
        if self.note:
            lines.append(f"note: {self.note}")
        for c in self.commands:
            lines.append(f"$ {shlex.join(c.command)} -> exit {c.exit_code}"
                         f"{' (timeout)' if c.timed_out else ''} in {c.duration_s:.1f}s")
            if c.exit_code != 0:
                lines.append(c.output_tail[-3000:])
        return "\n".join(lines)

    def failures(self) -> list[str]:
        out = []
        for c in self.commands:
            if c.exit_code != 0:
                tail = c.output_tail.strip().splitlines()[-15:]
                out.append(f"Test command `{shlex.join(c.command)}` failed "
                           f"(exit {c.exit_code}{', timeout' if c.timed_out else ''}). "
                           "Last output:\n" + "\n".join(tail))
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


def resolve_command(cmd: list[str], workspace: Path,
                    env: dict[str, str] | None = None) -> list[str]:
    """Point a bare `python`/`python3` at a real interpreter.

    macOS ships `python3` but no `python`, and a project usually keeps its own venv. Order:
    the workspace's .venv/venv, the active $VIRTUAL_ENV, then `python`, then `python3` on PATH.
    Anything else, or an explicit path, is left alone.

    A workspace environment is only used when it can run the requested tool: a worktree
    left with a half-built `.venv` must not shadow the host project's interpreter.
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
    for name in (cmd[0], "python3", "python"):
        found = shutil.which(name, path=path)
        if found:
            return [found, *cmd[1:]]
    return cmd


def _is_test_path(path: str) -> bool:
    name = Path(path).name
    return name.startswith("test_") and name.endswith(".py")


def _module_test_candidates(workspace: Path, source: str) -> list[str]:
    """Test files that plausibly cover a changed source file.

    `src/ai_dev_team/flow.py` maps to tests/test_flow.py; a frontend asset such as
    `app.js` maps to the UI smoke tests that drive those pages.
    """
    stem = Path(source).stem
    tests = workspace / "tests"
    if not tests.is_dir():
        return []
    hits = [f"tests/test_{stem}.py"] if (tests / f"test_{stem}.py").is_file() else []
    for candidate in (f"tests/test_{stem}s.py", f"tests/test_{stem}_ui.py"):
        if (tests / Path(candidate).name).is_file():
            hits.append(candidate)
    return hits


UI_ASSET_SUFFIXES = (".html", ".css", ".js")


def targeted_test_commands(workspace: Path, owned_files: list[str] | None) -> list[list[str]]:
    """Test commands for just this task's files, or [] when nothing specific is known.

    The per-task gate must not spend the whole suite's time: a UI task only needs the
    tests that drive its pages, while the integration merge still runs everything.
    """
    owned = [p for p in (owned_files or []) if p]
    if not owned:
        return []
    selected: list[str] = []
    ui_task = False
    for path in owned:
        if _is_test_path(path):
            if (workspace / path).is_file():
                selected.append(path)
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


class Tester:
    __test__ = False
    def __init__(self, require_tests: bool = True, tail_chars: int = 8000):
        self.require_tests = require_tests
        self.tail_chars = tail_chars

    def run_checks(self, workspace: Path, scope_files: list[str] | None = None) -> TestReport:
        """Run the project's checks.

        ``scope_files`` narrows the run to the tests covering one task's files. The
        integration regression and acceptance checks pass no scope, so they always run
        the complete configured suite; only the per-task gate is narrowed.
        """
        commands, detected, timeout_s = load_project_commands(workspace)
        narrowed = targeted_test_commands(workspace, scope_files) if scope_files else []
        if narrowed:
            commands = narrowed
        if not commands:
            return TestReport(
                passed=not self.require_tests, detected=detected,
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
                          detected=detected)
