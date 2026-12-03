from types import SimpleNamespace

import pytest

from ai_dev_team.agents.planning import ProjectPlan
from ai_dev_team.config import ModelRegistry
from ai_dev_team.llm import LiteLLMClient, LLMError

PLAN = ('```json\n{"summary":"s","milestones":[{"name":"m","goal":"g"}],'
        '"completion_criteria":["c"]}\n```')


def resp(text):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
                           usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5))


def test_fallback_and_repair(monkeypatch, config_path):
    import litellm
    monkeypatch.setenv("DASHSCOPE_API_KEY", "x")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "y")
    calls = []

    def fake_completion(model, **kw):
        calls.append((model, kw["api_base"]))
        if model.startswith("dashscope/"):
            raise RuntimeError("503 provider down")
        if len([c for c in calls if c[0] == model]) == 1:
            return resp("not json at all")
        return resp(PLAN)

    monkeypatch.setattr(litellm, "completion", fake_completion)
    usage = []
    client = LiteLLMClient(ModelRegistry.load(config_path),
                           usage_sink=lambda *a, **k: usage.append(a[3]))
    plan = client.complete_json("manager", "sys", "req", ProjectPlan)
    assert plan.summary == "s"
    assert [c[0] for c in calls] == ["dashscope/qwen4-max", "deepseek/deepseek-v4-pro",
                                     "deepseek/deepseek-v4-pro"]
    assert calls[1][1] == "https://api.deepseek.com"
    assert usage == ["ERROR", "INVALID", "OK"]


def test_missing_key_fails_loudly(monkeypatch, config_path):
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    client = LiteLLMClient(ModelRegistry.load(config_path))
    with pytest.raises(LLMError, match="DASHSCOPE_API_KEY"):
        client.complete_json("manager", "s", "u", ProjectPlan)


class RateLimitError(Exception):
    status_code = 429

    def __init__(self, msg, retry_after=None):
        super().__init__(msg)
        self.response = SimpleNamespace(headers={"retry-after": retry_after} if retry_after
                                        else {})


def test_rate_limit_retries_same_model_with_backoff(monkeypatch, config_path):
    import litellm
    monkeypatch.setenv("DEEPSEEK_API_KEY", "y")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "x")
    calls, sleeps, usage = [], [], []

    def fake_completion(model, **kw):
        calls.append(model)
        if len(calls) <= 2:
            raise RateLimitError("429 slow down", retry_after="3" if len(calls) == 1 else None)
        return resp('{"verdict":"PASS","score":90,"criteria_check":["ok"]}')

    monkeypatch.setattr(litellm, "completion", fake_completion)
    from ai_dev_team.reviewer import ModelVerdict
    client = LiteLLMClient(ModelRegistry.load(config_path), sleep=sleeps.append,
                           usage_sink=lambda *a, **k: usage.append(a[3]))
    v = client.complete_json("reviewer", "s", "u", ModelVerdict)
    assert v.verdict == "PASS"
    assert calls == ["deepseek/deepseek-v4-pro"] * 3          # never switched reviewer model
    assert sleeps == [3.0, 10.0]                              # Retry-After, then 5*2^1
    assert usage == ["RETRY", "RETRY", "OK"]


def test_persistent_rate_limit_gives_up(monkeypatch, config_path):
    import litellm
    monkeypatch.setenv("DEEPSEEK_API_KEY", "y")

    def always_429(model, **kw):
        raise RateLimitError("429")

    monkeypatch.setattr(litellm, "completion", always_429)
    from ai_dev_team.reviewer import ModelVerdict
    client = LiteLLMClient(ModelRegistry.load(config_path), sleep=lambda s: None,
                           transient_retries=2)
    with pytest.raises(LLMError, match="all models failed for reviewer"):
        client.complete_json("reviewer", "s", "u", ModelVerdict)


def test_rate_limit_backoff_comes_from_config(monkeypatch, config_path):
    """Defaults: 5 retries doubling from 5 s, but the retry loop waits at most 60 s total."""
    import litellm
    monkeypatch.setenv("DEEPSEEK_API_KEY", "y")
    calls, sleeps = [], []

    def always_429(model, **kw):
        calls.append(model)
        raise RateLimitError("429 temporarily rate-limited upstream")

    monkeypatch.setattr(litellm, "completion", always_429)
    from ai_dev_team.reviewer import ModelVerdict
    reg = ModelRegistry.load(config_path)
    client = LiteLLMClient(reg, sleep=sleeps.append)
    assert (client.transient_retries, client.backoff_s) == (5, 5.0)
    assert client.retry_budget_s == 60.0
    with pytest.raises(LLMError):
        client.complete_json("reviewer", "s", "u", ModelVerdict)
    # 5 + 10 + 20 = 35; the fourth wait is clipped to the 25 s left of the budget, and
    # the fifth attempt is refused because nothing is left — never more than 60 s.
    assert sleeps[:5] == [5.0, 10.0, 20.0, 25.0]

    reg.defaults.transient_retries, reg.defaults.retry_backoff_s = 1, 2.0
    calls.clear(); sleeps.clear()
    with pytest.raises(LLMError):
        LiteLLMClient(reg, sleep=sleeps.append).complete_json("reviewer", "s", "u", ModelVerdict)
    assert sleeps[:1] == [2.0] and len(calls) // len({*calls}) == 2


