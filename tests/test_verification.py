from ai_dev_team.contract import RequirementContract
from ai_dev_team.contract_verifier import contract_test_import_problems, is_verification_task
from ai_dev_team.domain import TaskSpec
from ai_dev_team.verification import VerificationRunner


def _task(title, description=""):
    return TaskSpec(id="t", project_id="p", title=title, description=description,
                    acceptance_criteria=[], owned_files=["textstats/readability.py"],
                    required_symbols=["sentence_count"])


def test_development_task_with_verification_vocabulary_stays_implementation():
    """Regression: planning text often says "确认/验收/run pytest" in the acceptance
    criteria of a real implementation task. Those words must not turn it into a
    read-only verification task, which would skip Developer, tests and Reviewer.
    """
    cases = [
        # (title, description, acceptance criteria) — all real UI implementation work.
        ("逐次模型调用日志最小兼容扩展",
         "在现有 model_calls 增加可空字段。配置值/request 值分开；未知 Provider 保持 NULL。",
         ["Database.initialize 向前升级且旧行新字段 NULL。"]),
        ("项目总览与四角色流转图",
         "重组现有 app 项目总览信息，保留现有四角色 flow。",
         ["uv run pytest tests/test_ui_smoke.py tests/test_flow.py -q。"]),
        ("只读任务看板与任务详情",
         "重整 dashboard iframe 里的真实状态计数与选中详情。",
         ["用当前 task/call API 字段；无 drag/drop、无前端状态写入。"]),
        ("分离验收与发布证据视图",
         "分别呈现自动测试/契约 artifact、Reviewer 结论与 human acceptance。",
         ["四类结果独立显示、不推导。"]),
        ("现有模型设置页信息分组",
         "重排现有 Agent/fallback/routing/Provider 区块。",
         ["不新增设置字段。"]),
        ("运行历史二级浏览",
         "改进 dashboard 中现有 runs selector 与 run details。",
         ["现有 run_id/tasks/events/calls 可筛选。"]),
    ]
    for title, description, criteria in cases:
        task = _task(title, description)
        task = task.model_copy(update={"acceptance_criteria": criteria})
        assert not is_verification_task(task), title


def test_verification_intent_is_not_implementation():
    assert is_verification_task(_task("Verify readability functions"))
    assert is_verification_task(_task("Run full test suite and confirm all tests pass"))
    assert is_verification_task(_task(
        "Verify readability functions", "Do not modify existing functions"))
    assert is_verification_task(_task("Reviewer independent verification and sign-off"))
    assert not is_verification_task(_task("Implement readability functions"))
    assert not is_verification_task(_task("Verify and fix readability functions"))
    assert not is_verification_task(_task("Reviewer fixes readability functions"))


def test_runner_passes_when_contract_and_tests_pass(tmp_path):
    (tmp_path / "textstats").mkdir()
    (tmp_path / "textstats" / "readability.py").write_text(
        "def sentence_count(text):\n    return 1\n")
    (tmp_path / ".ai-dev-team.yaml").write_text(
        "test_commands:\n  - [python, -c, \"print('ok')\"]\n")
    contract = RequirementContract(
        request="verify", artifacts=["textstats/readability.py"],
        symbols={"textstats/readability.py": ["sentence_count"]})
    result = VerificationRunner().run(tmp_path, _task("Verify readability"), contract)
    assert result.passed
    assert result.contract is not None and result.contract.passed
    assert result.tests is not None and result.tests.passed


def test_runner_fails_when_a_contract_symbol_is_missing(tmp_path):
    (tmp_path / "textstats").mkdir()
    (tmp_path / "textstats" / "readability.py").write_text("VALUE = 1\n")
    (tmp_path / ".ai-dev-team.yaml").write_text(
        "test_commands:\n  - [python, -c, \"print('ok')\"]\n")
    contract = RequirementContract(
        request="verify", artifacts=["textstats/readability.py"],
        symbols={"textstats/readability.py": ["sentence_count"]})
    result = VerificationRunner().run(tmp_path, _task("Verify readability"), contract)
    assert not result.passed
    assert result.contract is not None and not result.contract.passed


def test_runner_fails_when_tests_import_a_shadow_module(tmp_path):
    (tmp_path / "textstats").mkdir()
    (tmp_path / "textstats" / "report.py").write_text(
        "def to_json(text):\n    return '{}'\n")
    (tmp_path / "report.py").write_text("def to_(text):\n    return '{}'\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_report.py").write_text(
        "from report import to_\n\n"
        "def test_wrong():\n    assert to_('x') == '{}'\n")
    (tmp_path / ".ai-dev-team.yaml").write_text(
        "test_commands:\n  - [python, -c, \"print('ok')\"]\n")
    contract = RequirementContract(
        request="report", artifacts=["textstats/report.py"],
        symbols={"textstats/report.py": ["to_json"]})
    result = VerificationRunner().run(tmp_path, _task("Verify report"), contract)
    assert not result.passed
    assert result.contract is not None
    assert any("test-imports" == c.name for c in result.contract.checks)


def test_tests_must_import_the_contract_module(tmp_path):
    (tmp_path / "textstats").mkdir()
    (tmp_path / "textstats" / "report.py").write_text(
        "def to_json(text):\n    return '{}'\n")
    (tmp_path / "report.py").write_text("def to_(text):\n    return '{}'\n")
    (tmp_path / "tests").mkdir()
    test_file = tmp_path / "tests" / "test_report.py"
    contract = RequirementContract(
        request="report", artifacts=["textstats/report.py"],
        symbols={"textstats/report.py": ["to_json"]})

    test_file.write_text(
        "from textstats.report import to_json\n\n"
        "def test_ok():\n    assert to_json('x') == '{}'\n")
    assert contract_test_import_problems(tmp_path, contract) == []

    test_file.write_text(
        "from report import to_\n\n"
        "def test_wrong():\n    assert to_('x') == '{}'\n")
    problems = contract_test_import_problems(tmp_path, contract)
    assert any("bare `report`" in problem for problem in problems)

    test_file.write_text(
        "from textstats.report import to_\n\n"
        "def test_wrong():\n    assert to_('x') == '{}'\n")
    problems = contract_test_import_problems(tmp_path, contract)
    assert any("does not define it" in problem for problem in problems)
