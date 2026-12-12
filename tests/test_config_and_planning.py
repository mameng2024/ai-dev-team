import pytest
import yaml

from ai_dev_team.agents.planning import (
    PlannedTask,
    Planner,
    ProjectPlan,
    TaskGraph,
    to_task_specs,
    validate_graph,
)
from ai_dev_team.config import ModelRegistry


def test_registry_loads_cross_vendor_config(config_path):
    reg = ModelRegistry.load(config_path)
    m, r = reg.get("manager"), reg.get("reviewer")
    assert m.provider == "dashscope" and r.provider == "deepseek"
    assert r.model == "deepseek/deepseek-v4-pro"
    assert [a.id for a in reg.by_role("DEVELOPER")] == ["developer-a", "developer-b"]
    assert reg.defaults.max_retries == 3 and reg.defaults.max_concurrency == 2


def test_manager_and_reviewer_same_model_rejected(config_path):
    data = yaml.safe_load(config_path.read_text())
    data["agents"]["reviewer"].update(provider="dashscope", model=data["agents"]["manager"]["model"])
    with pytest.raises(ValueError, match="must not use the same"):
        ModelRegistry.model_validate(data)


def test_retired_style_model_without_provider_rejected(config_path):
    data = yaml.safe_load(config_path.read_text())
    data["agents"]["developer-a"]["model"] = "deepseek-chat"
    with pytest.raises(ValueError):
        ModelRegistry.model_validate(data)


class FakeLLM:
    def __init__(self, graphs):
        self.graphs = list(graphs)
        self.calls = []

    def complete_json(self, agent_id, system, user, schema, task_id=None):
        self.calls.append((agent_id, user))
        if schema is ProjectPlan:
            return ProjectPlan(summary="build it", milestones=[{"name": "m1", "goal": "g"}],
                               completion_criteria=["tests pass"])
        return self.graphs.pop(0)


def T(key, deps=(), files=(), crit=("ok",)):
    return PlannedTask(key=key, title=key, description="d", acceptance_criteria=list(crit),
                       dependencies=list(deps), files=list(files))


def test_validate_graph_catches_problems():
    bad = TaskGraph(tasks=[T("A", ["B"]), T("B", ["A"]), T("C", ["Z"]),
                           T("D", files=["../secrets.txt"]), T("E", files=["~/.ssh/id_rsa"])])
    probs = " | ".join(validate_graph(bad))
    assert "cycle" in probs and "unknown dependency Z" in probs and "unsafe path" in probs


def test_planner_rejects_renamed_contract_path_and_symbol(tmp_path):
    request = "新建 `textstats/readability.py`：提供 sentence_count(text)\n不要改动现有函数。"
    bad = TaskGraph(tasks=[T("A", files=["readability.py"],
                             crit=("sentence_count exists",))])
    llm = FakeLLM([bad])
    state = Planner(llm, max_attempts=1).run(request)
    problems = " | ".join(state["problems"])
    assert "textstats/readability.py" in problems
    assert "textstats/readability.py" in llm.calls[1][1]


def test_planner_architect_sees_repository_inventory_without_named_files(tmp_path):
    """calc-demo regression: a request that names no file must still see calc/ops.py."""
    (tmp_path / "calc").mkdir()
    (tmp_path / "calc" / "__init__.py").write_text("")
    (tmp_path / "calc" / "ops.py").write_text(
        "def subtract(a, b):\n    return a - b\n\n"
        "def multiply(a, b):\n    return a * b\n")
    request = "给项目新增 add(a, b)、divide(a, b)、power(a, b) 三个函数"
    graph = TaskGraph(tasks=[T("A", files=["calc/ops.py"],
                               crit=("add divide power exist",))])
    llm = FakeLLM([graph])
    state = Planner(llm, max_attempts=2, project_root=tmp_path).run(request)
    assert not state["problems"]
    manager_prompt = llm.calls[0][1]
    assert "Existing repository inventory" in manager_prompt
    assert "calc/ops.py: multiply, subtract" in manager_prompt
    assert "src/calc.py when calc/" in manager_prompt


def test_planner_rejects_creating_src_module_that_shadows_package(tmp_path):
    """calc-demo regression: src/calc.py would shadow the existing calc/ package."""
    (tmp_path / "calc").mkdir()
    (tmp_path / "calc" / "__init__.py").write_text("")
    (tmp_path / "calc" / "ops.py").write_text("def subtract(a, b):\n    return a - b\n")
    request = "给 calc 新增 add(a, b)、divide(a, b)、power(a, b)"
    bad = TaskGraph(tasks=[T("A", files=["src/calc.py"],
                             crit=("add divide power exist",))])
    llm = FakeLLM([bad])
    state = Planner(llm, max_attempts=1, project_root=tmp_path).run(request)
    problems = " | ".join(state["problems"])
    assert "src/calc.py" in problems and "shadows the existing package calc" in problems


def test_planner_rejects_package_file_conflict(tmp_path):
    (tmp_path / "textstats.py").write_text("old module\n")
    request = "新建 `textstats/readability.py`：提供 sentence_count(text)"
    good = TaskGraph(tasks=[T("A", files=["textstats/readability.py"],
                              crit=("sentence_count exists",))])
    llm = FakeLLM([good])
    state = Planner(llm, max_attempts=1, project_root=tmp_path).run(request)
    assert any("textstats.py" in p and "cannot be created" in p for p in state["problems"])


