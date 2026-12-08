"""v10.28: OpenCode check recognises built-in providers and both opencode.json
sections (``provider`` and ``providers``)."""
from __future__ import annotations

import json

import pytest

from ai_dev_team.config_service import check, opencode_config_status, write_opencode_provider


def _cfg(provider: str, base: str, env: str = "T_KEY") -> dict:
    return {"providers": {"p1": {"api_key_env": "P1_KEY"},
                          "p2": {"api_key_env": "P2_KEY"},
                          provider: {"api_key_env": env, "api_base": base}},
            "agents": {"manager": {"role": "MANAGER", "provider": "p1",
                                   "model": "p1/m"},
                       "reviewer": {"role": "REVIEWER", "provider": "p2",
                                    "model": "p2/m"},
                       "dev-a": {"role": "DEVELOPER", "provider": provider,
                                 "model": f"{provider}/m", "executor": "opencode"}}}


@pytest.fixture()
def _keys(monkeypatch):
    for name in ("P1_KEY", "P2_KEY", "T_KEY"):
        monkeypatch.setenv(name, "x")


def _opencode_warnings(cfg: dict) -> list[str]:
    _, warnings = check(cfg)
    return [w for w in warnings if "opencode.json" in w]


def test_builtin_openrouter_needs_no_entry(_keys, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = _cfg("openrouter", "https://openrouter.ai/api/v1")
    assert _opencode_warnings(cfg) == []
    assert opencode_config_status(cfg)["needed"] == []


def test_builtin_openrouter_trailing_slash(_keys, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = _cfg("openrouter", "https://openrouter.ai/api/v1/")
    assert _opencode_warnings(cfg) == []


def test_builtin_anthropic_needs_no_entry(_keys, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = _cfg("anthropic", "https://api.anthropic.com/v1")
    assert _opencode_warnings(cfg) == []


def test_builtin_openrouter_ignores_unrelated_entries(_keys, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg_dir = tmp_path / ".config" / "opencode"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "opencode.json").write_text(json.dumps(
        {"provider": {"glm": {"options": {"baseURL": "https://integrate.api.nvidia.com/v1"}}}}),
        encoding="utf-8")
    cfg = _cfg("openrouter", "https://openrouter.ai/api/v1")
    assert _opencode_warnings(cfg) == []


def test_custom_base_still_warns(_keys, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = _cfg("openrouter", "https://proxy.example.com/v1")
    assert _opencode_warnings(cfg)
    st = opencode_config_status(cfg)
    assert len(st["needed"]) == 1
    assert st["needed"][0]["present"] is False


def test_custom_provider_still_warns_when_missing(_keys, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = _cfg("agnes", "https://apihub.agnes-ai.com/v1")
    assert _opencode_warnings(cfg)


def test_plural_section_counts_as_present(_keys, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg_dir = tmp_path / ".config" / "opencode"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "opencode.json").write_text(json.dumps(
        {"providers": {"router": {"settings": {"baseURL": "http://127.0.0.1:20128/v1"}}}}),
        encoding="utf-8")
    cfg = _cfg("router", "http://127.0.0.1:20128/v1", env="R_KEY")
    monkeypatch.setenv("R_KEY", "x")
    assert _opencode_warnings(cfg) == []
    st = opencode_config_status(cfg)
    assert st["needed"][0]["present"] is True
    assert st["needed"][0]["entry"] == "router"


def test_write_skips_when_present_in_plural_section(_keys, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg_dir = tmp_path / ".config" / "opencode"
    cfg_dir.mkdir(parents=True)
    path = cfg_dir / "opencode.json"
    path.write_text(json.dumps(
        {"providers": {"router": {"settings": {"baseURL": "http://127.0.0.1:20128/v1"}}}}),
        encoding="utf-8")
    cfg = _cfg("router", "http://127.0.0.1:20128/v1", env="R_KEY")
    monkeypatch.setenv("R_KEY", "x")
    out = write_opencode_provider(cfg, "router")
    assert out["needed"][0]["present"] is True
    assert not list(cfg_dir.glob("*.bak-*"))  # no backup: nothing was written
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert "provider" not in doc  # no duplicate entry added
