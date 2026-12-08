import asyncio
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
from pathlib import Path

import typer
from rich import print
from rich.table import Table

from .config import Settings
from .db import Database
from .domain import TaskStatus
from .repository import TaskRepository

app = typer.Typer(no_args_is_help=True, help="AI Dev Team orchestrator")


def _repo(settings: Settings | None = None) -> tuple[Settings, TaskRepository]:
    settings = settings or Settings.load()
    db = Database(settings.database_path)
    db.initialize()
    # Background jobs export the id of the run that started them; every write this
    # process makes is then attached to that run instead of a time window.
    return settings, TaskRepository(db, run_id=os.getenv("AI_DEV_TEAM_RUN_ID") or None)


@app.command()
def init():
    """Create/upgrade the SQLite database and register agents from config/agents.yaml."""
    settings, repo = _repo()
    reg = settings.registry()
    for agent in reg.agents.values():
        repo.register_agent(agent.id, agent.role.value, agent.model)
    print(f"[green]Initialized[/green] database: {settings.database_path.resolve()}")
    print(f"Registered {len(reg.agents)} agents from {settings.config_path}.")
    problems = settings.config_problems()
    if problems:
        print("[yellow]Not ready for real model calls yet:[/yellow]")
        for p in problems:
            print(f"  - {p}")


@app.command("use-preset")
def use_preset(name: str = typer.Argument(..., help="Preset name, e.g. openrouter")):
    """Replace the active agents.yaml with a built-in preset (old file kept as .bak)."""
    from importlib.resources import files
    src = files("ai_dev_team").joinpath("presets", f"{name}.yaml")
    if not src.is_file():
        avail = sorted(p.name[:-5] for p in files("ai_dev_team").joinpath("presets").iterdir()
                       if p.name.endswith(".yaml"))
        print(f"[red]No preset '{name}'.[/red] Available: {', '.join(avail)}")
        raise typer.Exit(1)
    settings = Settings.load()
    dest = settings.config_path
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        shutil.copy2(dest, dest.with_suffix(".yaml.bak"))
    dest.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    print(f"[green]Preset '{name}' written to[/green] {dest}")
    for p in settings.config_problems():
        print(f"  - {p}")


@app.command()
def status():
    """Show database counts and task status breakdown."""
    _, repo = _repo()
    counts = repo.db.counts()
    table = Table(title="AI Dev Team")
    table.add_column("Resource")
    table.add_column("Count", justify="right")
    for key, value in counts.items():
        table.add_row(key, str(value))
    by_status: dict[str, int] = {}
    for t in repo.list_tasks():
        by_status[t["status"]] = by_status.get(t["status"], 0) + 1
    for s, n in sorted(by_status.items()):
        table.add_row(f"tasks.{s}", str(n))
    print(table)


def db_now_minus(days: int) -> str:
    """UTC timestamp string ``days`` days ago, in SQLite's own format."""
    import sqlite3

    with sqlite3.connect(":memory:") as conn:
        return conn.execute("SELECT datetime('now', ?)",
                            (f"-{int(days)} days",)).fetchone()[0]


SECRET_RE = re.compile(
    r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{12,}|"
    r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|"
    r"\bAIza[0-9A-Za-z_-]{20,}|"
    r"\bxox[baprs]-[A-Za-z0-9-]{10,}")


def redact_secrets(row: dict) -> dict:
    """Mask key-shaped strings; exports get pasted into issues and chats."""
    out = {}
    for key, value in row.items():
        if isinstance(value, str):
            out[key] = SECRET_RE.sub(lambda m: m.group(0)[:4] + "…REDACTED", value)
        else:
            out[key] = value
    return out


@app.command("export-calls")
def export_calls(out: Path = typer.Argument(..., help="输出文件；- 表示 stdout"),
                 project: str = typer.Option(None, help="只导出这个项目"),
                 task: str = typer.Option(None, help="只导出这个任务"),
                 run: str = typer.Option(None, help="只导出这次运行"),
                 days: int = typer.Option(0, min=0, help="只导出最近 N 天；0 表示全部"),
                 full_text: bool = typer.Option(False, "--full-text/--no-full-text",
                                                help="包含完整输入/输出正文（可能很大）"),
                 redact: bool = typer.Option(True, "--redact/--no-redact",
                                             help="遮蔽疑似 API Key 的字符串")):
    """Export model calls as JSON Lines (one object per line), for backup or sharing."""
    _, repo = _repo()
    since = None
    if days > 0:
        since = db_now_minus(days)
    rows = repo.export_calls(project_id=project, task_id=task, run_id=run,
                             since=since, full_text=full_text)
    if redact:
        rows = [redact_secrets(row) for row in rows]
    lines = [json.dumps(row, ensure_ascii=False) for row in rows]
    if str(out) == "-":
        for line in lines:
            print(line)
    else:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
        print(f"[green]Exported[/green] {len(lines)} call(s) to {out.resolve()}")
        if not full_text:
            print("Only previews were written; add --full-text for the full bodies.")


