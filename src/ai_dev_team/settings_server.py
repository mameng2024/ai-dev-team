"""Local model-settings page: `ai-dev-team ui` -> http://127.0.0.1:8765/?token=...

- Binds to 127.0.0.1 only; every API call needs the random token printed at startup
  (blocks other web pages in your browser from changing settings).
- Edits config/agents.yaml (validated with the same ModelRegistry rules as the CLI;
  the previous file is kept in config/backups/).
- API keys go to ~/.ai-dev-team/secrets.env (chmod 600) and are never sent back.
Stdlib only: no web framework dependency.
"""
from __future__ import annotations

import json
import os
import secrets as pysecrets
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import yaml
from pydantic import ValidationError

from .config import ModelRegistry
from .domain import AgentRole
from .event_hub import EventHub
from .secrets import delete_secret, secret_source, set_secret

HEADER = """# AI Dev Team - per-agent model configuration (edited by `ai-dev-team ui`)
# Model IDs use LiteLLM format "<provider>/<model-id>". Verify IDs in your provider console.
# API keys are NOT stored here: environment variables or ~/.ai-dev-team/secrets.env.
"""


def load_raw(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


ZH = {
    "Manager and Reviewer must not use the same provider and model":
        "Manager 和 Reviewer 不能用同一个模型",
    "Reviewer must not fall back to the Manager's model":
        "Reviewer 的备用模型不能是 Manager 的模型",
    "exactly one MANAGER and one REVIEWER are required": "必须正好有一个 Manager 和一个 Reviewer",
}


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
    return [], warnings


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
    tmp.write_text(HEADER + "\n" + yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
                   encoding="utf-8")
    tmp.replace(path)
    return backup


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
    # A short retry so a momentary 429 on a shared free pool does not read as "broken".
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


OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
_catalog_cache: dict = {"at": 0.0, "data": None}


def _price(pricing: dict | None) -> tuple[float, float] | None:
    try:
        return float(pricing["prompt"]), float(pricing["completion"])
    except (KeyError, TypeError, ValueError):
        return None


def build_catalog(raw: list[dict]) -> list[dict]:
    """OpenRouter /models -> picker rows, free first, then strongest first.

    OpenRouter publishes no capability score, so "strongest" is a proxy: a free model is
    ranked by the price of its paid twin (same id without ":free"), else by context length;
    paid models by their own price. JSON / tool support decide which roles can use it."""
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
            "price_in": ref[0] * 1e6 if ref else None,      # USD per million tokens
            "price_out": ref[1] * 1e6 if ref else None,
            "twin": bool(twin),
        })
    rows.sort(key=lambda r: (not r["free"], -((r["price_in"] or 0) + (r["price_out"] or 0)),
                             -r["context"], r["id"]))
    return rows


def model_catalog(fetch=None, ttl_s: float = 600) -> dict:
    """Cached for 10 minutes; a failure returns the last good list with an error."""
    now = time.monotonic()
    if _catalog_cache["data"] is not None and now - _catalog_cache["at"] < ttl_s:
        return {"models": _catalog_cache["data"], "source": OPENROUTER_MODELS_URL}
    try:
        raw = (fetch or _fetch_openrouter)()
        data = build_catalog(raw)
        _catalog_cache.update(at=now, data=data)
        return {"models": data, "source": OPENROUTER_MODELS_URL}
    except Exception as exc:  # noqa: BLE001 - offline etc.: the page still works by typing
        return {"models": _catalog_cache["data"] or [], "source": OPENROUTER_MODELS_URL,
                "error": f"无法获取 OpenRouter 模型列表：{type(exc).__name__}: {str(exc)[:200]}"}


def _fetch_openrouter() -> list[dict]:
    import ssl
    import urllib.request
    try:
        import certifi  # the frozen app has no system CA path; certifi ships with httpx
        ctx = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        ctx = ssl.create_default_context()
    req = urllib.request.Request(OPENROUTER_MODELS_URL, headers={"User-Agent": "ai-dev-team"})
    with urllib.request.urlopen(req, timeout=15, context=ctx) as r:
        return json.loads(r.read().decode("utf-8")).get("data") or []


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


