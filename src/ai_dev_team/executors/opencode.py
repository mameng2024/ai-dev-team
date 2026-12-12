"""OpenCode CLI executor (P2).

Verified against the OpenCode CLI docs (https://opencode.ai/docs/cli/commands/, V2):
`opencode run [--model provider/model] [--standalone] [--auto] [--archived]
[--format json] "<prompt>"`. V2 has no `--dir`: the working directory is the process cwd,
so each task's worktree is passed as cwd. Flags are probed from `opencode run --help`
once, so older/newer versions only get the flags they support.

- --standalone: private server per run, so the API key in this process env is used and
  two Developers never share one server-side session/cwd.
- --auto: auto-approve tool permissions that are not explicitly denied (no human at the
  terminal). Only ever runs inside a disposable worktree. Can be disabled in config.
- The process runs in its own process group and the whole group is killed on timeout.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import subprocess
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from ..agents.prompts import DISPUTE_GROUNDS
from ..contract_verifier import function_names
from ..domain import DISPUTE_FILENAME, ExecutionResult, TaskSpec, allowed_files

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")  # colour codes from opencode

REF_MAX_CHARS = 32_000  # per reference file: bigger files show signatures only


def _descendants(pid: int) -> list[int]:
    """Every live descendant of ``pid``, deepest last. Best effort via `ps`."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True,
                             text=True, check=False, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    children: dict[int, list[int]] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    found: list[int] = []
    frontier = [pid]
    while frontier:
        frontier = [c for p in frontier for c in children.get(p, ())]
        found.extend(frontier)
    return found