@app.command("prune-calls")
def prune_calls(days: int = typer.Option(30, min=0, help="保留天数；0 表示不删除")):
    """Delete model call bodies older than N days (default 30; 0 keeps all)."""
    _, repo = _repo()
    if days <= 0:
        print("Retention disabled; nothing deleted.")
        return
    n = repo.prune_calls(days)
    print(f"Deleted {n} model call(s) older than {days} day(s).")


@app.command("prune-history")
def prune_history(days: int = typer.Option(30, min=0, help="保留天数；0 表示不删除")):
    """Delete old events and model-usage rows (default 30 days; 0 keeps all)."""
    _, repo = _repo()
    if days <= 0:
        print("Retention disabled; nothing deleted.")
        return
    counts = repo.prune_history(days)
    print(f"Deleted {counts['events']} event(s) and {counts['model_usage']} usage row(s) "
          f"older than {days} day(s).")


@app.command()
def agents():
    """List agents with model, fallbacks and whether their API key is present."""
    settings = Settings.load()
    reg = settings.registry()
    table = Table(title="Agent Registry")
    for col in ("ID", "Role", "Model", "Fallbacks", "Reasoning", "Key"):
        table.add_column(col)
    for a in reg.agents.values():
        # A provider the app does not configure (a CLI executor's own
        # namespace, e.g. `opencode`) has no app-side key to report.
        p = reg.providers.get(a.provider)
        key = "—" if p is None else ("[green]set[/green]" if p.api_key() is not None else "[red]missing[/red]")
        table.add_row(a.id, a.role.value, a.model, ", ".join(a.fallbacks) or "-",
                      a.reasoning, key)
    print(table)


@app.command("config-check")
def config_check():
    """Validate config, API key env vars and the OpenCode binary (no model is called)."""
    settings = Settings.load()
    problems = settings.config_problems()
    oc = shutil.which(settings.opencode_bin)
    if oc:
        try:
            ver = subprocess.run([oc, "--version"], check=False, capture_output=True, text=True,
                                 timeout=15).stdout.strip()
            print(f"OpenCode: {oc} ({ver or 'version unknown'})")
        except Exception as exc:  # noqa: BLE001
            print(f"OpenCode found at {oc} but --version failed: {exc}")
    if problems:
        from .settings_server import _cn_problem
        print("[red]Problems / 还缺：[/red]")
        for p in problems:
            print(f"  - {p}")
            cn = _cn_problem(p, settings.opencode_bin)
            if cn != p:
                print(f"    {cn}")
        raise typer.Exit(1)
    print("[green]Config OK[/green]")


@app.command("project-add")
def project_add(project_id: str, repo_path: Path, name: str = "", branch: str = "main"):
    """Register a Git repository as a project (nothing in it is modified)."""
    _, repo = _repo()
    repo_path = repo_path.expanduser().resolve()
    if not (repo_path / ".git").exists():
        raise typer.BadParameter(f"{repo_path} is not a Git repository")
    existing = repo.get_project(project_id)
    if existing is not None:
        if Path(existing["repo_path"]) == repo_path:
            print(f"[yellow]项目 {project_id} 已经添加过了（{repo_path}），无需再加。"
                  f"直接在项目列表里选它即可。[/yellow]")
            return
        raise typer.BadParameter(
            f"项目 ID {project_id} 已被占用，对应的是 {existing['repo_path']}。"
            f"请换一个项目 ID。 (project id already exists)")
    repo.create_project(project_id, name or project_id, str(repo_path), branch)
    print(f"[green]Project added[/green] {project_id} -> {repo_path}")


@app.command()
def plan(project_id: str, request: str,
         save: bool = typer.Option(True, help="Save the task DAG to SQLite"),
         draft: bool = typer.Option(False, help="Save as an editable draft for approval instead of tasks"),
         context_file: Path | None = typer.Option(None, help="Extra project context")):
    """Manager plans, Architect builds a validated task DAG (calls cloud models)."""
    ctx = context_file.read_text(encoding="utf-8") if context_file else ""
    _plan(project_id, request, save, ctx, draft=draft)


