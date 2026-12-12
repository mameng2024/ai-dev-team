"""Deterministic verification tasks: check the repository without asking a Developer."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .contract import RequirementContract
from .contract_verifier import ContractReport, ContractVerifier
from .domain import TaskSpec
from .tester import Tester, TestReport


@dataclass
class VerificationResult:
    passed: bool
    contract: ContractReport | None = None
    tests: TestReport | None = None
    reason: str = ""


class VerificationRunner:
    """Run the same deterministic gates a verification-only task needs.

    A verification task must not go through a Developer: there is no code to change,
    and an empty diff would be rejected as a failed implementation. Contract checks
    and the project's own test commands are the work.
    """

    def __init__(self, tester: Tester | None = None,
                 verifier: ContractVerifier | None = None) -> None:
        self.tester = tester or Tester()
        self.verifier = verifier or ContractVerifier()

    def run(self, workspace: Path, task: TaskSpec,
            contract: RequirementContract | None) -> VerificationResult:
        contract_report = None
        try:
            if contract is not None:
                contract_report = self.verifier.verify_task(workspace, task, contract)
                if not contract_report.passed:
                    return VerificationResult(
                        False, contract=contract_report,
                        reason="; ".join(contract_report.failures()),
                    )
            tests = self.tester.run_checks(workspace)
        except Exception as exc:  # noqa: BLE001 - a broken verifier must block the task
            return VerificationResult(
                False, contract=contract_report,
                reason=f"{type(exc).__name__}: {exc}",
            )
        if not tests.passed:
            return VerificationResult(
                False, contract=contract_report, tests=tests,
                reason="; ".join(tests.failures()) or "tests failed",
            )
        return VerificationResult(True, contract=contract_report, tests=tests)