def _kill_pid(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


async def _drain(proc: asyncio.subprocess.Process,
                 grace: float = 5.0) -> tuple[bytes, bytes]:
    """Collect what a killed worker wrote, without waiting for EOF forever.

    A descendant that survived SIGKILL can still hold the inherited pipe open, which
    would block ``communicate()`` indefinitely and stall the scheduler for hours.
    """
    try:
        return await asyncio.wait_for(proc.communicate(), grace)
    except TimeoutError:  # leaked pipe: drop partial output instead of stalling
        return b"", b""


@dataclass
class OpenCodeCapabilities:
    version: str = "unknown"
    flags: set[str] = field(default_factory=set)
    error: str | None = None

    def has(self, flag: str) -> bool:
        return flag in self.flags


def probe(binary: str = "opencode", timeout: int = 20) -> OpenCodeCapabilities:
    caps = OpenCodeCapabilities()
    try:
        v = subprocess.run([binary, "--version"], capture_output=True, text=True,
                           timeout=timeout, check=False)
        caps.version = (v.stdout or v.stderr).strip().splitlines()[0] if (
            v.stdout or v.stderr).strip() else "unknown"
        h = subprocess.run([binary, "run", "--help"], capture_output=True, text=True,
                           timeout=timeout, check=False)
        caps.flags = set(re.findall(r"(--[a-z][a-z0-9-]+)", h.stdout + h.stderr))
        if "--model" not in caps.flags:
            caps.error = "`opencode run --help` does not list --model; unsupported version?"
    except FileNotFoundError:
        caps.error = f"OpenCode binary '{binary}' not found"
    except subprocess.TimeoutExpired:
        caps.error = "OpenCode did not answer --help in time"
    return caps


def _error_text(err, ev) -> str:
    """Best-effort message from an opencode error/retry event.

    opencode v2.4 puts the provider message on ``error.message`` (retry
    events) or ``error.data.message`` (error events); either may be absent,
    and a bare ``error: {}`` must not collapse to a useless fallback — the
    raw event is kept so the failure stays diagnosable.
    """
    if isinstance(err, str):
        return err
    if not isinstance(err, dict):
        return ""
    data = err.get("data")
    if isinstance(data, dict) and data.get("message"):
        return str(data["message"])
    if isinstance(data, str) and data:
        return data
    if err.get("message"):
        return str(err["message"])
    if err.get("name"):
        return str(err["name"])
    return json.dumps(ev, ensure_ascii=False)[:500]


def _parse_events(raw: str):
    """Full parse: (text, input, output, errors, cache_read, cache_write).

    Token counts are None when no step reported usage, so callers can tell
    "unmetered" apart from a real zero. input still includes the cache parts
    (the historical totals definition); cache_read/cache_write expose the
    split (P1).
    """
    texts: list[str] = []
    errors: list[str] = []
    in_tok = out_tok = cache_read = cache_write = 0
    seen_usage = False
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        part = ev.get("part") or {}
        if ev.get("type") == "text" and part.get("text"):
            texts.append(part["text"])
        elif ev.get("type") == "step_finish":
            tok = part.get("tokens") or {}
            if tok:
                seen_usage = True
                cache = tok.get("cache") or {}
                cache_read += int(cache.get("read") or 0)
                cache_write += int(cache.get("write") or 0)
                in_tok += int(tok.get("input") or 0) + int(cache.get("read") or 0) \
                    + int(cache.get("write") or 0)
                out_tok += int(tok.get("output") or 0) + int(tok.get("reasoning") or 0)
        elif ev.get("type") in ("error", "retry"):
            # opencode retries a rate-limited request internally and reports
            # each attempt as a "retry" event; the final failure may carry
            # no message at all. Keep the first occurrence of each distinct
            # message so a repeated 429 does not flood the error tail.
            msg = _error_text(ev.get("error") or {}, ev)
            if msg and msg not in errors:
                errors.append(msg)
    if not texts and not seen_usage and not errors:
        return raw, None, None, [], None, None
    return "\n".join(texts), (in_tok if seen_usage else None), \
        (out_tok if seen_usage else None), errors, \
        (cache_read if seen_usage else None), (cache_write if seen_usage else None)


def parse_json_output(raw: str) -> tuple[str, int | None, int | None, list[str]]:
    """Rebuild the transcript and usage from `opencode run --format json` output.

    Events are JSONL: ``text`` parts carry the agent's narration, ``step_finish``
    parts carry per-step ``tokens`` ({input, output, reasoning, cache{read,write}})
    and ``error`` events carry failures.  Returns (text, input_tokens,
    output_tokens, errors); the token counts are None when no step reported
    usage, so callers can tell "unmetered" apart from a real zero.
    """
    text, in_tok, out_tok, errors, _, _ = _parse_events(raw)
    return text, in_tok, out_tok, errors


def _reference_section(workspace: Path | None, files: list[str], owned: list[str]) -> str:
    """Read-only context: files owned by this task's dependencies.

    A test task covers code it does not own; without seeing the real return
    shape it guesses one, and the guess becomes a failing test. These files
    are shown so the Developer matches the implementation, never edits them.
    """
    refs = [f for f in (files or []) if f not in (owned or [])]
    if workspace is None or not refs:
        return ""
    parts = []
    for path in refs:
        target = workspace / path
        if not target.is_file():
            continue
        try:
            content = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if len(content) > REF_MAX_CHARS:
            if path.endswith(".py"):
                names = function_names(content)
                body = ("(too large to show whole: signatures only)\n" + "\n".join(names)) \
                    if names else "(too large to show)"
            else:
                body = content[:REF_MAX_CHARS] + "\n...(truncated)"
        else:
            body = content
        parts.append(f"--- {path} (read-only reference, DO NOT modify) ---\n{body}")
    if not parts:
        return ""
    return (
        "Read-only reference files (owned by this task's dependencies — the "
        "implementation this task must match). Do NOT modify them; the contract "
        "rejects any change to them. If a test expectation contradicts this code "
        "and the acceptance criteria, correct the test to match the code.\n\n"
        + "\n\n".join(parts) + "\n\n"
    )


def _existing_inventory(workspace: Path | None, files: list[str]) -> str:
    """List functions already in the task's files, so the developer preserves them."""
    if workspace is None:
        return ""
    rows: list[str] = []
    for path in files:
        if not path.endswith(".py"):
            continue
        target = workspace / path
        try:
            names = function_names(target.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        if names:
            rows.append(f"- {path}: {', '.join(names)}")
    if not rows:
        return ""
    return (
        "Existing functions in the allowed files. The contract compares them by AST: "
        "do not modify, rename, reformat or remove them; add only the missing functions.\n"
        + "\n".join(rows) + "\n\n"
    )


def build_prompt(task: TaskSpec, rework_notes: list[str] | None,
                 workspace: Path | None = None) -> str:
    criteria = "\n".join(f"- {item}" for item in task.acceptance_criteria)
    fixes = ""
    if rework_notes:
        fixes = ("Required fixes from earlier attempts (tests, Reviewer or merge). The latest "
                 "attempt is last; all must be resolved:\n"
                 + "\n".join(f"- {n}" for n in rework_notes) + "\n\n")
    owned = allowed_files(task)
    existing = _existing_inventory(workspace, owned)
    ref = _reference_section(workspace, task.reference_files, owned)
    if owned:
        scope = (
            "Allowed files for this task (the contract rejects every other path):\n"
            + "\n".join(f"- {path}" for path in owned)
            + "\n\nModify ONLY those files. Do not create a second test file with another name. "
            "Update tests only when a test file is listed above; otherwise run the existing "
            "tests and leave new tests to the task that owns them.\n\n"
        )
        tests_rule = ("Never delete or weaken existing tests — except correcting a test "
                      "expectation that contradicts the accepted implementation and the "
                      "acceptance criteria; that correction is a fix, not a weakening, "
                      "and the rework note says so when it applies. ")
    else:
        scope = ""
        tests_rule = ("Add or update tests that prove each acceptance criterion; never delete "
                      "or weaken existing tests — except correcting a test expectation that "
                      "contradicts the accepted implementation and the acceptance criteria; "
                      "that correction is a fix, not a weakening. ")
    return (
        "You are a software development worker. Implement only this task.\n"
        f"Task ID: {task.id}\nTitle: {task.title}\n\n{task.description}\n\n"
        f"Acceptance criteria:\n{criteria}\n\n{fixes}{existing}{ref}{scope}"
        "Before writing, inspect every allowed file that already exists and list which "
        "required symbols are already present. Do not rewrite those functions. "
        "You MUST use the edit/write tools to change the files in this workspace. "
        "The orchestrator checks git diff after you finish: a reply that only describes "
        "or plans changes is rejected as an empty diff. Do not stop until the code and "
        "any allowed tests are written.\n\n"
        "Rules: work only inside the current directory. Respect the existing architecture. "
        "If a required function already exists, keep it unchanged and add only what is missing. "
        f"{tests_rule}Do not read secrets. Do not commit, merge, push, rebase or switch "
        "branches (the orchestrator does that). "
        "Run ONLY the tests relevant to this task before finishing — never the whole suite. "
        "Pick them from the files this task owns: a test file in the allowed list, or the test "
        "file(s) covering the modules you changed. Examples:\n"
        "- one test file: `python -m pytest -q tests/test_ui_smoke.py`\n"
        "- several related files: `python -m pytest -q tests/test_flow.py tests/test_ui_smoke.py`\n"
        "The orchestrator runs its own gate and a full regression at integration time, so "
        "running the entire suite here only wastes the task's time budget. "
        "This workspace has no separate virtualenv: run tests with the `python`/`pytest` "
        "already on PATH. Do NOT run `uv sync`, `uv run`, `pip install` or create a `.venv` "
        "here; that would rebuild a large environment inside this worktree and time out the task. "
        f"If the contract itself is broken, do NOT write code. Write a file named "
        f"{DISPUTE_FILENAME} at the workspace root holding one or two sentences (which "
        "criterion conflicts with what, and what is needed), then stop.\n\n"
        f"{DISPUTE_GROUNDS}\n\n"
        "End with a short summary of changed files, the exact commands you ran and their "
        "results, and remaining risks."
    )


class OpenCodeExecutor:
    """Runs one isolated OpenCode CLI invocation in the task's worktree (cwd)."""

    def __init__(self, binary: str = "opencode", timeout_seconds: int = 1800,
                 auto_approve: bool = True, env: dict[str, str] | None = None,
                 model_map: dict[str, str] | None = None,
                 caps: OpenCodeCapabilities | None = None):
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
        cmd = [self.binary, "run"]
        if model:
            cmd += ["--model", self.model_map.get(model, model)]
        if caps.has("--standalone"):
            cmd.append("--standalone")
        # The CLI may default to a read-only/plan agent.  Be explicit: the Developer
        # must run the build agent that can edit files.
        if caps.has("--agent"):
            cmd += ["--agent", "build"]
        if self.auto_approve and caps.has("--auto"):
            cmd.append("--auto")
        if caps.has("--archived"):
            cmd.append("--archived")
        if caps.has("--format"):
            # JSON events carry per-step token usage; without them a Developer
            # call is unmetered and its cost silently missing from every total.
            cmd += ["--format", "json"]
        if caps.has("--dir"):                  # older CLIs
            cmd += ["--dir", str(workspace)]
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
        # cwd= alone does not update the inherited PWD.  OpenCode can resolve its
        # project root from PWD, which would make it edit the main checkout instead
        # of this task's worktree.  Pin PWD to the worktree explicitly.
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
        raw_out = ANSI.sub("", stdout_b.decode("utf-8", errors="replace"))
        raw_err = ANSI.sub("", stderr_b.decode("utf-8", errors="replace"))
        in_tok = out_tok = cache_read = cache_write = None
        caps = self.caps
        if caps is not None and caps.has("--format"):
            raw_out, in_tok, out_tok, json_errors, cache_read, cache_write = \
                _parse_events(raw_out)
            if json_errors:
                raw_err = (raw_err + "\n" + "\n".join(json_errors)).strip()
        if (proc.returncode not in (0, None) and not timed_out
                and not raw_out.strip() and not raw_err.strip()):
            # A silent non-zero exit: record the code instead of leaving an
            # empty stderr that classifies as a bare implementation error.
            raw_err = (f"opencode exited with code {proc.returncode} "
                       "and produced no output")
        return ExecutionResult(
            execution_id=execution_id, task_id=task.id, worker_id=worker_id,
            exit_code=proc.returncode if proc.returncode is not None else -9,
            stdout=raw_out[-200000:], stderr=raw_err[-200000:], prompt=prompt,
            started_at=started, finished_at=datetime.now(UTC), timed_out=timed_out,
            input_tokens=in_tok, output_tokens=out_tok,
            cache_read_tokens=cache_read, cache_write_tokens=cache_write)

    @staticmethod
    def _kill_group(proc: asyncio.subprocess.Process) -> None:
        # `opencode serve --stdio` calls setsid() and leaves this process group while
        # still holding the inherited stdout/stderr pipes, so killpg alone leaves it
        # alive and any later read of those pipes never sees EOF. Collect the tree
        # first (while it is still attached), then the group.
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
