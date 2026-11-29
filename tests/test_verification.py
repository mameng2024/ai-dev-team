from ai_dev_team.contract import RequirementContract
from ai_dev_team.contract_verifier import is_verification_task
from ai_dev_team.domain import TaskSpec
from ai_dev_team.verification import VerificationRunner


def _task(title, description=""):
    return TaskSpec(id="t", project_id="p", title=title, description=description,
                    acceptance_criteria=[], owned_files=["textstats/readability.py"],
                    required_symbols=["sentence_count"])


def test_verification_intent_is_not_implementation():
    assert is_verification_task(_task("Verify readability functions"))
    assert is_verification_task(_task("Run full test suite and confirm all tests pass"))
    assert is_verification_task(_task(
        "Verify readability functions", "Do not modify existing functions"))
    assert not is_verification_task(_task("Implement readability functions"))
    assert not is_verification_task(_task("Verify and fix readability functions"))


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
