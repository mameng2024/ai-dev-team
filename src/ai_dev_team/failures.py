"""Failure taxonomy shared by the scheduler, the test gate and the Reviewer.

A baseline/dependency failure must not be handled like an implementation bug: the
Developer cannot fix a missing upstream commit by editing business code.
"""
from __future__ import annotations

from enum import StrEnum


class FailureType(StrEnum):
    IMPLEMENTATION_ERROR = "implementation_error"
    TEST_ERROR = "test_error"
    DEPENDENCY_ERROR = "dependency_error"
    BASELINE_ERROR = "baseline_error"
    ENVIRONMENT_ERROR = "environment_error"
    REVIEWER_REJECTION = "reviewer_rejection"
    TIMEOUT = "timeout"
    PROVIDER_ERROR = "provider_error"
    # The provider will keep refusing until a human tops up / reinstates the account.
    # Same request, same answer: retrying only delays the report.
    PERMANENT_PROVIDER = "permanent_provider"


# Failures that should not consume the Developer's rework budget.
NON_REWORK = {
    FailureType.DEPENDENCY_ERROR,
    FailureType.BASELINE_ERROR,
    FailureType.ENVIRONMENT_ERROR,
    FailureType.TIMEOUT,
    FailureType.PROVIDER_ERROR,
    FailureType.PERMANENT_PROVIDER,
}

_TRANSIENT = ("ratelimit", "rate limit", "429", "timeout", "timed out", "503", "502",
              "serviceunavailable", "apiconnection", "internalserver")

# Billing / account markers, matched against the response body. Deliberately NOT a rule
# about HTTP status: a 401 or 403 alone can be a bad key path or a missing scope, and
# treating those as permanent would park a task nobody has to fix. Only text that names
# the account state counts.
_PERMANENT_PROVIDER = (
    "arrearage",                 # aliyun / bailian: unpaid balance
    "account overdue", "account_overdue",
    "credits exhausted",         # codebuddy: out of credits
    "credit balance",            # "insufficient credit balance"
    "insufficient quota", "quota exhausted",
    "not in good standing",
    "no active credentials",
    # OpenRouter free tier: 50 free-model requests/day, reset 00:00 UTC.
    # The same request today gets the same 429, so retrying only burns
    # attempts; the task blocks until the quota resets or credits are added.
    "free-models-per-day",
)


def permanent_provider_marker(text: str) -> str | None:
    """The marker that proves this is a permanent provider failure, else None.

    Returned so the caller can record *why* it classified the failure that way: a task
    parked as BLOCKED has to be explainable months later.
    """
    lowered = (text or "").lower()
    for marker in _PERMANENT_PROVIDER:
        if marker in lowered:
            return marker
    return None


def attempt_status_for_task(status_value: str) -> str:
    """Map a task status after an execution to the attempt's status."""
    if status_value == "TESTING":
        return "TESTING"
    if status_value == "REVIEWING":
        return "REVIEWING"
    if status_value in {"MERGE_QUEUED", "MERGED", "COMPLETED"}:
        return "SUCCEEDED"
    return "FAILED"


def classify_execution(*, timed_out: bool = False, exit_code: int = 0,
                       stderr: str = "") -> FailureType:
    text = (stderr or "").lower()
    if timed_out or "timed out" in text or "timeout" in text:
        return FailureType.TIMEOUT
    if exit_code == 127 or "command not found" in text or "permission denied" in text:
        return FailureType.ENVIRONMENT_ERROR
    # Before the transient rules: a body that names a dead account is not a 429 to retry.
    if permanent_provider_marker(stderr):
        return FailureType.PERMANENT_PROVIDER
    if any(marker in text for marker in _TRANSIENT):
        return FailureType.PROVIDER_ERROR
    return FailureType.IMPLEMENTATION_ERROR


def classify_test_output(output: str) -> FailureType:
    """Classify a failed test command from its output tail."""
    text = (output or "").lower()
    if "modulenotfounderror" in text or "no module named" in text:
        return FailureType.DEPENDENCY_ERROR
    if "importerror" in text or "cannot import name" in text:
        return FailureType.DEPENDENCY_ERROR
    if "syntaxerror" in text:
        return FailureType.IMPLEMENTATION_ERROR
    if "assertionerror" in text or "assert " in text or "failed" in text:
        return FailureType.TEST_ERROR
    if "command not found" in text or "permission denied" in text:
        return FailureType.ENVIRONMENT_ERROR
    return FailureType.TEST_ERROR
