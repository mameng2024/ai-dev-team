"""P2: one disposable Git worktree + branch per task, plus one integration worktree.

Layout (outside the target repo, nothing is written into its working tree):
    ~/.ai-dev-team/worktrees/<project>/<task-key>/     branch aidt/<project>/<task-key>
    ~/.ai-dev-team/worktrees/<project>/_integration/  branch aidt/<project>/integration

Rules
- The target repo's default branch (main) is never checked out, committed, reset or merged
  into. Task branches start from the integration branch, which starts from main once.
- A worktree that already exists is reused, so rework continues on the previous attempt.
- A corrupted worktree (directory gone, or .git link broken) is pruned and recreated from
  its branch; the branch keeps the work.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Self

from .gitdiff import is_junk, is_secret_path
from .secrets import home_dir

PROTECTED = {"main", "master", "develop", "trunk"}

# Attempt branches live outside `aidt/` on purpose: git cannot hold both `aidt/p/T1`
# (the legacy per-task branch) and `aidt/p/T1/<attempt>`, so sharing the root would
# permanently block every retry of a task that ever had a legacy worktree.
ATTEMPT_PREFIX = "aidt-attempts"
_REPO_LOCKS: dict[str, RepoLock] = {}
_LOCKS_GUARD = threading.Lock()


class GitError(RuntimeError):
    pass


class RepoLock:
    """One lock per repository, shared by threads *and* processes.

    The desktop app and the CLI can point at the same checkout, so a threading lock
    alone cannot stop two processes from merging/resetting the integration branch at
    the same time (and a failed test in one process would wipe the other's merge).
    An OS file lock makes the critical section global; a per-thread depth counter
    keeps ``with wt.lock`` re-entrant like the RLock it replaces.
    """

    WAIT_SECONDS = 900.0

    def __init__(self, repo: Path):
        self._thread = threading.RLock()
        self._depth = threading.local()
        digest = hashlib.sha256(str(Path(repo).resolve()).encode("utf-8")).hexdigest()[:16]
        self.path = home_dir() / "locks" / f"repo-{digest}.lock"
        self._fd: int | None = None

    def __enter__(self) -> Self:
        self._thread.acquire()
        depth = getattr(self._depth, "value", 0)
        try:
            if depth == 0:
                self._lock_file()
        except BaseException:
            self._thread.release()
            raise
        self._depth.value = depth + 1
        return self

    def __exit__(self, *exc_info) -> None:
        depth = getattr(self._depth, "value", 1) - 1
        self._depth.value = depth
        try:
            if depth == 0:
                self._unlock_file()
        finally:
            self._thread.release()

    def _lock_file(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        if os.name == "nt" and os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")           # msvcrt locks a byte range, not an empty file
        deadline = time.monotonic() + self.WAIT_SECONDS
        try:
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise GitError(
                            "另一个 ai-dev-team 进程正在操作这个仓库（锁超过 "
                            f"{int(self.WAIT_SECONDS)} 秒未释放）：{self.path}") from None
                    time.sleep(0.2)
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd

    def _unlock_file(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def repo_lock(repo: Path) -> RepoLock:
    """The process-wide RepoLock for a checkout: git ref/worktree updates from the
    scheduler and the merge queue never race on .git locks, in any process."""
    key = str(Path(repo).resolve())
    with _LOCKS_GUARD:
        lock = _REPO_LOCKS.get(key)
        if lock is None:
            lock = _REPO_LOCKS[key] = RepoLock(Path(repo))
        return lock


def git(cwd: Path, *args: str, check: bool = True, timeout: int = 120) -> subprocess.CompletedProcess:
    r = subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=ai-dev-team",
         "-c", "user.email=ai-dev-team@localhost", "-c", "commit.gpgsign=false", *args],
        capture_output=True, text=True, timeout=timeout, check=False)
    if check and r.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {(r.stderr or r.stdout).strip()[:800]}")
    return r


def safe_key(task_id: str) -> str:
    key = task_id.split(":", 1)[-1]
    key = re.sub(r"[^A-Za-z0-9._-]+", "-", key).strip(".-") or "task"
    return key[:80]


class WorktreeManager:
    def __init__(self, repo_path: Path, project_id: str, default_branch: str = "main",
                 root: Path | None = None):
        self.repo = Path(repo_path).expanduser().resolve()
        self.project = re.sub(r"[^A-Za-z0-9._-]+", "-", project_id)
        self.default_branch = default_branch
        self.root = Path(root or home_dir() / "worktrees") / self.project
        if not (self.repo / ".git").exists():
            raise GitError(f"{self.repo} is not a git repository")
        self.lock = repo_lock(self.repo)

    # -------------------------------------------------------------- names
    @property
    def integration_branch(self) -> str:
        return f"aidt/{self.project}/integration"

    @property
    def integration_path(self) -> Path:
        return self.root / "_integration"

    def branch_for(self, task_id: str) -> str:
        return f"aidt/{self.project}/{safe_key(task_id)}"

    def path_for(self, task_id: str) -> Path:
        return self.root / safe_key(task_id)

    # ----------------------------------------------------- per-attempt names
    def path_for_attempt(self, task_id: str, attempt_id: str) -> Path:
        """One worktree per attempt. ``_attempts`` keeps these separate from the
        legacy single-worktree-per-task layout, so an old worktree can never contain
        a new attempt directory (or be overwritten by one)."""
        return self.root / "_attempts" / safe_key(task_id) / safe_key(attempt_id)

    def branch_for_attempt(self, task_id: str, attempt_id: str) -> str:
        # A separate root, not `aidt/<project>/<task>/...`: git cannot keep the ref
        # `a/b` and refs `a/b/c` at the same time, so the legacy per-task branch
        # (`branch_for`) would make every attempt branch for that task fail to create.
        return (f"{ATTEMPT_PREFIX}/{self.project}/{safe_key(task_id)}/"
                f"{safe_key(attempt_id)}")

    def ensure_attempt(self, task_id: str, attempt_id: str, base_commit: str) -> Path:
        """Create/reuse one attempt worktree pinned to a full base commit.

        An existing attempt is reused only when its branch and path still match;
        a new attempt always gets a new path and a new branch.
        """
        if not re.fullmatch(r"[0-9a-f]{40}([0-9a-f]{24})?", base_commit or ""):
            raise GitError(f"attempt base must be a full commit SHA, got {base_commit!r}")
        if git(self.repo, "rev-parse", "--verify", base_commit, check=False).returncode != 0:
            raise GitError(f"attempt base commit {base_commit} does not exist")
        return self._ensure(self.path_for_attempt(task_id, attempt_id),
                            self.branch_for_attempt(task_id, attempt_id), base_commit)

    def _guard(self, branch: str) -> None:
        if branch in PROTECTED or branch == self.default_branch or not (
                branch.startswith(("aidt/", f"{ATTEMPT_PREFIX}/"))):
            raise GitError(f"refusing to operate on protected branch '{branch}'")

    def _branch_exists(self, branch: str) -> bool:
        return git(self.repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}",
                   check=False).returncode == 0

    def branch_exists(self, branch: str) -> bool:
        return self._branch_exists(branch)

    def _healthy(self, path: Path, branch: str) -> bool:
        if not path.is_dir():
            return False
        r = git(path, "rev-parse", "--abbrev-ref", "HEAD", check=False)
        top = git(path, "rev-parse", "--show-toplevel", check=False).stdout.strip()
        return r.returncode == 0 and r.stdout.strip() == branch and \
            Path(top).resolve() == path.resolve()

    def _ensure(self, path: Path, branch: str, start_point: str) -> Path:
        self._guard(branch)
        with self.lock:
            return self._ensure_locked(path, branch, start_point)

    def _ensure_locked(self, path: Path, branch: str, start_point: str) -> Path:
        if self._healthy(path, branch):
            return path
        if path.exists():                         # corrupted: keep the branch, drop the dir
            shutil.rmtree(path, ignore_errors=True)
        git(self.repo, "worktree", "prune")
        path.parent.mkdir(parents=True, exist_ok=True)
        if self._branch_exists(branch):
            git(self.repo, "worktree", "add", "--force", str(path), branch)
        else:
            git(self.repo, "worktree", "add", "-b", branch, str(path), start_point)
        return path

    # -------------------------------------------------------------- public
    def ensure_integration(self) -> Path:
        return self._ensure(self.integration_path, self.integration_branch,
                            self.default_branch)

    def planning_root(self) -> Path:
        """The tree new tasks will actually start from.

        Once the integration worktree exists, plans must be validated against it, not
        against the project checkout: a migration committed on main is invisible to a
        stale integration branch and would otherwise surface only as a rework later.
        """
        if self._healthy(self.integration_path, self.integration_branch):
            return self.integration_path
        # The branch may exist while its worktree is missing or detached. Repair it from
        # the branch instead of silently planning against main: task worktrees start from
        # the integration branch, so main is the wrong fact source and its code can be
        # many merges behind. When the branch does not exist yet, main is the right base.
        if self._branch_exists(self.integration_branch):
            try:
                return self.ensure_integration()
            except GitError:
                pass
        return self.repo

    def ensure_task(self, task_id: str) -> Path:
        self.ensure_integration()
        return self._ensure(self.path_for(task_id), self.branch_for(task_id),
                            self.integration_branch)

    def commit_task(self, task_id: str, message: str) -> str:
        """Commit everything the Developer changed (build junk excluded). Also concludes a
        merge the Developer resolved. Returns HEAD."""
        return self.commit_workspace(self.path_for(task_id), message,
                                     branch=self.branch_for(task_id))

    def commit_workspace(self, path: Path, message: str,
                         branch: str | None = None) -> str:
        """Commit a specific (attempt) worktree. ``branch`` is checked when given."""
        if branch is not None:
            self._guard(branch)
        with self.lock:
            return self._commit_locked(Path(path), message)

    def is_branch_merged(self, branch: str) -> bool:
        self._guard(branch)
        return git(self.repo, "merge-base", "--is-ancestor", branch,
                   self.integration_branch, check=False).returncode == 0

    def _commit_locked(self, path: Path, message: str) -> str:
        raw = git(path, "status", "--porcelain", "-z", "-uall").stdout.split("\0")
        paths, i = [], 0
        while i < len(raw):
            entry = raw[i]
            if len(entry) > 3:
                paths.append(entry[3:])
                if entry[0] in "RC":          # rename/copy: next field is the old path
                    paths.append(raw[i + 1])
                    i += 1
            i += 1
        # is_junk already covers secret paths; naming it here keeps the commit rule
        # explicit: a `.env` the Developer generated is never staged, whatever
        # .gitignore says.
        keep = [p for p in paths if not is_junk(p) and not is_secret_path(p)]
        if keep:
            git(path, "add", "-A", "--", *keep)
        merging = (Path(git(path, "rev-parse", "--git-dir").stdout.strip()) / "MERGE_HEAD")
        merging = merging if merging.is_absolute() else path / merging
        if keep or merging.exists():
            git(path, "commit", "--no-verify", "-m", message, "--allow-empty")
        return git(path, "rev-parse", "HEAD").stdout.strip()

    def is_merged(self, task_id: str) -> bool:
        return git(self.repo, "merge-base", "--is-ancestor", self.branch_for(task_id),
                   self.integration_branch, check=False).returncode == 0

    def remove_task(self, task_id: str, delete_branch: bool = True,
                    force_branch: bool = False) -> None:
        path, branch = self.path_for(task_id), self.branch_for(task_id)
        self._guard(branch)
        with self.lock:
            self._remove_locked(task_id, path, branch, delete_branch, force_branch)

    def _remove_locked(self, task_id, path, branch, delete_branch,
                       force_branch: bool = False) -> None:
        if path.exists():
            git(self.repo, "worktree", "remove", "--force", str(path), check=False)
            shutil.rmtree(path, ignore_errors=True)
        git(self.repo, "worktree", "prune", check=False)
        if delete_branch and self._branch_exists(branch) and (force_branch or self.is_merged(task_id)):
            git(self.repo, "branch", "-D", branch, check=False)

    def prune_superseded(self, task_ids) -> list[str]:
        """Delete leftover worktrees/branches for cancelled (superseded) tasks."""
        cleaned: list[str] = []
        for tid in task_ids:
            branch = self.branch_for(tid)
            existed = self.path_for(tid).exists() or self._branch_exists(branch)
            self.remove_task(tid, delete_branch=True, force_branch=True)
            if existed:
                cleaned.append(tid)
        return cleaned

    # ------------------------------------------------- attempt evidence
    def attempt_evidence_exists(self, task_id: str, attempt_id: str) -> bool:
        """True while an attempt's worktree directory or branch still exists."""
        return (self.path_for_attempt(task_id, attempt_id).exists()
                or self._branch_exists(self.branch_for_attempt(task_id, attempt_id)))

    def remove_attempt(self, task_id: str, attempt_id: str,
                       delete_branch: bool = True) -> None:
        """Remove one attempt's worktree and (optionally) its branch.

        The retention sweep uses this once a closed task's evidence is older
        than the configured retention period, so — unlike the legacy
        remove_task path — branch deletion is not gated on is_merged: the
        expiry itself is the decision to give the evidence up. The attempt's
        database row is never touched here.
        """
        path = self.path_for_attempt(task_id, attempt_id)
        branch = self.branch_for_attempt(task_id, attempt_id)
        self._guard(branch)
        if branch == self.integration_branch or path == self.integration_path:
            raise GitError(f"refusing to remove the integration worktree '{branch}'")
        with self.lock:
            if path.exists():
                git(self.repo, "worktree", "remove", "--force", str(path),
                    check=False)
                shutil.rmtree(path, ignore_errors=True)
            git(self.repo, "worktree", "prune", check=False)
            if delete_branch and self._branch_exists(branch):
                git(self.repo, "branch", "-D", branch, check=False)
    def integration_diff(self, max_chars: int = 400_000) -> dict:
        """What merging the integration branch would bring into the default branch.

        Uses ``default...integration`` (changes since the merge base), the same view as a
        pull request, so later commits on main do not show up as reverse changes.
        """
        out = {"base": self.default_branch, "branch": self.integration_branch,
               "files": [], "patch": "", "truncated": False}
        if not self._branch_exists(self.integration_branch):
            return out
        rng = f"{self.default_branch}...{self.integration_branch}"
        for line in git(self.repo, "diff", "--numstat", rng).stdout.splitlines():
            parts = line.split("\t", 2)
            if len(parts) == 3:
                a, r, path = parts
                out["files"].append({"path": path,
                                     "added": int(a) if a.isdigit() else None,
                                     "removed": int(r) if r.isdigit() else None})
        patch = git(self.repo, "diff", "--no-color", rng, timeout=60).stdout
        if len(patch) > max_chars:
            patch, out["truncated"] = patch[:max_chars], True
        out["patch"] = patch
        return out

    def merge_into_default(self) -> str:
        """Merge the integration branch into the default branch of the user's checkout.

        Only ever called from an explicit user action (合并到 main). Safe by default: the
        checkout must be on the default branch with no uncommitted changes, and a
        conflicting merge is aborted so main is left exactly as it was. The merge commit
        uses the user's own git identity, not ai-dev-team's.
        """
        with self.lock:
            if not self._branch_exists(self.integration_branch):
                raise GitError(f"集成分支 {self.integration_branch} 不存在")
            head = git(self.repo, "symbolic-ref", "--quiet", "--short", "HEAD",
                       check=False).stdout.strip()
            if head != self.default_branch:
                raise GitError(f"{self.repo} 当前在分支 {head or '(detached)'}，"
                               f"请先 git checkout {self.default_branch}")
            dirty = git(self.repo, "status", "--porcelain",
                        "--untracked-files=no").stdout.strip()
            if dirty:
                raise GitError(f"{self.repo} 有未提交的改动，请先提交或暂存（git stash）："
                               f"\n{dirty[:400]}")
            if not self.integration_log(1):
                raise GitError("没有需要合并的提交，main 已经包含集成分支")
            r = subprocess.run(
                ["git", "-C", str(self.repo), "merge", "--no-ff", "--no-edit",
                 self.integration_branch], capture_output=True, text=True, timeout=300,
                check=False)
            if r.returncode != 0:
                subprocess.run(["git", "-C", str(self.repo), "merge", "--abort"],
                               capture_output=True, text=True, timeout=60, check=False)
                raise GitError("合并有冲突，已取消，main 没有变化：\n"
                               + (r.stdout + r.stderr).strip()[:800])
            return git(self.repo, "rev-parse", "--short", "HEAD").stdout.strip()

    def integration_log(self, limit: int = 20) -> list[str]:
        if not self._branch_exists(self.integration_branch):
            return []
        return git(self.repo, "log", "--oneline", f"-{limit}",
                   f"{self.default_branch}..{self.integration_branch}").stdout.splitlines()
