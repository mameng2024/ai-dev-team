import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from ai_dev_team.domain import Claim, ExecutionResult, ReviewResult, TaskSpec, TaskStatus
from ai_dev_team.executors import DryRunExecutor
from ai_dev_team.scheduler import DurableScheduler, Scheduler, WorkerSpec
from ai_dev_team.tester import TestReport
from ai_dev_team.verification import VerificationResult

WORKERS = [WorkerSpec("developer-a", "deepseek/deepseek-flash"),
           WorkerSpec("developer-b", "deepseek/deepseek-flash")]


def test_scheduler_respects_parallel_limit():
    async def run():
        active = 0
        peak = 0

        async def worker(task, worker_id):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1

        tasks = [
            (TaskSpec(id=f"t{i}", project_id="p", title=f"T{i}", description="x"), f"w{i%2}")
            for i in range(6)
        ]
        await Scheduler(2).run_batch(tasks, worker)
        assert peak == 2

    asyncio.run(run())


def specs(edges):
    return [TaskSpec(id=k, project_id="p1", title=k, description="x",
                     acceptance_criteria=["ok"], dependencies=v) for k, v in edges.items()]


def test_complexity_routing_overrides_the_worker_main_model(repo):
    worker = WorkerSpec("developer-a", "base/model")
    sched = DurableScheduler(repo, DryRunExecutor(0.01), [worker], lambda c: Path("."),
                             routing={"simple": "route/simple", "complex": "route/complex"})
    complex_task = TaskSpec(id="t", project_id="p1", title="t", description="x",
                            required_capabilities=["complex"])
    simple_task = TaskSpec(id="s", project_id="p1", title="s", description="x",
                           required_capabilities=["simple"])
    plain = TaskSpec(id="p", project_id="p1", title="p", description="x")
    assert sched.model_for(complex_task, worker) == "route/complex"
    assert sched.model_for(simple_task, worker) == "route/simple"
    assert sched.model_for(plain, worker) == "base/model"

def test_complexity_without_a_route_uses_the_developer_main_model(repo):
    worker = WorkerSpec("developer-a", "agnes/agnes-3.0-flash")
    scheduler = DurableScheduler(repo, DryRunExecutor(0.01), [worker], lambda claim: Path("."))
    task = TaskSpec(id="t", project_id="p1", title="t", description="x",
                    required_capabilities=["simple"])
    assert scheduler.model_for(task, worker) == "agnes/agnes-3.0-flash"

def test_executor_receives_selected_primary_model_and_prepared_prompt(repo):
    worker = WorkerSpec("developer-a", "agnes/agnes-3.0-flash")
    repo.create_task(TaskSpec(id="p1:T1", project_id="p1", title="t", description="d",
                              acceptance_criteria=["ok"], required_capabilities=["simple"]))

    class CapturingExecutor:
        def __init__(self):
            self.model = None
            self.prompt = None

        def prepare_prompt(self, task, rework_notes, workspace):
            return "prepared Agnes prompt"

        async def execute(self, task, workspace, model, worker_id, timeout=None,
                          rework_notes=None, prompt=None):
            self.model, self.prompt = model, prompt
            now = datetime.now(UTC)
            return ExecutionResult(execution_id="e1", task_id=task.id, worker_id=worker_id,
                                   exit_code=0, prompt=prompt, started_at=now, finished_at=now)

        async def cancel(self, execution_id):
            return None

    executor = CapturingExecutor()
    scheduler = DurableScheduler(repo, executor, [worker], lambda claim: Path("."),
                                 poll_seconds=0.01)
    asyncio.run(scheduler.run_until_idle())
    assert executor.model == "agnes/agnes-3.0-flash"
    assert executor.prompt == "prepared Agnes prompt"
    call = repo.model_calls(task_id="p1:T1")[0]
    assert call["model"] == executor.model
    assert repo.model_call(call["id"])["input_text"] == executor.prompt


def test_routed_model_is_written_to_the_task(repo):
    repo.create_task(TaskSpec(id="t", project_id="p1", title="t", description="x",
                              acceptance_criteria=["ok"], required_capabilities=["complex"]))
    sched = DurableScheduler(
        repo, DryRunExecutor(0.01), [WorkerSpec("developer-a", "base/model")],
        lambda c: Path("."), routing={"complex": "route/complex"}, poll_seconds=0.01)
    asyncio.run(sched.run_until_idle())
    assert repo.get_task("t")["assigned_model"] == "route/complex"


