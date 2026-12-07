"""Direct executor (P2): one-shot LLM file generation with a bounded repair loop.

External CLI agents (OpenCode/omp) are built for open-ended work: they explore,
retry and re-send their whole history every step, so a 30-line task can burn
millions of input tokens. This executor is the opposite trade: the app assembles
ONE call (task spec + the owned files' current contents), the model answers with
complete file bodies in a strict block format, the app writes them into the
worktree and runs the task's targeted tests. A failure sends back only the test
output tail plus the changed files' current contents — never a replayed history —
for at most ``max_repairs`` repair rounds. Every round is recorded in
model_calls (kind="direct") with the API's own usage numbers, so metering is
exact and the scheduler writes no summary row (SELF_RECORDS).

Deliberately not offered: exploration. A task whose spec does not name its
files, or whose files are too large to send, fails fast and the task follows
the normal rework path — which is the signal that it belonged on an agent
route in the first place.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from ..agents.prompts import DISPUTE_GROUNDS
from ..domain import DISPUTE_FILENAME, ExecutionResult, TaskSpec, allowed_files
from ..llm import LLMError, _proxy_kwargs, usage_cache
from ..tester import Tester
from .opencode import _existing_inventory, _reference_section

log = logging.getLogger(__name__)

MAX_FILE_CHARS = 32_000          # per spec: bigger files are not sent whole
FAILURE_TAIL_CHARS = 2_000       # test output tail in a repair prompt
BLOCK_RE = re.compile(
    r"^=== FILE: (?P<path>.+?) ===\n(?P<body>.*?)^=== END FILE ===",
    re.MULTILINE | re.DOTALL)
DISPUTE_MARKER = "=== DISPUTE ==="


def parse_dispute(text: str) -> str | None:
    """A reply that opens with === DISPUTE === is a contract dispute, not code.

    Returns the reason, "" when the marker is there but the reason is empty,
    None when there is no marker. The marker must lead the reply so a mere
    mention of disputes in passing never triggers it.
    """
    stripped = (text or "").lstrip()
    if not stripped.startswith(DISPUTE_MARKER):
        return None
    rest = stripped[len(DISPUTE_MARKER):]
    # The reason ends where file blocks (if any) begin: a reply that carries
    # both is still a dispute, and the blocks are not written.
    cut = re.search(r"^=== (FILE|END FILE)", rest, re.MULTILINE)
    return (rest[:cut.start()] if cut else rest).strip()

SYSTEM = (
    "You are a software development worker. You receive one task and the current "
    "contents of the only files you may change. Answer with the complete new "
    "contents of every file that must change, in the exact block format "
    "requested — no explanations outside the blocks."
)


def _signature_listing(text: str) -> str:
    """Def/class lines only, for files too large to send whole."""
    lines = [ln.rstrip() for ln in text.splitlines()
             if re.match(r"\s*(async\s+def|def|class)\s", ln)]
    return "\n".join(lines) if lines else "(no def/class lines found)"


def _steering_from(prompt: str | None) -> str:
    """User steering notes the scheduler appended to the agent prompt."""
    if not prompt or "## 用户追加指示" not in prompt:
        return ""
    return prompt.split("## 用户追加指示", 1)[1].strip()


def build_direct_prompt(task: TaskSpec, rework_notes: list[str] | None,
                        workspace: Path, steering: str = "") -> str:
    owned = allowed_files(task)
    criteria = "\n".join(f"- {item}" for item in task.acceptance_criteria)
    parts = [
        "Implement only this task.",
        f"Task ID: {task.id}\nTitle: {task.title}\n\n{task.description}",
        f"Acceptance criteria:\n{criteria}",
    ]
    if rework_notes:
        parts.append(
            "Required fixes from earlier attempts (tests, Reviewer or merge). "
            "The latest attempt is last; all must be resolved:\n"
            + "\n".join(f"- {n}" for n in rework_notes))
    if steering:
        parts.append("User steering notes (follow these first):\n" + steering)
    existing = _existing_inventory(workspace, owned)
    if existing:
        parts.append(existing.rstrip())
    ref = _reference_section(workspace, task.reference_files, owned)
    if ref:
        parts.append(ref.rstrip())
    parts.append("Files you may change (the contract rejects every other path):")
    for path in owned:
        target = workspace / path
        if not target.is_file():
            parts.append(f"--- {path} (new file, does not exist yet) ---")
            continue
        try:
            content = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            parts.append(f"--- {path} (unreadable; treat as new) ---")
            continue
        if len(content) > MAX_FILE_CHARS:
            parts.append(
                f"--- {path} (too large to send whole: {len(content)} chars; "
                "signatures only — if this task truly needs the full body, it "
                "belongs on an agent route) ---\n" + _signature_listing(content))
        else:
            parts.append(f"--- {path} (current contents) ---\n{content}")
    parts.append(
        "Output format — reply with ONLY blocks like this, one per changed file, "
        "each holding the file's COMPLETE new contents:\n"
        "=== FILE: path/to/file.py ===\n<full file contents>\n=== END FILE ===\n"
        "Rules: change only the files listed above; do not rename or reformat "
        "existing functions unless the task requires it; never delete or weaken "
        "existing tests (except correcting a test expectation that contradicts "
        "the accepted implementation and the acceptance criteria — that is a "
        "fix, not a weakening); do not add commentary outside the blocks.")
    parts.append(
        "If the contract itself is broken, do NOT write code. Reply with ONLY "
        "this block instead:\n"
        "=== DISPUTE ===\n<one or two sentences: which criterion conflicts with "
        "what, and what is needed>\n\n" + DISPUTE_GROUNDS)
    return "\n\n".join(parts)


def parse_file_blocks(text: str) -> tuple[dict[str, str], str | None]:
    """Extract {path: body} from a model reply; (files, error)."""
    files: dict[str, str] = {}
    for m in BLOCK_RE.finditer(text or ""):
        path = m.group("path").strip().removeprefix("./")
        files[path] = m.group("body")
    if not files:
        return {}, ("no file blocks found; reply with === FILE: <path> === "
                    "blocks only")
    return files, None


def litellm_caller(registry, timeout_s: int = 300):
    """Default model caller: one litellm completion, no JSON mode, with usage.

    Mirrors LiteLLMClient._call's provider resolution (key, api_base, local
    proxy bypass) but returns free text — the direct format is file blocks,
    not a JSON object.
    """
    def call(model: str, system: str, user: str) -> tuple[str, dict]:
        import litellm  # lazy: keeps CLI startup fast and tests offline

        provider = registry.provider_of_model(model)
        kwargs: dict = {}
        if provider:
            key = provider.api_key()
            if not key:
                raise LLMError(f"{provider.api_key_env} not set for {model}")
            kwargs["api_key"] = key
            if provider.api_base:
                kwargs["api_base"] = provider.api_base
        resp = litellm.completion(
            model=provider.litellm_model(model) if provider else model,
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": user}],
            timeout=timeout_s, drop_params=True,
            **kwargs, **_proxy_kwargs(provider))
        text = resp.choices[0].message.content or ""
        usage = getattr(resp, "usage", None)
        cache_read, cache_write = usage_cache(usage)
        return text, {
            "input_tokens": getattr(usage, "prompt_tokens", 0) or 0,
            "output_tokens": getattr(usage, "completion_tokens", 0) or 0,
            "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_write,
        }
    return call


class DirectExecutor:
    """CodeExecutor that generates whole files in one call per round."""

    CALL_KIND = "direct"
    SELF_RECORDS = True

    def __init__(self, caller, trace_sink=None, start_sink=None,
                 usage_sink=None,
                 project_id: str | None = None, max_repairs: int = 2,
                 tester: Tester | None = None, timeout_seconds: int = 900):
        self.caller = caller
        self.trace_sink = trace_sink
        self.start_sink = start_sink
        self.usage_sink = usage_sink
        self.project_id = project_id
        self.max_repairs = max_repairs
        self.tester = tester or Tester()
        self.timeout_seconds = timeout_seconds
        self._cancelled: set[str] = set()

    # -- call recording (best effort, mirrors LiteLLMClient) ---------------
    def _start(self, task: TaskSpec, worker_id: str, model: str,
               input_text: str) -> int | None:
        if not (self.start_sink and self.trace_sink):
            return None
        try:
            return self.start_sink(role=worker_id, kind="direct", model=model,
                                   task_id=task.id, project_id=self.project_id,
                                   input_text=input_text)
        except Exception:  # noqa: BLE001 - logging must never break a run
            return None

    def _trace(self, call_id: int | None, task: TaskSpec, worker_id: str,
               model: str, status: str, input_text: str, output_text: str,
               usage: dict, t0: float) -> None:
        if not self.trace_sink:
            return
        try:
            self.trace_sink(
                role=worker_id, kind="direct", model=model, status=status,
                input_text=input_text, output_text=output_text,
                input_tokens=usage.get("input_tokens", 0),
                output_tokens=usage.get("output_tokens", 0),
                cache_read_tokens=usage.get("cache_read_tokens"),
                cache_write_tokens=usage.get("cache_write_tokens"),
                duration_ms=int((time.monotonic() - t0) * 1000),
                task_id=task.id, project_id=self.project_id,
                **({"call_id": call_id} if call_id is not None else {}))
        except Exception as exc:  # noqa: BLE001 - logging must never break a run
            log.debug("direct trace sink failed for task %s: %s", task.id, exc)

    # -- execution ----------------------------------------------------------
    async def execute(self, task: TaskSpec, workspace: Path, model: str,
                      worker_id: str, timeout: int | None = None,
                      rework_notes: list[str] | None = None,
                      prompt: str | None = None) -> ExecutionResult:
        execution_id = str(uuid.uuid4())
        started = datetime.now(UTC)
        deadline = time.monotonic() + (timeout or self.timeout_seconds)
        owned = allowed_files(task)
        totals = {"input_tokens": 0, "output_tokens": 0,
                  "cache_read_tokens": 0, "cache_write_tokens": 0}
        metered = False

        def finish(exit_code: int, stdout: str, stderr: str = "",
                   timed_out: bool = False) -> ExecutionResult:
            return ExecutionResult(
                execution_id=execution_id, task_id=task.id, worker_id=worker_id,
                exit_code=exit_code, stdout=stdout[-200000:], stderr=stderr[-200000:],
                prompt=first_prompt, started_at=started,
                finished_at=datetime.now(UTC), timed_out=timed_out,
                input_tokens=totals["input_tokens"] if metered else None,
                output_tokens=totals["output_tokens"] if metered else None,
                cache_read_tokens=totals["cache_read_tokens"] if metered else None,
                cache_write_tokens=totals["cache_write_tokens"] if metered else None)

        first_prompt = build_direct_prompt(task, rework_notes, workspace,
                                           _steering_from(prompt))
        if not owned:
            return finish(1, "[direct] no owned files; direct mode needs a task "
                             "that names its files",
                          "direct executor requires owned_files on the task")
        user = first_prompt
        last_failure = ""
        rounds = 0
        for round_no in range(self.max_repairs + 1):
            if execution_id in self._cancelled:
                return finish(1, "[direct] cancelled", "cancelled")
            if time.monotonic() > deadline:
                return finish(1, "[direct] timed out", "direct execution timed out",
                              timed_out=True)
            rounds += 1
            call_id = self._start(task, worker_id, model, f"[system]\n{SYSTEM}\n\n[user]\n{user}")
            t0 = time.monotonic()
            try:
                text, usage = await asyncio.to_thread(self.caller, model, SYSTEM, user)
            except Exception as exc:  # noqa: BLE001 - provider/network failure
                self._trace(call_id, task, worker_id, model, "ERROR", user,
                            f"{type(exc).__name__}: {exc}", {}, t0)
                return finish(1, f"[direct] model call failed in round {rounds}",
                              f"{type(exc).__name__}: {exc}")
            metered = True
            for k in totals:
                totals[k] += int(usage.get(k) or 0)
            if self.usage_sink:
                try:
                    self.usage_sink(model, int(usage.get("input_tokens") or 0),
                                    int(usage.get("output_tokens") or 0), "OK",
                                    task_id=task.id,
                                    cache_read_tokens=usage.get("cache_read_tokens"),
                                    cache_write_tokens=usage.get("cache_write_tokens"))
                except Exception as exc:  # noqa: BLE001 - accounting must not break a run
                    log.debug("direct usage sink failed for task %s: %s",
                              task.id, exc)
            # A dispute outranks file blocks: the contract itself is broken,
            # so no code is written and no repair round is spent on it. The
            # scheduler sees DISPUTE.md and routes the task to a human.
            dispute = parse_dispute(text)
            if dispute:
                (workspace / DISPUTE_FILENAME).write_text(dispute, encoding="utf-8")
                self._trace(call_id, task, worker_id, model, "DISPUTE", user,
                            text, usage, t0)
                return finish(0, f"[direct] dispute raised: {dispute[:200]}")
            files, error = parse_file_blocks(text)
            if error is not None and dispute == "":
                error = ("dispute block without a reason: say which contract line "
                         "conflicts with what, or reply with ONLY the file blocks")
            if error is None:
                outside = [p for p in files if p not in owned]
                if outside:
                    error = ("paths outside the allowed files were returned and "
                             "the whole round was rejected: " + ", ".join(outside))
            if error is not None:
                self._trace(call_id, task, worker_id, model, "INVALID", user,
                            text, usage, t0)
                last_failure = error
                user = (f"Your previous reply was rejected: {error}\n\n"
                        "Reply again with ONLY the file blocks for these files: "
                        + ", ".join(owned)
                        + "\n\nOriginal task follows.\n\n" + first_prompt)
                continue
            self._trace(call_id, task, worker_id, model, "OK", user, text,
                        usage, t0)
            for path, body in files.items():
                target = workspace / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(body, encoding="utf-8")
            report = await asyncio.to_thread(
                self.tester.run_checks, workspace, owned, None,
                task.acceptance_criteria)
            if report.passed:
                summary = report.summary().splitlines()[0]
                return finish(0, f"[direct] {rounds} round(s); wrote "
                                 f"{', '.join(sorted(files))}; tests: {summary}")
            tail = "\n".join(report.failures())[-FAILURE_TAIL_CHARS:]
            last_failure = tail or (report.note or "targeted tests failed")
            current = []
            for path in sorted(files):
                try:
                    body = (workspace / path).read_text(encoding="utf-8")
                except OSError:
                    continue
                current.append(f"--- {path} (current contents) ---\n"
                               f"{body[:MAX_FILE_CHARS]}")
            user = (
                "The files you wrote are in place, but the task's targeted tests "
                f"fail. Fix the files and reply with ONLY the corrected file "
                f"blocks.\n\nTest failure (tail):\n{tail}\n\n"
                + "\n\n".join(current)
                + "\n\nOriginal task follows.\n\n" + first_prompt)
        return finish(1, f"[direct] still failing after {rounds} round(s)",
                      last_failure)

    async def cancel(self, execution_id: str) -> None:
        self._cancelled.add(execution_id)
