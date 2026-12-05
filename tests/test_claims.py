import os
import threading
import time

import pytest

from ai_dev_team.db import Database
from ai_dev_team.domain import TaskSpec
from ai_dev_team.domain import TaskStatus as S
from ai_dev_team.repository import ProcessProbe, TaskRepository, TransitionError


def make(repo, n):
    repo.create_tasks([TaskSpec(id=f"t{i}", project_id="p1", title=f"t{i}", description="x",
                                acceptance_criteria=["ok"]) for i in range(n)])
    repo.promote_ready()


def test_concurrent_claims_never_double_assign(repo, tmp_path):
    make(repo, 20)
    workers = [f"w{i}" for i in range(8)]
    for w in workers:
        repo.register_agent(w, "DEVELOPER")
    claimed: list[tuple[str, str]] = []
    lock = threading.Lock()

    def worker(wid):
        # each thread uses its own connections, like separate processes would
        r = TaskRepository(Database(repo.db.path))
        while True:
            c = r.claim_next(wid, "m", 60)
            if c is None:
                if not any(t["status"] == "READY" for t in r.list_tasks()):
                    return
                continue
            with lock:
                claimed.append((c.task.id, wid))
            r.mark_running(c)
            r.finish_execution(c, success=True, exit_code=0)

    threads = [threading.Thread(target=worker, args=(w,)) for w in workers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    ids = [t for t, _ in claimed]
    assert sorted(ids) == sorted(f"t{i}" for i in range(20))
    assert len(ids) == len(set(ids))


def test_claim_and_promote_scope_to_plan(repo):
    repo.create_tasks([TaskSpec(id=f"t{i}", project_id="p1", title=f"t{i}", description="x",
                                acceptance_criteria=["ok"]) for i in range(3)])
    assert repo.promote_ready("p1", task_ids=["t1"]) == ["t1"]
    assert repo.status_of("t0") == S.PENDING
    assert repo.status_of("t2") == S.PENDING
    claim = repo.claim_next("developer-a", "m", 60, "p1", ["t1"])
    assert claim is not None and claim.task.id == "t1"
    assert repo.claim_next("developer-b", "m", 60, "p1", ["t1"]) is None
    assert repo.claim_next("developer-b", "m", 60, "p1", []) is None


def test_new_plan_cancels_previous_unfinished_tasks(repo):
    repo.create_tasks([TaskSpec(id=f"t{i}", project_id="p1", title=f"t{i}", description="x",
                                acceptance_criteria=["ok"]) for i in range(2)])
    repo.save_plan("p1", "new request", {"tasks": []}, ["t1"])
    assert repo.status_of("t0") == S.CANCELLED
    assert repo.status_of("t1") == S.PENDING
    assert repo.promote_ready("p1", task_ids=["t1"]) == ["t1"]
    assert repo.claim_next("developer-a", "m", 60, "p1", ["t0"]) is None
    assert repo.claim_next("developer-a", "m", 60, "p1", ["t1"]).task.id == "t1"


def test_worker_holds_one_task_at_a_time(repo):
    make(repo, 3)
    assert repo.claim_next("developer-a", "m", 60) is not None
    assert repo.claim_next("developer-a", "m", 60) is None
    assert repo.claim_next("developer-b", "m", 60) is not None


def test_expired_lease_recovered_and_stale_worker_rejected(repo):
    make(repo, 1)
    c = repo.claim_next("developer-a", "m", 60)
    repo.mark_running(c)
    assert repo.recover_expired_leases(now=time.time()) == []          # lease still valid
    assert repo.recover_expired_leases(now=time.time() + 120) == ["t0"]
    assert repo.status_of("t0") == S.READY
    assert repo.get_task("t0")["retry_count"] == 0                      # not a rework attempt
    with pytest.raises(TransitionError):                                # zombie worker returns
        repo.finish_execution(c, success=True, exit_code=0)
    c2 = repo.claim_next("developer-b", "m", 60)
    assert c2.task.id == "t0" and c2.execution_id != c.execution_id


def test_process_probe_unknown_waits_for_expiry(repo):
    make(repo, 1)
    c = repo.claim_next("developer-a", "m", 3600)
    repo.process_probe = ProcessProbe(probe=lambda pid: None)
    assert repo.recover_expired_leases(now=time.time()) == []
    assert repo.status_of("t0") == S.ASSIGNED
    with repo.db.transaction() as conn:
        conn.execute("UPDATE tasks SET lease_expires_at=? WHERE id=?",
                     (time.time() - 1, c.task.id))
    assert repo.recover_expired_leases() == ["t0"]
    assert repo.status_of("t0") == S.READY


def test_process_probe_self_check():
    assert ProcessProbe().self_check() is True
    assert ProcessProbe(probe=lambda pid: None).self_check() is False


def test_lease_renewal(repo):
    make(repo, 1)
    repo.claim_next("developer-a", "m", 1)
    assert repo.renew_lease("t0", "developer-a", 300)
    assert not repo.renew_lease("t0", "developer-b", 300)
    assert repo.recover_expired_leases(now=time.time() + 10) == []


def test_restart_recovery_on_existing_db(repo):
    make(repo, 2)
    c = repo.claim_next("developer-a", "m", 0)  # simulate a crash: lease expires immediately
    time.sleep(0.01)
    fresh = TaskRepository(Database(repo.db.path))   # "restarted" process
    fresh.db.initialize()                             # idempotent migration
    assert fresh.recover_expired_leases() == [c.task.id]
    assert {t["status"] for t in fresh.list_tasks()} == {"READY"}


def test_dead_worker_lease_recovered_before_expiry(repo, monkeypatch):
    """A killed run must not leave a task 开发中 until the lease times out."""
    make(repo, 1)
    c = repo.claim_next("developer-a", "m", 3600)          # lease valid for an hour
    repo.mark_running(c)
    assert repo.recover_expired_leases(now=time.time()) == []   # worker still alive
    monkeypatch.setattr("ai_dev_team.repository._pid_alive", lambda pid: False)
    assert repo.recover_expired_leases() == [c.task.id]     # worker gone: back to READY now
    assert repo.status_of("t0") == S.READY
    assert repo.get_task("t0")["retry_count"] == 0           # not a rework attempt
    with pytest.raises(TransitionError):                     # zombie worker returns
        repo.finish_execution(c, success=True, exit_code=0)


def test_release_process_leases_hands_back_own_claims(repo):
    """Graceful stop: the run process returns its own claims at once."""
    make(repo, 2)
    c1 = repo.claim_next("developer-a", "m", 3600)
    repo.claim_next("developer-b", "m", 3600)
    assert sorted(repo.release_process_leases()) == ["t0", "t1"]
    assert {t["status"] for t in repo.list_tasks()} == {"READY"}
    with pytest.raises(TransitionError):
        repo.finish_execution(c1, success=True, exit_code=0)


def test_release_process_leases_spares_other_workers(repo):
    make(repo, 1)
    repo.claim_next("developer-a", "m", 3600)
    assert repo.release_process_leases(pid=os.getpid() + 12345) == []  # another process
    assert repo.status_of("t0") == S.ASSIGNED


def test_recover_expired_leases_is_project_scoped(repo):
    """Starting one project's run must not steal another project's stale lease."""
    make(repo, 1)
    assert repo.claim_next("developer-a", "m", 60) is not None
    later = time.time() + 120                      # lease expired
    assert repo.recover_expired_leases(now=later, project_id="p2") == []
    assert repo.status_of("t0") == S.ASSIGNED
    assert repo.recover_expired_leases(now=later, project_id="p1") == ["t0"]
    assert repo.status_of("t0") == S.READY


def test_claim_tags_the_execution_and_run_membership(repo):
    make(repo, 1)
    repo.start_run("r1", "run", project_id="p1")
    scoped = TaskRepository(Database(repo.db.path), run_id="r1")
    claim = scoped.claim_next("developer-a", "m", 60)
    assert claim is not None
    with repo.db.connect() as conn:
        row = conn.execute("SELECT run_id FROM executions WHERE id=?",
                           (claim.execution_id,)).fetchone()
    assert row["run_id"] == "r1"
    assert repo.run("r1")["task_ids"] == ["t0"]

    scoped.mark_running(claim)
    scoped.finish_execution(claim, success=True, exit_code=0)
    with repo.db.connect() as conn:
        row = conn.execute(
            "SELECT run_id FROM events WHERE task_id='t0' AND event_type='TASK_TRANSITION' "
            "ORDER BY id DESC LIMIT 1").fetchone()
    assert row["run_id"] == "r1"


def test_new_plan_refuses_while_a_task_is_running(repo):
    make(repo, 1)
    claim = repo.claim_next("developer-a", "m", 60)
    assert claim is not None
    repo.mark_running(claim)
    with pytest.raises(TransitionError, match="正在执行"):
        repo.save_plan("p1", "new", {"tasks": []}, [])
    assert repo.status_of("t0") == S.RUNNING
