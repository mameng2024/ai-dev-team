"""Review and Integration gates.

A task only enters integration when every hard condition holds:

1. all required dependencies are COMPLETED,
2. the test gate passed,
3. the latest independent review is PASS,
4. the attempt has a full-SHA baseline and a clean-enough worktree,
5. the integration target exists,
6. there are no unresolved conflicts.

``blocked`` means the gate cannot judge the task under the current conditions
(missing test report, missing attempt, no integration branch); it is not a code
quality failure.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .baseline import is_full_sha
from .domain import TaskStatus
from .gitdiff import is_junk
from .repository import TaskRepository
from .worktrees import GitError, git


@dataclass
class GateCheck:
    name: str
    passed: bool
    detail: str = ""

    def as_dict(self) -> dict:
        return {"name": self.name, "passed": self.passed, "detail": self.detail}


@dataclass
class GateReport:
    checks: list[GateCheck] = field(default_factory=list)
    blocked: bool = False

    @property
    def ok(self) -> bool:
        return not self.blocked and all(c.passed for c in self.checks)

    def reasons(self) -> list[str]:
        return [f"{c.name}: {c.detail}" if c.detail else c.name
                for c in self.checks if not c.passed]

    def as_dict(self) -> dict:
        return {"ok": self.ok, "blocked": self.blocked,
                "checks": [c.as_dict() for c in self.checks],
                "reasons": self.reasons()}


def git_state(workspace: Path, owned_files: list[str] | tuple[str, ...] = (),
              exclude: set[str] | None = None) -> dict:
    """Read-only worktree state: untracked files, conflicts and dirty tracked files.

    ``exclude`` are paths the pipeline itself created (e.g. a data file the
    acceptance commands generate while running the tests): they stay listed
    under ``untracked`` for information but do not count as ``outside_scope``.
    """
    ws = Path(workspace)
    out = {"untracked": [], "outside_scope": [], "conflicts": [], "modified": [],
           "ok": True, "error": None}
    if not ws.is_dir():
        out.update(ok=False, error="workspace missing")
        return out
    try:
        raw = git(ws, "status", "--porcelain", "-uall", check=False)
    except (GitError, OSError) as exc:
        out.update(ok=False, error=str(exc))
        return out
    if raw.returncode != 0:
        out.update(ok=False, error=(raw.stderr or raw.stdout).strip()[:400])
        return out
    owned = set(owned_files or ())
    excluded = set(exclude or ())
    for line in raw.stdout.splitlines():
        if len(line) < 4:
            continue
        code, path = line[:2], line[3:].strip()
        if is_junk(path):
            continue
        if code == "??":
            out["untracked"].append(path)
            if owned and path not in owned and path not in excluded:
                out["outside_scope"].append(path)
        elif code.strip() in {"UU", "AA", "DD", "AU", "UA", "DU", "UD"}:
            out["conflicts"].append(path)
        else:
            out["modified"].append(path)
    return out


class ReviewGate:
    """Hard checks the Reviewer must pass before a verdict can be trusted."""

    def evaluate(self, repo: TaskRepository, task_id: str, *,
                 attempt=None, workspace: Path | None = None,
                 test_report=None, diff=None) -> GateReport:
        checks: list[GateCheck] = []
        blocked = False

        open_deps = repo.unfinished_dependencies(task_id)
        checks.append(GateCheck("dependencies", not open_deps,
                                "" if not open_deps else f"open: {open_deps}"))

        if test_report is None:
            checks.append(GateCheck("tests", False, "no test report"))
            blocked = True
        else:
            checks.append(GateCheck("tests", bool(test_report.passed),
                                    "" if test_report.passed else "test command failed"))

        if diff is None:
            checks.append(GateCheck("diff", False, "no diff"))
            blocked = True
        else:
            checks.append(GateCheck("diff", not diff.empty,
                                    "" if not diff.empty else "no code changes"))
            checks.append(GateCheck("deleted-tests", not diff.deleted_tests,
                                    ", ".join(diff.deleted_tests)))
            checks.append(GateCheck("conflict-markers", not diff.conflict_markers,
                                    ", ".join(diff.conflict_markers)))

        if attempt is not None:
            checks.append(GateCheck("baseline", is_full_sha(attempt.base_commit),
                                    attempt.base_commit or "no base commit"))
            checks.append(GateCheck("attempt-worktree",
                                    bool(attempt.worktree_path),
                                    str(attempt.worktree_path or "no worktree")))

        if workspace is not None:
            state = git_state(workspace, repo.task_spec(task_id).owned_files)
            checks.append(GateCheck("git-conflicts", not state["conflicts"],
                                    ", ".join(state["conflicts"])))
            checks.append(GateCheck("git-untracked-scope", not state["outside_scope"],
                                    ", ".join(state["outside_scope"])))
        return GateReport(checks=checks, blocked=blocked)


class IntegrationGate(ReviewGate):
    """Everything ReviewGate checks, plus the merge target and review verdict."""

    def evaluate(self, repo: TaskRepository, task_id: str, *,
                 attempt=None, workspace: Path | None = None,
                 test_report=None, diff=None, worktrees=None) -> GateReport:
        report = super().evaluate(repo, task_id, attempt=attempt, workspace=workspace,
                                  test_report=test_report, diff=diff)
        review = repo.latest_review(task_id)
        report.checks.append(GateCheck(
            "review-pass", bool(review and review.get("verdict") == "PASS"),
            "no PASS review" if not review else str(review.get("verdict"))))
        # v10.38: an obsolete completion never ran the test commands, so there
        # is no TEST_REPORT — but the deterministic symbol check recorded as
        # the program review row IS the evidence for a task with no code
        # change, and the merge queue still runs the post-merge regression.
        # Without this the missing report strands the files the completion
        # queued for merge and sends an already-done task back to REWORK.
        if (review and review.get("verdict") == "PASS"
                and review.get("reviewer_model") == "obsolete-check"):
            for check in report.checks:
                if check.name == "tests" and not check.passed \
                        and check.detail == "no test report":
                    check.passed = True
                    check.detail = ("obsolete check: no code change to test; "
                                    "post-merge regression still runs")
            if all(c.passed for c in report.checks):
                report.blocked = False
        if worktrees is None:
            report.checks.append(GateCheck("integration-target", False,
                                           "no worktree manager"))
        else:
            exists = worktrees.branch_exists(worktrees.integration_branch)
            report.checks.append(GateCheck(
                "integration-target", exists,
                "" if exists else f"{worktrees.integration_branch} does not exist"))
        if workspace is not None:
            state = git_state(workspace, repo.task_spec(task_id).owned_files)
            report.checks.append(GateCheck("unresolved-merge", not state["conflicts"],
                                           ", ".join(state["conflicts"])))
        return report


class IntegrationManager:
    """Records each merge into the integration branch as a first-class row."""

    def __init__(self, repo: TaskRepository):
        self.repo = repo

    def record(self, project_id: str, task_id: str, *, attempt=None,
               source_commit: str, integration_before: str,
               integration_after: str, status: str = "MERGED") -> str:
        import uuid

        record_id = str(uuid.uuid4())
        with self.repo.db.transaction() as conn:
            conn.execute(
                """INSERT INTO integration_records(
                       id,project_id,task_id,attempt_id,source_commit,
                       integration_before,integration_after,status)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (record_id, project_id, task_id,
                 attempt.id if attempt is not None else None, source_commit,
                 integration_before, integration_after, status))
            self.repo._event(conn, "INTEGRATION_RECORDED", task_id=task_id,
                             project_id=project_id,
                             integration_before=integration_before,
                             integration_after=integration_after,
                             source_commit=source_commit, status=status)
        return record_id

    def history(self, project_id: str) -> list[dict]:
        with self.repo.db.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM integration_records WHERE project_id=? "
                "ORDER BY merged_at, rowid", (project_id,)).fetchall()]


def integration_ready(repo: TaskRepository, task_id: str) -> bool:
    """Cheap guard used before moving a task to MERGE_QUEUED."""
    if repo.status_of(task_id) != TaskStatus.REVIEWING:
        return False
    review = repo.latest_review(task_id)
    return bool(review and review.get("verdict") == "PASS")
