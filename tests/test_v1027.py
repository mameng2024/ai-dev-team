"""v10.27: Developer dispute channel — a broken contract goes to a human
instead of burning retries on code that satisfies a wrong spec."""
import asyncio
from pathlib import Path

from ai_dev_team.domain import DISPUTE_FILENAME, TaskSpec, read_dispute
from ai_dev_team.domain import TaskStatus as S
from ai_dev_team.executors.direct import DirectExecutor, build_direct_prompt, parse_dispute
from ai_dev_team.executors.opencode import build_prompt

REASON = ("验收标准第 2 条要求 last() 返回字符串列表，"
          "但 calc_demo.py 的 last() 返回 4 元组列表，两者冲突，无法同时满足。")


def run(coro):
    return asyncio.run(coro)


def make_task() -> TaskSpec:
    return TaskSpec(
        id="T900", project_id="p1", title="给 divide 补测试",
        description="为 calc.divide 编写 pytest 测试，覆盖正常除法与除零报错。",
        acceptance_criteria=["python -m pytest -q tests/test_calc_ops.py 全部通过"],
        owned_files=["tests/test_calc_ops.py"])


def block(path: str, body: str) -> str:
    return f"=== FILE: {path} ===\n{body}=== END FILE ===\n"


# ---------------------------------------------------------------- parse_dispute
def test_parse_dispute_leading_marker_returns_reason():
    assert parse_dispute("=== DISPUTE ===\n" + REASON) == REASON
    assert parse_dispute("\n\n  === DISPUTE ===\n" + REASON) == REASON


def test_parse_dispute_without_marker_is_none():
    assert parse_dispute("=== FILE: x.py ===\nprint(1)\n=== END FILE ===\n") is None
    assert parse_dispute("I disagree with the plan") is None


def test_parse_dispute_marker_without_reason_is_empty():
    assert parse_dispute("=== DISPUTE ===\n") == ""
    assert parse_dispute("=== DISPUTE ===") == ""


def test_parse_dispute_marker_buried_in_text_is_not_a_dispute():
    # A mere mention of disputes must never trigger the channel.
    assert parse_dispute("Some notes\n=== DISPUTE ===\n" + REASON) is None
    assert parse_dispute(block("x.py", "text = '=== DISPUTE ==='\n")) is None


# ------------------------------------------------------------------ read_dispute
def test_read_dispute_file(tmp_path: Path):
    assert read_dispute(tmp_path) is None
    (tmp_path / DISPUTE_FILENAME).write_text(REASON)
    assert read_dispute(tmp_path) == REASON
    (tmp_path / DISPUTE_FILENAME).write_text("  \n")
    assert read_dispute(tmp_path) is None


# ------------------------------------------------------- direct executor path
def test_direct_dispute_writes_marker_and_writes_no_code(tmp_path: Path):
    calls = []

    def caller(model, system, user):
        calls.append(user)
        return "=== DISPUTE ===\n" + REASON, {"input_tokens": 10, "output_tokens": 5}

    result = run(DirectExecutor(caller).execute(make_task(), tmp_path, "m", "developer-b"))
    assert result.exit_code == 0
    assert len(calls) == 1  # no repair rounds spent on a dispute
    assert (tmp_path / DISPUTE_FILENAME).read_text() == REASON
    assert not (tmp_path / "tests" / "test_calc_ops.py").exists()
    assert "dispute raised" in result.stdout


def test_direct_dispute_outranks_file_blocks(tmp_path: Path):
    def caller(model, system, user):
        return ("=== DISPUTE ===\n" + REASON + "\n"
                + block("tests/test_calc_ops.py", "x = 1\n"),
                {"input_tokens": 10, "output_tokens": 5})

    result = run(DirectExecutor(caller).execute(make_task(), tmp_path, "m", "developer-b"))
    assert result.exit_code == 0
    assert (tmp_path / DISPUTE_FILENAME).read_text() == REASON
    assert not (tmp_path / "tests" / "test_calc_ops.py").exists()


def test_direct_empty_dispute_asks_for_a_reason_then_accepts_code(tmp_path: Path):
    replies = ["=== DISPUTE ===\n",
               block("tests/test_calc_ops.py", "x = 1\n")]

    def caller(model, system, user):
        return replies.pop(0), {"input_tokens": 10, "output_tokens": 5}

    # The tester would fail on "x = 1" (no tests), so stub it: the point is
    # the second reply's blocks are accepted instead of blocking on dispute.
    ex = DirectExecutor(caller)
    ex.tester = _PassingTester()
    result = run(ex.execute(make_task(), tmp_path, "m", "developer-b"))
    assert result.exit_code == 0
    assert (tmp_path / "tests" / "test_calc_ops.py").read_text() == "x = 1\n"
    assert not (tmp_path / DISPUTE_FILENAME).exists()


class _PassingTester:
    def run_checks(self, *args, **kwargs):
        from ai_dev_team.tester import TestReport

        return TestReport(passed=True, commands=[], note="stubbed pass")


# --------------------------------------------------------------------- prompts
def test_direct_prompt_carries_dispute_instruction(tmp_path: Path):
    prompt = build_direct_prompt(make_task(), None, tmp_path)
    assert "=== DISPUTE ===" in prompt
    assert "directly contradicts the read-only reference" in prompt
    assert "Never dispute because the task is hard" in prompt


def test_agent_prompt_carries_dispute_instruction(tmp_path: Path):
    prompt = build_prompt(make_task(), None, tmp_path)
    assert DISPUTE_FILENAME in prompt
    assert "directly contradicts the read-only reference" in prompt
    assert "Never dispute because the task is hard" in prompt


# ------------------------------------------------------------- repo fail path
def test_dispute_blocks_without_spending_retry(repo):
    repo.create_tasks([TaskSpec(id="t1", project_id="p1", title="t", description="d",
                                acceptance_criteria=["works"], max_retries=3)])
    repo.promote_ready()
    claim = repo.claim_next("developer-a", "m", 60, "p1", ["t1"])
    repo.mark_running(claim)
    status = repo.fail_execution_dispute(claim, reason=REASON)
    assert status == S.BLOCKED
    row = repo.get_task("t1")
    assert row["retry_count"] == 0
    assert row["last_error"].startswith("需裁决：开发者异议：")
    assert "last()" in row["last_error"]
    assert any(e["event_type"] == "MANAGER_REPLAN" for e in repo.events("t1"))
    # A human can still retry it once the contract is fixed.
    assert repo.retry_blocked("p1", ["t1"]) == ["t1"]
    assert repo.status_of("t1") == S.READY
    assert repo.get_task("t1")["retry_count"] == 0
