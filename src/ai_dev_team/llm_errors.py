"""Turn a raw model-call failure into one readable line plus a next action.

The raw text comes from provider SDKs (litellm) and reads like::

    ServiceUnavailableError: litellm.ServiceUnavailableError:
    ServiceUnavailableError: OpenAIException -
    [antigravity/gemini-4-hydrogen-high] [403]: HTTP 403 (reset after 1m 57s)

The page shows the summary; the full text stays in the call detail
(board modal / inspector expansion).

Only facts present in the text are reported (status code, reset window,
model id). Anything inferred is marked 可能. When nothing can be parsed
the function returns None and the caller falls back to the raw preview.
"""
from __future__ import annotations

import re

_MODEL_RE = re.compile(r"\[([A-Za-z0-9_.\-]+/[^\]\s]+)\]")
_HTTP_RE = re.compile(r"HTTP\s+(\d{3})")
_BRACKET_STATUS_RE = re.compile(r"\[(\d{3})\]")
_STATUS_KV_RE = re.compile(r"status[_ ]?code[=: ]+(\d{3})", re.IGNORECASE)
# A bare code only counts next to its reason phrase ("503 Service
# Unavailable"); a bare number anywhere else could be anything.
_BARE_STATUS_RE = re.compile(
    r"\b(400|401|403|404|408|429|500|502|503|504)\s+"
    r"(Bad Request|Unauthorized|Forbidden|Not Found|Request Timeout|"
    r"Too Many Requests|Internal Server Error|Bad Gateway|"
    r"Service Unavailable|Gateway Timeout|Service Temporarily Unavailable)\b")
_RESET_M_RE = re.compile(r"reset after\s+(\d+)\s*m\s*(\d+)\s*s", re.IGNORECASE)
_RESET_S_RE = re.compile(r"reset after\s+(\d+)\s*s", re.IGNORECASE)
_RETRY_AFTER_RE = re.compile(r"retry[- ]after[:\s]+(\d+)", re.IGNORECASE)
_EXC_RE = re.compile(r"^\s*([A-Za-z_][\w.]*?(?:Error|Exception|Timeout))\b")

_REASONS: dict[int, str] = {
    400: "请求有误",
    401: "未授权（可能 API Key 无效）",
    403: "服务拒绝访问（可能账号授权失效）",
    404: "模型不存在",
    408: "调用超时",
    429: "请求限流",
    500: "服务内部错误",
    502: "网关错误",
    503: "服务暂不可用",
    504: "网关超时",
}


def _fmt_reset(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} 秒"
    m, s = divmod(seconds, 60)
    return f"{m} 分 {s} 秒" if s else f"{m} 分钟"


def _action_for(status: int | None, model: str | None, timed_out: bool) -> str:
    if status == 403 and model and ("antigravity" in model or model.startswith("ag/")):
        return "去 9router 控制台检查 Antigravity 账号授权（重连 OAuth），或等重置窗口后重试。"
    if status == 403:
        return "检查账号授权，或等重置窗口后重试。"
    if status == 401:
        return "检查 API Key 是否有效，或重新授权。"
    if status == 404:
        return "检查模型 ID 是否正确，或换个模型。"
    if status == 429:
        return "等重置窗口后重试，或换个模型。"
    if status is not None and status >= 500 or timed_out:
        return "等一会儿再重试，或换个模型。"
    return "查看完整报错，或换个模型重试。"


def summarize_llm_error(text: str | None, model: str | None = None) -> dict | None:
    """One human-readable line + a next action for a failed model call.

    Returns ``{"summary", "action", "model", "http_status", "reset_s"}``,
    or None when the text carries nothing recognisable.
    """
    raw = (text or "").strip()
    if not raw:
        return None
    found_model = _MODEL_RE.search(raw)
    model = (found_model.group(1) if found_model else None) or model
    status = None
    for rx in (_HTTP_RE, _BRACKET_STATUS_RE, _STATUS_KV_RE, _BARE_STATUS_RE):
        m = rx.search(raw)
        if m:
            status = int(m.group(1))
            break
    reset_s = None
    m = _RESET_M_RE.search(raw)
    if m:
        reset_s = int(m.group(1)) * 60 + int(m.group(2))
    else:
        m = _RESET_S_RE.search(raw) or _RETRY_AFTER_RE.search(raw)
        if m:
            reset_s = int(m.group(1))
    exc = _EXC_RE.search(raw)
    exc_name = exc.group(1).split(".")[-1] if exc else None
    if status is None and exc_name and exc_name.startswith("RateLimit"):
        # The SDK only raises RateLimit* for 429s; the number itself may
        # be absent from the message.
        status = 429
    timed_out = bool(re.search(r"timed?\s*out|Timeout", raw))
    if model is None and status is None and exc_name is None and not timed_out:
        return None
    if status is not None:
        reason = _REASONS.get(status, "服务返回错误")
        head = f"调用 {model} 失败" if model else "调用失败"
        summary = f"{head}：HTTP {status} {reason}"
    elif timed_out:
        head = f"调用 {model} 失败" if model else "调用失败"
        summary = f"{head}：调用超时"
    elif exc_name:
        head = f"调用 {model} 失败" if model else "调用失败"
        summary = f"{head}（{exc_name}）"
    else:  # a model id alone: the call failed, reason unknown
        summary = f"调用 {model} 失败"
    if reset_s is not None:
        summary += f"，约 {_fmt_reset(reset_s)}后可重试"
    return {"summary": summary,
            "action": _action_for(status, model, timed_out),
            "model": model, "http_status": status, "reset_s": reset_s}
