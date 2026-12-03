import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import types
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from ai_dev_team.config import ModelRegistry
from ai_dev_team.domain import TaskSpec
from ai_dev_team.scheduler import DurableScheduler, WorkerSpec
from ai_dev_team.settings_server import make_handler

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "t0ken"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never via a proxy


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_DEV_TEAM_HOME", str(tmp_path / "home"))
    for k in ("DEEPSEEK_API_KEY", "DASHSCOPE_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    cfg = tmp_path / "config" / "agents.yaml"
    cfg.parent.mkdir()
    shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, TOKEN))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", cfg
    srv.shutdown()


def call(base, path, body=None, token=TOKEN, host=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Token"] = token
    if host:
        headers["Host"] = host
    req = urllib.request.Request(base + path, headers=headers,
                                 data=None if body is None else json.dumps(body).encode())
    try:
        with OPENER.open(req) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def test_shared_assets_and_vocabulary(server):
    """i18n.js is the single wording source and is served without the API token."""
    base, _ = server
    code, body = call(base, "/i18n.js", token=None)
    assert code == 200
    assert "AIDT.label" in body and "MERGE_QUEUED" in body
    code, css = call(base, "/ui.css", token=None)
    assert code == 200 and "--bg: #edecea" in css and 'html[data-theme="dark"]' in css
    for page in ("/", "/dashboard", "/settings"):
        html = call(base, f"{page}?token={TOKEN}", token=None)[1]
        assert '<script src="/i18n.js"></script>' in html, page
        # no page keeps its own copy of the status table
        assert 'PENDING:"等待依赖"' not in html, page


def test_token_and_host_required(server):
    base, _ = server
    assert call(base, "/api/state", token=None)[0] == 403
    assert call(base, "/api/state", token="wrong")[0] == 403
    assert call(base, "/api/state", host="evil.example")[0] == 403
    code, page = call(base, f"/?token={TOKEN}", token=None)
    assert code == 200 and "模型设置" in page
    # POST must carry the header token, not just the query string
    assert call(base + "", f"/api/validate?token={TOKEN}", {"config": {}}, token=None)[0] == 403


def test_state_reports_missing_keys(server):
    base, _ = server
    st = json.loads(call(base, "/api/state")[1])
    assert st["errors"] == []
    assert st["keys"]["deepseek"] == {"env": "DEEPSEEK_API_KEY", "source": None}
    assert any("DEEPSEEK_API_KEY" in w for w in st["warnings"])


def test_validate_blocks_same_manager_and_reviewer_model(server):
    base, cfg = server
    data = yaml.safe_load(cfg.read_text())
    data["agents"]["manager"].update(provider="deepseek", model="deepseek/deepseek-v4-pro")
    res = json.loads(call(base, "/api/validate", {"config": data})[1])
    assert any("不能用同一个模型" in e for e in res["errors"])
    code, _ = call(base, "/api/save", {"config": data})
    assert code == 400 and yaml.safe_load(cfg.read_text())["agents"]["manager"]["provider"] \
        == "dashscope"


def test_save_writes_valid_config_and_backup(server):
    base, cfg = server
    data = yaml.safe_load(cfg.read_text())
    data["agents"]["developer-b"]["model"] = "deepseek/deepseek-v4-pro"
    data["agents"]["developer-b"]["fallbacks"] = []
    st = json.loads(call(base, "/api/save", {"config": data})[1])
    assert st["backup"] and Path(st["backup"]).exists()
    reg = ModelRegistry.load(cfg)
    assert reg.get("developer-b").model == "deepseek/deepseek-v4-pro"
    assert "ai-dev-team ui" in cfg.read_text().splitlines()[0]


def test_keys_saved_privately_and_never_returned(server, tmp_path):
    base, _ = server
    code, body = call(base, "/api/key", {"name": "DEEPSEEK_API_KEY", "value": "sk-abc123"})
    assert code == 200 and "sk-abc123" not in body
    assert json.loads(body)["keys"]["deepseek"]["source"] == "file"
    f = tmp_path / "home" / "secrets.env"
    assert "DEEPSEEK_API_KEY=sk-abc123" in f.read_text()
    assert stat.S_IMODE(os.stat(f).st_mode) == 0o600
    assert ModelRegistry.load(ROOT / "tests" / "fixtures" / "agents.yaml").providers["deepseek"].api_key() \
        == "sk-abc123"
    assert call(base, "/api/key", {"name": "bad name", "value": "x"})[0] == 400
    call(base, "/api/key", {"name": "DEEPSEEK_API_KEY", "delete": True})
    assert "sk-abc123" not in f.read_text()


def test_env_var_wins_over_file(server, monkeypatch):
    base, _ = server
    call(base, "/api/key", {"name": "DEEPSEEK_API_KEY", "value": "from-file"})
    monkeypatch.setenv("DEEPSEEK_API_KEY", "from-env")
    reg = ModelRegistry.load(ROOT / "tests" / "fixtures" / "agents.yaml")
    assert reg.providers["deepseek"].api_key() == "from-env"


def test_model_test_button(server, monkeypatch):
    base, cfg = server
    seen = {}

    def completion(**kw):
        seen.update(kw)
        msg = types.SimpleNamespace(content='{"ok": true}')
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg)],
                                     usage=types.SimpleNamespace(prompt_tokens=9,
                                                                 completion_tokens=3))
    monkeypatch.setitem(sys.modules, "litellm", types.SimpleNamespace(completion=completion))
    data = yaml.safe_load(cfg.read_text())
    res = json.loads(call(base, "/api/test", {"config": data,
                                              "model": "deepseek/deepseek-v4-pro"})[1])
    assert res["ok"] is False and "DEEPSEEK_API_KEY" in res["error"]   # no key yet
    assert res["cause"] == "missing_key" and "API Key" in res["hint"]
    call(base, "/api/key", {"name": "DEEPSEEK_API_KEY", "value": "sk-x"})
    res = json.loads(call(base, "/api/test", {"config": data,
                                              "model": "deepseek/deepseek-v4-pro"})[1])
    assert res["ok"] and res["input_tokens"] == 9
    assert seen["api_key"] == "sk-x" and seen["api_base"] == "https://api.deepseek.com"


