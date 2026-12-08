"""Stage 0: provider probe, executor registry, and new config checks."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ai_dev_team.config_service import check, console_url_for, is_local_base, probe_provider
from ai_dev_team.executors.registry import create_executor, list_executors


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_DEV_TEAM_HOME", str(tmp_path / "aidt-home"))
    yield


class _ModelsHandler(BaseHTTPRequestHandler):
    code = 200

    def log_message(self, *args):  # quiet
        pass

    def do_GET(self):
        body = json.dumps({"data": [{"id": "a"}, {"id": "b"}, {"id": "c"}]}).encode()
        self.send_response(type(self).code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture()
def stub_server():
    servers = []

    def start(code: int = 200) -> str:
        handler = type("H", (_ModelsHandler,), {"code": code})
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        return f"http://127.0.0.1:{srv.server_address[1]}/v1"

    yield start
    for srv in servers:
        srv.shutdown()


def _cfg(base: str, env: str = "PROBE_TEST_KEY") -> dict:
    return {"providers": {"router": {"api_key_env": env, "api_base": base,
                                     "no_proxy": True}},
            "agents": {}}


def test_probe_ok_counts_models(stub_server, monkeypatch):
    monkeypatch.setenv("PROBE_TEST_KEY", "secret")
    out = probe_provider(_cfg(stub_server(200)), "router")
    assert out["status"] == "ok"
    assert out["models"] == 3
    assert out["local"] is True


def test_probe_auth(stub_server, monkeypatch):
    monkeypatch.setenv("PROBE_TEST_KEY", "bad")
    out = probe_provider(_cfg(stub_server(401)), "router")
    assert out["status"] == "auth"


def test_probe_unreachable(monkeypatch):
    monkeypatch.setenv("PROBE_TEST_KEY", "secret")
    out = probe_provider(_cfg("http://127.0.0.1:1/v1"), "router", timeout_s=1.0)
    assert out["status"] == "unreachable"


def test_probe_no_key(monkeypatch):
    monkeypatch.delenv("PROBE_TEST_KEY", raising=False)
    out = probe_provider(_cfg("http://127.0.0.1:20128/v1"), "router")
    assert out["status"] == "no_key"


def test_probe_unknown_provider():
    assert probe_provider({"providers": {}}, "nope")["status"] == "unknown_provider"


def test_console_url_derivation():
    assert console_url_for({"api_base": "http://127.0.0.1:20128/v1"}) == \
        "http://127.0.0.1:20128"
    assert console_url_for({"api_base": "https://openrouter.ai/api/v1"}) == \
        "https://openrouter.ai"
    assert console_url_for({"console_url": "http://x:9/ui",
                            "api_base": "http://127.0.0.1:20128/v1"}) == "http://x:9/ui"
    assert is_local_base("http://localhost:8080/v1") is True
    assert is_local_base("https://openrouter.ai/api/v1") is False
    assert is_local_base(None) is False


def _base_config(devs: dict | None) -> dict:
    agents = {
        "manager": {"role": "MANAGER", "provider": "p1", "model": "p1/m-a"},
        "reviewer": {"role": "REVIEWER", "provider": "p2", "model": "p2/m-b"},
    }
    agents.update(devs or {})
    return {"providers": {"p1": {"api_key_env": "P1_KEY"},
                          "p2": {"api_key_env": "P2_KEY"},
                          "router": {"api_key_env": "R_KEY",
                                     "api_base": "http://127.0.0.1:20128/v1"}},
            "agents": agents}


@pytest.fixture()
def _keys(monkeypatch):
    for name in ("P1_KEY", "P2_KEY", "R_KEY"):
        monkeypatch.setenv(name, "x")


def test_check_warns_without_developer(_keys):
    errors, warnings = check(_base_config(None))
    assert errors == []
    assert any("没有配置 Developer" in w for w in warnings)


def test_check_opencode_base_warning_and_fix(_keys, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    dev = {"dev-a": {"role": "DEVELOPER", "provider": "router",
                     "model": "router/m-c", "executor": "opencode"}}
    _, warnings = check(_base_config(dev))
    assert any("opencode.json" in w for w in warnings)

    cfg_dir = tmp_path / ".config" / "opencode"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "opencode.json").write_text(json.dumps(
        {"provider": {"9router": {"options": {"baseURL": "http://127.0.0.1:20128/v1"}}}}),
        encoding="utf-8")
    _, warnings = check(_base_config(dev))
    assert not any("opencode.json" in w for w in warnings)


def test_config_problems_flags_zero_developers(tmp_path, monkeypatch):
    import yaml

    from ai_dev_team.config import Settings

    path = tmp_path / "agents.yaml"
    path.write_text(yaml.safe_dump(_base_config(None)), encoding="utf-8")
    monkeypatch.setenv("AI_DEV_TEAM_CONFIG", str(path))
    problems = Settings().config_problems()
    assert any("DEVELOPER" in p for p in problems)


def test_opencode_config_status_and_write(_keys, tmp_path, monkeypatch):
    from ai_dev_team.config_service import opencode_config_status, write_opencode_provider

    monkeypatch.setenv("HOME", str(tmp_path))
    dev = {"dev-a": {"role": "DEVELOPER", "provider": "router",
                     "model": "router/m-c", "executor": "opencode"}}
    cfg = _base_config(dev)
    st = opencode_config_status(cfg)
    assert st["exists"] is False
    assert st["needed"] and st["needed"][0]["present"] is False

    out = write_opencode_provider(cfg, "router")
    row = out["needed"][0]
    assert row["present"] is True and row["entry"] == "router"
    path = tmp_path / ".config" / "opencode" / "opencode.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    entry = doc["provider"]["router"]
    assert entry["options"]["baseURL"] == "http://127.0.0.1:20128/v1"
    assert entry["options"]["apiKey"] == "{env:R_KEY}"
    # Idempotent: a second write changes nothing and makes no backup.
    out2 = write_opencode_provider(cfg, "router")
    assert out2["needed"][0]["present"] is True
    assert not list((tmp_path / ".config" / "opencode").glob("*.bak-*"))


class _FakeResp:
    def __init__(self, payload):
        self._body = payload if isinstance(payload, bytes) \
            else json.dumps(payload).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeOpener:
    def __init__(self, payload):
        self.payload = payload
        self.calls = 0

    def open(self, req, timeout=None):
        self.calls += 1
        return _FakeResp(self.payload)


@pytest.fixture()
def fake_models_http(monkeypatch):
    """Mock urllib's opener so provider_models tests never touch the network."""
    import urllib.request

    from ai_dev_team import config_service

    config_service._probe_cache.clear()
    config_service._auto_prices.clear()
    holder = {}

    def install(payload):
        config_service._probe_cache.clear()  # a new payload means a new upstream
        config_service._auto_prices.clear()
        opener = _FakeOpener(payload)
        monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **k: opener)
        holder["opener"] = opener
        return opener

    yield install
    config_service._probe_cache.clear()
    config_service._auto_prices.clear()