def test_two_developers_take_different_tasks(repo):
    repo.create_tasks(specs({f"t{i}": [] for i in range(6)}))
    ex = DryRunExecutor(delay=0.05)
    sched = DurableScheduler(repo, ex, WORKERS, lambda c: Path("."), poll_seconds=0.01)
    report = asyncio.run(sched.run_until_idle())
    ids = [t for t, _ in report.claimed]
    assert sorted(ids) == [f"t{i}" for i in range(6)] and len(set(ids)) == 6
    assert {w for _, w in report.claimed} == {"developer-a", "developer-b"}
    assert report.peak_concurrency == 2
    assert set(report.outcomes.values()) == {"TESTING"}   # P3 gate takes over from here


def test_dag_runs_in_dependency_order_with_simulated_pipeline(repo):
    # a -> (b, c) -> d ; pipeline stub: review PASS + merge so dependants unlock
    repo.create_tasks(specs({"a": [], "b": ["a"], "c": ["a"], "d": ["b", "c"]}))
    order: list[str] = []

    async def pipeline(tid):
        repo.start_review(tid)
        repo.apply_review(ReviewResult(task_id=tid, verdict="PASS", score=90,
                                       reviewer_model="deepseek/deepseek-v4-pro"))
        repo.record_merge(tid, f"sha-{tid}")
        order.append(tid)

    sched = DurableScheduler(repo, DryRunExecutor(0.02), WORKERS, lambda c: Path("."),
                             poll_seconds=0.01, on_testing=pipeline)
    asyncio.run(sched.run_until_idle())
    assert order[0] == "a" and order[-1] == "d" and set(order[1:3]) == {"b", "c"}
    assert {t["status"] for t in repo.list_tasks()} == {"COMPLETED"}


def test_task_with_all_required_functions_already_present_is_completed(repo, tmp_path):
    (tmp_path / "textstats").mkdir()
    (tmp_path / "textstats" / "readability.py").write_text(
        "def sentence_count(text):\n    return 1\n")
    repo.create_tasks([TaskSpec(
        id="x", project_id="p1", title="Implement readability",
        description="Implement sentence_count", acceptance_criteria=["works"],
        owned_files=["textstats/readability.py"], required_symbols=["sentence_count"]),
        TaskSpec(id="y", project_id="p1", title="Next", description="after x",
                 acceptance_criteria=["works"], dependencies=["x"])])
    ex = DryRunExecutor()
    sched = DurableScheduler(repo, ex, WORKERS, lambda c: tmp_path, poll_seconds=0.01)
    report = asyncio.run(sched.run_until_idle())
    assert [c[0] for c in ex.calls] == ["y"]          # x skipped, its dependent still runs
    assert report.outcomes["x"] == "COMPLETED"
    assert repo.status_of("x").value == "COMPLETED"
    assert repo.latest_execution("x")["status"] == "SUCCEEDED"


class FakeVerifier:
    def __init__(self, passed: bool):
        self.passed = passed

    def run(self, workspace, task, contract):
        return VerificationResult(
            self.passed,
            tests=TestReport(passed=self.passed, commands=[]),
            reason="" if self.passed else "contract failed",
        )


def test_verification_task_completes_without_a_developer(repo, tmp_path):
    (tmp_path / "textstats").mkdir()
    (tmp_path / "textstats" / "readability.py").write_text(
        "def sentence_count(text):\n    return 1\n")
    repo.create_tasks([TaskSpec(
        id="x", project_id="p1", title="Verify readability",
        description="Verify sentence_count meets the contract",
        acceptance_criteria=["works", "Do not modify existing functions"],
        owned_files=["textstats/readability.py"],
        required_symbols=["sentence_count"])])
    ex = DryRunExecutor()
    sched = DurableScheduler(repo, ex, WORKERS, lambda c: tmp_path, poll_seconds=0.01,
                             verifier=FakeVerifier(True))
    report = asyncio.run(sched.run_until_idle())
    assert ex.calls == []
    assert report.outcomes["x"] == "COMPLETED"
    assert repo.status_of("x").value == "COMPLETED"
    assert repo.latest_execution("x")["status"] == "SUCCEEDED"
    assert repo.latest_artifact("x", "TEST_REPORT") is not None


def test_failed_verification_blocks_for_a_replan(repo, tmp_path):
    (tmp_path / "textstats").mkdir()
    (tmp_path / "textstats" / "readability.py").write_text(
        "def sentence_count(text):\n    return 1\n")
    repo.create_tasks([TaskSpec(
        id="x", project_id="p1", title="Verify readability",
        description="Verify sentence_count meets the contract",
        acceptance_criteria=["works"], owned_files=["textstats/readability.py"],
        required_symbols=["sentence_count"])])
    ex = DryRunExecutor()
    sched = DurableScheduler(repo, ex, WORKERS, lambda c: tmp_path, poll_seconds=0.01,
                             verifier=FakeVerifier(False))
    report = asyncio.run(sched.run_until_idle())
    assert ex.calls == []
    assert report.outcomes["x"] == "BLOCKED"
    assert repo.get_task("x")["last_error"] == "contract failed"