def test_model_test_button_retries_rate_limit(monkeypatch, tmp_path):
    from ai_dev_team import settings_server
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-x")

    class RateLimitError(Exception):
        status_code = 429

    calls = []

    def completion(**kw):
        calls.append(1)
        raise RateLimitError("429 temporarily rate-limited upstream")

    monkeypatch.setitem(sys.modules, "litellm", types.SimpleNamespace(completion=completion))
    import time as _t
    monkeypatch.setattr(_t, "sleep", lambda s: None)
    data = yaml.safe_load((ROOT / "tests" / "fixtures" / "agents.yaml").read_text())
    res = settings_server.test_model(data, "deepseek/deepseek-v4-pro")
    assert res["ok"] is False and len(calls) == 3
    assert res["cause"] == "rate_limit"
    assert "已自动重试 2 次" in res["error"] and "RateLimitError" in res["error"]


@pytest.mark.parametrize("exc, cause", [
    (type("AuthenticationError", (Exception,), {"status_code": 401})("bad key"), "auth"),
    (type("NotFoundError", (Exception,), {"status_code": 404})("model_not_found"), "model_not_found"),
    (type("APIConnectionError", (Exception,), {})("connection error"), "endpoint"),
    (RuntimeError("something odd"), "other"),
])
def test_model_test_button_names_the_failure_cause(exc, cause):
    """A failed 测试 says whether it is the key, the model id, the endpoint or the network."""
    from ai_dev_team.settings_server import _test_failure
    assert _test_failure(exc)["cause"] == cause


