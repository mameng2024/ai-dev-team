"""v10.33: the OpenCode executor test must check OpenCode's full universe.

v10.30 routed the test by executor, but the OpenCode branch checked the
model against the built-in `opencode/` free list only. A developer on a
custom provider in opencode.json (e.g. 9router/ag/...) could never pass,
while the same model passed the manager's live LiteLLM test -- the
settings page then showed the same provider + model green for the
manager and red for the developer. v10.33 checks the test against every
`provider/model` token `opencode models` prints (built-ins plus every
provider in opencode.json); the picker still offers only the built-in
free list. The same version also fixes the token parser, which only
accepted one slash per id and silently dropped namespaced models such
as 9router/ag/gemini-4-hydrogen-high before either list could see them.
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


def _cfg_dev(provider: str, model: str, executor: str) -> dict:
    return {"providers": {"p1": {"api_key_env": "P1_KEY"},
                          "p2": {"api_key_env": "P2_KEY"}},
            "agents": {"manager": {"role": "MANAGER", "provider": "p1", "model": "p1/m"},
                       "reviewer": {"role": "REVIEWER", "provider": "p2", "model": "p2/m"},
                       "dev-a": {"role": "DEVELOPER", "provider": provider,
                                 "model": model, "executor": executor}}}


def _full_probe(monkeypatch):
    monkeypatch.setattr(cs, "list_opencode_models",
                        lambda **k: {"provider": "opencode", "status": "ok",
                                     "models": [{"id": "deepseek-v4.1-flash-free"}],
                                     "all_models": [
                                         {"id": "opencode/deepseek-v4.1-flash-free"},
                                         {"id": "9router/ag/gemini-4-hydrogen-high"},
                                         {"id": "9router/deepseek-v4.1-flash"},
                                         {"id": "9router-bailian/kimi-k3.1-pro"},
                                         {"id": "agnes/agnes-3.0-flash"}]})


def test_parse_cli_model_lines_keeps_namespaced_ids():
    text = ("Available models:\n"
            "9router/ag/gemini-4-hydrogen-high\n"
            "openrouter/deepseek/deepseek-chat\n"
            "some words here\n")
    assert cs._parse_cli_model_lines(text) == [
        "9router/ag/gemini-4-hydrogen-high", "openrouter/deepseek/deepseek-chat"]


def test_list_opencode_models_returns_all_models_too(monkeypatch):
    def fake_run(argv, **kwargs):
        return _Proc(0, "opencode/deepseek-v4.1-flash-free\n"
                        "9router/ag/gemini-4-hydrogen-high\n"
                        "9router-bailian/kimi-k3.1-pro\n"
                        "agnes/agnes-3.0-flash\n")

    monkeypatch.setattr(cs.subprocess, "run", fake_run)
    res = cs.list_opencode_models()
    assert res["status"] == "ok"
    # The picker still offers only the built-in free list, bare ids.
    assert res["models"] == [{"id": "deepseek-v4.1-flash-free"}]
    # The executor test sees every provider OpenCode knows.
    assert res["all_models"] == [{"id": "opencode/deepseek-v4.1-flash-free"},
                                 {"id": "9router/ag/gemini-4-hydrogen-high"},
                                 {"id": "9router-bailian/kimi-k3.1-pro"},
                                 {"id": "agnes/agnes-3.0-flash"}]


def test_executor_test_passes_for_custom_provider_model(monkeypatch):
    _full_probe(monkeypatch)
    cfg = _cfg_dev("9router", "9router/ag/gemini-4-hydrogen-high", "opencode")
    res = cs.test_executor_model(cfg, "opencode", "9router/ag/gemini-4-hydrogen-high")
    assert res["ok"] is True
    assert res["found"] is True


def test_executor_test_still_fails_for_unlisted_model(monkeypatch):
    _full_probe(monkeypatch)
    cfg = _cfg_dev("9router", "9router/ag/gemini-4-hydrogen-nope", "opencode")
    res = cs.test_executor_model(cfg, "opencode", "9router/ag/gemini-4-hydrogen-nope")
    assert res["ok"] is False
    assert "OpenCode 的模型列表里没有这个模型" in res["detail"]


def test_executor_test_falls_back_without_all_models(monkeypatch):
    # A probe in the old shape (no all_models key) still checks the
    # built-in list, so the v10.30 mocks keep their meaning.
    monkeypatch.setattr(cs, "list_opencode_models",
                        lambda **k: {"status": "ok",
                                     "models": [{"id": "deepseek-v4.1-flash-free"}]})
    cfg = _cfg_dev("opencode", "opencode/deepseek-v4.1-flash-free", "opencode")
    assert cs.test_executor_model(cfg, "opencode",
                                  "opencode/deepseek-v4.1-flash-free")["ok"] is True
    assert cs.test_executor_model(cfg, "opencode",
                                  "9router/ag/gemini-4-hydrogen-high")["ok"] is False
