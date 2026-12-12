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


def test_parse_model_pricing_openrouter_shape():
    from ai_dev_team.pricing import parse_model_pricing

    # OpenRouter returns USD per token as strings: $0.15/$0.47 per 1M.
    assert parse_model_pricing(
        {"id": "nvidia/nemotron-3.5-super-vl",
         "pricing": {"prompt": "0.00000015", "completion": "0.00000047"}}) == \
        pytest.approx((0.15, 0.47))
    # Numeric values work too; "0"/0 on both legs is a free model.
    assert parse_model_pricing(
        {"id": "x:free", "pricing": {"prompt": 0, "completion": "0"}}) == (0.0, 0.0)
    # Plain OpenAI shape and malformed pricing carry no price.
    assert parse_model_pricing({"id": "x", "object": "model"}) is None
    assert parse_model_pricing({"id": "x", "pricing": {"prompt": "0.1"}}) is None
    assert parse_model_pricing({"id": "x", "pricing": {"prompt": "-1",
                                                       "completion": "0"}}) is None
    assert parse_model_pricing({"id": "x", "pricing": {"prompt": "n/a",
                                                       "completion": "0"}}) is None
    assert parse_model_pricing(None) is None
    assert parse_model_pricing("not-a-dict") is None


def test_auto_price_beats_builtin_but_not_override():
    # Vendor-reported price wins over the built-in table ...
    auto = {"deepseek/deepseek-chat": (0.05, 0.06)}
    assert price_for("deepseek/deepseek-chat", auto=auto) == (0.05, 0.06)
    # ... but an explicit manual override still wins over the vendor price.
    ov = {"deepseek": {"input": 0.1, "output": 0.2}}
    assert price_for("deepseek/deepseek-chat", ov, auto) == (0.1, 0.2)
    assert call_cost("deepseek/deepseek-chat", 1_000_000, 1_000_000, ov, auto) == \
        pytest.approx(0.3)


def test_auto_price_longest_match_within_tier():
    auto = {"glm": (0.5, 0.5), "z-ai/glm-5.3-flash": (0.0356, 0.0815)}
    assert price_for("z-ai/glm-5.3-flash", auto=auto) == pytest.approx((0.0356, 0.0815))
    # A provider-prefixed usage id still matches the vendor-reported id.
    assert price_for("openrouter/z-ai/glm-5.3-flash", auto=auto) == \
        pytest.approx((0.0356, 0.0815))


def test_glm_4_flash_is_free_but_prime_is_not():
    # glm-4-flash is Zhipu's free-tier model: it must price at zero, not at
    # the generic paid "glm" row (that mis-pricing once produced a $0.087
    # "estimate" for entirely free usage).
    assert price_for("zhipuai/glm-4-flash-250414") == (0.0, 0.0)
    assert call_cost("zhipuai/glm-4-flash-250414", 10**6, 10**6) == 0.0
    # The free entry only matches glm-4-flash proper: glm-4.7-flash and the
    # paid glm-5.3-prime keep the generic paid "glm" price.
    assert price_for("z-ai/glm-4.7-flash") == (0.60, 2.20)
    assert price_for("z-ai/glm-5.3-prime") == (0.60, 2.20)
