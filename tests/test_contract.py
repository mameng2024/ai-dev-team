import subprocess

import pytest

from ai_dev_team.agents.planning import PlannedTask, TaskGraph, to_task_specs
from ai_dev_team.contract import RequirementContract, extract_contract, validate_contract
from ai_dev_team.contract_verifier import ContractVerifier, module_layout_conflicts
from ai_dev_team.domain import TaskSpec
from ai_dev_team.domain import TaskStatus as S
from ai_dev_team.gitdiff import DiffBundle, FileChange
from ai_dev_team.repository import TransitionError
from ai_dev_team.reviewer import (
    ModelVerdict,
    apply_guardrails,
    build_input,
    render_prompt,
)
from ai_dev_team.tester import TestReport

REQUEST = """给 textstats 增加两个独立功能：
- 新建 `textstats/readability.py`：提供 sentence_count(text) 和 avg_word_length(text)
- 新建 `textstats/report.py`：提供 to_json(text)
- 两个模块各自配 unittest 测试（tests/test_readability.py、tests/test_report.py）
- 验收：python3 -m unittest discover -s tests 全部通过
不要改动现有函数。"""


def task(key="T1", files=(), description="d"):
    return PlannedTask(key=key, title=key, description=description,
                       acceptance_criteria=["met"], files=list(files))


def test_extract_contract_preserves_exact_paths_symbols_and_commands():
    contract = extract_contract(REQUEST)
    assert contract.artifacts == [
        "textstats/readability.py", "textstats/report.py",
        "tests/test_readability.py", "tests/test_report.py"]
    assert contract.symbols["textstats/readability.py"] == [
        "sentence_count", "avg_word_length"]
    assert contract.symbols["textstats/report.py"] == ["to_json"]
    assert contract.commands == [["python3", "-m", "unittest", "discover", "-s", "tests"]]
    assert contract.constraints == ["不要改动现有函数。"]


def test_validate_contract_rejects_renamed_path():
    contract = extract_contract(REQUEST)
    graph = TaskGraph(tasks=[task(files=["readability.py", "report.py",
                                     "tests/test_readability.py", "tests/test_report.py"],
                                description="sentence_count to_json")])
    problems = " | ".join(validate_contract(graph.tasks, contract))
    assert "textstats/readability.py" in problems
    assert "textstats/report.py" in problems


def test_validate_contract_rejects_renamed_symbol():
    contract = extract_contract(REQUEST)
    graph = TaskGraph(tasks=[task(files=["textstats/readability.py", "textstats/report.py",
                                     "tests/test_readability.py", "tests/test_report.py"],
                                description="sentence_count avg_word_length to_")])
    problems = " | ".join(validate_contract(graph.tasks, contract))
    assert "to_json" in problems


def test_validate_contract_detects_module_package_conflict(tmp_path):
    (tmp_path / "textstats.py").write_text("old module\n")
    contract = extract_contract("- 新建 textstats/readability.py：提供 sentence_count(text)")
    graph = TaskGraph(tasks=[task(files=["textstats/readability.py"],
                                description="sentence_count")])
    problems = " | ".join(validate_contract(graph.tasks, contract, tmp_path))
    assert "textstats.py" in problems and "cannot be created" in problems


def test_module_layout_conflicts_rejects_module_shadowing_package(tmp_path):
    (tmp_path / "calc").mkdir()
    (tmp_path / "calc" / "__init__.py").write_text("")
    problems = " | ".join(module_layout_conflicts(
        tmp_path, [task(files=["src/calc.py"])]))
    assert "src/calc.py" in problems and "shadows the existing package calc" in problems


def test_module_layout_conflicts_allows_new_file_inside_package(tmp_path):
    (tmp_path / "calc").mkdir()
    (tmp_path / "calc" / "__init__.py").write_text("")
    assert module_layout_conflicts(tmp_path, [task(files=["calc/power.py"])]) == []


