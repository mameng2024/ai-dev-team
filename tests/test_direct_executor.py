"""P2 direct executor + P1 cache columns: one-shot file generation, strict
parsing, bounded repair loop, per-round metering, and the schema-10 migration
that lets model_calls carry kind='direct' and the cache split."""
import asyncio
import sqlite3
from pathlib import Path

from ai_dev_team.db import Database
from ai_dev_team.domain import TaskSpec
from ai_dev_team.executors.direct import DirectExecutor, parse_file_blocks
from ai_dev_team.executors.registry import create_executor, list_executors

CALC = '''\
def add(a, b):
    return a + b


def divide(a, b):
    if b == 0:
        raise ValueError("must not be 0")
    return a / b
'''

GOOD_TESTS = '''\
from calc import divide


class TestCalcDivide:
    def test_divide_normal(self):
        assert divide(6, 3) == 2.0

    def test_divide_zero(self):
        import pytest
        with pytest.raises(ValueError, match="must not be 0"):
            divide(1, 0)
'''

BAD_TESTS = GOOD_TESTS.replace("== 2.0", "== 3.0")

USAGE = {"input_tokens": 1000, "output_tokens": 200,
         "cache_read_tokens": 300, "cache_write_tokens": 10}


def make_workspace(tmp_path: Path) -> Path:
    (tmp_path / "calc.py").write_text(CALC)
    (tmp_path / "conftest.py").write_text("")
    (tmp_path / ".ai-dev-team.yaml").write_text(
        'test_commands:\n  - ["python", "-m", "pytest", "-q"]\n')
    # The tester resolves `python` to the workspace venv when one exists;
    # point it at the test-running venv (which has pytest) like a real
    # project's .venv would.
    import sys
    venv = Path(sys.executable).parent.parent
    if (venv / "bin" / "pytest").exists():
        (tmp_path / ".venv").symlink_to(venv, target_is_directory=True)
    return tmp_path


def make_task() -> TaskSpec:
    return TaskSpec(
        id="T900", project_id="p1", title="给 divide 补测试",
        description="为 calc.divide 编写 pytest 测试，覆盖正常除法与除零报错。",
        acceptance_criteria=[
            "python -m pytest -q tests/test_calc_ops.py 全部通过",
            "除零用例断言 ValueError 且 match='must not be 0'"],
        owned_files=["tests/test_calc_ops.py"])


def block(path: str, body: str) -> str:
    return f"=== FILE: {path} ===\n{body}=== END FILE ===\n"


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro) \
        if False else asyncio.run(coro)


def test_direct_happy_path_writes_files_and_meters(tmp_path):
    ws = make_workspace(tmp_path)
    seen_prompts = []

    def caller(model, system, user):
        seen_prompts.append(user)
        return block("tests/test_calc_ops.py", GOOD_TESTS), dict(USAGE)

    recorded = []
    ex = DirectExecutor(caller, trace_sink=lambda **kw: recorded.append(kw),
                        start_sink=lambda **kw: 7)
    result = run(ex.execute(make_task(), ws, "some/model", "developer-b"))
    assert result.exit_code == 0
    assert (ws / "tests" / "test_calc_ops.py").read_text() == GOOD_TESTS
    assert result.input_tokens == 1000 and result.output_tokens == 200
    assert result.cache_read_tokens == 300 and result.cache_write_tokens == 10
    assert recorded and recorded[0]["kind"] == "direct"
    assert recorded[0]["role"] == "developer-b"
    assert "direct" in result.stdout


def test_direct_repair_round_sends_only_failure_tail(tmp_path):
    ws = make_workspace(tmp_path)
    replies = iter([block("tests/test_calc_ops.py", BAD_TESTS),
                    block("tests/test_calc_ops.py", GOOD_TESTS)])
    prompts = []

    def caller(model, system, user):
        prompts.append(user)
        return next(replies), dict(USAGE)

    ex = DirectExecutor(caller)
    result = run(ex.execute(make_task(), ws, "some/model", "developer-b"))
    assert result.exit_code == 0
    assert len(prompts) == 2
    assert "Test failure (tail)" in prompts[1]
    assert result.input_tokens == 2000  # both rounds metered


def test_direct_rejects_out_of_scope_paths(tmp_path):
    ws = make_workspace(tmp_path)
    replies = iter([
        block("evil.py", "x = 1\n") + block("tests/test_calc_ops.py", GOOD_TESTS),
        block("tests/test_calc_ops.py", GOOD_TESTS)])

    def caller(model, system, user):
        return next(replies), dict(USAGE)

    ex = DirectExecutor(caller)
    result = run(ex.execute(make_task(), ws, "some/model", "developer-b"))
    assert result.exit_code == 0
    assert not (ws / "evil.py").exists()  # rejected round wrote nothing at all


