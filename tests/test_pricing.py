"""Display-time pricing: substring match, longest wins, overrides beat defaults."""
import pytest

from ai_dev_team.pricing import call_cost, price_for


def test_known_models_price():
    assert price_for("deepseek/deepseek-chat") == (0.27, 1.10)
    assert price_for("cbai/claude-sonnet-4.5") == (3.00, 15.00)
    assert price_for("gpt-4o-mini") == (0.15, 0.60)


def test_longest_match_wins():
    # "gpt-4o-mini" must not fall through to the "gpt-4o" price.
    assert price_for("openai/gpt-4o-mini") == (0.15, 0.60)
    # "gemini-2.5-flash" beats the generic "gemini" row.
    assert price_for("gemini-2.5-flash") == (0.30, 2.50)


def test_free_models_are_zero():
    assert price_for("qiniu/conatus-free") == (0.0, 0.0)
    assert call_cost("some/free-model", 10**6, 10**6) == 0.0


def test_unknown_model_has_no_price():
    assert price_for("acme/mystery-9000") is None
    assert call_cost("acme/mystery-9000", 1000, 1000) is None
    assert price_for(None) is None
    assert price_for("") is None


def test_override_beats_default_and_matches_substring():
    ov = {"deepseek": {"input": 0.1, "output": 0.2}}
    assert price_for("deepseek/deepseek-chat", ov) == (0.1, 0.2)
    assert call_cost("deepseek/deepseek-chat", 1_000_000, 500_000, ov) == 0.1 + 0.1


def test_call_cost_math():
    # 2M in at $0.27 + 1M out at $1.10
    assert call_cost("deepseek-chat", 2_000_000, 1_000_000) == pytest.approx(2 * 0.27 + 1.10)
