"""omp (oh-my-pi) CLI executor.

omp is a Pi-fork terminal coding agent. Its non-interactive mode is a print
flag (``-p`` / ``--print``): the prompt goes in as an argument, tools run
without a human at the terminal, and the process exits when the task is done.
Exact flags differ between builds, so — like the OpenCode executor — the
command line is probed from ``omp --help`` once and only supported flags are
used. The task prompt, the worktree discipline (cwd + PWD pinned to the
task's worktree, private process group, whole tree killed on timeout) and
the output handling are shared with the OpenCode executor.
"""
from __future__ import annotations

import asyncio
import os
import re
import signal
import subprocess
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from ..domain import ExecutionResult, TaskSpec
from .opencode import ANSI, _descendants, _drain, _kill_pid, build_prompt

# Flags that mean "do not stop to ask for tool approval", across Pi forks.
_APPROVE_FLAGS = ("--auto-approve", "--approve-all", "--yolo")


@dataclass
class OmpCapabilities:
    version: str = "unknown"
    flags: set[str] = field(default_factory=set)
    help_text: str = ""
    error: str | None = None

    def has(self, flag: str) -> bool:
        return flag in self.flags

    @property
    def print_flag(self) -> str | None:
        if "--print" in self.flags:
            return "--print"
        if re.search(r"(?<![\w-])-p(?![\w])", self.help_text):
            return "-p"
        return None


def probe(binary: str = "omp", timeout: int = 20) -> OmpCapabilities:
    caps = OmpCapabilities()
    try:
        v = subprocess.run([binary, "--version"], capture_output=True, text=True,
                           timeout=timeout, check=False)
        out = (v.stdout or v.stderr).strip()
        caps.version = out.splitlines()[0] if out else "unknown"
        h = subprocess.run([binary, "--help"], capture_output=True, text=True,
                           timeout=timeout, check=False)
        caps.help_text = h.stdout + h.stderr
        caps.flags = set(re.findall(r"(--[a-z][a-z0-9-]+)", caps.help_text))
        if caps.print_flag is None:
            caps.error = "`omp --help` lists no -p/--print flag; unsupported version?"
    except FileNotFoundError:
        caps.error = f"omp binary '{binary}' not found"
    except subprocess.TimeoutExpired:
        caps.error = "omp did not answer --help in time"
    return caps


class OmpExecutor:
    """Runs one isolated omp print-mode invocation in the task's worktree (cwd)."""

    def __init__(self, binary: str = "omp", timeout_seconds: int = 1800,
                 auto_approve: bool = True, env: dict[str, str] | None = None,
                 model_map: dict[str, str] | None = None,
                 caps: OmpCapabilities | None = None):
        self.binary = binary
        self.timeout_seconds = timeout_seconds
        self.auto_approve = auto_approve
        self.extra_env = env or {}
        self.model_map = model_map or {}
        self.caps = caps
        self._processes: dict[str, asyncio.subprocess.Process] = {}

    def command(self, model: str, prompt: str, workspace: Path) -> list[str]:
        caps = self.caps or probe(self.binary)
        self.caps = caps
        if caps.error:
            raise RuntimeError(caps.error)
        cmd = [self.binary, caps.print_flag]
        if model and caps.has("--model"):
            cmd += ["--model", self.model_map.get(model, model)]
        if caps.has("--no-session"):
            # Task runs must not resume or pollute the user's interactive sessions.
            cmd.append("--no-session")
        if self.auto_approve:
            for flag in _APPROVE_FLAGS:
                if caps.has(flag):
                    cmd.append(flag)
                    break
        cmd.append(prompt)
        return cmd

    def prepare_prompt(self, task: TaskSpec, rework_notes: list[str] | None = None,
                       workspace: Path | None = None) -> str:
        return build_prompt(task, rework_notes, workspace)

    async def execute(self, task: TaskSpec, workspace: Path, model: str, worker_id: str,
                      timeout: int | None = None, rework_notes: list[str] | None = None,
                      prompt: str | None = None) -> ExecutionResult:
        execution_id = str(uuid.uuid4())
        started = datetime.now(UTC)
        prompt = prompt if prompt is not None else self.prepare_prompt(task, rework_notes, workspace)
        cmd = await asyncio.to_thread(self.command, model, prompt, workspace)
        # Same PWD pinning as the OpenCode executor: cwd alone does not update
        # the inherited PWD, and tools may resolve the project root from it.
        env = {**os.environ, **self.extra_env, "PWD": str(workspace)}
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=str(workspace), env=env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True)
        self._processes[execution_id] = proc
        timed_out = False
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=timeout or self.timeout_seconds)
        except TimeoutError:
            timed_out = True
            self._kill_group(proc)
            stdout_b, stderr_b = await _drain(proc)
        except asyncio.CancelledError:
            self._kill_group(proc)
            raise
        finally:
            self._processes.pop(execution_id, None)
        return ExecutionResult(
            execution_id=execution_id, task_id=task.id, worker_id=worker_id,
            exit_code=proc.returncode if proc.returncode is not None else -9,
            stdout=ANSI.sub("", stdout_b.decode("utf-8", errors="replace"))[-200000:],
            stderr=ANSI.sub("", stderr_b.decode("utf-8", errors="replace"))[-200000:],
            prompt=prompt,
            started_at=started, finished_at=datetime.now(UTC), timed_out=timed_out)

    @staticmethod
    def _kill_group(proc: asyncio.subprocess.Process) -> None:
        for pid in _descendants(proc.pid):
            _kill_pid(pid)
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                proc.kill()

    async def cancel(self, execution_id: str) -> None:
        proc = self._processes.get(execution_id)
        if proc and proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