def test_to_task_specs_carries_exact_files_and_symbols():
    contract = extract_contract(REQUEST)
    graph = TaskGraph(tasks=[task(files=["textstats/readability.py",
                                     "textstats/report.py"],
                                description="sentence_count avg_word_length to_json")])
    spec = to_task_specs(graph, "p1", contract=contract)[0]
    assert spec.owned_files == ["textstats/readability.py", "textstats/report.py"]
    assert spec.required_symbols == ["sentence_count", "avg_word_length", "to_json"]
    assert spec.contract_refs == spec.owned_files
    assert "Required symbols" in spec.description


def test_contract_round_trips_through_repository(repo):
    contract = extract_contract(REQUEST)
    repo.create_task(TaskSpec(
        id="p1:T1", project_id="p1", title="readability", description="sentence_count",
        acceptance_criteria=["met"], owned_files=["textstats/readability.py"],
        required_symbols=["sentence_count"],
        contract_refs=["textstats/readability.py"]))
    repo.save_plan("p1", REQUEST, {"summary": "s"}, ["p1:T1"],
                   contract=contract.model_dump())
    assert repo.task_spec("p1:T1").owned_files == ["textstats/readability.py"]
    stored = repo.contract_for_task("p1:T1")
    assert stored["artifacts"] == contract.artifacts
    assert stored["symbols"]["textstats/report.py"] == ["to_json"]


def test_verifier_checks_exact_importable_symbols(tmp_path):
    ws = tmp_path / "ws"
    (ws / "textstats").mkdir(parents=True)
    (ws / "textstats" / "__init__.py").write_text("")
    (ws / "textstats" / "readability.py").write_text(
        "def sentence_count(t):\n    return 0\n"
        "def avg_word_length(t):\n    return 0\n")
    contract = extract_contract("- 新建 textstats/readability.py：提供 sentence_count(text)")
    spec = TaskSpec(id="T1", project_id="p", title="t", description="sentence_count",
                    owned_files=["textstats/readability.py"],
                    required_symbols=["sentence_count"],
                    contract_refs=["textstats/readability.py"])
    report = ContractVerifier().verify_task(ws, spec, contract)
    assert report.passed, report.model_dump()
    (ws / "textstats" / "readability.py").write_text("def to_(t):\n    return 0\n")
    report = ContractVerifier().verify_task(ws, spec, contract)
    assert not report.passed
    assert "sentence_count" in report.failures()[0]


def test_verifier_imports_symbols_in_src_layout(tmp_path):
    ws = tmp_path / "ws"
    (ws / "src" / "pkg").mkdir(parents=True)
    (ws / "src" / "pkg" / "mod.py").write_text("def run():\n    return 1\n")
    contract = extract_contract("新建 `src/pkg/mod.py`：提供 run()")
    task = TaskSpec(id="T1", project_id="p", title="t", description="run",
                    owned_files=["src/pkg/mod.py"],
                    required_symbols=["run"], contract_refs=["src/pkg/mod.py"])
    report = ContractVerifier().verify_task(ws, task, contract)
    assert report.passed, report.failures()


