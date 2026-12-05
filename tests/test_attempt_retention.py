"""Attempt-evidence cleanup: pure selection, worktree removal, sweep.

Attempts keep their branch + worktree after a task closes (evidence for
inspection and the post-merge undo), but only until the history cleanup
ages them out: the cleanup's own 「保留最近 N 天」 days value decides, and
the git evidence goes while the database rows stay. days <= 0 disables
the history cleanup, attempts included.
"""
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ai_dev_team.domain import TaskSpec
from ai_dev_team.retention import (
    AttemptEvidence,
    parse_db_timestamp,
    prune_expired_attempts,
    select_tasks_to_prune,
)
from ai_dev_team.settings_server import _prune_attempt_evidence
from ai_dev_team.worktrees import WorktreeManager, git

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)


def rec(task_id, task_status, attempt_status, finished_days_ago, attempt_id=None):
    fin = None if finished_days_ago is None else NOW - timedelta(days=finished_days_ago)
    return AttemptEvidence(task_id=task_id, attempt_id=attempt_id or f"{task_id}-a1",
                           task_status=task_status, attempt_status=attempt_status,
                           finished_at=fin)


# ------------------------------------------------------------- selection

def test_terminal_and_expired_is_selected():
    records = [rec("t1", "COMPLETED", "SUCCEEDED", 8)]
    assert select_tasks_to_prune(records, now=NOW, days=7) == ["t1"]


def test_terminal_but_within_retention_is_kept():
    records = [rec("t1", "COMPLETED", "SUCCEEDED", 6)]
    assert select_tasks_to_prune(records, now=NOW, days=7) == []


def test_exactly_at_boundary_is_not_yet_expired():
    records = [rec("t1", "COMPLETED", "SUCCEEDED", 7)]
    assert select_tasks_to_prune(records, now=NOW, days=7) == []


def test_cleanup_days_decide_what_is_pruned():
    records = [rec("t1", "COMPLETED", "SUCCEEDED", 8)]
    assert select_tasks_to_prune(records, now=NOW, days=30) == []
    assert select_tasks_to_prune(records, now=NOW, days=7) == ["t1"]


def test_active_task_is_never_selected():
    records = [rec("t1", "RUNNING", "SUCCEEDED", 40),
               rec("t2", "MERGED", "SUCCEEDED", 40),
               rec("t3", "PENDING", "FAILED", 40)]
    assert select_tasks_to_prune(records, now=NOW, days=7) == []


def test_task_with_a_live_attempt_keeps_all_evidence():
    records = [rec("t1", "COMPLETED", "SUCCEEDED", 40, attempt_id="t1-a1"),
               rec("t1", "COMPLETED", "RUNNING", None, attempt_id="t1-a2")]
    assert select_tasks_to_prune(records, now=NOW, days=7) == []


def test_recent_latest_attempt_keeps_older_attempts_too():
    # The undo window is measured from when the task closed (its latest
    # attempt), not from an early failed try.
    records = [rec("t1", "COMPLETED", "FAILED", 40, attempt_id="t1-a1"),
               rec("t1", "COMPLETED", "SUCCEEDED", 2, attempt_id="t1-a2")]
    assert select_tasks_to_prune(records, now=NOW, days=7) == []


def test_unknown_finish_time_is_kept():
    records = [rec("t1", "COMPLETED", "SUCCEEDED", None)]
    assert select_tasks_to_prune(records, now=NOW, days=7) == []


def test_cancelled_task_and_failed_attempt_count_as_closed():
    records = [rec("t1", "CANCELLED", "ABANDONED", 10),
               rec("t2", "COMPLETED", "FAILED", 9)]
    assert select_tasks_to_prune(records, now=NOW, days=7) == ["t1", "t2"]


def test_parse_db_timestamp():
    dt = parse_db_timestamp("2026-11-01 10:00:00")
    assert dt == datetime(2026, 11, 1, 10, 0, tzinfo=UTC)
    assert parse_db_timestamp(None) is None
    assert parse_db_timestamp("") is None
    assert parse_db_timestamp("not a date") is None


# ------------------------------------------------------------- execution