def _plan(project_id: str, request: str, save: bool, ctx: str = "", draft: bool = False) -> None:
    from .agents.planning import Planner, to_task_specs
    from .llm import LiteLLMClient
    from .worktrees import WorktreeManager

    settings, repo = _repo()
    project = repo.get_project(project_id)
    if project is None:
        raise typer.BadParameter(f"unknown project {project_id}; run project-add first")
    reg = settings.registry()
    llm = LiteLLMClient(reg, usage_sink=repo.record_usage, trace_sink=repo.record_call,
                        start_sink=repo.start_call, project_id=project_id)
    worktrees = WorktreeManager(Path(project["repo_path"]), project_id,
                                project.get("default_branch") or "main")
    state = Planner(llm, project_root=worktrees.planning_root()).run(request, ctx)
    if state.get("problems"):
        print("[red]Architect could not produce a valid DAG:[/red]")
        for p in state["problems"]:
            print(f"  - {p}")
        raise typer.Exit(1)
    plan_obj = state["plan"]
    contract = state.get("contract")
    if contract and contract.has_hard_contract():
        print("[bold]Requirement contract[/bold] (immutable):")
        for art in contract.artifacts:
            print(f"  - file: {art}")
        for art, names in contract.symbols.items():
            print(f"  - symbols in {art}: {', '.join(names)}")
        for cmd in contract.commands:
            print("  - command: " + shlex.join(cmd))
    print("[bold]Plan[/bold]: " + plan_obj.summary)
    checks = plan_obj.checks()
    if checks:
        print("[bold]Acceptance[/bold] (checked when every task is done):")
        for c in checks:
            how = shlex.join(c.command) if c.kind == "command" else (c.how_to_verify or "by you")
            print(f"  - [{'program' if c.kind == 'command' else 'you'}] {c.criterion}: {how}")
    taken = {r["id"] for r in repo.list_tasks(project_id)}
    specs = to_task_specs(state["graph"], project_id, reg.defaults.max_retries, taken,
                          contract=contract)
    if taken and any(s.id.split(":", 1)[1] not in {t.key for t in state["graph"].tasks}
                     for s in specs):
        print("[yellow]项目里已有之前的任务，新任务编号顺延（旧任务不受影响）。[/yellow]")
    t = Table(title="Task DAG")
    for c in ("ID", "Title", "Depends on", "Priority"):
        t.add_column(c)
    for s in specs:
        t.add_row(s.id, s.title, ", ".join(s.dependencies) or "-", str(s.priority))
    print(t)
    if draft:
        repo.save_plan_draft(project_id, request, plan_obj.model_dump(),
                             [s.model_dump() for s in specs],
                             contract=contract.model_dump() if contract else None)
        print(f"[green]Draft saved: {len(specs)} tasks waiting for approval.[/green]")
    elif save:
        repo.create_tasks(specs)
        repo.save_plan(project_id, request, plan_obj.model_dump(), [s.id for s in specs],
                       contract=contract.model_dump() if contract else None,
                       worktrees=worktrees)
        promoted = repo.promote_ready(project_id)
        print(f"[green]Saved {len(specs)} tasks[/green]; {len(promoted)} READY now.")


@app.command()
def tasks(project_id: str | None = None):
    """List tasks."""
    _, repo = _repo()
    t = Table(title="Tasks")
    for c in ("ID", "Title", "Status", "Retries", "Worker"):
        t.add_column(c)
    for r in repo.list_tasks(project_id):
        t.add_row(r["id"], r["title"], r["status"], f"{r['retry_count']}/{r['max_retries']}",
                  r["assigned_worker"] or "-")
    print(t)


@app.command()
def events(task_id: str | None = None, limit: int = 50,
           run: str | None = typer.Option(None, "--run",
                                           help="只看某次运行（run id）的事件")):
    """Show the event log."""
    _, repo = _repo()
    for e in repo.events(task_id, run_id=run)[-limit:]:
        print(f"{e['created_at']}  {e['run_id'] or '-':<14} {e['event_type']:<16} "
              f"{e['task_id'] or '-':<24} "
              f"{json.dumps(json.loads(e['payload_json']), ensure_ascii=False)}")


@app.command("retry-blocked")
def retry_blocked(
        project_id: str,
        all_tasks: bool = typer.Option(
            False, "--all-tasks", help="Also requeue BLOCKED tasks from older plans.")):
    """Put BLOCKED tasks of the latest plan back in the queue with fresh retries."""
    _, repo = _repo()
    latest = None if all_tasks else repo.latest_plan(project_id)
    scope = latest["task_ids"] if latest else None
    ids = repo.retry_blocked(project_id, scope)
    print(f"已重新排队 {len(ids)} 个阻塞任务: {', '.join(ids) or '-'}")
    if scope is not None:
        older = [t["id"] for t in repo.list_tasks(project_id)
                 if t["status"] == "BLOCKED" and t["id"] not in set(scope)]
        if older:
            print(f"旧计划里还有 {len(older)} 个阻塞任务未动（{', '.join(older)}）。"
                  "正式开发只跑最新计划；要处理它们，请重新规划。")
    if ids:
        print("点「正式开发」继续。")


