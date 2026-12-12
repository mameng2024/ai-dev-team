"""P4: serialized merge queue into the integration branch, never into main.

For each MERGE_QUEUED task, one at a time:
 1. commit the task worktree (Developer output + any resolved conflict)
 2. if the task branch is already in integration (crash after merge) -> just record it
 3. merge --no-ff into the integration worktree
    - conflict: abort, start the same merge inside the task worktree so the conflict
      markers are there for the Developer, task -> REWORK with the conflicted files
 4. run the project's tests on integration (post-merge regression)
    - fail: undo the merge (reset to the previous integration HEAD), task -> REWORK
 5. record_merge (idempotent) -> COMPLETED, remove the task worktree, unlock dependents
"""
from __future__ import annotations

import asyncio
import logging
import threading
from pathlib import Path

from .domain import TaskStatus
from .repository import TaskRepository
from .tester import Tester
from .worktrees import GitError, WorktreeManager, git

log = logging.getLogger(__name__)


# --- Unmerged-work detection (v10.38) --------------------------------------
#
# Verification and obsolete completions never merge: a task can finish with
# files that exist only on its attempt branch (T092: the 228-line
# tests/test_integration_validation.py pinned the exact "分母不能为 0" and
# last-5 --history assertions and was never merged to the integration
# branch). Before such a completion closes the task, find_unmerged_source
# scans attempt worktrees newest-first, then the legacy task worktree, and
# returns the first one holding files the integration branch does not have.
# The caller routes it through this same merge queue. Content is compared by
# blob hash, so a file that merely matches integration is not "unmerged".

def _ref_blob(wt: WorktreeManager, path: str, ref: str) -> str | None:
    """Blob SHA of ``path`` on ``ref``, or None when the ref does not have it."""
    result = git(wt.repo, "rev-parse", f"{ref}:{path}", check=False)
    if result.returncode != 0:
        return None
    sha = result.stdout.strip()
    return sha or None


def _worktree_unmerged_files(wt: WorktreeManager, worktree: Path,
                             owned_files: set[str]) -> list[str]:
    """Files in ``worktree`` whose content differs from the integration branch.

    Modified/deleted tracked files, plus untracked files that are owned or
    live under tests/. Pipeline-created files outside the owned scope
    (e.g. calc_history.json) are ignored — they are not the task's work.
    """
    from .gates import git_state

    state = git_state(worktree, list(owned_files))
    if state["error"]:
        return []
    ref = (wt.integration_branch if wt.branch_exists(wt.integration_branch)
           else wt.default_branch)
    unmerged: list[str] = []
    for path in [*state["modified"], *state["untracked"], *state["conflicts"]]:
        if path in state["untracked"] and path not in owned_files \
                and not path.startswith("tests/"):
            continue
        target = worktree / path
        ref_blob = _ref_blob(wt, path, ref)
        if target.is_file():
            if ref_blob is None:
                unmerged.append(path)           # new file, not on the ref
            else:
                blob = git(worktree, "hash-object", path, check=False)
                if blob.returncode != 0 or blob.stdout.strip() != ref_blob:
                    unmerged.append(path)       # content differs from the ref
        elif ref_blob is not None:
            unmerged.append(path)               # deleted in the worktree
    return unmerged


def _branch_has_unmerged_commits(wt: WorktreeManager, attempt) -> bool:
    """True when the attempt branch holds commits its base does not."""
    if not attempt or not attempt.branch_name or not attempt.base_commit:
        return False
    if wt.is_branch_merged(attempt.branch_name):
        return False
    result = git(wt.repo, "rev-list", "--count",
                 f"{attempt.base_commit}..{attempt.branch_name}", check=False)
    try:
        return int(result.stdout.strip() or "0") > 0
    except ValueError:
        return False


def find_unmerged_source(wt: WorktreeManager, attempt_manager,
                         task_id: str, owned_files=None) -> tuple[Path, str, object] | None:
    """The worktree/branch/attempt holding files not on the integration branch.

    Scans attempt worktrees newest-first, then the legacy task worktree.
    Returns ``(path, branch, attempt)`` (attempt is None for the legacy
    worktree) or None when nothing is unmerged.
    """
    owned = set(owned_files or ())
    attempts = attempt_manager.history(task_id) if attempt_manager is not None else []
    for attempt in reversed(attempts):
        if not attempt.worktree_path:
            continue
        path = Path(attempt.worktree_path)
        if not path.is_dir():
            continue
        if _worktree_unmerged_files(wt, path, owned) \
                or _branch_has_unmerged_commits(wt, attempt):
            return (path, attempt.branch_name, attempt)
    legacy = wt.path_for(task_id)
    if legacy.is_dir():
        if _worktree_unmerged_files(wt, legacy, owned):
            return (legacy, wt.branch_for(task_id), None)
        branch = wt.branch_for(task_id)
        if wt.branch_exists(branch) and not wt.is_branch_merged(branch):
            result = git(wt.repo, "rev-list", "--count",
                         f"{wt.integration_branch}..{branch}", check=False)
            try:
                if int(result.stdout.strip() or "0") > 0:
                    return (legacy, branch, None)
            except ValueError:
                pass
    return None


