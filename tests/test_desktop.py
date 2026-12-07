import yaml

from ai_dev_team import desktop


def test_first_start_seeds_free_preset(tmp_path, monkeypatch):
    for var in ("AI_DEV_TEAM_CONFIG", "AI_DEV_TEAM_DB"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AI_DEV_TEAM_APP_DIR", str(tmp_path))
    folder = desktop.prepare_environment()
    cfg = yaml.safe_load((folder / "agents.yaml").read_text())
    models = [a["model"] for a in cfg["agents"].values()]
    assert models and all(m.endswith(":free") for m in models)


def test_existing_config_is_kept(tmp_path, monkeypatch):
    for var in ("AI_DEV_TEAM_CONFIG", "AI_DEV_TEAM_DB"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AI_DEV_TEAM_APP_DIR", str(tmp_path))
    (tmp_path / "agents.yaml").write_text("mine: true\n")
    desktop.prepare_environment()
    assert (tmp_path / "agents.yaml").read_text() == "mine: true\n"


def _app_env(tmp_path, monkeypatch):
    for var in ("AI_DEV_TEAM_CONFIG", "AI_DEV_TEAM_DB"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AI_DEV_TEAM_APP_DIR", str(tmp_path))


def test_app_requires_a_saved_plan_before_development_actions():
    from importlib.resources import files

    html = (files("ai_dev_team") / "app.html").read_text(encoding="utf-8")
    js = (files("ai_dev_team") / "app.js").read_text(encoding="utf-8")
    css = (files("ai_dev_team") / "app.css").read_text(encoding="utf-8")
    assert 'confirm("保存这次规划生成的任务？")' not in html + js
    assert 'confirm("开始正式开发？' not in html + js
    assert "const planned = (p.total||0) > 0" in js
    assert "step-locked" in css


def test_ui_does_not_show_contract_details():
    from importlib.resources import files

    def page(name):
        return "".join((files("ai_dev_team") / f"{name}.{ext}").read_text(encoding="utf-8")
                       for ext in ("html", "js", "css"))
    assert "<th>契约</th>" not in page("dashboard")
    assert "需求契约已锁定" not in page("app")


def test_packaged_app_accepts_python_dash_m_for_jobs(tmp_path, monkeypatch, capsys):
    """Jobs launch `sys.executable -m ai_dev_team ...`; in the packaged app sys.executable
    is the app itself, which used to fail with `No such option: -m`."""
    import pytest
    _app_env(tmp_path, monkeypatch)
    with pytest.raises(SystemExit) as exc:
        desktop.main(["-m", "ai_dev_team", "--help"])
    assert exc.value.code == 0
    assert "project-add" in capsys.readouterr().out


def test_packaged_app_runs_review_worker_module(tmp_path, monkeypatch):
    from ai_dev_team import review_worker
    _app_env(tmp_path, monkeypatch)
    monkeypatch.setattr(review_worker, "main", lambda: 7)
    assert desktop.main(["-m", "ai_dev_team.review_worker"]) == 7
    assert desktop.main(["-m", "something_else"]) == 2


def test_job_runner_works_through_desktop_entry(tmp_path, monkeypatch):
    """End to end: the job manager pointed at the app entry adds a project."""
    import subprocess
    import sys
    import time

    from ai_dev_team.jobs import JobManager
    _app_env(tmp_path, monkeypatch)
    repo = tmp_path / "demo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    entry = tmp_path / "fake_app.py"
    entry.write_text("import sys\nfrom ai_dev_team.desktop import main\nsys.exit(main())\n")
    launcher = tmp_path / "fake_app"
    launcher.write_text(f"#!/bin/sh\nexec '{sys.executable}' '{entry}' \"$@\"\n")
    launcher.chmod(0o755)
    import os
    jm = JobManager(env={**os.environ, "AI_DEV_TEAM_APP_DIR": str(tmp_path)},
                    python=str(launcher))
    job = jm.start("project_add", {"id": "demo", "path": str(repo), "branch": "main"})
    for _ in range(300):
        if job.finished is not None:
            break
        time.sleep(0.1)
    view = job.view()
    assert job.proc.returncode == 0, view


def test_titlebar_fusion_never_raises_without_native_window():
    """Fusion is best-effort: no NSWindow handle (older pywebview) or no
    AppKit (non-macOS) must leave a standard window, never break startup."""
    class _Bare:
        pass

    class _NoNative:
        native = None

    desktop._fuse_macos_titlebar(_Bare())
    desktop._fuse_macos_titlebar(_NoNative())


def test_window_controls_are_native_not_drawn_by_the_page():
    """v10.10: the self-drawn traffic lights are gone for good — the page
    must not carry window controls or a JS bridge for them again."""
    from importlib.resources import files

    html = (files("ai_dev_team") / "app.html").read_text(encoding="utf-8")
    js = (files("ai_dev_team") / "app.js").read_text(encoding="utf-8")
    for gone in ("winCtl", "wcClose", "wcMin", "wcZoom",
                 "win_close", "win_minimize", "win_zoom"):
        assert gone not in html + js
    assert not hasattr(desktop, "_WindowApi")


def test_status_line_wording():
    """The menu's status line follows the status bar's phrasing: counts
    appear only when non-zero, both zero reads as idle."""
    assert desktop._status_line(0, 0) == "空闲"
    assert desktop._status_line(2, 0) == "待你处理 2"
    assert desktop._status_line(0, 3) == "运行中 3"
    assert desktop._status_line(2, 3) == "待你处理 2 · 运行中 3"
    # v10.20: Manager-waiting projects join the line, with names — the
    # status bar already calls them out while the menu hid them entirely.
    assert desktop._status_line(0, 0, [("p1", "Demo")]) == "待 Manager 验收 1（Demo）"
    assert desktop._status_line(1, 2, [("p1", "Demo"), ("p2", "Other")]) == (
        "待你处理 1 · 待 Manager 验收 2（Demo、Other） · 运行中 2")
    # More than three names: only the first two, with an ellipsis.
    assert desktop._status_line(0, 0, [("p1", "A"), ("p2", "B"),
                                       ("p3", "C"), ("p4", "D")]) == "待 Manager 验收 4（A、B…）"


def test_status_todos_lists_waiting_projects_with_names(monkeypatch):
    """Todo rows for the menu (v10.20): user-waiting projects and
    Manager-waiting projects, with names. Filters mirror _status_counts
    and the status bar — except Manager-waiting, where the status bar's
    anyMgr check has no stale filter, so a stale NEEDS_MANAGER_CHECK
    still shows (p5 below)."""
    from ai_dev_team import board_service

    def fake_overview(config_path, db_path, repo=None):
        return {"projects": [
            {"id": "p1", "name": "Alpha", "acceptance": {"status": "AWAITING_HUMAN", "stale": False}},
            {"id": "p2", "name": "Beta", "acceptance": {"status": "GAPS", "stale": False}},
            {"id": "p3", "name": "Gamma", "acceptance": {"status": "GAPS", "stale": True}},
            {"id": "p4", "name": "Delta", "acceptance": {"status": "NEEDS_MANAGER_CHECK", "stale": False}},
            {"id": "p5", "name": "Epsilon", "acceptance": {"status": "NEEDS_MANAGER_CHECK", "stale": True}},
            {"id": "p6", "name": "Zeta", "acceptance": {"status": "APPROVED", "stale": False}},
            {"id": "p7", "name": "Eta"},
        ]}

    monkeypatch.setattr(board_service, "overview", fake_overview)
    assert desktop._status_todos("cfg.yaml", "app.db") == (
        [("p1", "Alpha"), ("p2", "Beta")],
        [("p4", "Delta"), ("p5", "Epsilon")])


def test_status_todos_failure_reads_as_unavailable(monkeypatch):
    from ai_dev_team import board_service

    def boom(config_path, db_path, repo=None):
        raise RuntimeError("db gone")

    monkeypatch.setattr(board_service, "overview", boom)
    assert desktop._status_todos("cfg.yaml", "app.db") is None


def test_status_counts_use_status_bar_definitions(monkeypatch):
    """Pending = acceptance AWAITING_HUMAN/GAPS and not stale (the exact
    filter app.js updateStatusBar applies to /api/overview); running =
    thinking roles + developers from the same flow_state /api/flow uses.
    No second set of rules on the Python side."""
    from ai_dev_team import board_service, flow

    def fake_overview(config_path, db_path, repo=None):
        return {"projects": [
            {"acceptance": {"status": "AWAITING_HUMAN", "stale": False}},
            {"acceptance": {"status": "GAPS", "stale": False}},
            {"acceptance": {"status": "GAPS", "stale": True}},
            {"acceptance": {"status": "NEEDS_MANAGER_CHECK", "stale": False}},
            {"acceptance": {"status": "PASSED", "stale": False}},
            {},
        ]}

    def fake_flow_state(db_path, project_id=None, **kw):
        return {"roles": {"manager": {"thinking": True},
                          "architect": {"thinking": False},
                          "reviewer": {"thinking": True}},
                "developers": [{"thinking": True}, {"thinking": False}]}

    monkeypatch.setattr(board_service, "overview", fake_overview)
    monkeypatch.setattr(flow, "flow_state", fake_flow_state)
    assert desktop._status_counts("cfg.yaml", "app.db") == (2, 3)


def test_status_counts_failure_reads_as_unavailable(monkeypatch):
    from ai_dev_team import board_service

    def boom(config_path, db_path, repo=None):
        raise RuntimeError("db gone")

    monkeypatch.setattr(board_service, "overview", boom)
    assert desktop._status_counts("cfg.yaml", "app.db") is None


def test_close_veto_hides_until_quitting(monkeypatch):
    """Resident in the menu bar, a window close hides instead of quitting
    (returning False is pywebview's veto); once a real quit path has set
    the flag, the same handler lets the close through."""
    hidden = []

    class _Win:
        def hide(self):
            hidden.append(True)

    monkeypatch.setitem(desktop._SHELL, "quitting", False)
    assert desktop._veto_close(_Win()) is False
    assert hidden == [True]
    monkeypatch.setitem(desktop._SHELL, "quitting", True)
    assert desktop._veto_close(_Win()) is None
    assert hidden == [True]


def test_close_window_marks_quitting(monkeypatch):
    """The page's shutdown request goes through _close_window; it must
    lift the close veto first or destroy() would veto itself."""
    monkeypatch.setitem(desktop._SHELL, "quitting", False)
    desktop._close_window()
    assert desktop._SHELL["quitting"] is True


def test_status_item_install_is_best_effort():
    """No AppKit (non-macOS, headless CI) must mean: no icon, no crash —
    the same terms as the title bar fusion test above."""
    assert desktop._install_macos_status_item(object(), lambda: (0, 0)) is False


class _FakeEvent:
    """pywebview's Event dispatch, mirrored from webview/event.py (6.2.1):
    the backends fire before_show/closing with no arguments of their own
    (cocoa.py calls `events.before_show.set()`), and Event.set picks the
    call shape from the handler's signature — no arguments for a
    zero-parameter handler, the window for one whose parameter is
    literally named "window", the event's own arguments otherwise.
    Handler exceptions are collected instead of raised: pywebview logs
    them and carries on, which is exactly how v10.14's dead lambda hid,
    so the tests assert on the collection."""

    def __init__(self, window):
        self._window = window
        self.items = []
        self.errors = []

    def __iadd__(self, func):
        self.items.append(func)
        return self

    def fire(self):
        import inspect

        return_values = set()
        for func in self.items:
            try:
                if len(inspect.signature(func).parameters.values()) == 0:
                    value = func()
                elif "window" in inspect.signature(func).parameters:
                    value = func(self._window)
                else:
                    value = func()
                return_values.add(value)
            except Exception as exc:  # noqa: BLE001 - collected for assertion
                self.errors.append(exc)
        return any(v is False for v in return_values)


class _FakeWindow:
    def __init__(self):
        import types

        self.events = types.SimpleNamespace(
            before_show=_FakeEvent(self), closing=_FakeEvent(self))
        self.native = None
        self.hidden = 0

    def hide(self):
        self.hidden += 1


def _open_with_fake_webview(monkeypatch, provider):
    import sys
    import types

    window = _FakeWindow()
    fake_webview = types.SimpleNamespace(
        create_window=lambda *a, **kw: window, start=lambda: None)
    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    monkeypatch.setattr(desktop.platform, "system", lambda: "Darwin")
    assert desktop._open_window("http://127.0.0.1:8765/",
                                status_provider=provider) is True
    return window


def test_open_window_handlers_survive_pywebview_dispatch(monkeypatch):
    """v10.16 regression: every handler _open_window registers must be
    callable the way pywebview actually calls it. v10.14's status item
    lambda named its parameter "w", so before_show invoked it with zero
    arguments, pywebview logged a TypeError, and the menu bar icon never
    appeared on a real Mac."""
    installed = []
    monkeypatch.setattr(
        desktop, "_install_macos_status_item",
        lambda w, provider, todos=None: installed.append((w, provider, todos)) or True)
    monkeypatch.setitem(desktop._SHELL, "quitting", False)

    def provider():
        return (0, 0)

    window = _open_with_fake_webview(monkeypatch, provider)
    # before_show: title bar fusion and the status item install both run.
    assert window.events.before_show.fire() is False
    assert window.events.before_show.errors == []
    assert installed == [(window, provider, None)]
    # closing: the veto handler receives the window and hides it.
    assert window.events.closing.fire() is True
    assert window.events.closing.errors == []
    assert window.hidden == 1


def test_open_window_without_provider_registers_no_close_veto(monkeypatch):
    """No status provider (browser-fallback callers) means no status item
    and no close veto — only the title bar fusion is registered."""
    window = _open_with_fake_webview(monkeypatch, None)
    assert window.events.closing.items == []
    assert window.events.before_show.fire() is False
    assert window.events.before_show.errors == []


def test_top_strip_reserves_room_and_whole_top_edge_drags():
    """The rail reserves a clearance strip for the native traffic lights
    (shown only in the macOS shell) and the whole window top edge — rail
    strip, brand and the content column's status bar — is a drag region."""
    from importlib.resources import files

    html = (files("ai_dev_team") / "app.html").read_text(encoding="utf-8")
    css = (files("ai_dev_team") / "app.css").read_text(encoding="utf-8")
    js = (files("ai_dev_team") / "app.js").read_text(encoding="utf-8")
    assert 'class="rail-topspace pywebview-drag-region"' in html
    assert 'class="statusbar pywebview-drag-region"' in html
    assert "body.mac-app .rail-topspace" in css
    assert 'classList.add("mac-app")' in js
    # v10.12: the content column reserves the same clearance, or the
    # fused title bar covers the status bar. Both strips share one
    # variable so their heights cannot drift apart.
    assert 'class="main-topspace pywebview-drag-region"' in html
    assert "body.mac-app .main-topspace" in css
    assert "--titlebar-h: 38px" in css
    assert css.count("height: var(--titlebar-h)") == 2


def test_status_target_factory_returns_a_class_not_itself(monkeypatch):
    """v10.17 regression: the factory's cache variable originally shared
    the factory's own name — the module-level `_status_target_class = None`
    was rebound by the def to the function itself, so the `is not None`
    guard returned the function on the very first call and the install
    died on `'function' object has no attribute 'alloc'`. Only a real Mac
    ever reached that line (everywhere else the AppKit import fails
    first), so this test injects a fake Foundation and runs the factory
    path for real."""
    import sys
    import types

    class FakeNSObject:
        @classmethod
        def alloc(cls):
            return object.__new__(cls)

        def init(self):
            return self

    fake_foundation = types.ModuleType("Foundation")
    fake_foundation.NSObject = FakeNSObject
    monkeypatch.setitem(sys.modules, "Foundation", fake_foundation)
    monkeypatch.setattr(desktop, "_status_target_cls_cache", None)

    cls = desktop._status_target_class()
    # A real class built on the NSObject stand-in — never the factory
    # function itself (the v10.17 bug returned exactly that).
    assert isinstance(cls, type)
    assert cls is not desktop._status_target_class
    assert issubclass(cls, FakeNSObject)
    # The cache works: a second call returns the very same class object.
    assert desktop._status_target_class() is cls
    # And it instantiates the way _install_macos_status_item drives it.
    target = cls.alloc().init()
    assert isinstance(target, cls)


def test_menu_todo_click_navigates_off_the_calling_thread(monkeypatch):
    """v10.20 hotfix regression: clicking a menu todo row ("待验收" /
    "Manager 验收") froze the whole app solid. Root cause, verified
    against the pywebview 6.2.1 sdist (webview/platforms/cocoa.py):
    its cocoa evaluate_js blocks the caller on a semaphore released
    only by the WKWebView completion handler, which runs on the main
    thread — and AppKit delivers menu actions on the main thread, so
    the semaphore could never release. openIssues_ called it inline.
    The fix runs the navigation on a daemon worker thread; this test
    pins that with a blocking fake evaluate_js (1s, standing in for
    the real semaphore wait): the handler must return in well under
    that, and the navigation must still happen, on another thread."""
    import sys
    import threading
    import time
    import types

    class FakeNSObject:
        @classmethod
        def alloc(cls):
            return object.__new__(cls)

        def init(self):
            return self

    fake_foundation = types.ModuleType("Foundation")
    fake_foundation.NSObject = FakeNSObject
    monkeypatch.setitem(sys.modules, "Foundation", fake_foundation)
    monkeypatch.setattr(desktop, "_status_target_cls_cache", None)

    calls = []
    done = threading.Event()

    class FakeWindow:
        def show(self):
            calls.append(("show", threading.current_thread()))

        def evaluate_js(self, script):
            calls.append(("evaluate_js", threading.current_thread()))
            assert "showTab('issues')" in script
            time.sleep(1.0)
            done.set()

    cls = desktop._status_target_class()
    target = cls.alloc().init()
    target._window = FakeWindow()

    caller = threading.current_thread()
    started = time.monotonic()
    target.openIssues_(None)
    elapsed = time.monotonic() - started
    # Returns at once despite the 1s navigation — inline evaluate_js
    # would have blocked here for the full second.
    assert elapsed < 0.5
    # And the navigation still happens, on a thread of its own.
    assert done.wait(timeout=2.0)
    assert [kind for kind, _ in calls] == ["show", "evaluate_js"]
    assert all(t is not caller for _, t in calls)