def test_zhipu_routes_through_openai_compatible_endpoint(monkeypatch, tmp_path):
    """zhipuai/glm-4.7-flash -> LiteLLM openai/glm-4.7-flash at open.bigmodel.cn, JSON mode on."""
    from pathlib import Path

    import litellm
    preset = Path(__file__).parents[1] / "src/ai_dev_team/presets/zhipu-free.yaml"
    monkeypatch.setenv("ZHIPU_API_KEY", "zk")
    calls = []

    def fake_completion(model, **kw):
        calls.append((model, kw))
        return resp(PLAN)

    monkeypatch.setattr(litellm, "completion", fake_completion)
    client = LiteLLMClient(ModelRegistry.load(preset))
    assert client.complete_json("manager", "sys", "req", ProjectPlan).summary == "s"
    model, kw = calls[0]
    assert model == "openai/glm-4.7-flash"
    assert kw["api_base"] == "https://open.bigmodel.cn/api/paas/v4"
    assert kw["api_key"] == "zk"
    assert kw["response_format"] == {"type": "json_object"}
    assert kw["drop_params"] is True


def test_zhipu_reviewer_fallback_and_missing_key(monkeypatch):
    from pathlib import Path

    import litellm
    preset = Path(__file__).parents[1] / "src/ai_dev_team/presets/zhipu-free.yaml"
    reg = ModelRegistry.load(preset)
    monkeypatch.delenv("ZHIPU_API_KEY", raising=False)
    with pytest.raises(LLMError, match="ZHIPU_API_KEY"):
        LiteLLMClient(reg).complete_json("reviewer", "s", "u", ProjectPlan)
    monkeypatch.setenv("ZHIPU_API_KEY", "zk")
    calls = []

    def fake_completion(model, **kw):
        calls.append(model)
        if model == "openai/glm-4.6v-flash":
            raise RuntimeError("400 model unavailable")
        return resp(PLAN)

    monkeypatch.setattr(litellm, "completion", fake_completion)
    LiteLLMClient(reg, transient_retries=0).complete_json("reviewer", "s", "u", ProjectPlan)
    assert calls == ["openai/glm-4.6v-flash", "openai/glm-4-flash-250414"]


def test_provider_without_route_keeps_model_id():
    from ai_dev_team.config import ProviderConfig
    assert ProviderConfig(api_key_env="X").litellm_model("deepseek/v4") == "deepseek/v4"
    assert ProviderConfig(api_key_env="X", litellm_provider="openai").litellm_model(
        "zhipuai/glm-4.7-flash") == "openai/glm-4.7-flash"


def test_unknown_prefix_with_api_base_routes_openai_compatible():
    from ai_dev_team.config import ProviderConfig

    p = ProviderConfig(api_key_env="NVIDIA_API_KEY", api_base="https://integrate.api.nvidia.com/v1")
    assert p.litellm_model("nvidia/meta/llama-3.3-70b-instruct") == "openai/meta/llama-3.3-70b-instruct"
    # Known LiteLLM providers keep their own route.
    q = ProviderConfig(api_key_env="OPENROUTER_API_KEY", api_base="https://openrouter.ai/api/v1")
    assert q.litellm_model("openrouter/x/y:free") == "openrouter/x/y:free"
    assert ProviderConfig(api_key_env="K").litellm_model("deepseek/x") == "deepseek/x"


def test_schema_echo_is_detected_and_repaired(monkeypatch, config_path):
    import json

    import litellm
    monkeypatch.setenv("DASHSCOPE_API_KEY", "x")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "y")
    prompts = []

    def fake_completion(model, messages, **kw):
        prompts.append(messages)
        if len(prompts) == 1:
            return resp(json.dumps(ProjectPlan.model_json_schema()))
        return resp(PLAN)

    monkeypatch.setattr(litellm, "completion", fake_completion)
    plan = LiteLLMClient(ModelRegistry.load(config_path)).complete_json(
        "manager", "sys", "req", ProjectPlan)
    assert plan.summary == "s"
    assert "Do NOT repeat the schema" in prompts[0][0]["content"]
    assert "You returned the JSON schema itself" in prompts[1][-1]["content"]