def _mcfg(base: str = "https://api.example.com/v1", env: str = "MODELS_TEST_KEY") -> dict:
    return {"providers": {"agnes": {"api_key_env": env, "api_base": base}},
            "agents": {}}


def test_provider_models_ok_lists_ids_and_names(fake_models_http, monkeypatch):
    from ai_dev_team.config_service import provider_models

    monkeypatch.setenv("MODELS_TEST_KEY", "secret")
    fake_models_http({"data": [{"id": "agnes-3.0-flash", "name": "Agnes 3.0 Flash"},
                               {"id": "agnes-2.5-flash"},
                               {"id": "agnes-3.0-flash", "name": "dup"},
                               {"id": "text-embedding-3"}]})
    out = provider_models(_mcfg(), "agnes")
    assert out["status"] == "ok"
    assert out["models"] == [{"id": "agnes-3.0-flash", "name": "Agnes 3.0 Flash"},
                             {"id": "agnes-2.5-flash"},
                             {"id": "text-embedding-3"}]


def test_provider_models_no_key(fake_models_http, monkeypatch):
    from ai_dev_team.config_service import provider_models

    monkeypatch.delenv("MODELS_TEST_KEY", raising=False)
    fake_models_http({"data": [{"id": "x"}]})
    out = provider_models(_mcfg(), "agnes")
    assert out["status"] == "no_key"
    assert out["models"] == []


def test_provider_models_without_data_field(fake_models_http, monkeypatch):
    from ai_dev_team.config_service import provider_models

    monkeypatch.setenv("MODELS_TEST_KEY", "secret")
    fake_models_http({"object": "list", "models": [{"id": "x"}]})
    out = provider_models(_mcfg(), "agnes")
    assert out["status"] == "ok"
    assert out["models"] == []

    fake_models_http(b"<html>not json</html>")
    out = provider_models(_mcfg(), "agnes")
    assert out["status"] != "ok"
    assert out["models"] == []


