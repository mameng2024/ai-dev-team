"""Local HTTP/SSE server: `ai-dev-team ui` -> http://127.0.0.1:8765/?token=...

- Binds to 127.0.0.1 only; every API call needs the random token printed at startup.
- Config logic lives in ``config_service``; board/git overview lives in ``board_service``.
Stdlib only: no web framework dependency.
"""
from __future__ import annotations

import json
import logging
import os
import secrets as pysecrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .board_service import (
    _GIT_CACHE,
    GIT_CACHE_TTL_S,
    RUN_KINDS,
    _acceptance,
    _cn_problem,
    _git_cache_clear,
    _git_snapshot,
    acceptance_file,
    overview,
    pick_folder,
    run_dashboard,
)
from .config import ModelRegistry
from .config_service import (
    HEADER,
    OPENROUTER_MODELS_URL,
    ZH,
    _catalog_cache,
    _fetch_openrouter,
    _test_failure,
    _vendor,
    build_catalog,
    check,
    diff_config,
    key_status,
    list_backups,
    load_raw,
    model_catalog,
    restore_backup,
    save,
    state,
    test_model,
)
from .event_hub import EventHub
from .secrets import delete_secret, set_secret

log = logging.getLogger(__name__)

__all__ = [
    "GIT_CACHE_TTL_S", "HEADER", "OPENROUTER_MODELS_URL", "RUN_KINDS", "ZH",
    "_GIT_CACHE", "_acceptance", "_catalog_cache", "_cn_problem", "_fetch_openrouter",
    "_git_cache_clear", "_git_snapshot", "_test_failure", "_vendor",
    "acceptance_file", "build_catalog", "check", "diff_config", "key_status",
    "list_backups", "load_raw", "make_handler", "model_catalog", "overview",
    "pick_folder", "restore_backup", "run_dashboard", "save", "serve",
    "start_server", "state", "stop_server", "test_model",
]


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

    jobs = jobs or JobManager(db_path=db_path)
    hub = hub or EventHub(None)
    repo_lock = threading.Lock()
    repo_cache: list = []

    def _repo():
        if db_path is None or not Path(db_path).exists():
            return None
        with repo_lock:
            if not repo_cache:
                from .db import Database
                from .repository import TaskRepository
                repo_cache.append(TaskRepository(Database(Path(db_path))))
            return repo_cache[0]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # quiet
            pass

        def _send(self, code: int, body, ctype="application/json"):
            raw = body if isinstance(body, bytes) else (
                body.encode() if isinstance(body, str) else
                json.dumps(body, ensure_ascii=False).encode())
            self.send_response(code)
            self.send_header("Content-Type", f"{ctype}; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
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
            if route == "/theme.js":
                return self._send(200, theme_js, "application/javascript")
            if route == "/i18n.js":
                return self._send(200, i18n_js, "application/javascript")
            if route in {"/ui.css", "/app.css", "/app.js", "/settings.css", "/settings.js",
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
                return self._send(200, overview(config_path, db_path, repo=_repo()))
            if route == "/api/jobs":
                return self._send(200, {"jobs": jobs.list()})
            if route == "/api/errors":
                from .obs import RING, read_error_log
                merged: list[dict] = []
                seen: set[tuple] = set()
                for row in [*RING.rows, *read_error_log(getattr(jobs, "error_log", None))]:
                    key = (row.get("ts"), row.get("level"), row.get("logger"),
                           row.get("message"), row.get("run_id"))
                    if key not in seen:
                        seen.add(key)
                        merged.append(row)
                merged.sort(key=lambda r: r.get("ts") or "", reverse=True)
                failed = sorted((j for j in jobs.jobs.values() if j.status == "failed"),
                                key=lambda j: j.finished or 0, reverse=True)[:10]
                return self._send(200, {
                    "errors": merged[:50],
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
                self.send_header("Content-Length", str(len(got[0])))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(got[0])
                return None
            if route == "/api/model-catalog":
                return self._send(200, model_catalog())
            if route == "/api/state":
                return self._send(200, state(config_path))
            if route == "/api/router-status":
                from .config_service import load_raw, probe_provider

                name = (q.get("provider") or [""])[0]
                # ?refresh=1 is the card's 重新检测 button: an explicit
                # re-check must fetch fresh, never re-serve a cached failure.
                force = (q.get("refresh") or [""])[0] in ("1", "true")
                return self._send(200, probe_provider(
                    load_raw(config_path), name, force=force))
            if route == "/api/provider-models":
                from .config_service import load_raw, provider_models

                name = (q.get("provider") or [""])[0]
                executor = (q.get("executor") or [""])[0] or None
                return self._send(200, provider_models(
                    load_raw(config_path), name, executor=executor))
            if route == "/api/executor-providers":
                from .config_service import executor_providers

                executor = (q.get("executor") or [""])[0]
                return self._send(200, executor_providers(executor))
            if route == "/api/executors":
                from .config import Settings
                from .executors.registry import list_executors

                _st = Settings.load()
                return self._send(200, {"executors": list_executors(
                    _st.opencode_bin, _st.omp_bin)})
            if route == "/api/opencode-config":
                from .config_service import load_raw, opencode_config_status

                return self._send(200, opencode_config_status(load_raw(config_path)))
            if route == "/api/backups":
                return self._send(200, {"backups": list_backups(config_path)})
            if route == "/dashboard":
                return self._send(200, board, "text/html")
            if route == "/api/dashboard":
                repo = _repo()
                if repo is None:
                    return self._send(200, {"projects": [], "tasks": [], "counts": {},
                                            "events": [], "usage": [], "active": [],
                                            "runs": [], "run": None,
                                            "note": "database not initialised (ai-dev-team init)"})
                project = (q.get("project") or [None])[0] or None
                run_id = (q.get("run") or [None])[0] or None
                try:
                    reg = ModelRegistry.load(config_path)
                    names = {a.id: a.name for a in reg.agents.values() if a.name}
                except Exception:  # noqa: BLE001 - names are cosmetic
                    names = {}
                snap = run_dashboard(repo, jobs, project, run_id, agent_names=names)
                try:  # per-task estimated cost, priced at display time
                    from .pricing import call_cost

                    overrides = self._price_overrides()
                    auto = self._auto_prices()
                    totals: dict[str, float] = {}
                    rows = repo.usage_by_task([t["id"] for t in snap.get("tasks", [])])
                    for row in rows:
                        c = call_cost(row["model"], row["input_tokens"],
                                      row["output_tokens"], overrides, auto)
                        if c is not None:
                            totals[row["task_id"]] = totals.get(row["task_id"], 0.0) + c
                    for t in snap.get("tasks", []):
                        if t["id"] in totals:
                            t["cost_usd"] = round(totals[t["id"]], 4)
                except Exception:  # noqa: BLE001, S110 - costs are cosmetic
                    pass
                return self._send(200, snap)
            if route == "/api/timeline":
                repo = _repo()
                pid = (q.get("project") or [""])[0]
                if repo is None or not pid:
                    return self._send(200, {"items": []})
                return self._send(200, {"items": repo.recent_events(pid)})
            if route == "/api/task/detail":
                return self._task_detail(q)
            if route == "/api/about":
                from . import __version__
                from .secrets import home_dir

                return self._send(200, {
                    "version": __version__,
                    "config_path": str(config_path),
                    "db_path": str(db_path),
                    "data_dir": str(home_dir())})
            if route == "/api/calls" or route.startswith("/api/calls/"):
                return self._calls(route, q)
            if route == "/api/plan/draft":
                repo = _repo()
                pid = (q.get("project") or [""])[0]
                d = repo.plan_draft(pid) if repo is not None and pid else None
                if d is None:
                    return self._send(200, {"draft": None})
                return self._send(200, {"draft": {
                    "request": d["request"], "created_at": d["created_at"],
                    "summary": (d["plan"] or {}).get("summary", ""),
                    "tasks": [{"id": s["id"], "title": s["title"],
                               "dependencies": s.get("dependencies", []),
                               "priority": s.get("priority", 5)} for s in d["specs"]]}})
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
                if raw_last:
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
                    eid = int(item.get("id") or 0)
                    if eid > 0:
                        if eid <= sent:
                            continue
                        sent = eid
                    self._sse(item)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                hub.unsubscribe(sub)

        def _sse(self, event: dict):
            data = json.dumps(event, ensure_ascii=False)
            eid = int(event.get("id") or 0)
            head = f"id: {eid}\n" if eid > 0 else ""
            self.wfile.write(f"{head}event: change\ndata: {data}\n\n".encode())
            self.wfile.flush()

        def _integration_diff(self, project_id: str):
            """Diff of the integration branch against main, for step ④."""
            repo = _repo()
            if repo is None:
                return self._send(404, {"error": "数据库还没初始化"})
            from .worktrees import GitError, WorktreeManager
            proj = repo.get_project(project_id)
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
            effort: dict[str, str] = {}
            roster: list[dict] = []
            try:
                reg = ModelRegistry.load(config_path)
                for a in reg.agents.values():
                    role = a.role.value.lower()
                    role_map[a.id] = role
                    configured.setdefault(role, a.model)
                    effort.setdefault(role, a.reasoning)
                    if role == "developer":
                        roster.append({"id": a.id, "name": a.name,
                                       "provider": a.provider, "model": a.model,
                                       "executor": a.executor,
                                       "reasoning": a.reasoning})
            except Exception:  # noqa: BLE001 - a broken config only loses the model labels
                role_map, configured, roster = {}, {}, []
            state = flow_state(db_path, (q.get("project") or [None])[0] or None,
                               role_map=role_map, configured=configured,
                               developers=roster)
            state["effort"] = effort
            # The board's roles[].model is the last model actually run, which
            # goes stale when the config changes; the vendor-availability
            # gating needs the currently configured model per role, so echo
            # the map the flow layer already computed (same payload, no new
            # endpoint).
            state["configured"] = configured
            try:  # display-time cost rollup for the flow header (estimates)
                from .pricing import call_cost

                repo = _repo()
                if repo is not None:
                    overrides = self._price_overrides()
                    auto = self._auto_prices()
                    usd, priced, calls, tin, tout = 0.0, 0, 0, 0, 0
                    for row in repo.usage_by_model((q.get("project") or [None])[0] or None):
                        calls += row["calls"] or 0
                        tin += row["input_tokens"] or 0
                        tout += row["output_tokens"] or 0
                        c = call_cost(row["model"], row["input_tokens"],
                                      row["output_tokens"], overrides, auto)
                        if c is not None:
                            usd += c
                            priced += row["calls"] or 0
                    state["cost"] = {"usd": round(usd, 4), "calls": calls,
                                      "priced_calls": priced,
                                      "input_tokens": tin, "output_tokens": tout}
                    # Per-role / per-Developer run cost, priced from the same
                    # parts the flow layer aggregated (R1: cost on the card).
                    overrides2 = self._price_overrides()
                    auto2 = self._auto_prices()
                    holders = list(state.get("roles", {}).values()) + \
                        list(state.get("developers") or [])
                    for h in holders:
                        u = h.get("usage")
                        if not u:
                            continue
                        tot, any_priced = 0.0, False
                        for part in u.get("run_parts") or []:
                            c = call_cost(part["model"], part["input_tokens"],
                                          part["output_tokens"], overrides2, auto2)
                            if c is not None:
                                tot += c
                                any_priced = True
                        u["run_cost_usd"] = round(tot, 4) if any_priced else None
                        u.pop("run_parts", None)
            except Exception:  # noqa: BLE001, S110 - the header figure is cosmetic
                pass
            return self._send(200, state)

        def _task_detail(self, q: dict):
            """Attempts, checkpoints (worktree commits) and queued notes for one task."""
            repo = _repo()
            tid = (q.get("task") or [""])[0]
            if repo is None or not tid:
                return self._send(404, {"error": "没有这个任务"})
            try:
                task = repo.get_task(tid)
            except KeyError:
                return self._send(404, {"error": "没有这个任务"})
            from datetime import datetime

            def _secs(a, b):
                try:
                    return int((datetime.fromisoformat(b)
                                - datetime.fromisoformat(a)).total_seconds())
                except (TypeError, ValueError):
                    return None

            attempts, checkpoints, attempt = [], [], None
            with repo.db.connect() as conn:
                arows = [dict(r) for r in conn.execute(
                    """SELECT a.*, (SELECT e.model_id FROM executions e
                       WHERE e.attempt_id=a.id ORDER BY e.started_at DESC,
                       e.rowid DESC LIMIT 1) AS model
                       FROM task_attempts a WHERE a.task_id=? ORDER BY a.attempt_no""",
                    (tid,))]
            for a in arows:
                attempts.append({
                    "no": a["attempt_no"], "status": a["status"],
                    "failure_type": a["failure_type"], "model": a["model"],
                    "duration_s": _secs(a["started_at"], a["finished_at"]),
                    "final_commit": (a["final_commit"] or "")[:7] or None,
                    "created_at": a["created_at"]})
                attempt = a
            if attempt is not None and attempt.get("branch_name"):
                try:
                    from pathlib import Path as _P

                    from .worktrees import git as _git

                    proj = repo.get_project(task["project_id"])
                    rng = (f"{attempt['base_commit']}..{attempt['branch_name']}"
                           if attempt.get("base_commit") else attempt["branch_name"])
                    r = _git(_P(proj["repo_path"]), "log",
                             "--format=%H%x1f%h%x1f%s%x1f%ct", "-n", "30", rng,
                             check=False)
                    if r.returncode == 0:
                        for line in r.stdout.splitlines():
                            parts = line.split("\x1f")
                            if len(parts) != 4:
                                continue
                            sha, short, subj, ts = parts
                            checkpoints.append({
                                "sha": sha, "short": short, "subject": subj,
                                "at": int(ts),
                                "final": sha == attempt.get("final_commit")})
                    if attempt.get("base_commit"):
                        checkpoints.append({
                            "sha": attempt["base_commit"],
                            "short": attempt["base_commit"][:7],
                            "subject": "起点（本次尝试开始前）", "at": None,
                            "final": False, "base": True})
                except Exception:  # noqa: BLE001 - checkpoints are best-effort
                    checkpoints = []
            return self._send(200, {
                "task": tid, "status": task["status"],
                "model_override": task.get("model_override"),
                "attempts": attempts, "checkpoints": checkpoints,
                "notes": repo.steering_notes(tid, pending_only=True)})

        def _price_overrides(self) -> dict:
            try:
                reg = ModelRegistry.load(config_path)
                return {k: v.model_dump() for k, v in reg.prices.items()}
            except Exception:  # noqa: BLE001 - pricing is cosmetic
                return {}

        def _auto_prices(self) -> dict:
            """Vendor-reported prices harvested from /models lists so far.

            Empty until some provider probe or model-list fetch returned a
            price — the rollups fall back to the built-in table meanwhile.
            """
            try:
                from .config_service import auto_prices

                return auto_prices()
            except Exception:  # noqa: BLE001 - pricing is cosmetic
                return {}

        def _calls(self, route: str, q: dict):
            """Model call log: list (no full texts) or one call with its input and output."""
            import sqlite3

            from .pricing import call_cost

            repo = _repo()
            if repo is None:
                return self._send(200, {"calls": []})
            overrides = self._price_overrides()
            auto = self._auto_prices()
            try:
                if route == "/api/calls":
                    rows = repo.model_calls(
                        (q.get("project") or [None])[0] or None,
                        (q.get("task") or [None])[0] or None,
                        since=(q.get("since") or [None])[0] or None,
                        until=(q.get("until") or [None])[0] or None,
                        run_id=(q.get("run") or [None])[0] or None)
                    for r in rows:
                        r["cost_usd"] = call_cost(r.get("model"), r.get("input_tokens"),
                                                  r.get("output_tokens"), overrides, auto)
                    return self._send(200, {"calls": rows})
                tail = route.rsplit("/", 1)[-1]
                call = repo.model_call(int(tail)) if tail.isdigit() else None
            except sqlite3.OperationalError:  # database from before v0.7: no call log yet
                return self._send(200, {"calls": []})
            if call is None:
                return self._send(404, {"error": "没有这条记录"})
            call["cost_usd"] = call_cost(call.get("model"), call.get("input_tokens"),
                                         call.get("output_tokens"), overrides, auto)
            # Same human-readable one-liner as the list rows, so the call
            # modal can lead with it instead of the raw traceback (v10.43).
            if call.get("status") in ("FAILED", "ERROR"):
                from .llm_errors import summarize_llm_error

                call["error_summary"] = summarize_llm_error(
                    (call.get("output_text") or "")[:1000], call.get("model"))
            return self._send(200, call)

        def do_POST(self):
            if not self._authorized() or self.headers.get("X-Token") is None:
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
                if route == "/api/task/retry-model":
                    repo = _repo()
                    if repo is None:
                        return self._send(404, {"error": "数据库还没初始化"})
                    from .store.errors import TransitionError

                    model = str(body.get("model") or "").strip()
                    if not model or len(model) > 200:
                        return self._send(400, {"error": "请填写要换的模型"})
                    try:
                        status = repo.retry_task(str(body.get("task") or ""), model)
                    except KeyError:
                        return self._send(404, {"error": "没有这个任务"})
                    except TransitionError as exc:
                        return self._send(400, {"error": str(exc)})
                    _git_cache_clear()
                    return self._send(200, {"status": status, "model": model})
                if route == "/api/task/note":
                    repo = _repo()
                    if repo is None:
                        return self._send(404, {"error": "数据库还没初始化"})
                    text = str(body.get("text") or "").strip()
                    if not 1 <= len(text) <= 2000:
                        return self._send(400, {"error": "指示内容为空或太长"})
                    tid = str(body.get("task") or "")
                    try:
                        repo.get_task(tid)
                    except KeyError:
                        return self._send(404, {"error": "没有这个任务"})
                    repo.add_steering_note(tid, text)
                    return self._send(200, {"queued": len(
                        repo.steering_notes(tid, pending_only=True))})
                if route == "/api/task/reopen":
                    from .store.errors import TransitionError

                    repo = _repo()
                    if repo is None:
                        return self._send(404, {"error": "数据库还没初始化"})
                    tid = str(body.get("task") or "")
                    reason = str(body.get("reason") or "").strip()
                    try:
                        status = repo.reopen_task(tid, reason=reason)
                    except KeyError:
                        return self._send(404, {"error": "没有这个任务"})
                    except (ValueError, TransitionError) as exc:
                        return self._send(400, {"error": str(exc)})
                    return self._send(200, {"status": status.value})
                if route == "/api/task/dispute":
                    # v10.46: rule on a Developer contract dispute from the
                    # issues page 需裁决 section. decision is "support" (the
                    # Developer is right) or "reject" (requeue the task).
                    from .store.errors import TransitionError

                    repo = _repo()
                    if repo is None:
                        return self._send(404, {"error": "数据库还没初始化"})
                    tid = str(body.get("task") or "")
                    decision = str(body.get("decision") or "").strip()
                    try:
                        status = repo.resolve_dispute(tid, decision)
                    except KeyError:
                        return self._send(404, {"error": "没有这个任务"})
                    except (ValueError, TransitionError) as exc:
                        return self._send(400, {"error": str(exc)})
                    return self._send(200, {"status": status.value})
                if route == "/api/task/restore":
                    repo = _repo()
                    if repo is None:
                        return self._send(404, {"error": "数据库还没初始化"})
                    tid = str(body.get("task") or "")
                    sha = str(body.get("sha") or "").strip()
                    try:
                        task = repo.get_task(tid)
                    except KeyError:
                        return self._send(404, {"error": "没有这个任务"})
                    if task["status"] not in ("BLOCKED", "FAILED", "REWORK"):
                        return self._send(400, {
                            "error": "只有阻塞/失败/返工中的任务能恢复检查点"})
                    from pathlib import Path as _P

                    from .worktrees import GitError
                    from .worktrees import git as _git

                    with repo.db.connect() as conn:
                        attempt = conn.execute(
                            "SELECT * FROM task_attempts WHERE task_id=? "
                            "ORDER BY attempt_no DESC LIMIT 1", (tid,)).fetchone()
                    if attempt is None or not attempt["worktree_path"]:
                        return self._send(400, {"error": "这个任务还没有尝试记录"})
                    wt = _P(attempt["worktree_path"])
                    if not wt.exists():
                        return self._send(400, {"error": "任务的 worktree 已不存在"})
                    try:
                        valid = set()
                        rng = (f"{attempt['base_commit']}..{attempt['branch_name']}"
                               if attempt["base_commit"] else attempt["branch_name"])
                        r = _git(wt, "log", "--format=%H", rng, check=False)
                        if r.returncode == 0:
                            valid = set(r.stdout.split())
                        if attempt["base_commit"]:
                            valid.add(attempt["base_commit"])
                        if sha not in valid:
                            return self._send(400, {"error": "这个提交不在该任务的检查点里"})
                        dirty = _git(wt, "status", "--porcelain", check=False)
                        if dirty.returncode == 0 and dirty.stdout.strip():
                            return self._send(400, {
                                "error": "worktree 有未提交的改动，先处理再恢复"})
                        _git(wt, "reset", "--hard", sha)
                    except (GitError, OSError) as exc:
                        return self._send(500, {"error": str(exc)})
                    repo.add_event("TASK_CHECKPOINT_RESTORE",
                                   project_id=task["project_id"], task_id=tid,
                                   sha=sha[:7])
                    _git_cache_clear()
                    return self._send(200, {"restored": sha})
                if route == "/api/plan/discard":
                    repo = _repo()
                    if repo is None:
                        return self._send(404, {"error": "数据库还没初始化"})
                    gone = repo.delete_plan_draft(str(body.get("project") or ""))
                    return self._send(200, {"discarded": gone})
                if route == "/api/plan/approve":
                    repo = _repo()
                    if repo is None:
                        return self._send(404, {"error": "数据库还没初始化"})
                    pid = str(body.get("project") or "")
                    draft = repo.plan_draft(pid)
                    if draft is None:
                        return self._send(404, {"error": "没有待批准的计划草稿"})
                    from pathlib import Path as _P

                    from .domain import TaskSpec
                    from .worktrees import WorktreeManager

                    edits = {t.get("id"): t for t in (body.get("tasks") or [])
                             if isinstance(t, dict) and t.get("id")}
                    kept: list[TaskSpec] = []
                    for raw in draft["specs"]:
                        if edits and raw["id"] not in edits:
                            continue  # removed in the draft editor
                        title = str((edits.get(raw["id"]) or {}).get("title")
                                    or raw["title"]).strip() or raw["title"]
                        kept.append(TaskSpec(**{**raw, "title": title}))
                    if not kept:
                        return self._send(400, {"error": "草稿里没有任务了，先恢复或重新规划"})
                    kept_ids = {s.id for s in kept}
                    for s in kept:
                        s.dependencies = [x for x in s.dependencies if x in kept_ids]
                        s.dependency_types = {k: v for k, v in s.dependency_types.items()
                                              if k in kept_ids}
                    project = repo.get_project(pid)
                    if project is None:
                        return self._send(404, {"error": "项目不存在"})
                    worktrees = WorktreeManager(_P(project["repo_path"]), pid,
                                                project.get("default_branch") or "main")
                    try:
                        # One transaction: a rejected save (running execution or live
                        # model call) must not leave PENDING tasks no plan owns.
                        repo.save_plan(pid, draft["request"], draft["plan"],
                                       [s.id for s in kept],
                                       contract=draft["contract"] or None,
                                       worktrees=worktrees, specs=kept)
                        promoted = repo.promote_ready(pid)
                    except Exception as exc:  # noqa: BLE001 - surface the reason
                        return self._send(400, {"error": str(exc)})
                    repo.delete_plan_draft(pid)
                    _git_cache_clear()
                    return self._send(200, {"saved": len(kept), "ready": len(promoted)})
                if route == "/api/prune":
                    repo = _repo()
                    if repo is None:
                        return self._send(404, {"error": "数据库还没初始化"})
                    days = int(body.get("days", 30))
                    if days < 0:
                        return self._send(400, {"error": "天数不能为负"})
                    calls = repo.prune_calls(days)
                    history = repo.prune_history(days)
                    # Attempt evidence rides along on this same cleanup, on
                    # this same clock: tasks closed more than `days` ago
                    # lose their attempt branches/worktrees (database rows
                    # stay). days <= 0 disables the whole cleanup, attempts
                    # included. Best effort — it logs its own failures and
                    # never fails this request.
                    attempts = _prune_attempt_evidence(repo, days)
                    return self._send(200, {"days": days, "calls": calls,
                                            **history,
                                            "attempts_pruned": len(attempts)})
                if route == "/api/shutdown":
                    if jobs.running() and not body.get("force"):
                        return self._send(409, {"error": "还有操作在进行",
                                                "running": len(jobs.running())})
                    self._send(200, {"ok": True})

                    def shutdown() -> None:
                        if on_shutdown is not None:
                            try:
                                on_shutdown()
                            except Exception as exc:  # noqa: BLE001
                                print(f"shutdown callback failed: {exc}", file=sys.stderr)
                        self.server.shutdown()

                    threading.Thread(target=shutdown, daemon=True).start()
                    return
                if route == "/api/validate":
                    errors, warnings = check(body["config"])
                    return self._send(200, {"errors": errors, "warnings": warnings})
                if route == "/api/opencode-config":
                    from .config_service import write_opencode_provider

                    return self._send(200, write_opencode_provider(
                        body["config"], str(body.get("provider") or "")))
                if route == "/api/diff":
                    return self._send(200, {"diff": diff_config(config_path, body["config"])})
                if route == "/api/restore":
                    res = restore_backup(config_path, str(body.get("name") or ""))
                    _git_cache_clear()
                    return self._send(200, res)
                if route == "/api/save":
                    backup = save(config_path, body["config"], bool(body.get("backup", True)))
                    _git_cache_clear()
                    return self._send(200, {**state(config_path),
                                            "backup": str(backup) if backup else None})
                if route == "/api/test":
                    return self._send(200, test_model(body["config"], body["model"],
                                                      body.get("reasoning", "low")))
                if route == "/api/test-executor":
                    from .config_service import test_executor_model

                    return self._send(200, test_executor_model(
                        body["config"], body["executor"], body["model"]))
                if route == "/api/key":
                    if body.get("delete"):
                        delete_secret(body["name"])
                    else:
                        set_secret(body["name"], body["value"])
                    _git_cache_clear()
                    st = state(config_path)
                    if isinstance(body.get("config"), dict):
                        st["keys"] = {**st["keys"], **key_status(body["config"])}
                    return self._send(200, st)
                return self._send(404, {"error": "not found"})
            except JobError as exc:
                return self._send(409, {"error": str(exc)})
            except (ValueError, KeyError) as exc:
                return self._send(400, {"error": str(exc)})

    return Handler


# Job kinds whose success can leave a project waiting for its Manager check.
_AUTO_ACCEPTANCE_KINDS = {"run", "merge", "review", "reverify"}


def _start_acceptance_if_needed(jobs, project_id, db_path) -> bool:
    """Start the Manager acceptance job iff the project sits in
    NEEDS_MANAGER_CHECK. Shared by the job-completion trigger and the
    startup sweep; best effort, never raises."""
    try:
        if not project_id or db_path is None or not Path(db_path).exists():
            return False
        from .acceptance import state as acceptance_state
        from .db import Database
        from .repository import TaskRepository
        from .worktrees import GitError, WorktreeManager

        repo = TaskRepository(Database(Path(db_path)))
        proj = repo.get_project(project_id)
        if proj is None:
            return False
        wt = None
        try:
            wt = WorktreeManager(Path(proj["repo_path"]), proj["id"],
                                 proj["default_branch"])
        except (GitError, OSError):
            wt = None
        if acceptance_state(repo, project_id, wt).get("status") != "NEEDS_MANAGER_CHECK":
            return False
        # Do not auto-start a check that is certain to refuse: without a
        # full-suite report covering the current integration HEAD, acceptance
        # fails with stale evidence every time, and the sweep + completion
        # hook would pile up identical failures (the ×10 CRASH rows). The
        # manual button stays as fallback and still fails loudly with the
        # reason; a probe error fails open to the old behaviour.
        try:
            from .acceptance import covering_report

            if covering_report(repo, project_id, wt) is None:
                log.info("skip auto acceptance for project %s: "
                         "no covering test report", project_id)
                return False
        except Exception:  # a broken probe must not block the check
            log.warning("covering-report probe failed for project %s",
                        project_id, exc_info=True)
        jobs.start("acceptance", {"project": project_id})
        return True
    except Exception:  # the trigger must never break job completion
        log.warning("auto acceptance trigger failed for project %s",
                    project_id, exc_info=True)
        return False


def _maybe_start_acceptance(jobs, job, db_path) -> bool:
    """Auto-start the Manager acceptance after a job that can complete a plan.

    The user should only ever make the final human decision; requiring a click
    to *run* the Manager check first was pure friction. Fires only when the
    acceptance state is NEEDS_MANAGER_CHECK, so a stale or missing check is
    (re)done and an existing fresh one is never repeated. The acceptance job
    itself is not in the trigger set, so this cannot self-loop. Best effort:
    any failure is logged and swallowed — the manual button stays as fallback.
    Returns True when an acceptance job was started.
    """
    if (job.kind not in _AUTO_ACCEPTANCE_KINDS or job.status != "succeeded"
            or not job.project):
        return False
    return _start_acceptance_if_needed(jobs, job.project, db_path)


def _sweep_pending_acceptance(jobs, db_path) -> None:
    """Startup sweep: a plan whose last job finished just before the app was
    closed sits in NEEDS_MANAGER_CHECK forever, because the auto-start hook
    only fires on job completion. The UI copy promises the check "将自动
    进行" — this sweep (run once, shortly after startup) makes that true
    across restarts too. Best effort; the manual button stays as fallback."""
    try:
        if db_path is None or not Path(db_path).exists():
            return
        from .db import Database
        from .repository import TaskRepository

        repo = TaskRepository(Database(Path(db_path)))
        for p in repo.dashboard().get("projects", []):
            _start_acceptance_if_needed(jobs, p["id"], db_path)
    except Exception:  # a sweep problem must not block startup
        log.warning("pending acceptance sweep failed", exc_info=True)


def _prune_attempt_evidence(repo, days: int) -> list[str]:
    """The attempt-evidence half of the history cleanup, over all projects:
    delete the attempt branches and worktrees of tasks closed more than
    ``days`` ago — the same ``days`` the caller prunes history rows with.
    Database records are kept. Best effort throughout — any failure is
    logged and never reaches the caller (a cleanup problem must not fail
    the history cleanup or block startup)."""
    pruned: list[str] = []
    try:
        if days <= 0:
            return pruned
        from .retention import prune_expired_attempts
        from .worktrees import GitError, WorktreeManager

        for p in repo.dashboard().get("projects", []):
            try:
                wt = WorktreeManager(Path(p["repo_path"]), p["id"],
                                     p["default_branch"])
            except (GitError, OSError):
                continue  # project repo gone or not a git checkout: skip it
            pruned.extend(prune_expired_attempts(repo, wt, days=days))
    except Exception:  # a sweep problem must not block the history cleanup
        log.warning("attempt evidence cleanup failed", exc_info=True)
    return pruned


def start_server(config_path: Path, port: int = 8765, db_path: Path | None = None,
                 on_shutdown=None):
    """Bind the local page and return (server, url, jobs) without blocking."""
    from .jobs import JobManager
    from .obs import setup_logging

    setup_logging()
    if db_path is not None and Path(db_path).exists():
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
            # Attempt evidence rides along on the startup history cleanup,
            # on the history clock: tasks closed more than history_days ago
            # lose their attempt branches/worktrees (database rows stay).
            _prune_attempt_evidence(repo, history_days)
            repo.stale_running_calls()
        except Exception as exc:  # noqa: BLE001 - a recovery problem must not block the page
            print(f"lease recovery skipped: {exc}", file=sys.stderr)

    token = pysecrets.token_urlsafe(24)
    hub = EventHub(db_path)
    hub.start()

    def _job_finished() -> None:
        _git_cache_clear()
        hub.publish({"id": 0, "project_id": None, "task_id": None,
                     "event_type": "JOB_FINISHED", "created_at": "", "payload": {}})

    def _auto_acceptance(job) -> None:
        # `jobs` is bound by the JobManager construction below; this closure is
        # only invoked from pump threads once jobs exist (late binding).
        _maybe_start_acceptance(jobs, job, db_path)

    jobs = JobManager(db_path=db_path, on_finish=_job_finished,
                      on_job_done=_auto_acceptance)
    # Restart recovery for the acceptance promise (see _sweep_pending_acceptance):
    # deferred a moment so server startup is never slowed by git work.
    threading.Thread(target=lambda: (time.sleep(1.5),
                                     _sweep_pending_acceptance(jobs, db_path)),
                     daemon=True).start()
    handler = make_handler(config_path, token, db_path, jobs, on_shutdown=on_shutdown, hub=hub)
    server = None
    for candidate in [port, *range(port + 1, port + 11)] if port else [0]:
        try:
            server = ThreadingHTTPServer(("127.0.0.1", candidate), handler)
            server.daemon_threads = True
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
