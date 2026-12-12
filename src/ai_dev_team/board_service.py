"""Board overview, run-scoped dashboard aggregation, git snapshots, and OS helpers."""
from __future__ import annotations

import re
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from .config_service import load_raw

RUN_KINDS = ("plan", "run")

_GIT_CACHE: dict[tuple, tuple[float, dict]] = {}
_GIT_CACHE_LOCK = threading.Lock()
GIT_CACHE_TTL_S = 10.0

_PROBLEMS_CACHE: dict[tuple, tuple[float, list[str]]] = {}
_PROBLEMS_LOCK = threading.Lock()
PROBLEMS_TTL_S = 10.0


def _git_cache_clear() -> None:
    with _GIT_CACHE_LOCK:
        _GIT_CACHE.clear()
    with _PROBLEMS_LOCK:
        _PROBLEMS_CACHE.clear()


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


def _with_agent_names(snap: dict, agent_names: dict | None) -> dict:
    """Attach each task's executor display name (config name for its agent id).
    Workers whose agent was deleted from the config keep the bare id."""
    if agent_names:
        for t in snap.get("tasks") or []:
            w = t.get("assigned_worker")
            if w and agent_names.get(w):
                t["assigned_name"] = agent_names[w]
    return snap


def run_dashboard(repo, jobs, project_id: str | None = None,
                  run_id: str | None = None,
                  agent_names: dict | None = None) -> dict:
    """A board scoped to one durable plan/run."""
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
        return _with_agent_names(snap, agent_names)

    run_project = selected.get("project") or project_id
    record = repo.run(selected["id"]) if selected.get("persisted") else None
    window = None
    if record is not None:
        ids = set(record.get("task_ids") or [])
        snap = repo.dashboard(run_project, task_ids=sorted(ids), run_id=selected["id"])
    else:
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
    return _with_agent_names(snap, agent_names)


def _acceptance(repo, project: dict, repo_ok: bool) -> dict:
    from .acceptance import state as acceptance_state
    from .worktrees import GitError, WorktreeManager

    wt = None
    if repo_ok:
        try:
            wt = WorktreeManager(Path(project["repo_path"]), project["id"],
                                 project["default_branch"])
        except (GitError, OSError):
            wt = None
    try:
        return acceptance_state(repo, project["id"], wt)
    except Exception as exc:  # noqa: BLE001 - the page must still load
        return {"status": "ERROR", "error": str(exc)}


def _git_snapshot(repo, project: dict, repo_ok: bool) -> dict:
    """Integration log + acceptance state, cached briefly: each read spawns git."""
    ss = sys.modules.get("ai_dev_team.settings_server")
    ttl = getattr(ss, "GIT_CACHE_TTL_S", GIT_CACHE_TTL_S)
    key = (str(getattr(repo.db, "path", "")), project["id"], project["repo_path"],
           project.get("default_branch") or "main")
    now = time.monotonic()
    with _GIT_CACHE_LOCK:
        hit = _GIT_CACHE.get(key)
        if hit is not None and now - hit[0] < ttl:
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


def _cached_problems(config_path: Path, db_path: Path | None) -> list[str]:
    from .config import Settings

    settings = Settings(config_path=config_path,
                        database_path=db_path or Path("data/ai-dev-team.sqlite3"))
    key = (str(config_path), settings.opencode_bin)
    now = time.monotonic()
    with _PROBLEMS_LOCK:
        hit = _PROBLEMS_CACHE.get(key)
        if hit is not None and now - hit[0] < PROBLEMS_TTL_S:
            return hit[1]
    problems = [_cn_problem(p, settings.opencode_bin) for p in settings.config_problems()]
    with _PROBLEMS_LOCK:
        _PROBLEMS_CACHE[key] = (now, problems)
    return problems


def _concurrency_info(raw: dict) -> dict:
    defaults = raw.get("defaults") or {}
    try:
        configured = max(1, int(defaults.get("max_concurrency") or 2))
    except (TypeError, ValueError):
        configured = 2
    devs = [a for a in (raw.get("agents") or {}).values()
            if str((a or {}).get("role", "")).upper() == "DEVELOPER"]
    developers = len(devs)
    provs = raw.get("providers") or {}
    used = {a.get("provider") for a in devs if a and a.get("provider")}
    caps: list[int] = []
    for pname in used:
        cap = (provs.get(pname) or {}).get("max_concurrency")
        try:
            if cap is not None and int(cap) >= 1:
                caps.append(int(cap))
        except (TypeError, ValueError):
            pass
    provider_limit = (sum(caps) if len(caps) == len(used) and caps
                      else min(caps) if caps else None)
    parts = [configured, developers or 1]
    if provider_limit is not None:
        parts.append(provider_limit)
    return {"configured": configured, "developers": developers,
            "provider_limit": provider_limit,
            "effective": max(1, min(parts))}


def overview(config_path: Path, db_path: Path | None, repo=None) -> dict:
    """Projects with task counts + integration status + readiness problems."""
    problems = _cached_problems(config_path, db_path)
    raw = load_raw(config_path)
    probe_ok: bool | None = None
    projects: list[dict] = []
    if db_path is not None and Path(db_path).exists():
        if repo is None:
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
            "concurrency": _concurrency_info(raw)}
