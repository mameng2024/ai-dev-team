"""Configuration validation, YAML persistence, backups, diffing, and OpenRouter catalog."""
from __future__ import annotations

import difflib
import json
import sys
import time
from datetime import datetime
from pathlib import Path

import yaml
from pydantic import ValidationError

from .config import ModelRegistry
from .domain import AgentRole
from .secrets import secret_source

HEADER = """# AI Dev Team - per-agent model configuration (edited by `ai-dev-team ui`)
# Model IDs use LiteLLM format "<provider>/<model-id>". Verify IDs in your provider console.
# API keys are NOT stored here: environment variables or ~/.ai-dev-team/secrets.env.
"""

ZH = {
    "Manager and Reviewer must not use the same provider and model":
        "Manager 和 Reviewer 不能用同一个模型",
    "Reviewer must not fall back to the Manager's model":
        "Reviewer 的备用模型不能是 Manager 的模型",
    "exactly one MANAGER and one REVIEWER are required": "必须正好有一个 Manager 和一个 Reviewer",
}

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
_catalog_cache: dict = {"at": 0.0, "data": None}


def load_raw(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _zh(msg: str) -> str:
    for en, zh in ZH.items():
        if en in msg:
            return zh
    return msg


def _vendor(model: str) -> str:
    """Model maker: 'openrouter/qwen/x' -> 'qwen', 'deepseek/x' -> 'deepseek'."""
    parts = model.split("/")
    return parts[1] if parts[0] == "openrouter" and len(parts) > 2 else parts[0]


def check(data: dict) -> tuple[list[str], list[str]]:
    """Return (errors, warnings) for a config dict, without saving."""
    try:
        reg = ModelRegistry.model_validate(json.loads(json.dumps(data)))
    except ValidationError as exc:
        return [_zh(f"{'.'.join(str(x) for x in e['loc']) or 'config'}: {e['msg']}")
                if e.get("loc") else _zh(e["msg"]) for e in exc.errors()], []
    except ValueError as exc:
        return [_zh(str(exc))], []
    warnings: list[str] = []
    m = reg.by_role(AgentRole.MANAGER)[0]
    r = reg.by_role(AgentRole.REVIEWER)[0]
    if _vendor(m.model) == _vendor(r.model):
        warnings.append(f"Manager 和 Reviewer 都用 {_vendor(m.model)} 的模型，建议用不同厂商保持审核独立")
    if r.model in m.fallbacks:
        warnings.append("Manager 的备用模型和 Reviewer 主模型相同：Manager 降级时两者会是同一个模型")
    if r.fallbacks:
        warnings.append("Reviewer 配了备用模型：主模型不可用时会换模型审核（不会降级到 Manager 的模型）")
    for a in reg.agents.values():
        for model in [a.model, *a.fallbacks]:
            prefix = model.split("/", 1)[0]
            if prefix not in reg.providers:
                warnings.append(f"{a.id}: 模型 {model} 的前缀 '{prefix}' 不是已配置的厂商，"
                                "将不带 API Key 调用")
    for name, p in reg.providers.items():
        used = any(a.provider == name or any(f.startswith(name + "/") for f in a.fallbacks)
                   for a in reg.agents.values())
        if used and not secret_source(p.api_key_env):
            warnings.append(f"{name}: 还没有设置 {p.api_key_env}")
    if not reg.by_role(AgentRole.DEVELOPER):
        warnings.append("没有配置 Developer：没有角色负责写代码")
    warnings.extend(_opencode_provider_warnings(reg))
    return [], warnings


# OpenCode ships these providers built in: at their default baseURL they need
# no entry in opencode.json (the API key alone is enough). A custom baseURL
# still needs an entry, as does any provider not listed here.
OPENCODE_BUILTIN_BASES: dict[str, str] = {
    "openrouter": "https://openrouter.ai/api/v1",
    "anthropic": "https://api.anthropic.com/v1",
    "openai": "https://api.openai.com/v1",
    "google": "https://generativelanguage.googleapis.com/v1beta",
    "deepseek": "https://api.deepseek.com/v1",
    "xai": "https://api.x.ai/v1",
    "groq": "https://api.groq.com/openai/v1",
    "mistral": "https://api.mistral.ai/v1",
    "ollama": "http://localhost:11434/v1",
}


def _opencode_configured_bases(doc: dict) -> dict[str, str]:
    """baseURL -> entry name already present in opencode.json, from both the
    ``provider`` section (``options.baseURL``) and the ``providers`` section
    (``settings.baseURL``, falling back to ``options.baseURL``)."""
    configured: dict[str, str] = {}
    for section in ("provider", "providers"):
        for name, entry in (doc.get(section) or {}).items():
            entry = entry or {}
            url = ((entry.get("settings") or {}).get("baseURL")
                   or (entry.get("options") or {}).get("baseURL"))
            if url:
                configured.setdefault(str(url).rstrip("/"), name)
    return configured


def _opencode_provider_warnings(reg: ModelRegistry) -> list[str]:
    """Developers running through OpenCode need a matching provider entry (with the
    same baseURL) in ~/.config/opencode/opencode.json; warn for each custom-base
    provider that is missing there. Built-in providers at their default baseURL
    need no entry. Never raises: this is advisory only."""
    try:
        bases: dict[str, str] = {}
        for a in reg.by_role(AgentRole.DEVELOPER):
            if a.executor != "opencode":
                continue
            p = reg.providers.get(a.provider)
            if p is not None and p.api_base:
                base = p.api_base.rstrip("/")
                if OPENCODE_BUILTIN_BASES.get(a.provider) == base:
                    continue  # OpenCode ships this provider; no entry needed
                bases[base] = a.provider
        if not bases:
            return []
        configured: dict[str, str] = {}
        cfg_path = Path.home() / ".config" / "opencode" / "opencode.json"
        if cfg_path.is_file():
            doc = json.loads(cfg_path.read_text(encoding="utf-8"))
            configured = _opencode_configured_bases(doc)
        return [f"Developer 使用 OpenCode 执行器，但 ~/.config/opencode/opencode.json 里"
                f"没有 baseURL 为 {base} 的 provider（{name}）：Developer 调用会失败，"
                "请在设置页的执行器区补上"
                for base, name in sorted(bases.items()) if base not in configured]
    except Exception:  # noqa: BLE001 - advisory only, never break validation
        return []


def dump_yaml(data: dict) -> str:
    return HEADER + "\n" + yaml.safe_dump(data, sort_keys=False, allow_unicode=True)


def save(path: Path, data: dict, backup_old: bool = True) -> Path | None:
    errors, _ = check(data)
    if errors:
        raise ValueError("; ".join(errors))
    backup = None
    if backup_old and path.exists():
        bdir = path.parent / "backups"
        bdir.mkdir(exist_ok=True)
        backup = bdir / f"{path.stem}-{datetime.now():%Y%m%d-%H%M%S-%f}.yaml"
        backup.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(dump_yaml(data), encoding="utf-8")
    tmp.replace(path)
    return backup


def diff_config(path: Path, data: dict) -> str:
    """Unified YAML diff between the saved file on disk and proposed ``data``."""
    old = yaml.safe_dump(load_raw(path), sort_keys=False, allow_unicode=True).splitlines() if path.exists() else []
    new = yaml.safe_dump(data, sort_keys=False, allow_unicode=True).splitlines()
    return "\n".join(difflib.unified_diff(
        old, new, fromfile=f"{path.name} (已保存)", tofile=f"{path.name} (当前修改)", lineterm=""))


def list_backups(path: Path, limit: int = 10) -> list[dict]:
    bdir = path.parent / "backups"
    if not bdir.is_dir():
        return []
    files = sorted((p for p in bdir.glob(f"{path.stem}-*.yaml") if p.is_file()),
                   key=lambda p: p.stat().st_mtime, reverse=True)[:limit]
    return [{"name": p.name, "mtime": p.stat().st_mtime} for p in files]


def restore_backup(path: Path, name: str) -> dict:
    if not name or Path(name).name != name:
        raise ValueError("非法的备份文件名")
    bdir = (path.parent / "backups").resolve()
    src = (bdir / name).resolve()
    if not src.is_file() or not src.is_relative_to(bdir):
        raise ValueError("找不到该备份文件")
    data = yaml.safe_load(src.read_text(encoding="utf-8")) or {}
    errors, _ = check(data)
    if errors:
        raise ValueError("备份配置无效：" + "; ".join(errors))
    backup = save(path, data, backup_old=True)
    return {**state(path), "restored": name, "backup": str(backup) if backup else None}


def _test_failure(exc: Exception) -> dict:
    """Why a test call failed and what to change (the page shows cause + hint)."""
    from .llm import is_transient

    name = type(exc).__name__
    text = f"{name}: {exc}".lower()
    status = getattr(exc, "status_code", None)
    if "not set for" in text or "api_key" in text or "no api key" in text:
        return {"cause": "missing_key",
                "hint": "这个厂商还没有 API Key：在下方粘贴 Key 后重试。"}
    if name in ("AuthenticationError", "PermissionDeniedError") or status in (401, 403) \
            or "invalid api key" in text or "incorrect api key" in text \
            or "unauthorized" in text:
        return {"cause": "auth",
                "hint": "Key 被拒绝：确认粘贴完整，且属于这个厂商（不要用别家的 Key）。"}
    if status == 404 or any(m in text for m in (
            "model_not_found", "model not found", "does not exist", "invalid model",
            "not a valid model", "unknown model", "no such model")):
        return {"cause": "model_not_found",
                "hint": "模型 ID 不存在：点模型框从列表里选，或核对厂商文档里的 ID。"}
    if name in ("APIConnectionError", "ConnectionError", "SSLError", "ConnectError") \
            or any(m in text for m in ("getaddrinfo", "name or service",
                                       "connection refused", "connection error")):
        return {"cause": "endpoint",
                "hint": "连不上这个地址：检查 API Base 是否写错，或本机网络/代理。"}
    if is_transient(exc):
        return {"cause": "rate_limit",
                "hint": "限流或服务暂时不可用（已自动重试 2 次）。配置本身没问题，"
                        "正式运行时会重试更久并切换备用模型。"}
    return {"cause": "other", "hint": ""}


def test_model(data: dict, model: str, reasoning: str = "low") -> dict:
    """One tiny completion to prove the model ID + key + base URL work."""
    from .llm import LiteLLMClient

    reg = ModelRegistry.model_validate(json.loads(json.dumps(data)))
    client = LiteLLMClient(reg, timeout_s=60, transient_retries=2, backoff_s=3.0)
    start = time.monotonic()
    try:
        text, usage = client._call_with_backoff(model, "Reply with JSON only.",
                                                'Return {"ok": true}.', reasoning, None)
        return {"ok": True, "latency_ms": int((time.monotonic() - start) * 1000),
                "reply": text[:200], **usage}
    except Exception as exc:  # noqa: BLE001 - shown to the user verbatim
        why = _test_failure(exc)
        prefix = (why["hint"] + "\n") if why["hint"] else ""
        return {"ok": False, "cause": why["cause"], "hint": why["hint"],
                "error": f"{prefix}{type(exc).__name__}: {str(exc)[:500]}"}


def _price(pricing: dict | None) -> tuple[float, float] | None:
    try:
        return float(pricing["prompt"]), float(pricing["completion"])
    except (KeyError, TypeError, ValueError):
        return None


def build_catalog(raw: list[dict]) -> list[dict]:
    """OpenRouter /models -> picker rows, free first, then strongest first."""
    by_id = {m.get("id"): m for m in raw if m.get("id")}
    rows = []
    for mid, m in by_id.items():
        params = set(m.get("supported_parameters") or [])
        free = mid.endswith(":free")
        own = _price(m.get("pricing"))
        twin = _price((by_id.get(mid[:-5]) or {}).get("pricing")) if free else None
        ref = twin if free else own
        rows.append({
            "id": "openrouter/" + mid, "name": m.get("name") or mid, "free": free,
            "context": int(m.get("context_length") or 0),
            "json": bool({"response_format", "structured_outputs"} & params),
            "tools": "tools" in params,
            "price_in": ref[0] * 1e6 if ref else None,
            "price_out": ref[1] * 1e6 if ref else None,
            "twin": bool(twin),
        })
    rows.sort(key=lambda r: (not r["free"], -((r["price_in"] or 0) + (r["price_out"] or 0)),
                             -r["context"], r["id"]))
    return rows


def _fetch_openrouter() -> list[dict]:
    import ssl
    import urllib.request
    try:
        import certifi
        ctx = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        ctx = ssl.create_default_context()
    req = urllib.request.Request(OPENROUTER_MODELS_URL, headers={"User-Agent": "ai-dev-team"})
    with urllib.request.urlopen(req, timeout=15, context=ctx) as r:
        return json.loads(r.read().decode("utf-8")).get("data") or []


def model_catalog(fetch=None, ttl_s: float = 600) -> dict:
    """Cached for 10 minutes; a failure returns the last good list with an error."""
    now = time.monotonic()
    if _catalog_cache["data"] is not None and now - _catalog_cache["at"] < ttl_s:
        return {"models": _catalog_cache["data"], "source": OPENROUTER_MODELS_URL}
    ss = sys.modules.get("ai_dev_team.settings_server")
    fetcher = fetch or getattr(ss, "_fetch_openrouter", _fetch_openrouter)
    try:
        raw = fetcher()
        data = build_catalog(raw)
        _catalog_cache.update(at=now, data=data)
        return {"models": data, "source": OPENROUTER_MODELS_URL}
    except Exception as exc:  # noqa: BLE001 - offline etc.: the page still works by typing
        return {"models": _catalog_cache["data"] or [], "source": OPENROUTER_MODELS_URL,
                "error": f"无法获取 OpenRouter 模型列表：{type(exc).__name__}: {str(exc)[:200]}"}


def key_status(data: dict) -> dict:
    """Whether each provider's key is set (env or file), never the key itself."""
    return {name: {"env": p.get("api_key_env"), "source": secret_source(p.get("api_key_env") or "")}
            for name, p in (data.get("providers") or {}).items()}


def state(path: Path) -> dict:
    data = load_raw(path)
    errors, warnings = check(data)
    keys = key_status(data)
    return {"config": data, "errors": errors, "warnings": warnings, "keys": keys,
            "path": str(path.resolve())}


# --- OpenCode executor config (~/.config/opencode/opencode.json) -------------

def _opencode_json_path() -> Path:
    return Path.home() / ".config" / "opencode" / "opencode.json"


def _opencode_needed_providers(reg: ModelRegistry) -> dict[str, dict]:
    """Providers that OpenCode-driven Developers use and that have a custom
    api_base: base -> {provider, api_key_env}. These need a matching provider
    entry in opencode.json. Built-in providers at their default baseURL are
    not needed: OpenCode ships them."""
    out: dict[str, dict] = {}
    for a in reg.by_role(AgentRole.DEVELOPER):
        if a.executor != "opencode":
            continue
        p = reg.providers.get(a.provider)
        if p is not None and p.api_base:
            base = p.api_base.rstrip("/")
            if OPENCODE_BUILTIN_BASES.get(a.provider) == base:
                continue
            out[base] = {"provider": a.provider,
                         "api_key_env": p.api_key_env}
    return out


def _read_opencode_json() -> dict:
    path = _opencode_json_path()
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def opencode_config_status(data: dict) -> dict:
    """Which of the needed providers are present in opencode.json (by baseURL)."""
    reg = ModelRegistry.model_validate(json.loads(json.dumps(data)))
    needed = _opencode_needed_providers(reg)
    doc = _read_opencode_json()
    present = _opencode_configured_bases(doc)
    rows = [{"provider": info["provider"], "api_base": base,
             "api_key_env": info["api_key_env"],
             "present": base in present, "entry": present.get(base)}
            for base, info in sorted(needed.items())]
    return {"path": str(_opencode_json_path()),
            "exists": _opencode_json_path().is_file(), "needed": rows}


def write_opencode_provider(data: dict, provider_name: str) -> dict:
    """Add the missing provider entry to opencode.json (with a timestamped
    backup). Only adds; never edits or removes existing entries."""
    reg = ModelRegistry.model_validate(json.loads(json.dumps(data)))
    p = reg.providers.get(provider_name)
    if p is None or not p.api_base:
        raise ValueError(f"provider '{provider_name}' has no api_base to write")
    base = p.api_base.rstrip("/")
    path = _opencode_json_path()
    doc = _read_opencode_json()
    providers = doc.setdefault("provider", {})
    if base in _opencode_configured_bases(doc):
        return opencode_config_status(data)  # already there; nothing to do
    backup = None
    if path.is_file():
        backup = path.with_name(f"opencode.json.bak-{datetime.now():%Y%m%d-%H%M%S}")
        backup.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    providers[provider_name] = {
        "npm": "@ai-sdk/openai-compatible",
        "options": {"baseURL": p.api_base,
                    "apiKey": "{env:" + p.api_key_env + "}"},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    return {**opencode_config_status(data),
            "backup": str(backup) if backup else None}


# --- Provider liveness probe (local routers such as 9Router) -----------------

_probe_cache: dict[str, tuple[float, dict, list | None]] = {}
_PROBE_TTL_S = 20.0
# A failed probe must not poison the status for the whole success TTL: a
# local service that is still starting (or briefly slow) would otherwise
# read as "down" for 20 s and every re-check in that window would just
# re-serve the stale failure. Only "ok" earns the long cache; anything
# else is re-fetched after a couple of seconds — still long enough that
# page polling cannot hammer a sick service.
_PROBE_FAIL_TTL_S = 2.0


def is_local_base(api_base: str | None) -> bool:
    if not api_base:
        return False
    from urllib.parse import urlparse

    host = (urlparse(api_base).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def console_url_for(provider: dict) -> str | None:
    """The provider's web console: explicit console_url, else api_base minus a
    trailing /v1-style segment (http://127.0.0.1:20128/v1 -> http://127.0.0.1:20128)."""
    if provider.get("console_url"):
        return provider["console_url"]
    base = (provider.get("api_base") or "").rstrip("/")
    if not base:
        return None
    for suffix in ("/api/v1", "/v1"):
        if base.endswith(suffix):
            return base[: -len(suffix)] or None
    return base


# --- Vendor-reported model prices (automatic pricing) -----------------------
# _fetch_models also harvests any pricing the provider returns with its
# model list. Only OpenRouter's /models entries carry a `pricing` object
# (prompt/completion in USD per token); the plain OpenAI shape
# (id/object/created/owned_by) carries none, so 9Router, Agnes, Zhipu and
# other OpenAI-compatible providers fall through to the built-in table.
# Prices are kept in-process only, keyed by the lowercased model id as
# returned, and are never written to the user's config: a failed fetch
# leaves the last known price in place, and a restart simply re-reads them
# on the next probe. price_for() applies them between manual overrides and
# the built-in table.
_auto_prices: dict[str, tuple[float, float]] = {}


def auto_prices() -> dict[str, tuple[float, float]]:
    """Vendor-reported prices harvested so far (model id -> USD/1M in/out)."""
    return dict(_auto_prices)


def _remember_auto_prices(raw: list | None) -> None:
    """Store any pricing a fresh /models payload carries; never evict.

    Entries without a parseable price are skipped, so a provider that
    stops reporting prices (or a failed fetch, which never reaches here)
    cannot wipe out prices learned earlier.
    """
    if not raw:
        return
    from .pricing import parse_model_pricing

    for entry in raw:
        if not isinstance(entry, dict):
            continue
        mid = entry.get("id")
        price = parse_model_pricing(entry)
        if mid and price is not None:
            _auto_prices[str(mid).lower()] = price


def _fetch_models(data: dict, name: str, timeout_s: float,
                  force: bool = False):
    """One GET <api_base>/models for a provider, shared by the probe and the
    model-list endpoint.

    Returns (result, raw): result is the probe-style status dict (without the
    model count); raw is the payload's `data` list when the request succeeded
    with one, else None. Key resolution, the no_proxy opener and the cache
    key/TTL are exactly the ones the liveness probe has always used, so the
    two callers share one upstream request. force=True skips the cache read
    (an explicit user re-check must always fetch fresh); the fresh result
    still replaces the cache entry.
    """
    import urllib.error
    import urllib.request

    providers = data.get("providers") or {}
    p = providers.get(name)
    if p is None:
        return {"provider": name, "status": "unknown_provider"}, None
    base = (p.get("api_base") or "").rstrip("/")
    result: dict = {"provider": name, "local": is_local_base(base),
                    "console_url": console_url_for(p)}
    if not base:
        return {**result, "status": "error",
                "detail": "provider has no api_base"}, None
    from .secrets import get_secret

    key = get_secret(p.get("api_key_env") or "")
    if not key:
        return {**result, "status": "no_key"}, None
    cache_key = f"{name}|{base}|{p.get('api_key_env')}"
    now = time.monotonic()
    hit = _probe_cache.get(cache_key)
    if hit is not None and not force:
        ttl = _PROBE_TTL_S if hit[1].get("status") == "ok" else _PROBE_FAIL_TTL_S
        if now - hit[0] < ttl:
            _remember_auto_prices(hit[2])
            return hit[1], hit[2]
    req = urllib.request.Request(
        base + "/models", headers={"Authorization": f"Bearer {key}",
                                   "User-Agent": "ai-dev-team"})
    if p.get("no_proxy"):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    else:
        opener = urllib.request.build_opener()
    raw = None
    try:
        with opener.open(req, timeout=timeout_s) as r:
            payload = json.loads(r.read().decode("utf-8"))
        models = payload.get("data") if isinstance(payload, dict) else None
        raw = models if isinstance(models, list) else None
        _remember_auto_prices(raw)
        result = {**result, "status": "ok"}
    except urllib.error.HTTPError as exc:
        result = {**result, "status": "auth" if exc.code in (401, 403) else "error",
                  "detail": f"HTTP {exc.code}"}
    except Exception as exc:  # noqa: BLE001 - unreachable/timeout/DNS: all "not up"
        result = {**result, "status": "unreachable",
                  "detail": f"{type(exc).__name__}: {str(exc)[:160]}"}
    _probe_cache[cache_key] = (now, result, raw)
    return result, raw


def probe_provider(data: dict, name: str, timeout_s: float = 2.5,
                   force: bool = False) -> dict:
    """Liveness of one provider's /models endpoint.

    Returns {"status": ok|unreachable|auth|no_key|error|unknown_provider, ...}.
    Successes are cached for a few seconds so page polling cannot hammer a
    sick local service; failures only briefly (see _PROBE_FAIL_TTL_S), and
    force=True bypasses the cache read entirely for an explicit re-check.
    """
    result, raw = _fetch_models(data, name, timeout_s, force=force)
    if result.get("status") == "ok":
        return {**result, "models": len(raw) if raw is not None else None}
    return result


_MODELS_LIMIT = 500


def provider_models(data: dict, name: str, timeout_s: float = 5.0) -> dict:
    """One provider's live model list: {provider, status, models: [{id, name?}]}.

    Same request, key resolution and cache as probe_provider — only the
    payload differs (the probe keeps just the count). Ids keep server order,
    are deduplicated, and are capped so a runaway catalog cannot flood the UI.
    """
    result, raw = _fetch_models(data, name, timeout_s)
    models: list[dict] = []
    if result.get("status") == "ok" and raw:
        seen: set[str] = set()
        for entry in raw:
            if isinstance(entry, dict):
                mid, label = entry.get("id"), entry.get("name")
            elif isinstance(entry, str):
                mid, label = entry, None
            else:
                continue
            if not mid or str(mid) in seen:
                continue
            seen.add(str(mid))
            row = {"id": str(mid)}
            if label and str(label) != row["id"]:
                row["name"] = str(label)
            # Vendor-reported price, when the provider returned one with
            # this entry (USD per 1M tokens) — the settings page can show
            # it; the cost rollups read the same store via auto_prices().
            price = _auto_prices.get(str(mid).lower())
            if price is not None:
                row["pricing"] = {"input": price[0], "output": price[1]}
            models.append(row)
            if len(models) >= _MODELS_LIMIT:
                break
    return {**result, "models": models}