def test_provider_models_dedupes_and_caps(fake_models_http, monkeypatch):
    from ai_dev_team.config_service import provider_models

    monkeypatch.setenv("MODELS_TEST_KEY", "secret")
    fake_models_http({"data": [{"id": f"m-{i % 700}"} for i in range(1400)]})
    out = provider_models(_mcfg(), "agnes")
    ids = [m["id"] for m in out["models"]]
    assert len(ids) == 500
    assert len(set(ids)) == 500
    assert ids[:3] == ["m-0", "m-1", "m-2"]


def test_provider_models_shares_probe_cache(fake_models_http, monkeypatch):
    from ai_dev_team.config_service import probe_provider, provider_models

    monkeypatch.setenv("MODELS_TEST_KEY", "secret")
    opener = fake_models_http({"data": [{"id": "a"}, {"id": "b"}]})
    assert provider_models(_mcfg(), "agnes")["status"] == "ok"
    out = probe_provider(_mcfg(), "agnes")
    assert out["status"] == "ok" and out["models"] == 2
    assert opener.calls == 1  # one upstream /models request served both


class _FlakyOpener:
    """A /models endpoint that refuses connections until flipped healthy —
    a local router that is still starting when the app first probes it."""

    def __init__(self):
        self.calls = 0
        self.healthy = False

    def open(self, req, timeout=None):
        import urllib.error

        self.calls += 1
        if not self.healthy:
            raise urllib.error.URLError("connection refused")
        return _FakeResp({"data": [{"id": "a"}, {"id": "b"}]})


@pytest.fixture()
def flaky_http(monkeypatch):
    import urllib.request

    from ai_dev_team import config_service

    config_service._probe_cache.clear()
    config_service._auto_prices.clear()
    opener = _FlakyOpener()
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **k: opener)
    yield opener
    config_service._probe_cache.clear()
    config_service._auto_prices.clear()


def _age_cache(seconds: float) -> None:
    from ai_dev_team import config_service

    for key, (ts, res, raw) in list(config_service._probe_cache.items()):
        config_service._probe_cache[key] = (ts - seconds, res, raw)


def test_probe_failure_not_cached_for_success_ttl(flaky_http, monkeypatch):
    monkeypatch.setenv("PROBE_TEST_KEY", "secret")
    cfg = _cfg("http://127.0.0.1:20128/v1")
    assert probe_provider(cfg, "router")["status"] == "unreachable"
    # v10.35: a down service costs two GETs (initial + one retry).
    assert flaky_http.calls == 2
    # Within the short failure TTL the cached failure is still served, so
    # polling cannot hammer a service that is genuinely down.
    assert probe_provider(cfg, "router")["status"] == "unreachable"
    assert flaky_http.calls == 2
    # Once the service is up, ageing past the *failure* TTL (far below the
    # 20 s success TTL) is enough for the next probe to fetch fresh and
    # report the router as connected.
    flaky_http.healthy = True
    _age_cache(2.1)
    out = probe_provider(cfg, "router")
    assert out["status"] == "ok" and out["models"] == 2
    assert flaky_http.calls == 3


def test_probe_success_keeps_long_ttl(flaky_http, monkeypatch):
    monkeypatch.setenv("PROBE_TEST_KEY", "secret")
    cfg = _cfg("http://127.0.0.1:20128/v1")
    flaky_http.healthy = True
    assert probe_provider(cfg, "router")["status"] == "ok"
    _age_cache(3.0)  # past the failure TTL, well within the success TTL
    assert probe_provider(cfg, "router")["status"] == "ok"
    assert flaky_http.calls == 1


def test_probe_force_bypasses_cached_failure(flaky_http, monkeypatch):
    monkeypatch.setenv("PROBE_TEST_KEY", "secret")
    cfg = _cfg("http://127.0.0.1:20128/v1")
    assert probe_provider(cfg, "router")["status"] == "unreachable"
    flaky_http.healthy = True
    # The 重新检测 button path: force must fetch fresh immediately, with no
    # ageing and no waiting for any TTL to expire. (2 calls so far: the
    # first probe retried once, v10.35.)
    out = probe_provider(cfg, "router", force=True)
    assert out["status"] == "ok"
    assert flaky_http.calls == 3
    # The fresh success also replaces the cache entry for plain probes.
    assert probe_provider(cfg, "router")["status"] == "ok"
    assert flaky_http.calls == 3


