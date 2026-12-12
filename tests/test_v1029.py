"""v10.29: opencode error events keep their message; daily quota blocks.

Regression for 2026-12-08: Developer runs on
openrouter/nvidia/nemotron-3-ultra-550b-a55b:free failed three times with a
bare "[stderr] opencode error" and failure type implementation_error. The
real cause was OpenRouter's free-tier daily limit (50/day), reported by
opencode v2.4.5 as "retry" events whose message the parser ignored, and a
final error event with no message at all.
"""
import json

from ai_dev_team.executors.opencode import parse_json_output
from ai_dev_team.failures import FailureType, classify_execution

RATE_LIMIT_MSG = (
    "Rate limit exceeded: free-models-per-day. Add 10 credits to unlock "
    "1000 free model requests per day: "
    "https://openrouter.ai/settings/credits?utm_source=api&utm_campaign=free_daily_limit"
)


def _retry(attempt, message=RATE_LIMIT_MSG):
    return json.dumps({
        "type": "retry", "attempt": attempt,
        "error": {"type": "provider.rate-limit", "message": message, "status": 429},
    })


def test_retry_events_surface_provider_message_deduped():
    raw = "\n".join([_retry(2), _retry(3), _retry(4)])
    _, _, _, errors = parse_json_output(raw)
    assert errors == [RATE_LIMIT_MSG]


def test_retry_then_error_keeps_both_messages():
    raw = "\n".join([
        _retry(2),
        json.dumps({"type": "error", "error": {"name": "APIError"}}),
    ])
    _, _, _, errors = parse_json_output(raw)
    assert errors == [RATE_LIMIT_MSG, "APIError"]


def test_error_event_message_direct():
    raw = json.dumps({"type": "error", "error": {"message": "boom"}})
    _, _, _, errors = parse_json_output(raw)
    assert errors == ["boom"]


def test_error_event_data_string():
    raw = json.dumps({"type": "error", "error": {"data": "plain failure"}})
    _, _, _, errors = parse_json_output(raw)
    assert errors == ["plain failure"]


def test_error_event_data_message_still_works():
    raw = json.dumps({"type": "error",
                      "error": {"name": "APIError", "data": {"message": "rate limited"}}})
    _, _, _, errors = parse_json_output(raw)
    assert errors == ["rate limited"]


def test_empty_error_event_keeps_raw_event_not_fallback():
    raw = json.dumps({"type": "error", "error": {}})
    _, _, _, errors = parse_json_output(raw)
    assert len(errors) == 1
    assert errors[0] != "opencode error"
    assert json.loads(errors[0])["type"] == "error"


def test_parsed_rate_limit_classifies_permanent_not_implementation():
    raw = "\n".join([_retry(2), _retry(3)])
    _, _, _, errors = parse_json_output(raw)
    assert classify_execution(exit_code=1, stderr="\n".join(errors)) is FailureType.PERMANENT_PROVIDER


def test_daily_quota_marker_is_permanent_provider():
    assert classify_execution(
        exit_code=1, stderr="Rate limit exceeded: free-models-per-day") is FailureType.PERMANENT_PROVIDER


def test_plain_rate_limit_stays_provider_error():
    assert classify_execution(
        exit_code=1, stderr="Rate limit exceeded: try again in 60s") is FailureType.PROVIDER_ERROR
