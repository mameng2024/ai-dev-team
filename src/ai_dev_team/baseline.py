"""Git Baseline Manager.

Every execution starts from an explicit, immutable base commit. This module:

- resolves the current integration commit for a task,
- collects the commits of its completed dependencies (from MERGE artifacts),
- proves with ``git merge-base --is-ancestor`` that every dependency commit is
  contained in the base (string comparison is never enough),
- verifies a worktree's HEAD still descends from the recorded base.

It is read-only: it never creates branches, worktrees or commits.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .domain import TaskStatus
from .repository import TaskRepository
from .worktrees import GitError, git

_FULL_SHA = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")


class BaselineError(RuntimeError):
    """The task cannot be started from a trustworthy Git baseline."""


def is_full_sha(value: str | None) -> bool:
    return bool(value) and bool(_FULL_SHA.fullmatch(value))


@dataclass(frozen=True)
class Baseline:
    task_id: str
    base_commit: str
    base_branch: str
    base_integration_commit: str
    dependency_commits: tuple[str, ...] = ()

    def as_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "base_commit": self.base_commit,
            "base_branch": self.base_branch,
            "base_integration_commit": self.base_integration_commit,
            "dependency_commits": list(self.dependency_commits),
        }


@dataclass
class BaselineReport:
    ok: bool
    base_commit: str | None = None
    head_commit: str | None = None
    branch: str | None = None
    problems: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"ok": self.ok, "base_commit": self.base_commit,
                "head_commit": self.head_commit, "branch": self.branch,
                "problems": list(self.problems)}


class GitBaselineManager:
    def __init__(self, repo: TaskRepository, repo_path: Path, project_id: str,
                 default_branch: str = "main", integration_branch: str | None = None):
        self.repo = repo
        self.repo_path = Path(repo_path).expanduser().resolve()
        self.project_id = project_id
        self.default_branch = default_branch
        self.integration_branch = integration_branch or f"aidt/{project_id}/integration"

    # ------------------------------------------------------------------ git
    def _rev(self, ref: str) -> str | None:
        r = git(self.repo_path, "rev-parse", "--verify", ref, check=False)
        return r.stdout.strip() if r.returncode == 0 else None

    def branch_exists(self, branch: str | None = None) -> bool:
        branch = branch or self.integration_branch
        return self._rev(f"refs/heads/{branch}") is not None

    def current_base_ref(self) -> tuple[str, str]:
        """(branch, commit) that a new task must start from."""
        if self.branch_exists():
            branch = self.integration_branch
        else:
            branch = self.default_branch
        commit = self._rev(f"refs/heads/{branch}")
        if not is_full_sha(commit):
            raise BaselineError(f"cannot resolve a full SHA for base branch '{branch}'")
        return branch, commit

    def contains(self, ancestor: str, descendant: str) -> bool:
        """True when ``ancestor`` is an ancestor of (or equal to) ``descendant``."""
        if not is_full_sha(ancestor) or not is_full_sha(descendant):
            return False
        if self._rev(ancestor) is None or self._rev(descendant) is None:
            return False
        return git(self.repo_path, "merge-base", "--is-ancestor", ancestor,
                   descendant, check=False).returncode == 0

    def commit_exists(self, sha: str) -> bool:
        return is_full_sha(sha) and self._rev(sha) is not None

    # -------------------------------------------------------------- resolve
    def _dependency_commit(self, dep_id: str, fallback: str) -> str | None:
        sha = self.repo.merged_commit_of(dep_id)
        if sha:
            return sha if self.commit_exists(sha) else None
        # A verification/no-op dependency adds no commit of its own. The current
        # integration tip already contains everything it checked, so it satisfies
        # the dependency without inventing a merge record.
        return fallback if self.repo.completed_without_merge(dep_id) else None

    def resolve(self, task_id: str) -> Baseline:
        """Resolve and validate the baseline for ``task_id``.

        Raises BaselineError when a required dependency is unfinished, has no
        recorded commit, or its commit is missing from the chosen base.
        """
        task = self.repo.get_task(task_id)
        open_deps = self.repo.unfinished_dependencies(task_id)
        if open_deps:
            raise BaselineError(
                f"{task_id}: required dependencies are not COMPLETED: {open_deps}")
        base_branch, base_commit = self.current_base_ref()
        deps: list[str] = []
        for dep in self.repo.dependencies_of(task_id, required_only=True):
            if dep["status"] != TaskStatus.COMPLETED.value:
                raise BaselineError(f"{task_id}: dependency {dep['id']} is {dep['status']}")
            commit = self._dependency_commit(dep["id"], base_commit)
            if commit is None:
                raise BaselineError(
                    f"{task_id}: dependency {dep['id']} has no recorded merge commit")
            if not self.contains(commit, base_commit):
                raise BaselineError(
                    f"{task_id}: dependency {dep['id']} commit {commit[:12]} is not "
                    f"contained in baseline {base_commit[:12]} ({base_branch})")
            deps.append(commit)
        return Baseline(task_id=task["id"], base_commit=base_commit,
                        base_branch=base_branch,
                        base_integration_commit=base_commit,
                        dependency_commits=tuple(dict.fromkeys(deps)))

    def recompute_after_integration(self, task_id: str) -> Baseline:
        """A downstream task's baseline after integration moved on."""
        return self.resolve(task_id)

    # --------------------------------------------------------------- verify
    def verify(self, workspace: Path, baseline: Baseline, *,
               expected_branch: str | None = None) -> BaselineReport:
        """Check a worktree against its recorded baseline without changing it."""
        ws = Path(workspace)
        problems: list[str] = []
        if not ws.is_dir():
            return BaselineReport(False, baseline.base_commit, problems=["workspace missing"])
        head = self._rev_in(ws, "HEAD")
        branch = self._rev_in(ws, "--abbrev-ref", "HEAD")
        if head is None:
            problems.append("workspace is not a readable Git worktree")
        elif not self.contains(baseline.base_commit, head):
            problems.append(
                f"HEAD {head[:12]} does not descend from base {baseline.base_commit[:12]}")
        if expected_branch and branch and branch != expected_branch:
            problems.append(f"worktree is on {branch}, expected {expected_branch}")
        if not self.commit_exists(baseline.base_commit):
            problems.append(f"base commit {baseline.base_commit} is not in the repository")
        for commit in baseline.dependency_commits:
            if head and not self.contains(commit, head):
                problems.append(
                    f"dependency commit {commit[:12]} is not contained in HEAD {head[:12]}")
        return BaselineReport(ok=not problems, base_commit=baseline.base_commit,
                              head_commit=head, branch=branch, problems=problems)

    @staticmethod
    def _rev_in(path: Path, *args: str) -> str | None:
        try:
            r = git(path, "rev-parse", "--verify", *args, check=False)
        except (GitError, OSError):
            return None
        return r.stdout.strip() if r.returncode == 0 else None
