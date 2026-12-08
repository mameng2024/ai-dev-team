"""v10.30: the model universe belongs to the executor.

The settings page used to offer only the app's own providers for every
agent, and every list/test/check assumed a LiteLLM provider. For CLI
executors that is wrong: OpenCode resolves models from opencode.json plus
its built-in `opencode` free provider, and omp resolves them from
~/.omp/agent/models.yml. v10.30 reads both universes live (opencode via
`opencode models`, omp via `omp models` with a models.yml fallback) and
routes the list, recommendation, test and checks by executor.
"""
from __future__ import annotations

import pytest

from ai_dev_team import config_service as cs


class _Proc:
    def __init__(self, rc: int, out: str, err: str = ""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


@pytest.fixture(autouse=True)
def _no_cli_cache():
    cs._cli_models_cache.clear()
    yield
    cs._cli_models_cache.clear()


def _missing(*args, **kwargs):
    raise FileNotFoundError("no such binary")


def _cfg_dev(provider: str, model: str, executor: str) -> dict:
    return {"providers": {"p1": {"api_key_env": "P1_KEY"},
                          "p2": {"api_key_env": "P2_KEY"}},
            "agents": {"manager": {"role": "MANAGER", "provider": "p1", "model": "p1/m"},
                       "reviewer": {"role": "REVIEWER", "provider": "p2", "model": "p2/m"},
                       "dev-a": {"role": "DEVELOPER", "provider": provider,
                                 "model": model, "executor": executor}}}


def test_parse_cli_model_lines_ignores_headers_and_junk():
    text = ("Available models:\n"
            "opencode/deepseek-v4.1-flash-free\n"
            "opencode/nemotron-3.5-super-vl-free\n"
            "opencode/deepseek-v4.1-flash-free\n"
            "some words here\n")
    assert cs._parse_cli_model_lines(text) == [
        "opencode/deepseek-v4.1-flash-free", "opencode/nemotron-3.5-super-vl-free"]


def test_list_opencode_models_returns_bare_ids_and_caches(monkeypatch):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return _Proc(0, "opencode/deepseek-v4.1-flash-free\nopencode/hy4-flash-free\n")

    monkeypatch.setattr(cs.subprocess, "run", fake_run)
    first = cs.list_opencode_models()
    assert first["status"] == "ok"
    assert first["models"] == [{"id": "deepseek-v4.1-flash-free"},
                               {"id": "hy4-flash-free"}]
    cs.list_opencode_models()
    assert len(calls) == 1  # cached for 120 s


def test_list_opencode_models_missing_binary(monkeypatch):
    monkeypatch.setattr(cs.subprocess, "run", _missing)
    res = cs.list_opencode_models()
    assert res["status"] == "unreachable"
    assert "未安装" in res["detail"]


def test_list_opencode_models_empty_output_is_unreachable(monkeypatch):
    monkeypatch.setattr(cs.subprocess, "run", lambda *a, **k: _Proc(0, "no models here\n"))
    res = cs.list_opencode_models()
    assert res["status"] == "unreachable"


def test_list_omp_models_prefers_cli_output(monkeypatch):
    monkeypatch.setattr(cs.subprocess, "run",
                        lambda *a, **k: _Proc(0, "openrouter/deepseek-v4.1-flash\nanthropic/claude-sonnet-4\n"))
    res = cs.list_omp_models()
    assert res["status"] == "ok"
    assert res["providers"] == ["anthropic", "openrouter"]
    assert res["models"] == [{"id": "openrouter/deepseek-v4.1-flash"},
                             {"id": "anthropic/claude-sonnet-4"}]


def test_list_omp_models_falls_back_to_models_yml(monkeypatch, tmp_path):
    monkeypatch.setattr(cs.subprocess, "run",
                        lambda *a, **k: _Proc(1, "", "unknown command: models"))
    d = tmp_path / ".omp" / "agent"
    d.mkdir(parents=True)
    (d / "models.yml").write_text(
        "providers:\n"
        "  openrouter:\n"
        "    apiKey: x\n"
        "    models:\n"
        "      - id: deepseek/deepseek-chat\n"
        "      - id: anthropic/claude-sonnet-4\n"
        "  groq:\n"
        "    models: []\n",
        encoding="utf-8")
    res = cs.list_omp_models(home=tmp_path)
    assert res["status"] == "ok"
    # groq contributes no models, so it is not offered as a provider.
    assert res["providers"] == ["openrouter"]
    assert res["models"] == [{"id": "openrouter/deepseek/deepseek-chat"},
                             {"id": "openrouter/anthropic/claude-sonnet-4"}]


def test_list_omp_models_nothing_available(monkeypatch, tmp_path):
    monkeypatch.setattr(cs.subprocess, "run",
                        lambda *a, **k: _Proc(1, "", "unknown command"))
    res = cs.list_omp_models(home=tmp_path)
    assert res["status"] == "unreachable"
    assert res["models"] == []


def test_provider_models_opencode_provider_uses_cli(monkeypatch):
    monkeypatch.setattr(cs, "list_opencode_models",
                        lambda **k: {"provider": "opencode", "status": "ok",
                                     "models": [{"id": "deepseek-v4.1-flash-free"}]})
    res = cs.provider_models({}, "opencode", executor="opencode")
    assert res["status"] == "ok"
    assert res["models"] == [{"id": "deepseek-v4.1-flash-free"}]


def test_provider_models_omp_filters_by_prefix(monkeypatch):
    monkeypatch.setattr(cs, "list_omp_models",
                        lambda **k: {"status": "ok",
                                     "models": [{"id": "openrouter/a"}, {"id": "groq/b"}],
                                     "providers": ["openrouter", "groq"]})
    res = cs.provider_models({}, "openrouter", executor="omp")
    assert res == {"provider": "openrouter", "status": "ok", "models": [{"id": "a"}]}
    unknown = cs.provider_models({}, "deepseek", executor="omp")
    assert unknown["status"] == "unknown_provider"


def test_provider_models_direct_keeps_endpoint_path(monkeypatch):
    monkeypatch.setattr(cs, "_fetch_models",
                        lambda *a, **k: ({"provider": "openrouter", "status": "ok"},
                                         [{"id": "x"}]))
    res = cs.provider_models({"providers": {"openrouter": {}}}, "openrouter",
                             executor="llm")
    assert res["status"] == "ok"
    assert res["models"] == [{"id": "x"}]


def test_executor_providers():
    assert cs.executor_providers("opencode") == {"executor": "opencode",
                                                 "providers": ["opencode"]}
    assert cs.executor_providers("llm") == {"executor": "llm", "providers": []}


def test_executor_providers_omp(monkeypatch):
    monkeypatch.setattr(cs, "list_omp_models",
                        lambda **k: {"status": "ok", "models": [{"id": "groq/b"}],
                                     "providers": ["groq"]})
    assert cs.executor_providers("omp")["providers"] == ["groq"]


def _cfg_with_model_map() -> dict:
    cfg = _cfg_dev("opencode", "opencode/deepseek-v4.1-flash-free", "opencode")
    cfg["opencode"] = {"model_map": {"opencode/old": "opencode/deepseek-v4.1-flash-free"}}
    return cfg


def test_test_executor_model_opencode_membership(monkeypatch):
    monkeypatch.setattr(cs, "list_opencode_models",
                        lambda **k: {"status": "ok",
                                     "models": [{"id": "deepseek-v4.1-flash-free"}]})
    cfg = _cfg_with_model_map()
    assert cs.test_executor_model(cfg, "opencode",
                                  "opencode/deepseek-v4.1-flash-free")["ok"] is True
    assert cs.test_executor_model(cfg, "opencode", "opencode/nope")["ok"] is False


def test_test_executor_model_applies_model_map(monkeypatch):
    monkeypatch.setattr(cs, "list_opencode_models",
                        lambda **k: {"status": "ok",
                                     "models": [{"id": "deepseek-v4.1-flash-free"}]})
    # "opencode/old" is not in the live list, but the model_map translates
    # it to a listed id — exactly as the real call does.
    assert cs.test_executor_model(_cfg_with_model_map(), "opencode",
                                  "opencode/old")["ok"] is True


def test_test_executor_model_omp_and_direct(monkeypatch):
    monkeypatch.setattr(cs, "list_omp_models",
                        lambda **k: {"status": "ok", "models": [{"id": "groq/b"}],
                                     "providers": ["groq"]})
    cfg = _cfg_with_model_map()
    assert cs.test_executor_model(cfg, "omp", "groq/b")["ok"] is True
    assert cs.test_executor_model(cfg, "omp", "groq/nope")["ok"] is False
    assert cs.test_executor_model(cfg, "llm", "openrouter/x")["ok"] is False


def test_check_skips_unknown_prefix_for_cli_executors(monkeypatch, tmp_path):
    for name in ("P1_KEY", "P2_KEY"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = _cfg_dev("opencode", "opencode/deepseek-v4.1-flash-free", "opencode")
    _, warnings = cs.check(cfg)
    assert not [w for w in warnings if "不是已配置的厂商" in w]
    assert cs.opencode_config_status(cfg)["needed"] == []


def test_check_still_warns_for_direct_unknown_prefix(monkeypatch, tmp_path):
    for name in ("P1_KEY", "P2_KEY"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("HOME", str(tmp_path))
    # Direct agent: provider is configured, but the model's prefix is not —
    # the call would go out with no API key for that prefix.
    cfg = _cfg_dev("p1", "opencode/deepseek-v4.1-flash-free", "llm")
    _, warnings = cs.check(cfg)
    assert [w for w in warnings if "不是已配置的厂商" in w]