def overview(config_path: Path, db_path: Path | None) -> dict:
    """Projects with task counts + integration status + readiness problems."""
    from .config import Settings

    settings = Settings(config_path=config_path,
                        database_path=db_path or Path("data/ai-dev-team.sqlite3"))
    problems = [_cn_problem(p, settings.opencode_bin) for p in settings.config_problems()]
    raw = load_raw(config_path)
    defaults = raw.get("defaults") or {}
    try:
        configured = max(1, int(defaults.get("max_concurrency") or 2))
    except (TypeError, ValueError):
        configured = 2
    developers = sum(
        1 for a in (raw.get("agents") or {}).values()
        if str((a or {}).get("role", "")).upper() == "DEVELOPER")
    effective = max(1, min(configured, developers or 1))
    probe_ok: bool | None = None
    projects: list[dict] = []
    if db_path is not None and Path(db_path).exists():
        from .db import Database
        from .repository import TaskRepository

        repo = TaskRepository(Database(Path(db_path)))
        probe_ok = repo.process_probe.usable
        snap = repo.dashboard()
        for p in snap["projects"]:
            tasks = [t for t in snap["tasks"] if t["project_id"] == p["id"]]
            counts: dict[str, int] = {}
            for t in tasks:
                counts[t["status"]] = counts.get(t["status"], 0) + 1
            entry = {**p, "counts": counts, "total": len(tasks),
                     "repo_ok": Path(p["repo_path"], ".git").exists()}
            entry.update(_git_snapshot(repo, p, entry["repo_ok"]))
            projects.append(entry)
    return {"projects": projects, "problems": problems,
            "db_ready": bool(db_path and Path(db_path).exists()),
            "platform": sys.platform, "process_probe": probe_ok,
            "concurrency": {"configured": configured, "developers": developers,
                            "effective": effective}}


RUN_KINDS = ("plan", "run")


def _utc(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(ts))


def _epoch(value) -> float:
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value)).replace(tzinfo=UTC).timestamp()
    except ValueError:
        return 0.0


def _run_view(row: dict, live: dict | None = None) -> dict:
    """Normalize a durable run row or an in-memory job into the board's run shape."""
    live = live or {}
    if "started_at" in row:
        return {"id": row.get("id"), "kind": row.get("kind"),
                "project": row.get("project_id"), "label": row.get("label"),
                "status": live.get("status") or row.get("status") or "running",
                "exit_code": row.get("exit_code"),
                "started": _epoch(row.get("started_at")),
                "finished": _epoch(row.get("finished_at")) or None,
                "persisted": True}
    return {"id": row.get("id"), "kind": row.get("kind"),
            "project": row.get("project"), "label": row.get("label"),
            "status": live.get("status") or row.get("status") or "running",
            "exit_code": row.get("exit_code"),
            "started": float(row.get("started") or 0),
            "finished": row.get("finished"), "persisted": False}