class MergeQueue:
    def __init__(self, repo: TaskRepository, worktrees: WorktreeManager, tester: Tester,
                 cleanup: bool = True, attempt_manager=None):
        self.repo = repo
        self.wt = worktrees
        self.tester = tester
        self.cleanup = cleanup
        self.attempt_manager = attempt_manager
        self._lock = threading.Lock()          # one merge at a time, across threads

    def _workspace_ref(self, task_id: str) -> tuple[Path, str]:
        """The attempt worktree/branch when attempts are enabled, else the legacy one."""
        if self.attempt_manager is not None:
            attempt = self.attempt_manager.latest(task_id)
            if attempt and attempt.worktree_path and attempt.branch_name:
                return attempt.worktree_path, attempt.branch_name
        return self.wt.path_for(task_id), self.wt.branch_for(task_id)

    async def __call__(self, task_id: str,
                       source: tuple[Path, str, object] | None = None) -> TaskStatus:
        """Merge ``task_id``; ``source`` overrides the default worktree/branch/attempt.

        The scheduler passes the explicit source a verification/obsolete
        completion found (v10.38): the attempt whose files are not yet on
        integration — which is not necessarily the latest attempt.
        """
        return await asyncio.to_thread(self.process, task_id, source)

    def drain(self, project_id: str | None = None) -> dict[str, str]:
        out = {}
        for t in self.repo.list_tasks(project_id):
            if t["status"] == TaskStatus.MERGE_QUEUED.value:
                out[t["id"]] = self.process(t["id"]).value
        if project_id and self.cleanup:
            self.cleanup_superseded(project_id, async_run=True)
        return out

    def cleanup_superseded(self, project_id: str, *, async_run: bool = True) -> list[str]:
        """Clean leftover branches/worktrees for CANCELLED tasks once merge queue is empty."""
        prune = getattr(self.wt, "prune_superseded", None)
        if prune is None:
            return []
        tasks = self.repo.list_tasks(project_id)
        if any(t["status"] == TaskStatus.MERGE_QUEUED.value for t in tasks):
            return []
        cancelled = [t["id"] for t in tasks if t["status"] == TaskStatus.CANCELLED.value]
        if not cancelled:
            return []

        def run_cleanup() -> list[str]:
            try:
                cleaned = prune(cancelled)
                if cleaned:
                    log.info("cleaned superseded worktrees/branches for %s: %s",
                             project_id, ", ".join(cleaned))
                return cleaned
            except GitError as exc:
                log.warning("superseded cleanup for %s failed: %s", project_id, exc)
                return []

        if async_run:
            threading.Thread(target=run_cleanup, name=f"prune-{project_id}", daemon=True).start()
            return []
        return run_cleanup()
    def process(self, task_id: str,
                source: tuple[Path, str, object] | None = None) -> TaskStatus:
        # Hold the repository lock from `before` through tests and reset/complete: the
        # tests run *after* the merge, so another process merging in that window would
        # have its commit wiped by this task's `reset --hard before` (or merge --abort).
        with self._lock, self.wt.lock:
            status = self.repo.status_of(task_id)
            if status != TaskStatus.MERGE_QUEUED:
                return status
            integ = self.wt.ensure_integration()
            self._clean_integration(integ)
            if source is not None:
                path, branch, attempt = source
            else:
                path, branch = self._workspace_ref(task_id)
                attempt = (self.attempt_manager.latest(task_id)
                           if self.attempt_manager is not None else None)
            if attempt is not None:
                gate = self._integration_gate(task_id, attempt, path)
                self.repo.add_artifact(task_id, "INTEGRATION_GATE", gate.as_dict())
                if not gate.ok:
                    log.info("%s: integration gate refused the merge: %s",
                             task_id, gate.reasons())
                    return self.repo.merge_failed(task_id, gate.reasons())
            head_task = self.wt.commit_workspace(path, f"{task_id}: reviewed changes",
                                                 branch=branch)
            if self.wt.is_branch_merged(branch):
                return self._complete(task_id, git(integ, "rev-parse", "HEAD").stdout.strip(),
                                      attempt=attempt)
            before = git(integ, "rev-parse", "HEAD").stdout.strip()
            m = git(integ, "merge", "--no-ff", "--no-edit", "-m",
                    f"Merge {task_id} ({head_task[:10]})", branch, check=False)
            if m.returncode != 0:
                files = self._conflicts(integ)
                git(integ, "merge", "--abort", check=False)
                git(integ, "reset", "--hard", before, check=False)
                return self._conflict_rework(task_id, files, path, branch)
            report = self.tester.run_checks(
                integ, scope_files=self._integration_scope(task_id, head_task))
            self.repo.add_artifact(task_id, "REGRESSION_REPORT", report.model_dump(),
                                   commit_sha=git(integ, "rev-parse", "HEAD").stdout.strip())
            if not report.passed:
                git(integ, "reset", "--hard", before)
                return self.repo.merge_failed(task_id, [
                    ("The change passed on its own branch but broke the integration branch "
                     "after merging (it conflicts in behaviour with work merged earlier). "
                     "Make it pass together with the latest integration code."),
                    *report.failures()])
            sha = git(integ, "rev-parse", "HEAD").stdout.strip()
            return self._complete(task_id, sha, before=before, attempt=attempt)

    # ---------------------------------------------------------------- helpers
    def _integration_scope(self, task_id: str, head_task: str) -> list[str] | None:
        """Files whose tests must pass after this merge.

        The full suite is not run per task: the final acceptance gate owns it. This
        scope keeps the merge honest for what the merge actually touched — the task's
        own files plus everything the merged commits changed — while Interface and
        conflict checks still run above. Returning None falls back to the full suite,
        which is the behaviour when the changed-file list cannot be read.
        """
        paths: list[str] = []
        try:
            task = self.repo.task_spec(task_id)
            paths.extend(task.owned_files or [])
            changed = git(self.wt.integration_path, "diff", "--name-only",
                          f"{head_task}^", head_task, check=False).stdout
            paths.extend(changed.splitlines())
        except Exception as exc:  # noqa: BLE001 - never narrow on a broken probe
            log.warning("could not derive the integration scope for %s: %s", task_id, exc)
            return None
        scope = [p.strip() for p in paths if p and p.strip()]
        return scope or None

    def _integration_gate(self, task_id: str, attempt, path: Path):
        from .gates import IntegrationGate
        from .gitdiff import collect_diff
        from .tester import TestReport

        artifact = self.repo.latest_artifact(task_id, "TEST_REPORT")
        report = None
        if artifact:
            try:
                report = TestReport.model_validate(artifact["metadata"])
            except ValueError:
                report = None
        diff = collect_diff(path, attempt.base_commit)
        return IntegrationGate().evaluate(
            self.repo, task_id, attempt=attempt, workspace=path,
            test_report=report, diff=diff, worktrees=self.wt)

    def _complete(self, task_id: str, sha: str, before: str | None = None,
                  attempt=None) -> TaskStatus:
        try:
            self.repo.record_merge(task_id, sha)
        except Exception:
            # The commit is already on integration but the DB refused to record it
            # (a contract/review guard, or a stale MERGE row). Roll the merge back so
            # the integration branch never contains a commit the database denies —
            # otherwise every later drain fails on the same sha and the task is stuck
            # in MERGE_QUEUED forever.
            if before:
                git(self.wt.integration_path, "reset", "--hard", before, check=False)
            raise
        if attempt is None:
            attempt = (self.attempt_manager.latest(task_id)
                       if self.attempt_manager is not None else None)
        if attempt is not None:
            self.attempt_manager.finish(attempt, status="SUCCEEDED", final_commit=sha)
            if before:
                from .gates import IntegrationManager

                IntegrationManager(self.repo).record(
                    self.repo.get_task(task_id)["project_id"], task_id,
                    attempt=attempt, source_commit=sha,
                    integration_before=before, integration_after=sha)
        # Attempt worktrees are evidence: keep them. Legacy task worktrees keep the
        # previous cleanup behaviour.
        if self.cleanup and attempt is None:
            try:
                self.wt.remove_task(task_id)
            except GitError as exc:  # cleanup failure never undoes a merge
                log.warning("cleanup of %s failed: %s", task_id, exc)
        # Scope the unlock to the merged task's project and plan: an unscoped sweep
        # marks other projects' (and superseded plans') PENDING tasks READY.
        project_id = self.repo.get_task(task_id)["project_id"]
        plan = self.repo.latest_plan(project_id)
        self.repo.promote_ready(project_id, task_ids=plan["task_ids"] if plan else None)
        return TaskStatus.COMPLETED

    def _clean_integration(self, integ: Path) -> None:
        """Recover from a crash mid-merge: abort and drop anything uncommitted."""
        git(integ, "merge", "--abort", check=False)
        git(integ, "reset", "--hard", "HEAD", check=False)
        git(integ, "clean", "-fdq", check=False)

    @staticmethod
    def _conflicts(cwd: Path) -> list[str]:
        out = git(cwd, "diff", "--name-only", "--diff-filter=U", check=False).stdout
        return [f for f in out.splitlines() if f]

    def _conflict_rework(self, task_id: str, files: list[str],
                         task_path: Path | None = None,
                         branch: str | None = None) -> TaskStatus:
        task_path = task_path or self.wt.path_for(task_id)
        branch = branch or self.wt.branch_for(task_id)
        # Bring integration into the task branch; leave conflict markers for the Developer.
        with self.wt.lock:
            r = git(task_path, "merge", "--no-ff", "--no-edit", self.wt.integration_branch,
                    check=False)
        if r.returncode == 0:
            # Merged cleanly in this direction: re-test and re-review the combined code.
            return self.repo.merge_failed(task_id, [
                ("The integration branch moved on; it has been merged into your branch. "
                 "Re-check that the task still works with the new code.")])
        files = self._conflicts(task_path) or files
        return self.repo.merge_failed(task_id, [
            "Merge conflict with work merged earlier. The merge is in progress in your "
            "workspace; resolve every conflict marker (<<<<<<< ======= >>>>>>>) in: "
            + ", ".join(files) + ". Keep both features working; do not drop either side."])
