"""Model access through the LiteLLM SDK (no proxy process: keeps memory low on 8 GB Macs).

Every call: per-agent model -> fallbacks in order, JSON output validated by Pydantic,
token usage recorded in SQLite. No SQLite transaction is held while waiting on a model.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Protocol, TypeVar

from pydantic import BaseModel, ValidationError

from .config import ModelRegistry

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

REASONING_EFFORT = {"low": "low", "medium": "medium", "high": "high"}


def _proxy_kwargs(provider) -> dict:
    """Keep a local endpoint off the system proxy, if its provider asks for that.

    macOS applies HTTPProxy/HTTPSProxy to every host, 127.0.0.1 included, so a request to
    a router on loopback is sent to the proxy and times out. httpx reads NO_PROXY from the
    environment, so setting it here (before the request) is what actually bypasses the
    proxy for these hosts.
    """
    if provider is None or not getattr(provider, "no_proxy", False):
        return {}
    hosts = {"127.0.0.1", "localhost", "::1"}
    current = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    merged = ",".join(sorted(hosts | {h.strip() for h in current.split(",") if h.strip()}))
    os.environ["NO_PROXY"] = merged
    os.environ["no_proxy"] = merged
    return {}


def usage_cache(usage) -> tuple[int | None, int | None]:
    """(cache_read, cache_write) from a litellm usage object, provider-shaped.

    OpenAI-style reports prompt_tokens_details.cached_tokens; Anthropic-style
    reports cache_read_input_tokens / cache_creation_input_tokens. Returns
    None for a side the provider did not report at all.
    """
    if usage is None:
        return None, None
    read = getattr(usage, "cache_read_input_tokens", None)
    if read is None:
        details = getattr(usage, "prompt_tokens_details", None)
        read = getattr(details, "cached_tokens", None) if details is not None else None
    write = getattr(usage, "cache_creation_input_tokens", None)
    return (int(read) if read is not None else None,
            int(write) if write is not None else None)


class LLMError(RuntimeError):
    pass


class LLMClient(Protocol):
    def complete_json(self, agent_id: str, system: str, user: str,
                      schema: type[T], task_id: str | None = None) -> T: ...


def extract_json(text: str) -> str:
    """Accept raw JSON or JSON inside a ```json fence."""
    m = re.search(r"```(?:json)?\s*(\{.*\}|\[.*\])\s*```", text, re.DOTALL)
    if m:
        return m.group(1)
    start = min([i for i in (text.find("{"), text.find("[")) if i >= 0], default=-1)
    if start < 0:
        raise LLMError("model returned no JSON")
    return text[start:]


def is_schema_echo(raw: str) -> bool:
    """True when a weak model sent the JSON schema back instead of an instance."""
    try:
        obj, _ = json.JSONDecoder().raw_decode(raw)
    except ValueError:
        return False
    return isinstance(obj, dict) and ("$defs" in obj or (
        obj.get("type") == "object" and isinstance(obj.get("properties"), dict)))


TRANSIENT_NAMES = ("RateLimit", "Timeout", "APIConnection", "ServiceUnavailable",
                   "InternalServerError", "BadGateway")


def is_transient(exc: Exception) -> bool:
    """429 / 5xx / timeouts / connection drops: worth retrying the same model."""
    code = getattr(exc, "status_code", None)
    if isinstance(code, int) and (code == 429 or code >= 500):
        return True
    return any(n in type(exc).__name__ for n in TRANSIENT_NAMES)


def retry_after(exc: Exception) -> float | None:
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    try:
        return float(headers.get("retry-after")) if headers.get("retry-after") else None
    except (TypeError, ValueError):
        return None


class LiteLLMClient:
    def __init__(self, registry: ModelRegistry, usage_sink=None, timeout_s: int | None = None,
                 transient_retries: int | None = None, backoff_s: float | None = None,
                 sleep=None,
                 trace_sink=None, project_id: str | None = None, start_sink=None):
        # trace_sink(**call) keeps each call's prompt and reply (TaskRepository.record_call);
        # start_sink(**call) -> id writes the call as RUNNING when it starts
        # (TaskRepository.start_call), so the board can show who is thinking right now.
        self.trace_sink = trace_sink
        self.start_sink = start_sink
        self.project_id = project_id
        d = registry.defaults
        self.transient_retries = (d.transient_retries if transient_retries is None
                                  else transient_retries)
        self.backoff_s = d.retry_backoff_s if backoff_s is None else backoff_s
        self.retry_budget_s = d.retry_budget_s
        import time as _time
        self.sleep = sleep or _time.sleep
        self.registry = registry
        self.usage_sink = usage_sink  # TaskRepository.record_usage or None
        self.timeout_s = timeout_s or registry.defaults.timeout_s

    def _call(self, model: str, system: str, user: str, reasoning: str) -> tuple[str, dict]:
        import litellm  # lazy: keeps CLI startup fast and tests offline

        provider = self.registry.provider_of_model(model)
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
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            response_format={"type": "json_object"},
            timeout=self.timeout_s,
            reasoning_effort=REASONING_EFFORT.get(reasoning),
            drop_params=True,  # providers that don't support a param simply ignore it
            **kwargs,
            **_proxy_kwargs(provider),
        )
        text = resp.choices[0].message.content or ""
        usage = getattr(resp, "usage", None)
        cache_read, cache_write = usage_cache(usage)
        out = {
            "input_tokens": getattr(usage, "prompt_tokens", 0) or 0,
            "output_tokens": getattr(usage, "completion_tokens", 0) or 0,
        }
        if cache_read is not None:
            out["cache_read_tokens"] = cache_read
        if cache_write is not None:
            out["cache_write_tokens"] = cache_write
        return text, out

    def complete_json(self, agent_id: str, system: str, user: str,
                      schema: type[T], task_id: str | None = None) -> T:
        agent = self.registry.get(agent_id)
        models = [agent.model, *agent.fallbacks]
        errors: list[str] = []
        js = schema.model_json_schema()
        required = ", ".join(js.get("required", []))
        sys_prompt = (system + "\n\nReturn ONLY one JSON object matching this JSON schema:\n"
                      + json.dumps(js, ensure_ascii=False)
                      + "\n\nThe schema only describes the shape. Do NOT repeat the schema "
                      "(no \"$defs\", \"properties\" or \"type\" keys at the top level). "
                      f"Return the actual data, with these top-level keys filled in: {required}.")
        echoed = False
        for model in models:
            echoed = False
            for attempt in range(2):  # one repair retry per model on invalid JSON
                prompt = user if attempt == 0 else (
                    user + f"\n\nYour previous answer was invalid: {errors[-1]}\nReturn valid JSON."
                    + ("\nYou returned the JSON schema itself. Return the data object instead, "
                       f"starting with keys: {required}." if echoed else ""))
                t0 = time.monotonic()
                trace = {"role": agent_id, "model": model, "task_id": task_id,
                         "input_text": f"[system]\n{sys_prompt}\n\n[user]\n{prompt}"}
                self._start(trace)
                try:
                    text, usage = self._call_with_backoff(model, sys_prompt, prompt,
                                                          agent.reasoning, task_id)
                except LLMError as exc:
                    self._trace(trace, "ERROR", str(exc), {}, t0)
                    raise
                except Exception as exc:  # noqa: BLE001 - network / provider error -> next model
                    errors.append(f"{model}: {exc}")
                    self._usage(model, {}, "ERROR", task_id)
                    self._trace(trace, "ERROR", f"{type(exc).__name__}: {exc}", {}, t0)
                    log.warning("model %s failed: %s", model, exc)
                    break
                try:
                    raw = extract_json(text)
                    echoed = is_schema_echo(raw)
                    if echoed:
                        raise LLMError("model returned the JSON schema instead of data")
                    result = schema.model_validate_json(raw)
                except (ValidationError, LLMError, ValueError) as exc:
                    errors.append(f"{model}: invalid output: {str(exc)[:300]}")
                    self._usage(model, usage, "INVALID", task_id)
                    self._trace(trace, "INVALID", text, usage, t0)
                    continue
                self._usage(model, usage, "OK", task_id)
                self._trace(trace, "OK", text, usage, t0)
                return result
        raise LLMError(f"all models failed for {agent_id}: " + " | ".join(errors))

    def _call_with_backoff(self, model, system, user, reasoning, task_id):
        """Retry the same model on rate limits / transient errors (exponential backoff,
        honouring Retry-After) before the caller falls back to the next model."""
        spent = 0.0
        for attempt in range(self.transient_retries + 1):
            try:
                return self._call(model, system, user, reasoning)
            except LLMError:
                raise
            except Exception as exc:
                if not is_transient(exc) or attempt == self.transient_retries:
                    raise
                wait = retry_after(exc) or self.backoff_s * (2 ** attempt)
                remaining = self.retry_budget_s - spent
                wait = min(wait, 60.0, remaining)
                if wait <= 0:
                    raise
                spent += wait
                self._usage(model, {}, "RETRY", task_id)
                log.warning("model %s transient error (%s); retry %d/%d in %.1fs", model,
                            type(exc).__name__, attempt + 1, self.transient_retries, wait)
                self.sleep(wait)
        raise AssertionError("unreachable")

    def _start(self, trace: dict) -> None:
        if not (self.start_sink and self.trace_sink):
            return
        try:
            trace["call_id"] = self.start_sink(kind="llm", project_id=self.project_id, **trace)
        except Exception as exc:  # noqa: BLE001 - the live view must never break a run
            log.warning("could not record model call start: %s", exc)

    def _trace(self, trace: dict, status: str, output: str, usage: dict, t0: float) -> None:
        if not self.trace_sink:
            return
        try:
            self.trace_sink(kind="llm", status=status, output_text=output,
                            input_tokens=usage.get("input_tokens", 0),
                            output_tokens=usage.get("output_tokens", 0),
                            cache_read_tokens=usage.get("cache_read_tokens"),
                            cache_write_tokens=usage.get("cache_write_tokens"),
                            duration_ms=int((time.monotonic() - t0) * 1000),
                            project_id=self.project_id, **trace)
        except Exception as exc:  # noqa: BLE001 - logging must never break a run
            log.warning("could not record model call: %s", exc)

    def _usage(self, model: str, usage: dict, status: str, task_id: str | None) -> None:
        if self.usage_sink:
            try:
                self.usage_sink(model, usage.get("input_tokens", 0),
                                usage.get("output_tokens", 0), status, task_id=task_id,
                                cache_read_tokens=usage.get("cache_read_tokens"),
                                cache_write_tokens=usage.get("cache_write_tokens"))
            except TypeError:  # a sink predating the cache kwargs
                self.usage_sink(model, usage.get("input_tokens", 0),
                                usage.get("output_tokens", 0), status, task_id=task_id)