def _commit_file(repo: Path, name: str, text: str, message: str) -> str:
    (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def _origin(tmp_path: Path) -> tuple[Path, str]:
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-b", "main")
    base = _commit_file(origin, "app.py", "VALUE = 1\n", "base")
    git(origin, "checkout", "-b", "aidt/p1/integration")
    _commit_file(origin, "app.py", "VALUE = 2\n", "integration")
    git(origin, "checkout", "main")
    return origin, base


def _closed_task_with_attempt(repo, wt, task_id, attempt_id, finished_at):
    """A COMPLETED task whose single SUCCEEDED attempt has a real worktree."""
    repo.create_task(TaskSpec(id=task_id, project_id="p1", title=task_id,
                              description="x", acceptance_criteria=["ok"]))
    base = _base_commit(wt)
    path = wt.ensure_attempt(task_id, attempt_id, base)
    branch = wt.branch_for_attempt(task_id, attempt_id)
    with repo.db.transaction() as conn:
        conn.execute("UPDATE tasks SET status='COMPLETED' WHERE id=?", (task_id,))
        conn.execute(
            """INSERT INTO task_attempts(
                   id, task_id, attempt_no, base_commit, base_branch,
                   base_integration_commit, worktree_path, branch_name,
                   status, finished_at)
               VALUES(?,?,1,?,'main',?,?,?,'SUCCEEDED',?)""",
            (attempt_id, task_id, base, base, str(path), branch, finished_at))
    return path, branch


def _base_commit(wt) -> str:
    return git(wt.repo, "rev-parse", "main").stdout.strip()


def test_remove_attempt_deletes_worktree_and_branch_but_not_integration(repo, tmp_path):
    origin, base = _origin(tmp_path)
    wt = WorktreeManager(origin, "p1")
    path = wt.ensure_attempt("t1", "a1", base)
    branch = wt.branch_for_attempt("t1", "a1")
    assert wt.attempt_evidence_exists("t1", "a1")

    wt.remove_attempt("t1", "a1")

    assert not path.exists()
    assert not wt.attempt_evidence_exists("t1", "a1")
    assert not wt.branch_exists(branch)
    # The integration branch and its worktree are never the sweep's business.
    assert wt.branch_exists(wt.integration_branch)


def test_sweep_prunes_expired_task_and_keeps_db_rows(repo, tmp_path):
    origin, _base = _origin(tmp_path)
    wt = WorktreeManager(origin, "p1")
    path, branch = _closed_task_with_attempt(
        repo, wt, "old-task", "old-a1", "2026-10-01 00:00:00")

    pruned = prune_expired_attempts(repo, wt, days=7, now=NOW)

    assert pruned == ["old-task"]
    assert not path.exists()
    assert not wt.branch_exists(branch)
    assert wt.branch_exists(wt.integration_branch)
    # Database records stay: the history is kept, only git evidence goes.
    with repo.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) c FROM tasks WHERE id='old-task'"
                            ).fetchone()["c"] == 1
        assert conn.execute("SELECT COUNT(*) c FROM task_attempts "
                            "WHERE id='old-a1'").fetchone()["c"] == 1


def test_sweep_keeps_recent_task_evidence(repo, tmp_path):
    origin, _base = _origin(tmp_path)
    wt = WorktreeManager(origin, "p1")
    path, branch = _closed_task_with_attempt(
        repo, wt, "new-task", "new-a1", "2026-12-04 00:00:00")

    pruned = prune_expired_attempts(repo, wt, days=7, now=NOW)

    assert pruned == []
    assert path.exists()
    assert wt.branch_exists(branch)


def test_sweep_with_zero_days_prunes_nothing(repo, tmp_path):
    # days <= 0 disables the history cleanup — attempt evidence included,
    # however old the closed task is.
    origin, _base = _origin(tmp_path)
    wt = WorktreeManager(origin, "p1")
    path, branch = _closed_task_with_attempt(
        repo, wt, "old-task", "old-a1", "2026-10-01 00:00:00")

    assert prune_expired_attempts(repo, wt, days=0, now=NOW) == []
    assert prune_expired_attempts(repo, wt, days=-3, now=NOW) == []
    assert path.exists()
    assert wt.branch_exists(branch)


def test_history_cleanup_prunes_attempts_with_the_same_days(repo, tmp_path):
    # _prune_attempt_evidence is the exact call /api/prune and the startup
    # retention pass make with the history cleanup's days value: one clock
    # for history rows and attempt evidence alike.
    origin, _base = _origin(tmp_path)
    with repo.db.transaction() as conn:
        conn.execute("UPDATE projects SET repo_path=? WHERE id='p1'",
                     (str(origin),))
    wt = WorktreeManager(origin, "p1")
    real_now = datetime.now(UTC)
    old_fin = (real_now - timedelta(days=65)).strftime("%Y-%m-%d %H:%M:%S")
    new_fin = (real_now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    old_path, old_branch = _closed_task_with_attempt(
        repo, wt, "old-task", "old-a1", old_fin)
    new_path, new_branch = _closed_task_with_attempt(
        repo, wt, "new-task", "new-a1", new_fin)

    # days=0: the whole cleanup is disabled, attempts untouched.
    assert _prune_attempt_evidence(repo, 0) == []
    assert old_path.exists() and wt.branch_exists(old_branch)

    assert _prune_attempt_evidence(repo, 7) == ["old-task"]
    assert not old_path.exists()
    assert not wt.branch_exists(old_branch)
    # The recent task keeps its evidence; integration and DB rows stay.
    assert new_path.exists() and wt.branch_exists(new_branch)
    assert wt.branch_exists(wt.integration_branch)
    with repo.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) c FROM task_attempts "
                            "WHERE id='old-a1'").fetchone()["c"] == 1