def run_dashboard(repo, jobs, project_id: str | None = None,
                  run_id: str | None = None) -> dict:
    """A board scoped to one durable plan/run.

    Membership comes from ``run_tasks`` (written when a plan is saved or a task is
    claimed), so a restart or a later task update cannot change an old run. The
    in-memory job list only supplies live status and a fallback for databases from
    before runs were persisted.
    """
    memory = [dict(j) for j in jobs.list()
              if j.get("kind") in RUN_KINDS
              and (not project_id or j.get("project") == project_id)]
    live = {j.get("id"): j for j in memory}
    try:
        durable = repo.runs(project_id, kinds=RUN_KINDS, limit=50)
    except Exception:  # noqa: BLE001 - an older DB without runs still loads the page
        durable = []
    runs = [_run_view(row, live.get(row["id"])) for row in durable]
    seen = {r["id"] for r in runs}
    runs.extend(_run_view(job, job) for job in memory if job.get("id") not in seen)
    runs.sort(key=lambda r: r.get("started") or 0, reverse=True)
    selected = next((r for r in runs if r.get("id") == run_id), runs[0] if runs else None)
    if selected is None:
        snap = repo.dashboard(project_id)
        snap.update({"tasks": [], "counts": {}, "events": [], "usage": [],
                     "active": [], "runs": [], "run": None, "window": None})
        return snap

    run_project = selected.get("project") or project_id
    record = repo.run(selected["id"]) if selected.get("persisted") else None
    window = None
    if record is not None:
        ids = set(record.get("task_ids") or [])
        snap = repo.dashboard(run_project, task_ids=sorted(ids), run_id=selected["id"])
    else:
        # Legacy in-memory run (or a database from before v7): infer once.
        end = selected.get("finished") or time.time()
        ids = set(repo.task_ids_touched(run_project, selected.get("started") or 0, end))
        if selected.get("kind") == "run" and run_project:
            plan = repo.latest_plan(run_project, before=selected.get("started") or 0)
            if plan:
                ids.update(plan["task_ids"])
        since, until = _utc(selected.get("started") or 0), _utc(end + 1)
        snap = repo.dashboard(run_project, task_ids=sorted(ids), since=since, until=until)
        window = {"since": since, "until": until}

    plan = repo.plan_by_id(record["plan_id"]) if record and record.get("plan_id") else None
    if plan is None:
        plan = repo.latest_plan(
            run_project,
            before=None if selected.get("kind") == "plan" else selected.get("started"))
    if plan:
        snap["contract"] = plan.get("contract") or None
        snap["plan_id"] = plan["id"]

    run = {**selected, "started_iso": _utc(selected.get("started") or 0),
           "finished_iso": None if not selected.get("finished")
           else _utc(selected["finished"])}
    snap.update({"runs": runs[:12], "run": run, "window": window})
    return snap


_GIT_CACHE: dict[tuple, tuple[float, dict]] = {}
_GIT_CACHE_LOCK = threading.Lock()
GIT_CACHE_TTL_S = 10.0


def _git_cache_clear() -> None:
    with _GIT_CACHE_LOCK:
        _GIT_CACHE.clear()


def _git_snapshot(repo, project: dict, repo_ok: bool) -> dict:
    """Integration log + acceptance state, cached briefly: each read spawns git."""
    key = (str(getattr(repo.db, "path", "")), project["id"], project["repo_path"],
           project.get("default_branch") or "main")
    now = time.monotonic()
    with _GIT_CACHE_LOCK:
        hit = _GIT_CACHE.get(key)
        if hit is not None and now - hit[0] < GIT_CACHE_TTL_S:
            return hit[1]
    entry = {"integration": None, "acceptance": _acceptance(repo, project, repo_ok)}
    if repo_ok:
        from .worktrees import GitError, WorktreeManager
        try:
            wt = WorktreeManager(Path(project["repo_path"]), project["id"],
                                 project["default_branch"])
            entry["integration"] = {"branch": wt.integration_branch,
                                    "commits": wt.integration_log(30),
                                    "merge_cmd": f"git -C '{wt.repo}' merge --no-ff "
                                                 f"{wt.integration_branch}"}
        except (GitError, OSError):
            pass
    with _GIT_CACHE_LOCK:
        _GIT_CACHE[key] = (now, entry)
    return entry


def _acceptance(repo, project: dict, repo_ok: bool) -> dict:
    from .acceptance import state
    from .worktrees import GitError, WorktreeManager

    wt = None
    if repo_ok:
        try:
            wt = WorktreeManager(Path(project["repo_path"]), project["id"],
                                 project["default_branch"])
        except (GitError, OSError):
            wt = None
    try:
        return state(repo, project["id"], wt)
    except Exception as exc:  # noqa: BLE001 - the page must still load
        return {"status": "ERROR", "error": str(exc)}


def acceptance_file(db_path: Path | None, project_id: str, rel: str) -> tuple[bytes, str] | None:
    """A screenshot the acceptance checks left in the integration worktree (images only)."""
    from .acceptance import IMAGE_EXT, artifact_dir
    from .db import Database
    from .repository import TaskRepository
    from .worktrees import WorktreeManager

    if db_path is None or not Path(db_path).exists():
        return None
    project = TaskRepository(Database(Path(db_path))).get_project(project_id)
    if project is None:
        return None
    integ = WorktreeManager(Path(project["repo_path"]), project_id,
                            project["default_branch"]).integration_path.resolve()
    path = (integ / rel).resolve()
    if path.suffix.lower() not in IMAGE_EXT or not path.is_file() \
            or not path.is_relative_to(artifact_dir(integ)):
        return None
    ctype = {".jpg": "image/jpeg", ".jpeg": "image/jpeg"}.get(
        path.suffix.lower(), f"image/{path.suffix.lower().lstrip('.')}")
    return path.read_bytes(), ctype