def test_model_test_button_zhipu(monkeypatch):
    """测试 on the Zhipu preset: key from secrets.env, routed to the mainland endpoint."""
    from ai_dev_team import settings_server
    from ai_dev_team.secrets import set_secret
    monkeypatch.delenv("ZHIPU_API_KEY", raising=False)
    seen = {}

    def completion(**kw):
        seen.update(kw)
        msg = types.SimpleNamespace(content='{"ok": true}')
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg)],
                                     usage=types.SimpleNamespace(prompt_tokens=7,
                                                                 completion_tokens=2))
    monkeypatch.setitem(sys.modules, "litellm", types.SimpleNamespace(completion=completion))
    data = yaml.safe_load((ROOT / "src/ai_dev_team/presets/zhipu-free.yaml").read_text())
    res = settings_server.test_model(data, "zhipuai/glm-4.7-flash")
    assert res["ok"] is False and "ZHIPU_API_KEY" in res["error"]
    set_secret("ZHIPU_API_KEY", "zk-1")
    res = settings_server.test_model(data, "zhipuai/glm-4.7-flash")
    assert res["ok"] and res["input_tokens"] == 7
    assert seen["model"] == "openai/glm-4.7-flash" and seen["api_key"] == "zk-1"
    assert seen["api_base"] == "https://open.bigmodel.cn/api/paas/v4"


def test_developer_complexity_routing_overrides_main_model(repo):
    """A configured route is an explicit override; no capability uses the main model."""
    from ai_dev_team.executors import DryRunExecutor
    s = DurableScheduler(repo, DryRunExecutor(0), [WorkerSpec("developer-a", "flash")],
                         lambda c: Path("."), routing={"simple": "s-model", "complex": "c-model"})
    w = s.workers[0]

    def t(caps):
        return TaskSpec(id="x", project_id="p", title="t", description="d",
                        acceptance_criteria=["c"], required_capabilities=caps)
    assert s.model_for(t(["complex"]), w) == "c-model"
    assert s.model_for(t(["simple"]), w) == "s-model"
    assert s.model_for(t([]), w) == "flash"
    # Compatibility for an old worker entry that has no main model.
    assert s.model_for(t(["complex"]), WorkerSpec("developer-old", None)) == "c-model"
    assert s.model_for(t(["simple"]), WorkerSpec("developer-old", None)) == "s-model"


def test_prune_route_deletes_old_history(tmp_path, repo):
    cfg = tmp_path / "agents.yaml"
    shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)
    repo.add_event("OLD_EVENT", project_id="p1")
    repo.record_usage("m", 1, 2, "OK")
    with repo.db.transaction() as conn:
        conn.execute("UPDATE events SET created_at=datetime('now','-40 days') "
                     "WHERE event_type='OLD_EVENT'")
        conn.execute("UPDATE model_usage SET created_at=datetime('now','-40 days')")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, TOKEN, repo.db.path))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        code, body = call(base, "/api/prune", {"days": 30})
        assert code == 200
        res = json.loads(body)
        assert res["events"] == 1 and res["model_usage"] == 1
        assert call(base, "/api/prune", {"days": -1})[0] == 400
    finally:
        srv.shutdown()
        srv.server_close()


def test_dashboard_api(tmp_path, repo):
    from ai_dev_team.domain import TaskSpec
    repo.create_task(TaskSpec(id="p1:T1", project_id="p1", title="first", description="d",
                              acceptance_criteria=["c"]))
    repo.create_task(TaskSpec(id="p1:T2", project_id="p1", title="second", description="d",
                              acceptance_criteria=["c"], dependencies=["p1:T1"]))
    repo.promote_ready()
    repo.record_usage("deepseek/deepseek-v4-pro", 100, 20, "OK", "p1:T1")
    repo.start_call(role="developer-a", kind="opencode",
                    model="openrouter/nvidia/nemotron-3.5-super-vl:free",
                    task_id="p1:T1", project_id="p1")
    cfg = tmp_path / "agents.yaml"
    shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)

    class FakeJobs:
        def __init__(self, rows):
            self.rows = rows

        def list(self):
            return self.rows

    fake = FakeJobs([{"id": "run1", "kind": "run", "project": "p1",
                      "label": "正式开发", "status": "running",
                      "started": 0.0, "finished": None}])
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, TOKEN, repo.db.path, jobs=fake))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        assert call(base, "/api/dashboard", token=None)[0] == 403
        assert "看板" in call(base, f"/dashboard?token={TOKEN}", token=None)[1]
        d = json.loads(call(base, "/api/dashboard?project=p1")[1])
        assert d["counts"] == {"READY": 1, "PENDING": 1}
        assert {t["id"]: t["depends_on"] for t in d["tasks"]}["p1:T2"] == "p1:T1"
        assert d["usage"][0]["input_tokens"] == 100
        assert any(e["event_type"] == "TASK_CREATED" for e in d["events"])
        assert d["run"]["id"] == "run1" and d["runs"][0]["id"] == "run1"
        assert d["active"][0]["model"] == "openrouter/nvidia/nemotron-3.5-super-vl:free"
        assert {t["id"]: t["active_model"] for t in d["tasks"]}["p1:T1"] == (
            "openrouter/nvidia/nemotron-3.5-super-vl:free")
        fake.rows = []  # a fresh app has no in-memory runs: the board must show zero
        zero = json.loads(call(base, "/api/dashboard?project=p1")[1])
        assert zero["counts"] == {} and zero["tasks"] == [] and zero["runs"] == []
        assert zero["active"] == []
    finally:
        srv.shutdown()


