"""Failure taxonomy: a dead account must not look like a bug the Developer can fix."""
from ai_dev_team.failures import (
    NON_REWORK,
    FailureType,
    classify_execution,
    permanent_provider_marker,
)

ARREARAGE = ('Error: [400]: {"error":{"message":"Access denied, please make sure your '
             'account is in good standing.","type":"Arrearage","code":"Arrearage"}}')
CREDITS = ('[429]: {"error":{"data":{"code":14018,"msg":"Credits exhausted. Please visit '
           'the link below to purchase add-on packs"}}}')
OVERDUE = '{"error":{"code":"account_overdue","message":"account overdue"}}'
RATE_LIMIT = 'litellm.RateLimitError: OpenAIException - 该模型当前访问量过大，请您稍后再试'


def test_billing_and_account_errors_are_permanent():
    for stderr in (ARREARAGE, CREDITS, OVERDUE):
        assert classify_execution(exit_code=1, stderr=stderr) \
            is FailureType.PERMANENT_PROVIDER, stderr


def test_permanent_failures_never_consume_the_rework_budget():
    assert FailureType.PERMANENT_PROVIDER in NON_REWORK


def test_the_marker_is_reported_as_the_classification_reason():
    assert permanent_provider_marker(ARREARAGE) == "arrearage"
    assert permanent_provider_marker(CREDITS) == "credits exhausted"
    assert permanent_provider_marker("all good") is None


def test_transient_failures_keep_their_existing_classification():
    """429/5xx/timeouts stay retryable: the account is fine, the moment is not."""
    assert classify_execution(exit_code=1, stderr=RATE_LIMIT) is FailureType.PROVIDER_ERROR
    assert classify_execution(exit_code=1, stderr="502 Bad Gateway") \
        is FailureType.PROVIDER_ERROR
    assert classify_execution(timed_out=True) is FailureType.TIMEOUT
    assert classify_execution(exit_code=1, stderr="Timeout after 30s") is FailureType.TIMEOUT


def test_a_bare_401_or_403_is_not_permanent():
    """Only text that names the account state counts; a status code alone does not.

    A 401 is usually a misconfigured key the operator can fix, and a 403 can be a missing
    model scope. Parking the task would hide a fixable configuration error.
    """
    for stderr in ("HTTP 403 Forbidden", "401 Unauthorized: invalid api key"):
        assert classify_execution(exit_code=1, stderr=stderr) \
            is FailureType.IMPLEMENTATION_ERROR, stderr


def test_unknown_errors_keep_the_old_behaviour():
    assert classify_execution(exit_code=1, stderr="SyntaxError: invalid syntax") \
        is FailureType.IMPLEMENTATION_ERROR
    assert classify_execution(exit_code=127, stderr="command not found: opencode") \
        is FailureType.ENVIRONMENT_ERROR