def test_task_with_a_missing_required_function_still_runs(repo, tmp_path):
    (tmp_path / "textstats").mkdir()
    (tmp_path / "textstats" / "readability.py").write_text(
        "def sentence_count(text):\n    return 1\n")
    repo.create_tasks([TaskSpec(
        id="x", project_id="p1", title="Add avg length",
        description="Add avg_word_length", acceptance_criteria=["works"],
        owned_files=["textstats/readability.py"],
        required_symbols=["sentence_count", "avg_word_length"])])
    ex = DryRunExecutor()
    sched = DurableScheduler(repo, ex, WORKERS, lambda c: tmp_path, poll_seconds=0.01)
    report = asyncio.run(sched.run_until_idle())
    assert [task_id for task_id, _ in ex.calls] == ["x"]
    assert report.outcomes["x"] == "TESTING"


def test_failed_execution_is_retried(repo):
    repo.create_tasks(specs({"x": []}))

    class FlakyOnce(DryRunExecutor):
        async def execute(self, task, *a, **k):
            r = await super().execute(task, *a, **k)
            if len(self.calls) == 1:
                r.exit_code = 1
            return r

    sched = DurableScheduler(repo, FlakyOnce(0.01), WORKERS, lambda c: Path("."),
                             poll_seconds=0.01)
    report = asyncio.run(sched.run_until_idle())
    assert [t for t, _ in report.claimed] == ["x", "x"]
    assert repo.status_of("x").value == "TESTING"
    assert repo.get_task("x")["retry_count"] == 1


def test_permanent_provider_error_blocks_without_spending_a_retry(repo):
    """A dead account is not a bug: one attempt, BLOCKED, retry budget untouched.

    The old path retried three times in two seconds and then parked the task with the
    budget gone, so `retry-blocked` was the only way out even after the account recovered.
    """
    repo.create_tasks(specs({"x": []}))

    class Arrearage(DryRunExecutor):
        async def execute(self, task, *a, **k):
            r = await super().execute(task, *a, **k)
            r.exit_code = 1
            r.stderr = ('Error: [400]: {"error":{"message":"Access denied, please make '
                        'sure your account is in good standing.","type":"Arrearage"}}')
            return r

    sched = DurableScheduler(repo, Arrearage(0.01), WORKERS, lambda c: Path("."),
                             poll_seconds=0.01)
    report = asyncio.run(sched.run_until_idle())
    assert [t for t, _ in report.claimed] == ["x"]          # exactly one attempt
    assert repo.status_of("x").value == "BLOCKED"
    assert repo.get_task("x")["retry_count"] == 0           # budget untouched
    last_error = repo.get_task("x")["last_error"]
    assert last_error.startswith("[PERMANENT_PROVIDER:arrearage]")   # basis recorded
    assert "Arrearage" in last_error                                # original text kept
    assert report.fatal["x"]["code"] == "PERMANENT_PROVIDER"


def test_obsolete_task_with_contract_is_completed(repo, tmp_path):
    """The completion guard needs a CONTRACT_REPORT; the obsolete path must write it."""
    (tmp_path / "textstats").mkdir()
    (tmp_path / "textstats" / "readability.py").write_text(
        "def sentence_count(text):\n    return 1\n")
    repo.create_tasks([
        TaskSpec(id="x", project_id="p1", title="Implement readability",
                 description="Implement sentence_count", acceptance_criteria=["works"],
                 owned_files=["textstats/readability.py"],
                 required_symbols=["sentence_count"],
                 contract_refs=["textstats/readability.py"]),
        TaskSpec(id="y", project_id="p1", title="Next", description="after x",
                 acceptance_criteria=["works"], dependencies=["x"]),
    ])
    sched = DurableScheduler(repo, DryRunExecutor(), WORKERS, lambda c: tmp_path,
                             poll_seconds=0.01)
    report = asyncio.run(sched.run_until_idle())
    assert report.outcomes["x"] == "COMPLETED"
    assert repo.status_of("x").value == "COMPLETED"
    assert repo.latest_execution("x")["status"] == "SUCCEEDED"
    checked = repo.latest_artifact("x", "CONTRACT_REPORT")
    # Honest evidence: the obsolete check never verified the whole contract, so the
    # report says "partial" instead of posing as a full pass. The completion guard
    # accepts it by name (source + partial), not by a fabricated "passed": true.
    assert checked["metadata"]["passed"] is False
    assert checked["metadata"]["partial"] is True
    assert checked["metadata"]["source"] == "obsolete"
    assert checked["metadata"]["skipped"]
    assert repo.get_task("y")["status"] == "TESTING"      # dependents were unlocked


