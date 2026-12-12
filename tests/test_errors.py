"""Error taxonomy: recoverable failures keep retrying, program bugs stop the job."""
import asyncio
from pathlib import Path

from ai_dev_team.domain import TaskSpec
from ai_dev_team.errors import classify, classify_text, describe, is_programming
from ai_dev_team.executors import DryRunExecutor
from ai_dev_team.scheduler import DurableScheduler, WorkerSpec


def test_programming_errors_are_not_retried():
    for exc in (TypeError("x"), KeyError("k"), AttributeError("a")):
        assert classify(exc) == "PROGRAMMING"
        assert is_programming(classify(exc))


def test_transient_and_config_errors_stay_recoverable():
    class RateLimitError(Exception):
        pass

    class LLMError(Exception):
        pass

    class MissingBinary(FileNotFoundError):
        pass

    assert classify(RateLimitError("429")) == "TRANSIENT"
    assert classify(LLMError("bad model")) == "CONFIG"
    assert classify(MissingBinary("opencode")) == "ENVIRONMENT"
    assert not is_programming("TRANSIENT") and not is_programming("CONFIG")


def test_job_output_is_classified_without_an_exception():
    assert classify_text("Traceback (most recent call last):\n  ...") == "PROGRAMMING"
    assert classify_text("litellm.RateLimitError: 429") == "TRANSIENT"
    assert classify_text("fatal: not a git repository") == "ENVIRONMENT"
    assert classify_text("nothing special") == "CRASH"


def test_stale_evidence_is_not_a_crash():
    """An acceptance that refuses for stale evidence is a handled refusal with
    an action (re-run the verification task), not an unclassified CRASH with a
    phantom traceback. (v10.21: the aidt-demo ×10 CRASH rows.)"""
    from ai_dev_team.errors import HINTS

    msg = ("the stored full-suite test report does not cover integration "
           "bc7af4336 (stored: aidt-demo:T122@unknown, aidt-demo:T123@unknown); "
           "re-run the verification task (UI09)")
    assert classify_text(msg) == "STALE_EVIDENCE"
    assert classify_text("no stored full-suite test report for this plan") == "STALE_EVIDENCE"
    assert "重新验证" in HINTS["STALE_EVIDENCE"]
    assert "traceback" not in HINTS["STALE_EVIDENCE"]


def test_describe_has_a_hint_for_every_code():
    for exc in (TypeError("x"), RuntimeError("y")):
        row = describe(exc)
        assert row["code"] and row["hint"] and row["message"]


def test_programming_error_blocks_instead_of_spending_retries(repo):
    repo.create_task(TaskSpec(id="t1", project_id="p1", title="t", description="d",
                              acceptance_criteria=["ok"]))

    class Buggy(DryRunExecutor):
        async def execute(self, *a, **k):
            raise TypeError("none is not callable")

    sched = DurableScheduler(repo, Buggy(0.01), [WorkerSpec("developer-a", "m")],
                             lambda c: Path("."), poll_seconds=0.01)
    report = asyncio.run(sched.run_until_idle())
    task = repo.get_task("t1")
    assert task["status"] == "BLOCKED"
    assert task["last_error"].startswith("[PROGRAMMING]")
    assert task["retry_count"] == 0              # no retry budget was consumed
    assert report.fatal["t1"]["code"] == "PROGRAMMING"


def test_environment_error_still_uses_the_retry_path(repo):
    repo.create_task(TaskSpec(id="t1", project_id="p1", title="t", description="d",
                              acceptance_criteria=["ok"]))

    class Missing(DryRunExecutor):
        async def execute(self, *a, **k):
            raise FileNotFoundError("opencode")

    sched = DurableScheduler(repo, Missing(0.01), [WorkerSpec("developer-a", "m")],
                             lambda c: Path("."), poll_seconds=0.01)
    report = asyncio.run(sched.run_until_idle())
    assert repo.get_task("t1")["status"] in ("READY", "BLOCKED")
    assert "t1" not in report.fatal