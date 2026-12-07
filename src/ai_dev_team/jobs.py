"""Background jobs started from the unified page.

Only a fixed set of `ai-dev-team` commands can be started (no arbitrary shell). Each job
is a child process `python -m ai_dev_team <command> ...` in its own process group, with
its output kept in memory for the page. One mutating job per project at a time.
"""
from __future__ import annotations

import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .secrets import home_dir

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
TASK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")
MUTATING = {"plan", "run", "merge", "review", "acceptance", "accept", "reject",
            "merge_main", "reverify"}
RUN_KINDS = {"plan", "run", "reverify"}

LABELS = {
    "init": "初始化", "project_add": "添加项目", "plan": "规划", "run": "运行",
    "merge": "处理合并队列", "integration": "集成分支", "recover": "恢复租约", "retry_blocked": "重试阻塞任务", "merge_main": "合并到 main",
    "review": "重新审核", "config_check": "检查配置", "opencode_check": "检查 OpenCode",
    "acceptance": "Manager 验收", "accept": "人工验收通过", "reject": "人工验收打回",
    "reverify": "重新验证",
}


log = logging.getLogger(__name__)


class JobError(ValueError):
    pass


def _need(args: dict, key: str, rx: re.Pattern, label: str) -> str:
    v = str(args.get(key, "")).strip()
    if not rx.match(v):
        raise JobError(f"{label}格式不对")
    return v


def build_argv(kind: str, args: dict) -> tuple[list[str], str | None]:
    """Whitelisted command line for a job kind -> (argv, project_id)."""
    if kind == "init":
        return ["init"], None
    if kind == "config_check":
        return ["config-check"], None
    if kind == "opencode_check":
        return ["opencode-check"], None
    if kind == "recover":
        return ["recover"], None
    if kind == "retry_blocked":
        pid = _need(args, "project", ID_RE, "项目 ID ")
        return ["retry-blocked", pid], pid
    if kind == "project_add":
        pid = _need(args, "id", ID_RE, "项目 ID ")
        path = Path(str(args.get("path", "")).strip()).expanduser()
        if not (path / ".git").exists():
            raise JobError(f"{path} 不是 Git 仓库（没有 .git）")
        branch = _need({"b": args.get("branch") or "main"}, "b", BRANCH_RE, "主分支名")
        argv = ["project-add", pid, str(path.resolve()), "--branch", branch]
        if args.get("name"):
            argv += ["--name", str(args["name"])[:80]]
        return argv, pid
    if kind == "plan":
        pid = _need(args, "project", ID_RE, "项目 ID ")
        req = str(args.get("request", "")).strip()
        if not 5 <= len(req) <= 8000:
            raise JobError("需求描述太短或太长")
        argv = ["plan", pid, req]
        if not args.get("save"):
            argv.append("--no-save")
        if args.get("draft"):
            argv.append("--draft")
        return argv, pid
    if kind == "run":
        pid = _need(args, "project", ID_RE, "项目 ID ")
        mode = args.get("mode", "dry")
        if mode not in ("dry", "opencode"):
            raise JobError("运行模式只能是 dry 或 opencode")
        return ["run", pid, "--opencode" if mode == "opencode" else "--dry-run"], pid
    if kind in ("merge", "integration"):
        pid = _need(args, "project", ID_RE, "项目 ID ")
        return [kind, pid], pid
    if kind == "acceptance":
        pid = _need(args, "project", ID_RE, "项目 ID ")
        return ["acceptance", pid], pid
    if kind == "reverify":
        pid = _need(args, "project", ID_RE, "项目 ID ")
        return ["reverify", pid], pid
    if kind == "merge_main":
        pid = _need(args, "project", ID_RE, "项目 ID ")
        return ["merge-main", pid], pid
    if kind in ("accept", "reject"):
        pid = _need(args, "project", ID_RE, "项目 ID ")
        note = str(args.get("note", "")).strip()
        if len(note) > 4000:
            raise JobError("备注太长")
        if kind == "reject":
            if len(note) < 2:
                raise JobError("打回时请写清楚哪里不对")
            argv = ["reject", pid, "--note", note]
            if args.get("replan", True):
                argv.append("--replan")
            return argv, pid
        argv = ["accept", pid] + (["--note", note] if note else [])
        if args.get("force"):
            argv.append("--force")
        return argv, pid
    if kind == "review":
        tid = _need(args, "task", TASK_RE, "任务 ID ")
        return ["review", tid], tid.split(":", 1)[0]
    raise JobError(f"不支持的操作: {kind}")