def test_verifier_enforces_no_edit_existing_functions(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    subprocess.run(["git", "-C", str(ws), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(ws), "-c", "user.email=t@t", "-c", "user.name=t",
                    "add", "calc.py"], check=True)
    subprocess.run(["git", "-C", str(ws), "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-qm", "base"], check=True)
    contract = extract_contract("修改 `calc.py`：提供 add\n不要改动现有函数。")
    task = TaskSpec(id="T1", project_id="p", title="t", description="add",
                    owned_files=["calc.py"], contract_refs=["calc.py"])
    assert ContractVerifier().verify_task(ws, task, contract, base_ref="HEAD").passed
    (ws / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    report = ContractVerifier().verify_task(ws, task, contract, base_ref="HEAD")
    assert not report.passed
    unchanged = next(c for c in report.checks if c.kind == "constraint")
    assert "add" in unchanged.detail
    assert "restore it exactly" in unchanged.detail


def test_verifier_explains_package_shadow_import_failure(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "textstats.py").write_text("def word_count(text):\n    return len(text.split())\n")
    (ws / "textstats").mkdir()
    (ws / "textstats" / "readability.py").write_text(
        "def sentence_count(text):\n    return 1\n")
    contract = extract_contract("新建 `textstats/readability.py`：提供 sentence_count(text)")
    task = TaskSpec(id="T1", project_id="p", title="t", description="sentence_count",
                    owned_files=["textstats/readability.py"],
                    required_symbols=["sentence_count"],
                    contract_refs=["textstats/readability.py"])
    report = ContractVerifier().verify_task(ws, task, contract)
    assert not report.passed
    assert any("module file shadows the package" in c.detail for c in report.checks)


def test_verifier_rejects_changes_outside_owned_files(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (ws / "extra.py").write_text("x = 1\n")
    contract = extract_contract("- 修改 calc.py：提供 add(a, b)")
    spec = TaskSpec(id="T1", project_id="p", title="t", description="add",
                    owned_files=["calc.py"], required_symbols=["add"],
                    contract_refs=["calc.py"])
    report = ContractVerifier().verify_task(ws, spec, contract,
                                            diff_files=["calc.py", "extra.py"])
    assert not report.passed
    scope = next(c for c in report.checks if c.kind == "scope" and not c.passed)
    assert "extra.py" in scope.detail
    # v10.26: the failure names the three remedies and warns that deleting
    # the file alone never fixes it (the acceptance run recreates it).
    assert "ask the Manager to add it to the task's owned files" in scope.detail
    assert ".gitignore" in scope.detail
    assert "does not work" in scope.detail


def test_reviewer_sees_contract_and_cannot_pass_a_failed_check():
    task = TaskSpec(id="p1:T1", project_id="p1", title="t", description="to_json",
                    acceptance_criteria=["to_json works"],
                    owned_files=["textstats/report.py"],
                    required_symbols=["to_json"],
                    contract_refs=["textstats/report.py"])
    contract = extract_contract("新建 `textstats/report.py`：提供 to_json(text)")
    report = {"passed": False, "checks": [
        {"name": "symbols:textstats/report.py", "kind": "symbol", "passed": False,
         "detail": "missing: to_json"}]}
    diff = DiffBundle(base_ref="main", head_sha="x", files=[
        FileChange(path="textstats/report.py", status="M", added=3, removed=0)],
        patch="+def to_(text): ...")
    inp = build_input(task, [], diff, TestReport(passed=True), contract, report)
    prompt = render_prompt(inp)
    assert "textstats/report.py" in prompt and "to_json" in prompt
    assert "Contract check [FAIL] symbols:textstats/report.py" in prompt
    verdict = ModelVerdict(verdict="PASS", score=95, criteria_check=["met"])
    out = apply_guardrails("p1:T1", verdict, inp, "fake", diff_empty=False)
    assert out.verdict == "REWORK"
    assert any("deterministic contract" in f for f in out.required_fixes)


def test_verifier_refuses_inline_code_commands(tmp_path):
    contract = RequirementContract(request="run",
                                   commands=[["python3", "-c", "print(1)"]])
    report = ContractVerifier().verify_plan(tmp_path, contract)
    assert not report.passed
    assert "inline code" in report.failures()[0]


def test_completion_guard_requires_passing_contract_report(repo):
    repo.create_task(TaskSpec(
        id="p1:T1", project_id="p1", title="t", description="add",
        acceptance_criteria=["met"], owned_files=["calc.py"],
        required_symbols=["add"], contract_refs=["calc.py"]))
    with repo.db.transaction() as conn:
        conn.execute("UPDATE tasks SET status='MERGED' WHERE id='p1:T1'")
    with repo.db.transaction() as conn, pytest.raises(
            TransitionError, match="contract verification has not run"):
        repo._transition(conn, "p1:T1", S.COMPLETED, expected=S.MERGED)
    repo.add_artifact("p1:T1", "CONTRACT_REPORT", {"passed": False})
    with repo.db.transaction() as conn, pytest.raises(
            TransitionError, match="contract verification failed"):
        repo._transition(conn, "p1:T1", S.COMPLETED, expected=S.MERGED)
    repo.add_artifact("p1:T1", "CONTRACT_REPORT", {"passed": True})
    with repo.db.transaction() as conn:
        assert repo._transition(conn, "p1:T1", S.COMPLETED,
                                expected=S.MERGED) == S.COMPLETED


def test_completion_guard_accepts_the_obsolete_partial_report(repo):
    """The obsolete check records a partial report by name, not a fake full pass."""
    repo.create_task(TaskSpec(
        id="p1:T1", project_id="p1", title="t", description="add",
        acceptance_criteria=["met"], owned_files=["calc.py"],
        required_symbols=["add"], contract_refs=["calc.py"]))
    with repo.db.transaction() as conn:
        conn.execute("UPDATE tasks SET status='MERGED' WHERE id='p1:T1'")
    repo.add_artifact("p1:T1", "CONTRACT_REPORT", {
        "passed": False, "source": "obsolete", "partial": True,
        "skipped": ["path", "command"], "checks": []})
    with repo.db.transaction() as conn:
        assert repo._transition(conn, "p1:T1", S.COMPLETED,
                                expected=S.MERGED) == S.COMPLETED


def test_dashboard_exposes_contract_and_report(repo):
    repo.create_task(TaskSpec(
        id="p1:T1", project_id="p1", title="t", description="add",
        acceptance_criteria=["met"], owned_files=["calc.py"],
        required_symbols=["add"], contract_refs=["calc.py"]))
    repo.add_artifact("p1:T1", "CONTRACT_REPORT", {"passed": True, "checks": []})
    task = next(t for t in repo.dashboard("p1")["tasks"] if t["id"] == "p1:T1")
    assert task["contract_refs"] == ["calc.py"]
    assert task["owned_files"] == ["calc.py"]
    assert task["contract_report"]["passed"] is True


def test_non_contract_task_with_owned_files_can_complete(repo):
    repo.create_task(TaskSpec(
        id="p1:T1", project_id="p1", title="t", description="x",
        acceptance_criteria=["met"], owned_files=["calc.py"]))
    with repo.db.transaction() as conn:
        conn.execute("UPDATE tasks SET status='MERGED' WHERE id='p1:T1'")
        assert repo._transition(conn, "p1:T1", S.COMPLETED,
                                expected=S.MERGED) == S.COMPLETED

def test_full_width_parens_and_chinese_neighbours_bind_symbols():
    from ai_dev_team.contract import extract_contract
    c = extract_contract("在 textstats/report.py 加 to_json（text） 和函数to_csv(text)")
    assert c.symbols == {"textstats/report.py": ["to_json", "to_csv"]}


def test_prose_words_are_not_commands():
    from ai_dev_team.contract import extract_contract
    c = extract_contract("请 make sure 测试通过，go ahead。\nUse uv to run it.\n"
                         "验收：`pytest -q tests`\nmake test")
    assert c.commands == [["pytest", "-q", "tests"], ["make", "test"]]


def test_contract_for_task_finds_the_plan_that_owns_it(repo):
    """A task still in flight when a new plan is saved keeps its own contract."""
    repo.create_tasks([
        TaskSpec(id="p1:T1", project_id="p1", title="one", description="d",
                 acceptance_criteria=["ok"]),
        TaskSpec(id="p1:T2", project_id="p1", title="two", description="d",
                 acceptance_criteria=["ok"]),
    ])
    repo.save_plan("p1", "first", {"tasks": []}, ["p1:T1"],
                   contract={"artifacts": ["a.py"]})
    repo.save_plan("p1", "second", {"tasks": []}, ["p1:T2"],
                   contract={"artifacts": ["b.py"]})
    assert repo.contract_for_task("p1:T1")["artifacts"] == ["a.py"]
    assert repo.contract_for_task("p1:T2")["artifacts"] == ["b.py"]
