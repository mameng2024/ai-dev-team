from pathlib import Path

from ai_dev_team.domain import TaskSpec
from ai_dev_team.failures import FailureType, classify_test_output
from ai_dev_team.pretest import PreTestValidator


def task(**kw) -> TaskSpec:
    base = {"id": "t", "project_id": "p1", "title": "t", "description": "x",
            "acceptance_criteria": ["ok"]}
    base.update(kw)
    return TaskSpec(**base)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_resolving_import_passes(tmp_path):
    write(tmp_path / "calc_demo.py", "def add(a, b):\n    return a + b\n")
    write(tmp_path / "tests" / "test_calc.py", "from calc_demo import add\n")
    report = PreTestValidator().validate(
        tmp_path, task(owned_files=["tests/test_calc.py"]), None)
    assert report.ok, report.problems
    assert report.missing_modules == []


def test_src_module_does_not_shadow_existing_package(tmp_path):
    """calc-demo regression: src/calc.py must not hide the calc/ package."""
    write(tmp_path / "calc" / "__init__.py", "")
    write(tmp_path / "calc" / "ops.py", "def subtract(a, b):\n    return a - b\n")
    write(tmp_path / "src" / "calc.py", "def add(a, b):\n    return a + b\n")
    write(tmp_path / "tests" / "test_ops.py", "from calc.ops import subtract\n")
    report = PreTestValidator().validate(
        tmp_path, task(owned_files=["src/calc.py"]), None)
    assert report.ok, report.problems
    assert report.missing_modules == []


def test_src_layout_package_still_resolves(tmp_path):
    write(tmp_path / "src" / "my_pkg" / "__init__.py", "")
    write(tmp_path / "src" / "my_pkg" / "mod.py", "def run():\n    return 1\n")
    write(tmp_path / "tests" / "test_mod.py", "from my_pkg.mod import run\n")
    report = PreTestValidator().validate(
        tmp_path, task(owned_files=["tests/test_mod.py"]), None)
    assert report.ok, report.problems
    assert report.missing_modules == []


def test_missing_project_module_is_a_baseline_error(tmp_path):
    write(tmp_path / "tests" / "test_calc.py",
          "from calc_demo import add, power\n")
    report = PreTestValidator().validate(
        tmp_path,
        task(owned_files=["tests/test_calc.py"], contract_refs=["calc_demo.py"]),
        None)
    assert not report.ok
    assert report.failure_type == FailureType.BASELINE_ERROR
    assert "calc_demo" in report.missing_modules
    assert any("baseline" in p for p in report.problems)


def test_missing_third_party_module_is_a_dependency_error(tmp_path):
    write(tmp_path / "tests" / "test_x.py", "import totally_missing_pkg_xyz\n")
    report = PreTestValidator().validate(tmp_path, task(owned_files=["tests/test_x.py"]), None)
    assert not report.ok
    assert report.failure_type == FailureType.DEPENDENCY_ERROR


def test_unparseable_test_file_is_reported(tmp_path):
    write(tmp_path / "tests" / "test_x.py", "def broken(:\n")
    report = PreTestValidator().validate(tmp_path, task(owned_files=["tests/test_x.py"]), None)
    assert not report.ok
    assert report.failure_type == FailureType.TEST_ERROR
    assert any("cannot parse" in p for p in report.problems)


def test_missing_required_symbol_is_an_implementation_error(tmp_path):
    write(tmp_path / "calc_demo.py", "def add(a, b):\n    return a + b\n")
    report = PreTestValidator().validate(
        tmp_path,
        task(owned_files=["calc_demo.py"], required_symbols=["add", "power"]),
        None)
    assert not report.ok
    assert report.failure_type == FailureType.IMPLEMENTATION_ERROR
    assert any("power" in p for p in report.problems)


def test_failure_classification_distinguishes_collection_and_assertions():
    assert classify_test_output("ModuleNotFoundError: No module named 'calc_demo'") \
        == FailureType.DEPENDENCY_ERROR
    assert classify_test_output("E   AssertionError: assert 1 == 2") \
        == FailureType.TEST_ERROR
    assert classify_test_output("SyntaxError: invalid syntax") \
        == FailureType.IMPLEMENTATION_ERROR


def test_dependency_failure_blocks_without_consuming_rework(repo):
    from ai_dev_team.domain import TaskStatus as S

    repo.create_task(task(id="t"))
    repo.promote_ready()
    claim = repo.claim_next("developer-a", "m", 60)
    repo.mark_running(claim)
    repo.finish_execution(claim, success=True, exit_code=0)
    assert repo.status_of("t") == S.TESTING
    assert repo.fail_dependency("t", ["missing calc_demo"],
                                failure_type=FailureType.BASELINE_ERROR.value) == S.BLOCKED
    assert repo.status_of("t") == S.BLOCKED
    assert repo.get_task("t")["retry_count"] == 0          # no Developer rework burned
    assert any(e["event_type"] == "MANAGER_REPLAN" for e in repo.events("t"))
