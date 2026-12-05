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
