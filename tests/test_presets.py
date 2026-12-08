from pathlib import Path

import yaml
from typer.testing import CliRunner

from ai_dev_team.cli import app
from ai_dev_team.config import ModelRegistry
from ai_dev_team.domain import AgentRole
from ai_dev_team.settings_server import _vendor

PRESET = Path(__file__).parents[1] / "src/ai_dev_team/presets/openrouter.yaml"


def test_openrouter_preset_is_valid():
    reg = ModelRegistry.load(PRESET)
    assert set(reg.providers) == {"openrouter"}
    for a in reg.agents.values():
        for m in [a.model, *a.fallbacks]:
            assert reg.provider_of_model(m) is reg.providers["openrouter"]


def test_vendor_looks_through_openrouter():
    assert _vendor("openrouter/qwen/qwen4-max") == "qwen"
    assert _vendor("deepseek/deepseek-v4-pro") == "deepseek"


def test_use_preset_writes_and_backs_up(tmp_path, monkeypatch):
    cfg = tmp_path / "agents.yaml"
    cfg.write_text("old: true\n")
    monkeypatch.setenv("AI_DEV_TEAM_CONFIG", str(cfg))
    monkeypatch.setenv("AI_DEV_TEAM_DB", str(tmp_path / "t.db"))
    res = CliRunner().invoke(app, ["use-preset", "openrouter"])
    assert res.exit_code == 0, res.output
    assert "openrouter/qwen/qwen4-max" in cfg.read_text()
    assert (tmp_path / "agents.yaml.bak").read_text() == "old: true\n"
    assert CliRunner().invoke(app, ["use-preset", "nope"]).exit_code == 1


def test_openrouter_free_preset_uses_only_free_models():
    from ai_dev_team.domain import AgentRole
    reg = ModelRegistry.load(PRESET.with_name("openrouter-free.yaml"))
    for a in reg.agents.values():
        for m in [a.model, *a.fallbacks]:
            assert m.endswith(":free"), m
    m = reg.by_role(AgentRole.MANAGER)[0]
    r = reg.by_role(AgentRole.REVIEWER)[0]
    assert _vendor(m.model) != _vendor(r.model)


def test_free_presets_make_concurrency_semantics_explicit():
    for name in ("openrouter-free.yaml", "zhipu-free.yaml"):
        reg = ModelRegistry.load(PRESET.with_name(name))
        developers = len(reg.by_role("DEVELOPER"))
        assert min(reg.defaults.max_concurrency, developers) == 1
        eff, cap = reg.effective_concurrency()
        assert eff == 1 and cap == 1
        reg.defaults.max_concurrency = 4
        assert reg.effective_concurrency()[0] == 1

def test_nine_router_preset_has_no_glm_prime():
    """glm-5.3-prime is paid (Bailian 16/56 CNY per 1M tokens, no free tier):
    the 9router preset must not ship it as a default any more (v10.20).
    The four roles that used it now run the model the user actually uses
    on 9router; Manager runs ag/gemini-4-hydrogen-high on plain 9router so
    Manager != Reviewer (the 9router-bailian sub-provider is gone, v10.32)."""
    reg = ModelRegistry.load(PRESET.with_name("9router.yaml"))
    for a in reg.agents.values():
        assert "glm-5.3-prime" not in a.model, a.id
    assert "9router-bailian" not in reg.providers
    assert reg.providers["9router"].model_prefix == ""
    for rid in ("architect", "developer-a", "developer-b", "reviewer"):
        a = reg.agents[rid]
        assert a.provider == "9router", rid
        assert a.model == "9router/nvidia/nemotron-3-ultra-550b-a55b", rid
    assert reg.agents["manager"].provider == "9router"
    assert reg.agents["manager"].model == "9router/ag/gemini-4-hydrogen-high"

def test_repo_default_matches_a_shipped_preset():
    """The committed config's effective settings must be reproducible from a preset.

    Comparing parsed configuration instead of raw bytes lets the shipped preset carry its
    own explanatory header while still guaranteeing that `use-preset <name>` restores
    exactly the agents, providers and routing that are committed.
    """
    root = Path(__file__).parents[1]
    committed = yaml.safe_load((root / "config/agents.yaml").read_text())
    presets = sorted((root / "src/ai_dev_team/presets").glob("*.yaml"))
    matching = [p.name for p in presets
                if yaml.safe_load(p.read_text()) == committed]
    assert matching, "config/agents.yaml has no equivalent preset in src/ai_dev_team/presets"


def test_agnes_preset_is_valid_and_keeps_developers_isolated():
    reg = ModelRegistry.load(PRESET.with_name("agnes-ui.yaml"))
    devs = reg.by_role(AgentRole.DEVELOPER)
    assert {a.id for a in devs} == {"developer-a", "developer-b"}
    for a in devs:
        assert a.provider == "agnes"
        assert a.model == "agnes/agnes-3.0-flash"
        assert a.executor == "opencode"
        assert a.fallbacks == [], "Developer fallbacks must stay empty"
    assert reg.developer_routing == {"simple": "", "complex": ""}
    # Manager and Reviewer must stay distinct (registry invariant), and untouched roles
    # keep the models the task plans assume.
    assert reg.get("manager").model == "agnes/agnes-2.5-flash"
    assert reg.get("reviewer").model == "agnes/agnes-3.0-flash"