def _cn_problem(text: str, opencode_bin: str) -> str:
    import re
    m = re.match(r"(\w+) not set \(provider '([^']+)'\)", text)
    if m:
        url = re.search(r"get a key at (\S+)", text)
        return (f"还没有填 {m.group(2)} 的 API Key（{m.group(1)}），在「模型设置」页底部填写"
                + (f"；Key 在这里创建：{url.group(1)}" if url else ""))
    if text.startswith("OpenCode binary"):
        return (f"找不到 OpenCode（{opencode_bin}）。请先安装 OpenCode；已经装了的话，"
                "重新运行一次打包脚本 build_app.sh，它会自动记下路径")
    if text.startswith("config invalid"):
        return "模型配置有错误：" + text.split(":", 1)[-1].strip()
    return text


def pick_folder() -> str | None:
    """macOS native folder chooser (the page itself cannot read local paths)."""
    if sys.platform != "darwin":
        raise ValueError("只有 macOS 上能弹出文件夹选择框，请直接粘贴路径")
    r = subprocess.run(
        ["osascript", "-e", 'POSIX path of (choose folder with prompt "选择项目的 Git 仓库")'],
        capture_output=True, text=True, timeout=300, check=False)
    return r.stdout.strip().rstrip("/") or None if r.returncode == 0 else None