def test_overview_caches_git_reads(tmp_path, monkeypatch):
    """Polling the page must not spawn three git commands per project every 4 s."""
    from ai_dev_team import settings_server as ss
    from ai_dev_team.db import Database
    from ai_dev_team.repository import TaskRepository
    from ai_dev_team.worktrees import WorktreeManager

    project = tmp_path / "project"
    project.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(project)], check=True)
    db = tmp_path / "overview.sqlite3"
    Database(db).initialize()
    TaskRepository(Database(db)).create_project("p1", "demo", str(project))
    cfg = tmp_path / "agents.yaml"
    shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)

    calls: list[int] = []
    real = WorktreeManager.integration_log
    monkeypatch.setattr(WorktreeManager, "integration_log",
                        lambda self, limit=20: calls.append(1) or real(self, limit))
    monkeypatch.setattr(ss, "GIT_CACHE_TTL_S", 60.0)
    ss._git_cache_clear()

    ss.overview(cfg, db)
    ss.overview(cfg, db)
    assert len(calls) == 1                         # second poll hit the cache
    ss._git_cache_clear()
    ss.overview(cfg, db)
    assert len(calls) == 2


CATALOG_RAW = [
    {"id": "google/gemma-4-31b-it", "name": "Gemma 4 31B", "context_length": 262144,
     "pricing": {"prompt": "0.0000002", "completion": "0.0000008"},
     "supported_parameters": ["response_format", "tools"]},
    {"id": "google/gemma-4-31b-it:free", "name": "Gemma 4 31B (free)", "context_length": 262144,
     "pricing": {"prompt": "0", "completion": "0"},
     "supported_parameters": ["response_format", "tools"]},
    {"id": "liquid/lfm-3-1.7b:free", "name": "LFM 3 1.7B (free)", "context_length": 262144,
     "pricing": {"prompt": "0", "completion": "0"}, "supported_parameters": ["response_format"]},
    {"id": "nvidia/nemotron-3-ultra-550b-a55b", "name": "Nemotron 3 Ultra",
     "context_length": 1000000, "pricing": {"prompt": "0.0000006", "completion": "0.0000024"},
     "supported_parameters": ["tools", "structured_outputs"]},
    {"id": "nvidia/nemotron-3-ultra-550b-a55b:free", "name": "Nemotron 3 Ultra (free)",
     "context_length": 1000000, "pricing": {"prompt": "0", "completion": "0"},
     "supported_parameters": ["tools"]},
]


def test_catalog_free_first_strongest_first():
    from ai_dev_team.settings_server import build_catalog
    rows = build_catalog(CATALOG_RAW)
    ids = [r["id"] for r in rows]
    assert ids == ["openrouter/nvidia/nemotron-3-ultra-550b-a55b:free",   # paid twin dearest
                   "openrouter/google/gemma-4-31b-it:free",
                   "openrouter/liquid/lfm-3-1.7b:free",                    # no twin: last free
                   "openrouter/nvidia/nemotron-3-ultra-550b-a55b",
                   "openrouter/google/gemma-4-31b-it"]
    ultra = rows[0]
    assert ultra["free"] and ultra["twin"] and ultra["tools"] and not ultra["json"]
    assert round(ultra["price_in"], 2) == 0.6 and round(ultra["price_out"], 2) == 2.4
    assert rows[2]["price_in"] is None and rows[2]["json"] and not rows[2]["tools"]
    assert rows[3]["json"]                                      # structured_outputs counts