ZHIPU = PRESET.with_name("zhipu-free.yaml")


def test_zhipu_free_preset_is_valid_and_mainland():
    from ai_dev_team.domain import AgentRole
    reg = ModelRegistry.load(ZHIPU)
    assert set(reg.providers) == {"zhipuai"}
    p = reg.providers["zhipuai"]
    assert p.api_base == "https://open.bigmodel.cn/api/paas/v4"   # mainland, not api.z.ai
    assert p.api_key_env == "ZHIPU_API_KEY"   # the env var OpenCode's zhipuai provider reads
    assert p.litellm_provider == "openai"
    free = {"zhipuai/glm-4.7-flash", "zhipuai/glm-4.6v-flash", "zhipuai/glm-4-flash-250414"}
    for a in reg.agents.values():
        for m in [a.model, *a.fallbacks]:
            assert m in free, m
            assert reg.provider_of_model(m) is p
    for role in (AgentRole.MANAGER, AgentRole.ARCHITECT, AgentRole.DEVELOPER):
        assert {a.model for a in reg.by_role(role)} == {"zhipuai/glm-4.7-flash"}
    assert all(a.executor == "opencode" for a in reg.by_role(AgentRole.DEVELOPER))
    assert set(reg.developer_routing.values()) == {"zhipuai/glm-4.7-flash"}
    assert reg.defaults.max_concurrency == 1
    assert "openrouter" not in ZHIPU.read_text().replace("OpenRouter", "")
    # The config copy shipped for source checkouts matches the packaged preset.
    assert (Path(__file__).parents[1] / "config/agents.zhipu-free.yaml").read_text() == \
        ZHIPU.read_text()


def test_use_preset_zhipu_free(tmp_path, monkeypatch):
    cfg = tmp_path / "agents.yaml"
    monkeypatch.setenv("AI_DEV_TEAM_CONFIG", str(cfg))
    monkeypatch.setenv("AI_DEV_TEAM_DB", str(tmp_path / "t.db"))
    monkeypatch.delenv("ZHIPU_API_KEY", raising=False)
    res = CliRunner().invoke(app, ["use-preset", "zhipu-free"])
    assert res.exit_code == 0, res.output
    assert cfg.read_text() == ZHIPU.read_text()
    assert "ZHIPU_API_KEY not set" in res.output


def test_default_preset_unchanged():
    from ai_dev_team.desktop import DEFAULT_PRESET
    assert DEFAULT_PRESET == "openrouter-free"


def test_zhipu_missing_key_message_is_clear(tmp_path, monkeypatch):
    from ai_dev_team.config import Settings
    from ai_dev_team.settings_server import _cn_problem
    monkeypatch.delenv("ZHIPU_API_KEY", raising=False)
    s = Settings(config_path=ZHIPU, database_path=tmp_path / "t.db")
    key = [p for p in s.config_problems() if "ZHIPU_API_KEY" in p]
    assert key and "bigmodel.cn/usercenter/proj-mgmt/apikeys" in key[0]
    cn = _cn_problem(key[0], "opencode")
    assert cn.startswith("还没有填 zhipuai 的 API Key（ZHIPU_API_KEY）")
    assert "Key 在这里创建：https://bigmodel.cn/usercenter/proj-mgmt/apikeys" in cn


def test_config_check_prints_chinese_hint(tmp_path, monkeypatch):
    cfg = tmp_path / "agents.yaml"
    cfg.write_text(ZHIPU.read_text())
    monkeypatch.setenv("AI_DEV_TEAM_CONFIG", str(cfg))
    monkeypatch.delenv("ZHIPU_API_KEY", raising=False)
    res = CliRunner().invoke(app, ["config-check"])
    assert res.exit_code == 1
    assert "还没有填 zhipuai 的 API Key" in res.output


def test_zhipu_key_saved_on_settings_page_is_used(tmp_path, monkeypatch):
    """Same mechanism as the OpenRouter key: the page lists the provider's key, saving it
    writes secrets.env, and the registry and OpenCode's env then see it."""
    from ai_dev_team.secrets import set_secret
    from ai_dev_team.settings_server import state
    monkeypatch.delenv("ZHIPU_API_KEY", raising=False)
    cfg = tmp_path / "agents.yaml"
    cfg.write_text(ZHIPU.read_text())
    st = state(cfg)
    assert st["keys"] == {"zhipuai": {"env": "ZHIPU_API_KEY", "source": None}}
    assert any("还没有设置 ZHIPU_API_KEY" in w for w in st["warnings"])
    set_secret("ZHIPU_API_KEY", "zk-test")
    st = state(cfg)
    assert st["keys"]["zhipuai"]["source"] == "file"
    assert not any("ZHIPU_API_KEY" in w for w in st["warnings"])
    reg = ModelRegistry.load(cfg)
    assert reg.key_env() == {"ZHIPU_API_KEY": "zk-test"}   # handed to OpenCode
    # The page round-trips the provider dict, so the LiteLLM route survives a save.
    from ai_dev_team.settings_server import save
    save(cfg, st["config"])
    assert ModelRegistry.load(cfg).providers["zhipuai"].litellm_provider == "openai"