def make_handler(config_path: Path, token: str, db_path: Path | None = None,
                 jobs=None, on_shutdown=None, hub: EventHub | None = None):
    from .jobs import LABELS, JobError, JobManager

    files = resources.files("ai_dev_team")
    shell = files.joinpath("app.html").read_text(encoding="utf-8")
    page = files.joinpath("settings.html").read_text(encoding="utf-8")
    board = files.joinpath("dashboard.html").read_text(encoding="utf-8")
    theme_js = files.joinpath("theme.js").read_text(encoding="utf-8")
    i18n_js = files.joinpath("i18n.js").read_text(encoding="utf-8")


    def _asset(name: str) -> bytes:
        return files.joinpath(name).read_bytes()
    jobs = jobs or JobManager()
    hub = hub or EventHub(None)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # quiet
            pass

        def _send(self, code: int, body, ctype="application/json"):
            raw = body if isinstance(body, bytes) else (
                body.encode() if isinstance(body, str) else
                json.dumps(body, ensure_ascii=False).encode())
            self.send_response(code)
            self.send_header("Content-Type", f"{ctype}; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            self.end_headers()
            self.wfile.write(raw)

        def _authorized(self) -> bool:
            host = (self.headers.get("Host") or "").split(":")[0]
            if host not in ("127.0.0.1", "localhost"):
                return False
            got = self.headers.get("X-Token") or parse_qs(urlparse(self.path).query).get(
                "token", [""])[0]
            return pysecrets.compare_digest(got, token)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 1_000_000:
                raise ValueError("request too large")
            return json.loads(self.rfile.read(n) or b"{}")

        def do_GET(self):
            route = urlparse(self.path).path
            # Non-sensitive shared asset; a plain <script> tag cannot attach the API token.
            if route == "/theme.js":
                return self._send(200, theme_js, "application/javascript")
            if route == "/i18n.js":
                return self._send(200, i18n_js, "application/javascript")
            if route in {"/app.css", "/app.js", "/settings.css", "/settings.js",
                         "/dashboard.css", "/dashboard.js"}:
                ctype = ("text/css" if route.endswith(".css")
                         else "application/javascript")
                return self._send(200, _asset(route.lstrip("/")), ctype)
            if not self._authorized():
                return self._send(403, {"error": "forbidden: open the URL printed by the CLI"})
            q = parse_qs(urlparse(self.path).query)
            if route == "/api/events/stream":
                return self._stream(hub)
            if route == "/":
                return self._send(200, shell, "text/html")
            if route == "/settings":
                return self._send(200, page, "text/html")
            if route == "/api/overview":
                return self._send(200, overview(config_path, db_path))
            if route == "/api/jobs":
                return self._send(200, {"jobs": jobs.list()})
            if route == "/api/errors":
                from .obs import RING
                failed = sorted((j for j in jobs.jobs.values() if j.status == "failed"),
                                key=lambda j: j.finished or 0, reverse=True)[:10]
                return self._send(200, {
                    "errors": list(RING.rows),
                    "failed_jobs": [{"id": j.id, "label": LABELS.get(j.kind, j.kind),
                                     "project": j.project, "exit_code": j.exit_code,
                                     "finished": j.finished, "error": j.error,
                                     "tail": list(j.lines)[-6:]} for j in failed]})
            if route.startswith("/api/jobs/"):
                job = jobs.jobs.get(route.rsplit("/", 1)[-1])
                if job is None:
                    return self._send(404, {"error": "没有这个任务"})
                return self._send(200, job.view(int((q.get("since") or ["0"])[0] or 0)))
            if route == "/api/acceptance/file":
                got = acceptance_file(db_path, (q.get("project") or [""])[0],
                                      (q.get("path") or [""])[0])
                if got is None:
                    return self._send(404, {"error": "没有这张截图"})
                self.send_response(200)
                self.send_header("Content-Type", got[1])
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(got[0])
                return None
            if route == "/api/model-catalog":
                return self._send(200, model_catalog())
            if route == "/api/state":
                return self._send(200, state(config_path))
            if route == "/dashboard":
                return self._send(200, board, "text/html")
            if route == "/api/dashboard":
                if db_path is None or not Path(db_path).exists():
                    return self._send(200, {"projects": [], "tasks": [], "counts": {},
                                            "events": [], "usage": [], "active": [],
                                            "runs": [], "run": None,
                                            "note": "database not initialised (ai-dev-team init)"})
                from .db import Database
                from .repository import TaskRepository
                project = (q.get("project") or [None])[0] or None
                run_id = (q.get("run") or [None])[0] or None
                return self._send(200, run_dashboard(
                    TaskRepository(Database(Path(db_path))), jobs, project, run_id))
            if route == "/api/calls" or route.startswith("/api/calls/"):
                return self._calls(route, q)
            if route == "/api/flow":
                return self._flow(q)
            if route == "/api/integration/diff":
                return self._integration_diff((q.get("project") or [""])[0])
            return self._send(404, {"error": "not found"})

        def _stream(self, hub: EventHub):
            """Long-lived SSE connection; the data is only a wake-up signal."""
            from queue import Empty

            sub = hub.subscribe()
            if sub is None:
                return self._send(503, {"error": "too many event streams"})
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                self.wfile.write(b"retry: 3000\n\n")
                self.wfile.flush()
                sent = 0
                raw_last = self.headers.get("Last-Event-ID")
                if raw_last:  # only a reconnect asks for missed events
                    try:
                        last = int(raw_last)
                    except ValueError:
                        last = 0
                    for event in hub.replay(last):
                        self._sse(event)
                        sent = max(sent, event["id"])
                while True:
                    try:
                        item = sub.get(timeout=15)
                    except Empty:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        continue
                    if item is None:
                        break
                    if item["id"] <= sent:
                        continue
                    sent = item["id"]
                    self._sse(item)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                hub.unsubscribe(sub)

        def _sse(self, event: dict):
            data = json.dumps(event, ensure_ascii=False)
            self.wfile.write(
                f"id: {event['id']}\nevent: change\ndata: {data}\n\n".encode())
            self.wfile.flush()

        def _integration_diff(self, project_id: str):
            """Diff of the integration branch against main, for step ④."""
            if db_path is None or not Path(db_path).exists():
                return self._send(404, {"error": "数据库还没初始化"})
            from .db import Database
            from .repository import TaskRepository
            from .worktrees import GitError, WorktreeManager
            proj = TaskRepository(Database(Path(db_path))).get_project(project_id)
            if proj is None:
                return self._send(404, {"error": "没有这个项目"})
            try:
                wt = WorktreeManager(Path(proj["repo_path"]), proj["id"],
                                     proj["default_branch"])
                return self._send(200, wt.integration_diff())
            except (GitError, OSError) as exc:
                return self._send(500, {"error": str(exc)})

        def _flow(self, q: dict):
            """Live team view: who is thinking, which handoff just happened."""
            from .flow import flow_state
            role_map: dict[str, str] = {}
            configured: dict[str, str] = {}
            try:
                reg = ModelRegistry.load(config_path)
                for a in reg.agents.values():
                    role = a.role.value.lower()
                    role_map[a.id] = role
                    configured.setdefault(role, a.model)
            except Exception:  # noqa: BLE001 - a broken config only loses the model labels
                role_map, configured = {}, {}
            return self._send(200, flow_state(db_path, (q.get("project") or [None])[0] or None,
                                              role_map=role_map, configured=configured))

        def _calls(self, route: str, q: dict):
            """Model call log: list (no full texts) or one call with its input and output."""
            import sqlite3

            from .db import Database
            from .repository import TaskRepository
            if db_path is None or not Path(db_path).exists():
                return self._send(200, {"calls": []})
            repo = TaskRepository(Database(Path(db_path)))
            try:
                if route == "/api/calls":
                    return self._send(200, {"calls": repo.model_calls(
                        (q.get("project") or [None])[0] or None,
                        (q.get("task") or [None])[0] or None,
                        since=(q.get("since") or [None])[0] or None,
                        until=(q.get("until") or [None])[0] or None,
                        run_id=(q.get("run") or [None])[0] or None)})
                tail = route.rsplit("/", 1)[-1]
                call = repo.model_call(int(tail)) if tail.isdigit() else None
            except sqlite3.OperationalError:  # database from before v0.7: no call log yet
                return self._send(200, {"calls": []})
            if call is None:
                return self._send(404, {"error": "没有这条记录"})
            return self._send(200, call)

        def do_POST(self):
            if not self._authorized() or self.headers.get("X-Token") is None:
                # Read the body before replying: closing with unread bytes turns the
                # 403 into a connection reset, so the page shows a network error.
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    if 0 < n <= 1_000_000:
                        self.rfile.read(n)
                except (ValueError, OSError):
                    pass
                return self._send(403, {"error": "forbidden"})
            route = urlparse(self.path).path
            try:
                body = self._body()
                if route == "/api/jobs":
                    job = jobs.start(body.get("kind", ""), body.get("args") or {})
                    _git_cache_clear()
                    return self._send(200, job.view())
                if route.startswith("/api/jobs/") and route.endswith("/stop"):
                    return self._send(200, jobs.stop(route.split("/")[3]).view())
                if route == "/api/pick-folder":
                    return self._send(200, {"path": pick_folder()})
                if route == "/api/prune":
                    if db_path is None or not Path(db_path).exists():
                        return self._send(404, {"error": "数据库还没初始化"})
                    from .db import Database
                    from .repository import TaskRepository
                    days = int(body.get("days", 30))
                    if days < 0:
                        return self._send(400, {"error": "天数不能为负"})
                    repo = TaskRepository(Database(Path(db_path)))
                    calls = repo.prune_calls(days)
                    history = repo.prune_history(days)
                    return self._send(200, {"days": days, "calls": calls, **history})
                if route == "/api/shutdown":
                    if jobs.running() and not body.get("force"):
                        return self._send(409, {"error": "还有操作在进行",
                                                "running": len(jobs.running())})
                    # Reply first: stopping jobs can take seconds, and the page
                    # must not wait for it. The caller of serve_forever() (desktop
                    # main / serve) stops the jobs after the server exits.
                    self._send(200, {"ok": True})

                    def shutdown() -> None:
                        if on_shutdown is not None:
                            try:
                                on_shutdown()
                            except Exception as exc:  # noqa: BLE001 - closing the window is best-effort
                                print(f"shutdown callback failed: {exc}", file=sys.stderr)
                        self.server.shutdown()

                    threading.Thread(target=shutdown, daemon=True).start()
                    return
                if route == "/api/validate":
                    errors, warnings = check(body["config"])
                    return self._send(200, {"errors": errors, "warnings": warnings})
                if route == "/api/save":
                    backup = save(config_path, body["config"], bool(body.get("backup", True)))
                    _git_cache_clear()
                    return self._send(200, {**state(config_path),
                                            "backup": str(backup) if backup else None})
                if route == "/api/test":
                    return self._send(200, test_model(body["config"], body["model"],
                                                      body.get("reasoning", "low")))
                if route == "/api/key":
                    if body.get("delete"):
                        delete_secret(body["name"])
                    else:
                        set_secret(body["name"], body["value"])
                    _git_cache_clear()
                    st = state(config_path)
                    if isinstance(body.get("config"), dict):
                        # A provider added on the page but not saved yet still gets its status.
                        st["keys"] = {**st["keys"], **key_status(body["config"])}
                    return self._send(200, st)
                return self._send(404, {"error": "not found"})
            except JobError as exc:
                return self._send(409, {"error": str(exc)})
            except (ValueError, KeyError) as exc:
                return self._send(400, {"error": str(exc)})

    return Handler


def start_server(config_path: Path, port: int = 8765, db_path: Path | None = None,
                 on_shutdown=None):
    """Bind the local page and return (server, url, jobs) without blocking.

    The caller runs ``server.serve_forever()`` (in a thread for the desktop app) and
    calls ``stop_server`` when done.
    """
    from .jobs import JobManager
    from .obs import setup_logging

    setup_logging()
    if db_path is not None and Path(db_path).exists():
        # Startup: reclaim tasks whose worker process is gone (app quit/crash/stopped
        # run) so they show READY at once instead of "开发中" until the lease expires.
        from .db import Database
        from .repository import TaskRepository
        try:
            repo = TaskRepository(Database(Path(db_path)))
            repo.recover_expired_leases()
            repo.close_orphan_runs()
            try:
                retention_days = int(os.getenv("AI_DEV_TEAM_CALL_RETENTION_DAYS", "30"))
            except ValueError:
                retention_days = 30
            try:
                history_days = int(os.getenv(
                    "AI_DEV_TEAM_HISTORY_RETENTION_DAYS", str(retention_days)))
            except ValueError:
                history_days = retention_days
            repo.prune_calls(retention_days)
            repo.prune_history(history_days)
            # A restart means no in-process call can still be running.  Close those
            # rows now instead of leaving "thinking" on screen until they age out.
            repo.stale_running_calls()
        except Exception as exc:  # noqa: BLE001 - a recovery problem must not block the page
            print(f"lease recovery skipped: {exc}", file=sys.stderr)

    token = pysecrets.token_urlsafe(24)
    jobs = JobManager(db_path=db_path, on_finish=_git_cache_clear)
    hub = EventHub(db_path)
    hub.start()
    handler = make_handler(config_path, token, db_path, jobs, on_shutdown=on_shutdown, hub=hub)
    server = None
    for candidate in [port, *range(port + 1, port + 11)] if port else [0]:
        try:
            server = ThreadingHTTPServer(("127.0.0.1", candidate), handler)
            break
        except OSError:
            continue
    if server is None:
        hub.close()
        raise SystemExit(f"ports {port}-{port + 10} are all in use")
    server.event_hub = hub
    url = f"http://127.0.0.1:{server.server_port}/?token={token}"
    return server, url, jobs


def stop_server(server, jobs) -> None:
    hub = getattr(server, "event_hub", None)
    if hub is not None:
        hub.close()
    jobs.stop_all()
    server.shutdown()
    server.server_close()


def serve(config_path: Path, port: int = 8765, open_browser: bool = True,
          db_path: Path | None = None, url_file: Path | None = None) -> None:
    server, url, jobs = start_server(config_path, port, db_path)
    print(f"AI Dev Team: {url}\nCtrl+C to stop.", flush=True)
    if url_file:
        url_file.parent.mkdir(parents=True, exist_ok=True)
        url_file.write_text(url, encoding="utf-8")
        os.chmod(url_file, 0o600)
    if open_browser:
        import webbrowser
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        jobs.stop_all()
        server.server_close()
        if url_file and url_file.exists():
            url_file.unlink()