def test_planner_architect_sees_existing_functions(tmp_path):
    (tmp_path / "textstats").mkdir()
    (tmp_path / "textstats" / "readability.py").write_text(
        "def sentence_count(text):\n    return 1\n")
    (tmp_path / "textstats" / "report.py").write_text("")
    request = ("在 `textstats/readability.py` 增加 avg_word_length(text)\n"
               "检查 `textstats/report.py` 是否已经存在\n不要改动现有函数。")
    graph = TaskGraph(tasks=[T("A", files=["textstats/readability.py"],
                               crit=("avg_word_length exists",)),
                              T("B", files=["textstats/report.py"])])
    llm = FakeLLM([graph])
    state = Planner(llm, max_attempts=1, project_root=tmp_path).run(request)
    assert not state["problems"]
    architect_prompt = llm.calls[1][1]
    assert "Existing files and functions" in architect_prompt
    assert "textstats/readability.py: sentence_count" in architect_prompt
    assert "textstats/report.py: exists with no functions" in architect_prompt


def test_planner_rejects_creating_an_existing_file(tmp_path):
    (tmp_path / "textstats").mkdir()
    (tmp_path / "textstats" / "report.py").write_text("")
    request = "新建 `textstats/report.py`：提供 to_json(text)\n不要改动现有函数。"
    bad = TaskGraph(tasks=[PlannedTask(
        key="A", title="Create report module",
        description="Create textstats/report.py with to_json",
        acceptance_criteria=["to_json works"], files=["textstats/report.py"])])
    llm = FakeLLM([bad])
    state = Planner(llm, max_attempts=1, project_root=tmp_path).run(request)
    problems = " | ".join(state["problems"])
    assert "already exists" in problems and "not create it" in problems


def test_planner_rejects_reimplementing_an_existing_function(tmp_path):
    (tmp_path / "textstats").mkdir()
    (tmp_path / "textstats" / "readability.py").write_text(
        "def sentence_count(text):\n    return 1\n")
    request = ("新建 `textstats/readability.py`：提供 sentence_count(text) 和 "
               "avg_word_length(text)\n不要改动现有函数。")
    bad = TaskGraph(tasks=[PlannedTask(
        key="A", title="Implement readability",
        description="Implement sentence_count and avg_word_length",
        acceptance_criteria=["both work"], files=["textstats/readability.py"])])
    llm = FakeLLM([bad])
    state = Planner(llm, max_attempts=1, project_root=tmp_path).run(request)
    problems = " | ".join(state["problems"])
    assert "already exist" in problems and "sentence_count" in problems


def test_planner_rejects_a_task_that_only_restates_existing_functions(tmp_path):
    (tmp_path / "textstats").mkdir()
    (tmp_path / "textstats" / "readability.py").write_text(
        "def sentence_count(text):\n    return 1\n")
    request = "`textstats/readability.py` 提供 sentence_count(text)\n不要改动现有函数。"
    bad = TaskGraph(tasks=[PlannedTask(
        key="A", title="Readability functions",
        description="sentence_count",
        acceptance_criteria=["it works"], files=["textstats/readability.py"])])
    llm = FakeLLM([bad])
    state = Planner(llm, max_attempts=1, project_root=tmp_path).run(request)
    problems = " | ".join(state["problems"])
    assert "every required function already exists" in problems


def test_planner_accepts_an_add_only_task_for_an_existing_file(tmp_path):
    (tmp_path / "textstats").mkdir()
    (tmp_path / "textstats" / "readability.py").write_text(
        "def sentence_count(text):\n    return 1\n")
    request = ("在 `textstats/readability.py` 新增 avg_word_length(text)\n"
               "不要改动现有函数。")
    good = TaskGraph(tasks=[PlannedTask(
        key="A", title="Add avg_word_length",
        description="Preserve sentence_count; add avg_word_length",
        acceptance_criteria=["avg_word_length works"], files=["textstats/readability.py"])])
    llm = FakeLLM([good])
    state = Planner(llm, max_attempts=1, project_root=tmp_path).run(request)
    assert not state["problems"]


def test_planner_accepts_a_verification_task_when_functions_exist(tmp_path):
    (tmp_path / "textstats").mkdir()
    (tmp_path / "textstats" / "readability.py").write_text(
        "def sentence_count(text):\n    return 1\n\n"
        "def avg_word_length(text):\n    return 1.0\n")
    request = ("`textstats/readability.py` 提供 sentence_count(text) 和 "
               "avg_word_length(text)\n不要改动现有函数。")
    graph = TaskGraph(tasks=[PlannedTask(
        key="A", title="Verify readability",
        description="Verify sentence_count and avg_word_length meet the contract",
        acceptance_criteria=["both work"], files=["textstats/readability.py"])])
    llm = FakeLLM([graph])
    state = Planner(llm, max_attempts=1, project_root=tmp_path).run(request)
    assert not state["problems"]


def test_planner_retries_architect_until_valid(repo):
    bad = TaskGraph(tasks=[T("A", ["B"]), T("B", ["A"])])
    good = TaskGraph(tasks=[T("A", files=["src/app.py"]), T("B", ["A"])])
    llm = FakeLLM([bad, good])
    state = Planner(llm).run("做一个待办事项 CLI")
    assert not state["problems"] and state["attempts"] == 2
    assert [c[0] for c in llm.calls] == ["manager", "architect", "architect"]
    assert "rejected" in llm.calls[2][1]                      # architect saw the problems
    specs = to_task_specs(state["graph"], "p1")
    repo.create_tasks(specs)
    assert repo.promote_ready("p1") == ["p1:A"]
    assert repo.get_task("p1:B")["status"] == "PENDING"