def test_a_retried_task_is_not_blessed_as_obsolete(repo, tmp_path):
    """retry_count resets on 重试, so it cannot decide "first attempt".

    The obsolete check only looks for required symbols in the worktree, and the
    attempt machinery carries the rejected attempt's files forward. With the old
    ``claim.attempt == 1`` gate a manual retry looked like a first try: the symbol
    check passed on the code the Reviewer had just refused, a program PASS row was
    written and the task went to MERGE_QUEUED without a second review.
    """
    (tmp_path / "textstats").mkdir()
    (tmp_path / "textstats" / "readability.py").write_text(
        "def sentence_count(text):\n    return 1\n")
    repo.create_tasks([
        TaskSpec(id="x", project_id="p1", title="Implement readability",
                 description="Implement sentence_count", acceptance_criteria=["works"],
                 owned_files=["textstats/readability.py"],
                 required_symbols=["sentence_count"],
                 contract_refs=["textstats/readability.py"]),
    ])
    # One earlier execution, then the user's retry reset retry_count to 0.
    with repo.db.transaction() as conn:
        conn.execute(
            "INSERT INTO executions(id,task_id,worker_id,model_id,started_at,status) "
            "VALUES('old','x','developer-a','m',datetime('now'),'FAILED')")
        conn.execute("UPDATE tasks SET retry_count=0 WHERE id='x'")
    sched = DurableScheduler(repo, DryRunExecutor(), WORKERS, lambda c: tmp_path,
                             poll_seconds=0.01)
    report = asyncio.run(sched.run_until_idle())
    assert report.outcomes["x"] != "COMPLETED"
    assert repo.status_of("x").value != "MERGE_QUEUED"
    assert not [e for e in repo.events("x") if e["event_type"] == "TASK_ALREADY_DONE"]
    assert repo.latest_artifact("x", "CONTRACT_REPORT") is None


def test_a_retried_task_does_not_re_earn_the_fast_lane(tmp_path):
    """Same rule as the obsolete gate: a manual retry is attempt 2, not attempt 1."""
    touched = []

    class Repo:
        def complete_fast_lane(self, *a, **k):
            touched.append("merge")

        def contract_for_task(self, *a, **k):
            return None

    class Verifier:
        def run(self, *a, **k):
            touched.append("verify")

    sched = DurableScheduler.__new__(DurableScheduler)
    sched.repo = Repo()
    sched.verifier = Verifier()
    task = TaskSpec(id="x", project_id="p1", title="Tiny", description="one file",
                    acceptance_criteria=["works"], owned_files=["a.py"],
                    required_capabilities=["simple"], fast_lane=True)
    claim = Claim(execution_id="e", task=task, worker_id="developer-a",
                  model_id="m", lease_expires_at=0, attempt=1)
    attempt = type("A", (), {"attempt_no": 2, "base_commit": "abc"})()
    assert asyncio.run(sched._try_fast_lane(claim, attempt, tmp_path)) == TaskStatus.TESTING
    assert touched == []


def test_claim_waits_for_a_free_slot(repo):
    """No second claim exists (leased, no heartbeat) while the only slot is busy."""
    repo.create_tasks(specs({"a": [], "b": []}))
    seen: dict[str, str] = {}

    class Slow(DryRunExecutor):
        async def execute(self, task, *args, **kwargs):
            seen[task.id] = repo.status_of("b").value
            return await super().execute(task, *args, **kwargs)

    sched = DurableScheduler(repo, Slow(0.3), WORKERS, lambda c: Path("."),
                             max_concurrency=1, poll_seconds=0.01)
    report = asyncio.run(sched.run_until_idle())
    assert seen["a"] == "READY"            # b was not claimed while a held the slot
    assert report.peak_concurrency == 1
    assert set(report.outcomes.values()) == {"TESTING"}


def test_a_verification_completion_records_the_merge_source(repo):
    """MERGE_SOURCE survives a crash between MERGE_QUEUED and the merge."""
    calls = []

    async def on_merge_queued(tid, source):
        calls.append((tid, source))
        return TaskStatus.MERGED

    sched = DurableScheduler(repo, DryRunExecutor(0.01), WORKERS, lambda c: Path("."),
                             on_merge_queued=on_merge_queued)
    repo.create_tasks([specs({"t": ()})[0]])
    repo.promote_ready()
    source = (Path("/tmp/attempt-7"), "aidt/attempt-7",
              SimpleNamespace(id="attempt-uuid"))
    assert asyncio.run(sched._drain_merge_queue("t", source)) == TaskStatus.MERGED
    assert calls == [("t", source)]
    stored = repo.latest_artifact("t", "MERGE_SOURCE")["metadata"]
    assert stored == {"worktree": "/tmp/attempt-7", "branch": "aidt/attempt-7",
                      "attempt_id": "attempt-uuid"}

