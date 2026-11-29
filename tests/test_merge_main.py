import subprocess

import pytest

from ai_dev_team.worktrees import GitError, WorktreeManager


def sh(cwd, *a):
    return subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def wt(tmp_path):
    repo = tmp_path / "proj"
    repo.mkdir()
    sh(repo, "init", "-q", "-b", "main")
    sh(repo, "config", "user.name", "Me")
    sh(repo, "config", "user.email", "me@example.com")
    (repo / "a.txt").write_text("1\n")
    sh(repo, "add", ".")
    sh(repo, "commit", "-qm", "init")
    w = WorktreeManager(repo, "p1", "main", root=tmp_path / "wt")
    integ = w.ensure_integration()
    (integ / "b.txt").write_text("new\n")
    sh(integ, "add", ".")
    sh(integ, "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", "feature")
    return w


def test_merge_into_main_uses_the_users_identity(wt):
    wt.merge_into_default()
    assert (wt.repo / "b.txt").exists()
    assert sh(wt.repo, "log", "-1", "--format=%an") == "Me"
    assert wt.integration_log(5) == []
    with pytest.raises(GitError, match="没有需要合并"):
        wt.merge_into_default()


def test_dirty_or_wrong_branch_is_refused(wt):
    (wt.repo / "a.txt").write_text("changed\n")
    with pytest.raises(GitError, match="未提交"):
        wt.merge_into_default()
    sh(wt.repo, "checkout", "-q", "--", "a.txt")
    sh(wt.repo, "checkout", "-q", "-b", "other")
    with pytest.raises(GitError, match="当前在分支 other"):
        wt.merge_into_default()


def test_conflict_is_aborted_and_main_is_unchanged(wt):
    (wt.repo / "b.txt").write_text("conflict\n")
    sh(wt.repo, "add", ".")
    sh(wt.repo, "commit", "-qm", "main side")
    before = sh(wt.repo, "rev-parse", "HEAD")
    with pytest.raises(GitError, match="冲突"):
        wt.merge_into_default()
    assert sh(wt.repo, "rev-parse", "HEAD") == before
    assert sh(wt.repo, "status", "--porcelain") == ""


def test_integration_diff_shows_what_merging_brings(wt):
    (wt.repo / "c.txt").write_text("later on main\n")         # must not show as removed
    sh(wt.repo, "add", ".")
    sh(wt.repo, "commit", "-qm", "main moves on")
    d = wt.integration_diff()
    assert [f["path"] for f in d["files"]] == ["b.txt"]
    assert d["files"][0]["added"] == 1 and "+new" in d["patch"]
    assert not d["truncated"]


def test_integration_diff_api(tmp_path, repo, wt):
    import json
    import shutil
    import threading
    import urllib.request
    from http.server import ThreadingHTTPServer
    from pathlib import Path

    from ai_dev_team.settings_server import make_handler

    repo.create_project("calc", "calc", str(wt.repo))
    cfg = tmp_path / "agents.yaml"
    shutil.copy(Path(__file__).parent / "fixtures" / "agents.yaml", cfg)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, "tk", repo.db.path))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{srv.server_port}/api/integration/diff?project=calc",
            headers={"X-Token": "tk"})
        with opener.open(req, timeout=10) as r:
            d = json.loads(r.read())
        assert d["branch"] == "aidt/calc/integration" or d["files"] == []
    finally:
        srv.shutdown()