def test_registry_listing_and_factory():
    entries = {e["name"]: e for e in list_executors("definitely-not-a-real-binary-xyz")}
    assert entries["opencode"]["available"] is False
    assert entries["dry-run"]["internal"] is True
    from ai_dev_team.executors import DryRunExecutor

    assert isinstance(create_executor("dry-run"), DryRunExecutor)
    from ai_dev_team.executors.omp import OmpExecutor

    assert isinstance(create_executor("omp"), OmpExecutor)
    assert entries["omp"]["planned"] is False
    with pytest.raises(KeyError):
        create_executor("no-such-executor")


def test_provider_models_returns_vendor_pricing(fake_models_http, monkeypatch):
    """OpenRouter-style /models entries: price rides along and is stored."""
    from ai_dev_team.config_service import auto_prices, provider_models

    monkeypatch.setenv("MODELS_TEST_KEY", "secret")
    fake_models_http({"data": [
        {"id": "nvidia/nemotron-3.5-super-vl", "name": "Nemotron 3.5 Super VL",
         "pricing": {"prompt": "0.00000015", "completion": "0.00000047"}},
        {"id": "nvidia/nemotron-3.5-super-vl:free",
         "pricing": {"prompt": "0", "completion": "0"}},
        {"id": "agnes-3.0-flash"}]})
    out = provider_models(_mcfg(), "agnes")
    assert out["status"] == "ok"
    assert out["models"] == [
        {"id": "nvidia/nemotron-3.5-super-vl", "name": "Nemotron 3.5 Super VL",
         "pricing": {"input": pytest.approx(0.15), "output": pytest.approx(0.47)}},
        {"id": "nvidia/nemotron-3.5-super-vl:free",
         "pricing": {"input": 0.0, "output": 0.0}},
        {"id": "agnes-3.0-flash"}]
    # The same prices are stored for the cost rollups (free model prices 0).
    stored = auto_prices()
    assert stored["nvidia/nemotron-3.5-super-vl"] == pytest.approx((0.15, 0.47))
    assert stored["nvidia/nemotron-3.5-super-vl:free"] == (0.0, 0.0)
    assert "agnes-3.0-flash" not in stored


def test_provider_models_plain_payload_no_prices(fake_models_http, monkeypatch):
    """Plain OpenAI shape (id/object/created/owned_by) carries no price:
    nothing is stored and the built-in table stays in charge."""
    from ai_dev_team.config_service import auto_prices, provider_models

    monkeypatch.setenv("MODELS_TEST_KEY", "secret")
    fake_models_http({"data": [{"id": "glm-4-flash-250414", "object": "model",
                                "created": 1, "owned_by": "zhipu"}]})
    out = provider_models(_mcfg(), "agnes")
    assert out["status"] == "ok"
    assert out["models"] == [{"id": "glm-4-flash-250414"}]
    assert auto_prices() == {}


def test_auto_prices_survive_failed_fetch(fake_models_http, monkeypatch):
    """A failed fetch must not wipe out prices learned earlier."""
    from ai_dev_team import config_service
    from ai_dev_team.config_service import auto_prices, provider_models

    monkeypatch.setenv("MODELS_TEST_KEY", "secret")
    opener = fake_models_http({"data": [{"id": "m-paid",
                                         "pricing": {"prompt": "0.000001",
                                                     "completion": "0.000002"}}]})
    assert provider_models(_mcfg(), "agnes")["status"] == "ok"
    assert auto_prices() == {"m-paid": pytest.approx((1.0, 2.0))}

    # Same upstream, next fetch fails: swap the payload and drop only the
    # probe cache (install() would clear the price store too, which is
    # exactly what production must not do on a failure).
    opener.payload = b"<html>not json</html>"
    config_service._probe_cache.clear()
    out = provider_models(_mcfg(), "agnes")
    assert out["status"] != "ok"
    assert auto_prices() == {"m-paid": pytest.approx((1.0, 2.0))}


def test_probe_harvests_vendor_pricing(fake_models_http, monkeypatch):
    """The liveness probe shares the fetch, so it harvests prices too."""
    from ai_dev_team.config_service import auto_prices, probe_provider

    monkeypatch.setenv("MODELS_TEST_KEY", "secret")
    fake_models_http({"data": [{"id": "m-paid",
                                "pricing": {"prompt": "0.000001",
                                            "completion": "0.000002"}}]})
    out = probe_provider(_mcfg(), "agnes")
    assert out["status"] == "ok"
    assert auto_prices() == {"m-paid": pytest.approx((1.0, 2.0))}