def test_direct_unparseable_output_fails_after_bounded_rounds(tmp_path):
    ws = make_workspace(tmp_path)
    calls = []

    def caller(model, system, user):
        calls.append(user)
        return "我觉得应该这样写……（没有文件块）", dict(USAGE)

    ex = DirectExecutor(caller)  # default max_repairs=2 -> 3 calls total
    result = run(ex.execute(make_task(), ws, "some/model", "developer-b"))
    assert result.exit_code == 1
    assert len(calls) == 3
    assert not (ws / "tests" / "test_calc_ops.py").exists()


def test_direct_requires_owned_files(tmp_path):
    ws = make_workspace(tmp_path)

    def caller(model, system, user):  # must never be reached
        raise AssertionError("caller called without owned files")

    task = make_task().model_copy(update={"owned_files": [], "contract_refs": []})
    result = run(DirectExecutor(caller).execute(task, ws, "m", "developer-b"))
    assert result.exit_code == 1


def test_direct_oversize_file_sends_signatures_only(tmp_path):
    ws = make_workspace(tmp_path)
    big = "def big_fn():\n    return 'SENTINEL'\n" + "# filler\n" * 4000
    (ws / "big.py").write_text(big)
    prompts = []

    def caller(model, system, user):
        prompts.append(user)
        return block("big.py", "def big_fn():\n    return 1\n"), dict(USAGE)

    task = make_task().model_copy(update={
        "owned_files": ["big.py"],
        "acceptance_criteria": ["python -m pytest -q tests/test_calc_ops.py"]})
    run(DirectExecutor(caller).execute(task, ws, "m", "developer-b"))
    assert "signatures only" in prompts[0]
    assert "SENTINEL" not in prompts[0]  # body never sent


def test_parse_file_blocks():
    files, err = parse_file_blocks(block("a.py", "x=1\n") + block("b/c.py", "y=2\n"))
    assert err is None and files == {"a.py": "x=1\n", "b/c.py": "y=2\n"}
    files, err = parse_file_blocks("no blocks here")
    assert files == {} and err


def test_registry_lists_and_builds_direct():
    entries = {e["name"]: e for e in list_executors()}
    assert entries["direct"]["available"] is True
    ex = create_executor("direct", caller=lambda m, s, u: ("", {}))
    assert isinstance(ex, DirectExecutor)


# -- P1: schema-10 migration + cache round-trip ------------------------------

OLD_CALLS_DDL = """
CREATE TABLE model_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT, task_id TEXT, run_id TEXT,
    role TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('llm','opencode')),
    model TEXT, status TEXT NOT NULL,
    input_text TEXT NOT NULL DEFAULT '', output_text TEXT NOT NULL DEFAULT '',
    payload_ref TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT
);
"""


def test_schema10_migration_preserves_rows_and_allows_direct(tmp_path):
    path = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute(OLD_CALLS_DDL)
    conn.execute("INSERT INTO model_calls(role, kind, status, input_tokens) "
                 "VALUES('manager', 'llm', 'OK', 42)")
    conn.commit()
    conn.close()
    Database(path).initialize()
    conn = sqlite3.connect(path)
    rows = conn.execute("SELECT role, kind, input_tokens FROM model_calls").fetchall()
    assert rows == [("manager", "llm", 42)]
    conn.execute("INSERT INTO model_calls(role, kind, status, cache_read_tokens) "
                 "VALUES('developer-b', 'direct', 'OK', 7)")
    conn.commit()
    assert conn.execute("SELECT cache_read_tokens FROM model_calls "
                        "WHERE kind='direct'").fetchone()[0] == 7
    conn.close()


def test_record_call_stores_cache_split(repo):
    repo.record_call(role="developer-b", kind="direct", model="m", status="OK",
                     input_tokens=1000, output_tokens=50,
                     cache_read_tokens=300, cache_write_tokens=10,
                     task_id=None, project_id="p1")
    calls = repo.model_calls("p1")
    assert calls[0]["cache_read_tokens"] == 300
    assert calls[0]["cache_write_tokens"] == 10
    by_model = {r["model"]: r for r in repo.usage_by_model("p1")}
    assert by_model["m"]["cache_read_tokens"] == 300