@app.command("reopen")
def reopen(task_id: str,
           reason: str = typer.Option(..., "--reason",
                                      help="Why this completed task must run again (audited)")):
    """Reopen a COMPLETED task that never actually did its work.

    Unlike retry-blocked this keeps retry_count: the reopen is an audit correction, not
    a retry the task earned. Refuses while the task has a live execution or model call.
    """
    _, repo = _repo()
    try:
        status = repo.reopen_task(task_id, reason=reason)
    except (KeyError, ValueError) as exc:
        print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    except Exception as exc:
        print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    print(f"[green]{task_id} reopened[/green] -> {status.value}")


@app.command()
def recover():
    """Return tasks with expired leases (crashed/stopped workers) to READY."""
    _, repo = _repo()
    ids = repo.recover_expired_leases()
    print(f"Recovered {len(ids)} task(s): {', '.join(ids) or '-'}")


@app.command()
def run(project_id: str,
        dry_run: bool = typer.Option(True, "--dry-run/--opencode",
                                     help="dry-run touches no code (default). --opencode runs "
                                          "OpenCode in one disposable worktree per task."),
        review: bool | None = typer.Option(
            None, "--review/--no-review",
            help="Test gate + independent Reviewer + merge queue after each task "
                 "(default: on with --opencode, off with --dry-run)."),
        all_tasks: bool = typer.Option(
            False, "--all-tasks",
            help="Run every READY task in the project, not only the latest plan.")):
    """Dispatch READY tasks to developer-a / developer-b (max 2 concurrent)."""
    from .executors.registry import create_executor
    from .scheduler import DurableScheduler, WorkerSpec

    settings, repo = _repo()
    reg = settings.registry()
    devs = [WorkerSpec(a.id, a.model) for a in reg.by_role("DEVELOPER")]
    on_testing = None
    on_merge_queued = None
    attempt_manager = None
    if dry_run:
        # Rehearse on a copy of the database: real task states never change.
        import tempfile

        from .db import Database
        tmpdir = Path(tempfile.mkdtemp(prefix="aidt-dry-"))
        copy = tmpdir / "rehearsal.sqlite3"
        src_db = settings.database_path
        with sqlite3.connect(src_db) as src, sqlite3.connect(copy) as dst:
            src.backup(dst)
        repo = TaskRepository(Database(copy), run_id=os.getenv("AI_DEV_TEAM_RUN_ID") or None)
        print("[dim]Dry run on a copy of the database; real task states are not changed.[/dim]")
        executor = create_executor("dry-run")
        workspace_fn = lambda claim: Path(".")
        if review:
            print("[yellow]--review needs --opencode (dry-run writes no code).[/yellow]")
    else:
        wt = _worktrees(repo, project_id)
        attempt_manager = _attempts(repo, project_id)
        # Each Developer names its executor in the config; build only the
        # backends actually in use and route per Developer. "llm" Developers
        # keep this command's historical behaviour: there is no separate
        # in-process LLM developer backend, so they run through OpenCode.
        dev_exec = {a.id: a.executor for a in reg.by_role("DEVELOPER")}
        needed = set(dev_exec.values()) or {"opencode"}
        routes: dict[str, object] = {}
        versions: list[str] = []
        if needed & {"opencode", "llm"}:
            from .executors.opencode import probe

            caps = probe(settings.opencode_bin)
            if caps.error:
                print(f"[red]{caps.error}[/red]")
                raise typer.Exit(1)
            routes["opencode"] = create_executor(
                "opencode",
                settings.opencode_bin, settings.command_timeout_seconds,
                auto_approve=reg.opencode.auto_approve, env=reg.key_env(),
                model_map=reg.opencode.model_map, caps=caps)
            routes["llm"] = routes["opencode"]
            versions.append(f"OpenCode {caps.version}")
        if "omp" in needed:
            from .executors.omp import probe as omp_probe

            ocaps = omp_probe(settings.omp_bin)
            if ocaps.error:
                users = ", ".join(sorted(w for w, e in dev_exec.items() if e == "omp"))
                print(f"[red]{ocaps.error} (configured for omp: {users})[/red]")
                raise typer.Exit(1)
            routes["omp"] = create_executor(
                "omp",
                settings.omp_bin, settings.command_timeout_seconds,
                auto_approve=reg.omp.auto_approve, env=reg.key_env(),
                model_map=reg.omp.model_map, caps=ocaps)
            versions.append(f"omp {ocaps.version}")
        if "direct" in needed:
            from .executors.direct import litellm_caller

            routes["direct"] = create_executor(
                "direct", caller=litellm_caller(reg),
                trace_sink=repo.record_call, start_sink=repo.start_call,
                usage_sink=repo.record_usage,
                project_id=project_id)
            versions.append("direct（内置直连）")
        if len(set(routes.values())) == 1:
            executor = next(iter(routes.values()))
        else:
            from .executors.routing import RoutingExecutor

            # Default to the first Developer's executor when it has a
            # route (RoutingExecutor itself falls back to the first route
            # if it does not); never hard-code an executor nobody uses.
            first_dev = next(iter(dev_exec.values()), "opencode")
            executor = RoutingExecutor(routes, dev_exec,
                                       default=first_dev if first_dev in routes
                                       else next(iter(routes)))
        def workspace_fn(claim):
            # Verification-only tasks have no attempt; they read the legacy workspace.
            path = wt.ensure_task(claim.task.id)
            repo.set_worktree(claim.task.id, str(path), wt.branch_for(claim.task.id))
            return path

        def review_workspace(task_id):
            attempt = attempt_manager.latest(task_id)
            if attempt and attempt.worktree_path:
                return attempt.worktree_path
            return wt.path_for(task_id)

        print(f"{'; '.join(versions)}; worktrees under {wt.root}; "
              f"integration branch {wt.integration_branch} (main is never touched)")
        if review is not False:
            from .merger import MergeQueue
            from .pipeline import resume_stuck, review_then_merge
            from .tester import Tester

            pipeline = _pipeline(settings, repo, review_workspace,
                                 base_ref=wt.integration_branch,
                                 attempt_manager=attempt_manager)
            merger = MergeQueue(repo, wt, Tester(), attempt_manager=attempt_manager)
            for tid, st in resume_stuck(repo, project_id, pipeline, merger).items():
                print(f"resumed {tid} -> {st}")
            on_testing = review_then_merge(pipeline, merger)
            # v10.38: a verification/obsolete completion whose attempt branch
            # holds files not on integration routes them through this same
            # merge queue instead of completing with "nothing merged".
            on_merge_queued = lambda task_id, source: merger(task_id, source=source)
    latest = None if all_tasks else repo.latest_plan(project_id)
    scope_ids = latest["task_ids"] if latest else None
    if scope_ids is not None:
        print(f"Scoped to latest plan {latest['id'][:8]}: {len(scope_ids)} task(s)")
        if repo.run_id:
            # The whole plan belongs to this run, including tasks resumed from TESTING.
            repo.add_run_tasks(repo.run_id, scope_ids)
    eff_concurrency, _ = reg.effective_concurrency()
    sched = DurableScheduler(
        repo, executor, devs, workspace_fn, on_testing=on_testing,
        on_merge_queued=on_merge_queued,
        routing=reg.developer_routing,
        max_concurrency=eff_concurrency,
        lease_seconds=reg.defaults.lease_seconds,
        timeout_seconds=settings.command_timeout_seconds, project_id=project_id,
        task_ids=scope_ids, attempt_manager=attempt_manager)
    try:
        report = asyncio.run(sched.run_until_idle())
    finally:
        # Stopped/interrupted: hand our leases back at once instead of waiting out
        # the lease timeout (a killed process is covered by the pid liveness check).
        stopped = repo.release_process_leases()
        if stopped:
            print(f"Leases released on stop: {', '.join(stopped)}")
        if not dry_run and review is not False:
            merger.cleanup_superseded(project_id, async_run=False)
    if report.recovered:
        print(f"Recovered after restart: {', '.join(report.recovered)}")
    for tid, worker in report.claimed:
        print(f"{worker:<12} {tid:<28} -> {report.outcomes.get(tid, '?')}")
    for tid, err in report.fatal.items():
        print(f"[red]{tid}: {err['code']} {err['hint']}[/red] {err['message'][:200]}")
    print(f"Peak concurrency: {report.peak_concurrency}")
    counts: dict[str, int] = {}
    active = set(scope_ids) if scope_ids is not None else None
    for t in repo.list_tasks(project_id):
        if active is not None and t["id"] not in active:
            continue
        counts[t["status"]] = counts.get(t["status"], 0) + 1
    print("Status: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    if counts.get("BLOCKED"):
        print("[yellow]Blocked tasks need the Manager to re-plan: `ai-dev-team tasks`, "
              "`ai-dev-team events <task>`.[/yellow]")


def _worktrees(repo: TaskRepository, project_id: str):
    from .worktrees import WorktreeManager

    project = repo.get_project(project_id)
    if project is None:
        raise typer.BadParameter(f"unknown project '{project_id}' (use project-add)")
    return WorktreeManager(Path(project["repo_path"]), project_id, project["default_branch"])


def _attempts(repo: TaskRepository, project_id: str):
    from .attempts import AttemptManager
    from .baseline import GitBaselineManager
    from .worktrees import WorktreeManager

    project = repo.get_project(project_id)
    if project is None:
        raise typer.BadParameter(f"unknown project '{project_id}' (use project-add)")
    wt = WorktreeManager(Path(project["repo_path"]), project_id,
                         project["default_branch"])
    baseline = GitBaselineManager(repo, Path(project["repo_path"]), project_id,
                                  project["default_branch"], wt.integration_branch)
    return AttemptManager(repo, wt, baseline)


def _review_workspace(repo: TaskRepository, project_id: str):
    attempts = _attempts(repo, project_id)

    def workspace(task_id: str) -> Path:
        attempt = attempts.latest(task_id)
        if attempt and attempt.worktree_path:
            return attempt.worktree_path
        return attempts.wt.path_for(task_id)

    return attempts, workspace


def _pipeline(settings: Settings, repo: TaskRepository, workspace_fn, base_ref=None,
              attempt_manager=None):
    from .pipeline import ReviewPipeline
    from .reviewer import Reviewer
    from .tester import Tester

    reviewer = Reviewer(settings.config_path.resolve())
    return ReviewPipeline(repo, Tester(), reviewer, workspace_fn, base_ref=base_ref,
                          attempt_manager=attempt_manager)


@app.command()
def review(task_id: str,
           workspace: Path | None = typer.Option(
               None, help="Override the task workspace (default: its worktree)")):
    """Run the test gate + independent Reviewer for a task in TESTING (or retry REVIEWING);
    a PASS then goes through the merge queue."""
    settings, repo = _repo()
    project_id = repo.get_task(task_id)["project_id"]
    try:
        if workspace is not None:
            ws = workspace.expanduser().resolve()
            status = _pipeline(settings, repo, lambda _t: ws).process(task_id)
        else:
            from .merger import MergeQueue
            from .tester import Tester

            attempts, workspace = _review_workspace(repo, project_id)
            wt = attempts.wt
            status = _pipeline(settings, repo, workspace,
                               base_ref=wt.integration_branch,
                               attempt_manager=attempts).process(task_id)
            if status == TaskStatus.MERGE_QUEUED:
                status = MergeQueue(repo, wt, Tester(),
                                    attempt_manager=attempts).process(task_id)
    except ValueError as exc:
        print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    print(f"{task_id} -> {status.value}")
    notes = repo.rework_notes(task_id)
    if status.value in ("READY", "BLOCKED") and notes:
        print("Rework notes for the next attempt:")
        print(f"  {notes[-1][:1500]}")
    for r in repo.reviews(task_id)[-1:]:
        print(f"verdict {r['verdict']} score {r['score']} by {r['reviewer_model']}")
        for fix in json.loads(r["required_fixes_json"]):
            print(f"  - {fix}")


@app.command()
def merge(project_id: str):
    """Process the merge queue (MERGE_QUEUED tasks) into the integration branch."""
    from .merger import MergeQueue
    from .tester import Tester

    _, repo = _repo()
    attempts = _attempts(repo, project_id)
    out = MergeQueue(repo, attempts.wt, Tester(),
                     attempt_manager=attempts).drain(project_id)
    for tid, st in out.items():
        print(f"{tid:<28} -> {st}")
    if not out:
        print("Merge queue is empty.")


@app.command()
def integration(project_id: str):
    """Show what the integration branch has on top of main, and how to take it."""
    _, repo = _repo()
    wt = _worktrees(repo, project_id)
    log_lines = wt.integration_log(50)
    print(f"Branch {wt.integration_branch} ({len(log_lines)} commit(s) ahead of "
          f"{wt.default_branch}); worktree {wt.integration_path}")
    for line in log_lines:
        print(f"  {line}")
    from .acceptance import state as acceptance_state
    st = acceptance_state(repo, project_id, wt)
    print(f"Acceptance: {STATUS_TEXT[st['status']]}")
    if st["status"] != "APPROVED" and log_lines:
        print("[yellow]Not accepted yet: run `ai-dev-team acceptance` and accept before "
              "merging.[/yellow]")
    print(f"[dim]Review, then merge it yourself: git -C {wt.repo} merge --no-ff "
          f"{wt.integration_branch}  (ai-dev-team never does this)[/dim]")


STATUS_TEXT = {
    "NO_PLAN": "no saved plan", "IN_PROGRESS": "tasks still running",
    "NEEDS_MANAGER_CHECK": "ready for the Manager check", "GAPS": "Manager found gaps",
    "AWAITING_HUMAN": "waiting for your acceptance", "APPROVED": "accepted by you",
    "REJECTED": "rejected by you",
}


@app.command()
def acceptance(project_id: str):
    """Final acceptance, step 1: run the plan's checks and the tests on the integration
    branch, then the Manager lines the evidence up against every completion criterion."""
    from .acceptance import AcceptanceError, ManagerAcceptance
    from .llm import LiteLLMClient

    settings, repo = _repo()
    wt = _worktrees(repo, project_id)
    llm = LiteLLMClient(settings.registry(), usage_sink=repo.record_usage,
                        trace_sink=repo.record_call, start_sink=repo.start_call,
                        project_id=project_id)
    try:
        report = ManagerAcceptance(llm, repo, wt).run(project_id)
    except AcceptanceError as exc:
        print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    mark = {"met": "[green]met[/green]", "unmet": "[red]unmet[/red]",
            "needs_human": "[yellow]you decide[/yellow]"}
    print(f"Tests on integration: {'PASS' if report.tests_passed else '[red]FAIL[/red]'}")
    for c in report.criteria:
        print(f"  {mark[c.status]:<28} {c.criterion}  [dim]({c.decided_by})[/dim]")
        if c.evidence:
            print(f"      [dim]{c.evidence.splitlines()[0][:200]}[/dim]")
        if c.status == "needs_human" and c.how_to_verify:
            print(f"      how: {c.how_to_verify}")
    if report.summary:
        print(f"Manager: {report.summary}")
    for f in report.human_focus:
        print(f"  look at: {f}")
    for s in report.screenshots:
        print(f"  screenshot: {wt.integration_path / s}")
    if report.verdict == "GAPS":
        print("[yellow]Gaps found.[/yellow] Fix with `ai-dev-team reject <project> --note ... "
              "--replan`, or accept anyway with `accept --force`.")
        for f in report.follow_ups:
            print(f"  - {f[:300]}")
    else:
        print("[green]Ready for your acceptance:[/green] check the items above, then "
              f"`ai-dev-team accept {project_id}` or `ai-dev-team reject {project_id} --note ...`")


@app.command()
def reverify(project_id: str):
    """Re-run the full test suite on the integration branch and store the report.

    The unblock for an acceptance that refuses with stale evidence: the stored
    full-suite report has no commit (or one the current integration HEAD does not
    descend from), so acceptance cannot trust it. Running the suite here, on the
    integration worktree, stamps a fresh report with the current HEAD; the next
    acceptance then has evidence it can use. Exits 1 when the suite itself fails
    (the report is still stored, so acceptance can say so instead of complaining
    about missing evidence).
    """
    from .acceptance import find_verification_task_id
    from .tester import Tester
    from .worktrees import git

    _, repo = _repo()
    wt = _worktrees(repo, project_id)
    task_id = find_verification_task_id(repo, project_id)
    if task_id is None:
        print("[red]no saved plan for this project; plan (and save) first[/red]")
        raise typer.Exit(1)
    integ = wt.ensure_integration()
    sha = git(integ, "rev-parse", "HEAD").stdout.strip()
    report = Tester().run_checks(integ)
    repo.add_artifact(task_id, "TEST_REPORT", report.model_dump())
    print(f"Full suite on integration {sha[:10]}: "
          f"{'PASS' if report.passed else '[red]FAIL[/red]'} "
          f"(stored under {task_id})")
    if not report.passed:
        for f in report.failures()[:20]:
            print(f"  - {f[:300]}")
        raise typer.Exit(1)


@app.command()
def accept(project_id: str, note: str = typer.Option("", help="Optional note"),
           force: bool = typer.Option(False, "--force", help="Accept even with gaps")):
    """Final acceptance, step 2: you accept the result (still never merges into main)."""
    from .acceptance import AcceptanceError, decide

    _, repo = _repo()
    wt = _worktrees(repo, project_id)
    try:
        st = decide(repo, project_id, wt, approve=True, note=note, force=force)
    except AcceptanceError as exc:
        print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    print(f"[green]Accepted.[/green] {STATUS_TEXT[st['status']]}. Merge it yourself: "
          f"git -C {wt.repo} merge --no-ff {wt.integration_branch}")


@app.command("merge-main")
def merge_main(project_id: str,
               force: bool = typer.Option(False, "--force",
                                          help="Merge even without human acceptance")):
    """Merge the integration branch into main (only when you ask for it)."""
    from .acceptance import state
    from .worktrees import GitError

    _, repo = _repo()
    wt = _worktrees(repo, project_id)
    st = state(repo, project_id, wt)
    if st["status"] != "APPROVED" and not force:
        print("[red]还没通过人工验收，不能合并。先在「整体验收」里点验收通过。[/red]")
        raise typer.Exit(1)
    try:
        sha = wt.merge_into_default()
    except GitError as exc:
        print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    print(f"[green]已合并到 {wt.default_branch}[/green]（{sha}）。")


@app.command()
def reject(project_id: str, note: str = typer.Option(..., help="What is wrong"),
           replan: bool = typer.Option(False, "--replan",
                                       help="Plan and save follow-up tasks from the note now")):
    """Final acceptance, step 2: you reject; the note becomes the next planning request."""
    from .acceptance import AcceptanceError, decide, replan_request

    _, repo = _repo()
    wt = _worktrees(repo, project_id)
    try:
        st = decide(repo, project_id, wt, approve=False, note=note)
    except AcceptanceError as exc:
        print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    request = replan_request(st, note)
    print("[yellow]Rejected.[/yellow] Next planning request:\n" + request)
    if replan:
        _plan(project_id, request, save=True)


@app.command("opencode-check")
def opencode_check():
    """Probe the installed OpenCode CLI: version, supported `run` flags, model ids."""
    from .executors.opencode import probe

    settings = Settings.load()
    reg = settings.registry()
    caps = probe(settings.opencode_bin)
    if caps.error:
        print(f"[red]{caps.error}[/red]")
        raise typer.Exit(1)
    print(f"OpenCode {caps.version}")
    for flag in ("--model", "--standalone", "--auto", "--archived", "--format", "--dir"):
        print(f"  {flag:<13} {'yes' if caps.has(flag) else 'no'}")
    import os
    # Same keys a real run hands OpenCode (e.g. ZHIPU_API_KEY saved on the settings page),
    # so providers that read their key from the environment list their models here too.
    r = subprocess.run([settings.opencode_bin, "models"], capture_output=True, text=True,
                       timeout=60, check=False, env={**os.environ, **reg.key_env()})
    available = set(r.stdout.split())
    models = {m for a in reg.by_role("DEVELOPER") for m in (a.model, *a.fallbacks)}
    models |= set(reg.developer_routing.values())
    print("Developer models (LiteLLM id -> OpenCode id):")
    for m in sorted(models):
        oc = reg.opencode.model_map.get(m, m)
        mark = "?" if not available else ("ok" if oc in available
                                         else "NOT in `opencode models`: add opencode.model_map")
        print(f"  {m} -> {oc}: {mark}")


@app.command()
def ui(port: int = 8765, no_browser: bool = typer.Option(False, "--no-browser"),
       url_file: Path | None = typer.Option(None, help="Write the page URL here (for the app)")):
    """Open the unified local page: projects & runs, dashboard, model settings."""
    from .settings_server import serve

    settings = Settings.load()
    path = settings.config_path
    if not path.exists():
        print(f"[red]config not found: {path.resolve()}[/red] (run from the project root "
              "or set AI_DEV_TEAM_CONFIG)")
        raise typer.Exit(1)
    try:
        init()                         # idempotent: DB schema + agents from the config
    except Exception as exc:  # noqa: BLE001 - the page shows config problems itself
        print(f"[yellow]init skipped: {exc}[/yellow]")
    serve(path, port=port, open_browser=not no_browser, db_path=settings.database_path,
          url_file=url_file)


@app.command()
def desktop(browser: bool = typer.Option(False, "--browser", help="Use the browser instead")):
    """Open AI Dev Team in its own window (the packaged app's entry point)."""
    from .desktop import main as desktop_main

    raise typer.Exit(desktop_main(["--browser"] if browser else []))


@app.command("test-check")
def test_check(workspace: Path = typer.Option(Path("."), help="Directory to test")):
    """Run only the test gate in a workspace and print the report (no state change)."""
    from .tester import Tester

    report = Tester().run_checks(workspace.expanduser().resolve())
    print(report.summary())
    raise typer.Exit(0 if report.passed else 1)


if __name__ == "__main__":
    app()