@dataclass
class Job:
    id: str
    kind: str
    argv: list[str]
    project: str | None
    started: float = field(default_factory=time.time)
    finished: float | None = None
    exit_code: int | None = None
    stopped: bool = False
    lines: deque = field(default_factory=lambda: deque(maxlen=3000))
    total: int = 0
    proc: subprocess.Popen | None = None
    error: dict | None = None          # code/hint/message when the job failed

    @property
    def status(self) -> str:
        if self.finished is None:
            return "running"
        if self.stopped:
            return "stopped"
        return "succeeded" if self.exit_code == 0 else "failed"

    def view(self, since: int = 0) -> dict:
        first = self.total - len(self.lines)
        start = max(since, first)
        out = list(self.lines)[start - first:]
        return {"id": self.id, "kind": self.kind, "label": LABELS.get(self.kind, self.kind),
                "project": self.project, "status": self.status, "exit_code": self.exit_code,
                "started": self.started, "finished": self.finished,
                "command": "ai-dev-team " + " ".join(self.argv[:3]) +
                           (" …" if len(self.argv) > 3 else ""),
                "lines": out, "next": self.total, "error": self.error}


class JobManager:
    def __init__(self, env: dict[str, str] | None = None, python: str = sys.executable,
                 db_path: Path | None = None, on_finish: Callable[[], None] | None = None,
                 on_job_done: Callable[[Job], None] | None = None):
        self.python = python
        self.env = env
        self.db_path = Path(db_path) if db_path is not None else None
        self.error_log = (self.db_path.parent / "errors.jsonl"
                          if self.db_path is not None else home_dir() / "errors.jsonl")
        self.on_finish = on_finish
        self.on_job_done = on_job_done
        self.jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self._runs_lock = threading.Lock()
        self._run_repo = None

    # ------------------------------------------------------------- run history
    def _runs(self):
        """Repository used only to persist run rows; None when there is no database."""
        if self.db_path is None or not self.db_path.exists():
            return None
        with self._runs_lock:
            if self._run_repo is None:
                from .db import Database
                from .repository import TaskRepository
                db = Database(self.db_path)
                db.initialize()
                self._run_repo = TaskRepository(db)
            return self._run_repo

    def _record_start(self, job: Job) -> None:
        if job.kind not in RUN_KINDS or not job.project:
            return
        try:
            repo = self._runs()
            if repo is None or repo.get_project(job.project) is None:
                return
            repo.start_run(job.id, job.kind, project_id=job.project,
                           label=LABELS.get(job.kind, job.kind), argv=job.argv)
        except Exception:
            log.warning("could not record run start for %s", job.id, exc_info=True)

    def _record_finish(self, job: Job, status: str | None = None) -> None:
        if job.kind not in RUN_KINDS or not job.project:
            return
        try:
            repo = self._runs()
            if repo is not None:
                repo.finish_run(job.id, status or job.status, job.exit_code)
        except Exception:
            log.warning("could not record run finish for %s", job.id, exc_info=True)

    def _notify_finished(self) -> None:
        if self.on_finish is None:
            return
        try:
            self.on_finish()
        except Exception:
            log.warning("job finish callback failed", exc_info=True)

    def _notify_job_done(self, job: Job) -> None:
        """Per-job completion hook (e.g. auto-starting the Manager acceptance).

        Runs after the run row is written and ``finished`` is set, so the job's
        status is final. A broken hook must never stall the pump.
        """
        if self.on_job_done is None:
            return
        try:
            self.on_job_done(job)
        except Exception:
            log.warning("job done callback failed", exc_info=True)

    def running(self) -> list[Job]:
        return [j for j in self.jobs.values() if j.finished is None]

    def start(self, kind: str, args: dict) -> Job:
        argv, project = build_argv(kind, args or {})
        with self._lock:
            if kind in MUTATING:
                for j in self.running():
                    if j.project == project and j.kind in MUTATING:
                        raise JobError(f"项目 {project} 已经有「{LABELS[j.kind]}」在进行，"
                                       "等它结束或先停止它")
            job = Job(uuid.uuid4().hex[:12], kind, argv, project)
            env = {**(self.env or os.environ), "PYTHONUNBUFFERED": "1", "NO_COLOR": "1",
                   "TERM": "dumb", "COLUMNS": "140", "AI_DEV_TEAM_RUN_ID": job.id,
                   "AI_DEV_TEAM_ERROR_LOG": str(self.error_log)}
            # Record the run before the child starts: its first claim/event may
            # otherwise arrive before the run row exists and be missed.
            self._record_start(job)
            try:
                job.proc = subprocess.Popen(
                    [self.python, "-m", "ai_dev_team", *argv], stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env,
                    start_new_session=True, text=True, encoding="utf-8", errors="replace",
                    bufsize=1)
            except OSError as exc:
                self._record_finish(job, "failed")
                raise JobError(f"无法启动任务：{exc}") from exc
            self.jobs[job.id] = job
        threading.Thread(target=self._pump, args=(job,), daemon=True).start()
        return job

    def _pump(self, job: Job) -> None:
        assert job.proc and job.proc.stdout
        exit_code = -1
        try:
            for line in job.proc.stdout:
                job.lines.append(line.rstrip("\n"))
                job.total += 1
            exit_code = job.proc.wait()
        except Exception:
            log.exception("job %s: output pump failed", job.id)
        finally:
            # Without this a crashed pump leaves the job "running" forever and blocks
            # every later mutating job for the project.
            job.exit_code = exit_code
            status = ("stopped" if job.stopped
                      else "succeeded" if exit_code == 0 else "failed")
            if status == "failed":
                from .errors import HINTS, classify_text

                tail = "\n".join(list(job.lines)[-40:])
                code = classify_text(tail)
                job.error = {"code": code, "hint": HINTS[code],
                             "message": tail[-500:] if tail else f"exit {exit_code}"}
            # Write the run row before `finished` flips: a reader that sees the job
            # finished must also see its final status in the database.
            self._record_finish(job, status)
            job.finished = time.time()
            self._notify_job_done(job)
            self._notify_finished()

    def stop(self, job_id: str, grace: float = 8.0) -> Job:
        job = self.jobs.get(job_id)
        if job is None:
            raise JobError("没有这个任务")
        if job.finished is None and job.proc:
            job.stopped = True
            try:
                os.killpg(job.proc.pid, signal.SIGINT)     # like Ctrl+C: leases recover
            except ProcessLookupError:
                return job

            def hard_kill():
                time.sleep(grace)
                if job.finished is None:
                    try:
                        os.killpg(job.proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            threading.Thread(target=hard_kill, daemon=True).start()
        return job

    def list(self) -> list[dict]:
        jobs = sorted(self.jobs.values(), key=lambda j: j.started, reverse=True)[:30]
        return [{k: v for k, v in j.view(j.total).items() if k != "lines"} for j in jobs]

    def stop_all(self, grace: float = 3.0) -> None:
        """Stop every job and wait for it before the app exits.

        The old fire-and-forget version could exit while a scheduler/OpenCode
        child was still alive, leaving a "thinking" row in the database after
        restart.
        """
        jobs = self.running()
        for j in jobs:
            self.stop(j.id, grace=grace)
        deadline = time.monotonic() + grace + 2.0
        while time.monotonic() < deadline:
            if all(j.finished is not None for j in jobs):
                return
            time.sleep(0.05)
        for j in jobs:
            if j.finished is None and j.proc is not None:
                try:
                    os.killpg(j.proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        # Give _pump a moment to record the exit.
        end = time.monotonic() + 1.0
        while time.monotonic() < end and any(j.finished is None for j in jobs):
            time.sleep(0.05)