def test_catalog_endpoint_caches_and_survives_offline(server, monkeypatch):
    from ai_dev_team import settings_server as ss
    base, _ = server
    ss._catalog_cache.update(at=0.0, data=None)
    fetched = []
    monkeypatch.setattr(ss, "_fetch_openrouter", lambda: fetched.append(1) or CATALOG_RAW)
    st, body = call(base, "/api/model-catalog")
    assert st == 200 and json.loads(body)["models"][0]["free"]
    call(base, "/api/model-catalog")
    assert len(fetched) == 1                                     # cached

    def offline():
        raise OSError("no network")
    ss._catalog_cache.update(at=0.0, data=None)
    monkeypatch.setattr(ss, "_fetch_openrouter", offline)
    res = json.loads(call(base, "/api/model-catalog")[1])
    assert res["models"] == [] and "无法获取" in res["error"]
    assert call(base, "/api/model-catalog", token=None)[0] == 403


def _page_and_js(base, page="/settings"):
    html = call(base, page)[1]
    js = call(base, "/settings.js", token=None)[1] if page == "/settings" else ""
    return html + js


def test_settings_page_has_model_picker(server):
    base, _ = server
    html = _page_and_js(base)
    assert "attachPicker(model" in html and "/api/model-catalog" in html
    # 推荐 applies the strongest free model that suits the role; 清理历史 prunes old rows.
    assert "function applyRecommended" in html and "推荐" in html
    assert "会覆盖对应任务的主模型" in html
    assert 'id="prune"' in html and "/api/prune" in html


def test_add_provider_uses_inline_input_not_prompt(server):
    # window.prompt() is ignored by older pywebview on macOS, so the button did nothing.
    base, _ = server
    html = _page_and_js(base)
    assert 'id="newProvider"' in html and "function addProvider" in html
    assert "prompt(" not in html.replace("render_prompt", "")
    assert "OPENROUTER_API_KEY" in html and "https://openrouter.ai/api/v1" in html


def test_key_status_for_provider_added_but_not_saved(server, monkeypatch):
    # A provider added on the page (not saved yet) must show its key as set after 保存 Key.
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    base, _ = server
    cfg = json.loads(call(base, "/api/state")[1])["config"]
    cfg["providers"]["openrouter2"] = {"api_key_env": "OPENROUTER2_API_KEY"}
    code, body = call(base, "/api/key", {"name": "OPENROUTER2_API_KEY", "value": "sk-or-x", "config": cfg})
    assert code == 200 and "sk-or-x" not in body
    assert json.loads(body)["keys"]["openrouter2"]["source"] == "file"
    body = call(base, "/api/key", {"name": "OPENROUTER2_API_KEY", "delete": True, "config": cfg})[1]
    assert json.loads(body)["keys"]["openrouter2"]["source"] is None


def test_autosave_can_skip_backup(server):
    base, cfg = server
    data = json.loads(call(base, "/api/state")[1])["config"]
    st = json.loads(call(base, "/api/save", {"config": data, "backup": False})[1])
    assert st["backup"] is None and not (cfg.parent / "backups").exists()


def test_settings_page_autosaves(server):
    base, _ = server
    html = _page_and_js(base)
    assert "function autoSave" in html and "function removeProvider" in html and 'id="save"' not in html and 'id="reload"' not in html


def test_diff_backups_and_restore(server):
    base, _ = server
    data = json.loads(call(base, "/api/state")[1])["config"]
    edited = json.loads(json.dumps(data))
    edited["defaults"]["max_concurrency"] = 3
    code, body = call(base, "/api/diff", {"config": edited})
    assert code == 200 and "max_concurrency: 3" in json.loads(body)["diff"]

    code, body = call(base, "/api/save", {"config": edited, "backup": True})
    assert code == 200 and json.loads(body)["backup"]
    code, body = call(base, "/api/backups")
    backups = json.loads(body)["backups"]
    assert code == 200 and len(backups) == 1

    code, body = call(base, "/api/restore", {"name": backups[0]["name"]})
    assert code == 200 and json.loads(body)["config"]["defaults"]["max_concurrency"] == 2
    code, _ = call(base, "/api/restore", {"name": "../evil.yaml"})
    assert code == 400
