"""One error taxonomy for the app, the jobs and the pages.

Two questions matter at a crash site:

- Is the failure *recoverable* (network, rate limit, timeout) or a *programming/setup*
  error that must stop the current job instead of being retried forever?
- What should the page tell the person? A stable code plus a one-line hint.

Recoverable failures keep the existing retry paths. Everything unknown is treated as
a programming error: it is logged, the job stops, and the page shows the code.
"""
from __future__ import annotations

from typing import Literal

Code = Literal[
    "TRANSIENT",        # 429/5xx/timeout/connection: retried by the caller
    "CONFIG",           # bad agents.yaml, missing key, unknown model
    "ENVIRONMENT",      # missing binary, unreadable repo, OS-level failure
    "PROGRAMMING",      # TypeError/KeyError/AttributeError...: never retried
    "STATE",            # illegal transition, lost lease, concurrent write
    "STALE_EVIDENCE",   # test evidence does not cover the current code: re-verify, don't retry
    "CRASH",            # unclassified
]

HINTS: dict[str, str] = {
    "TRANSIENT": "网络/限流问题；已按退避重试，稍后再试即可。",
    "CONFIG": "检查模型设置：Provider、模型 ID、API Key 或 base URL 有误。",
    "ENVIRONMENT": "检查本机环境：命令是否存在、仓库是否可读、磁盘是否可写。",
    "PROGRAMMING": "这是程序缺陷，重试不会成功；请保留日志并修复。",
    "STATE": "任务状态或租约发生冲突；先运行「恢复租约」，再重试。",
    "STALE_EVIDENCE": "测试证据过期或缺失：点「重新验证」重跑验证任务，再做 Manager 验收。",
    "CRASH": "未分类的错误；请查看日志中的 traceback。",
}

# Exception type names that mean "the machine/environment", not "our code".
_ENV_NAMES = {"FileNotFoundError", "PermissionError", "OSError", "TimeoutError",
              "subprocess.TimeoutExpired", "ConnectionError", "ConnectionRefusedError"}
# Names that mean "the caller must fix the task/config", never a code bug.
_STATE_NAMES = {"TransitionError", "DependencyError", "ClaimError", "LeaseError"}
_CONFIG_NAMES = {"LLMError", "ModelRegistryError", "ValidationError", "ConfigError"}


def classify(exc: BaseException) -> Code:
    """Map an exception to the code the UI and the job lifecycle use."""
    name = type(exc).__name__
    if name in _STATE_NAMES:
        return "STATE"
    if name in _CONFIG_NAMES:
        return "CONFIG"
    if name in _ENV_NAMES:
        return "ENVIRONMENT"
    if isinstance(exc, (TypeError, KeyError, AttributeError, NameError, IndexError,
                        AssertionError, NotImplementedError)):
        return "PROGRAMMING"
    if isinstance(exc, (OSError, ConnectionError, TimeoutError)):
        return "ENVIRONMENT"
    # Transient HTTP failures arrive as provider SDK errors; llm.is_transient knows
    # the names, but importing llm here would pull litellm into every caller.
    import re
    if re.search(r"RateLimit|Timeout|APIConnection|ServiceUnavailable|InternalServer",
                 name):
        return "TRANSIENT"
    return "CRASH"


def describe(exc: BaseException) -> dict:
    """The one shape the UI renders: code, hint and a short message."""
    code = classify(exc)
    return {"code": code, "hint": HINTS[code],
            "message": f"{type(exc).__name__}: {exc}"[:500]}


def classify_text(text: str) -> Code:
    """Best-effort code for a failed job, from its captured output tail."""
    if "Traceback (most recent call last)" in text:
        return "PROGRAMMING"
    if any(m in text for m in ("RateLimit", "429", "503", "502", "timed out", "Timeout")):
        return "TRANSIENT"
    if any(m in text for m in ("Invalid model", "api_key", "API key", "Unauthorized",
                               "401", "403", "agents.yaml", "does not exist")):
        return "CONFIG"
    if any(m in text for m in ("No such file", "Permission denied",
                               "not a git repository", "command not found")):
        return "ENVIRONMENT"
    if any(m in text for m in ("Illegal task transition", "lease lost", "concurrent")):
        return "STATE"
    if any(m in text for m in ("does not cover integration",
                               "no stored full-suite test report",
                               "re-run the verification task")):
        return "STALE_EVIDENCE"
    if any(m in text for m in ("Invalid model", "api_key", "API key", "Unauthorized",
                               "401", "403", "models.yaml", "agents.yaml")):
        return "CONFIG"
    return "CRASH"


def is_programming(error_code: str) -> bool:
    """Should a running job stop instead of retrying?"""
    return error_code == "PROGRAMMING"