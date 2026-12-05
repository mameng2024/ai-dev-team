

def test_project_add_twice_is_friendly(tmp_path, monkeypatch):
    import subprocess

    from typer.testing import CliRunner

    from ai_dev_team.cli import app
    monkeypatch.setenv("AI_DEV_TEAM_DB", str(tmp_path / "db.sqlite3"))
    repo = tmp_path / "r"; repo.mkdir(); subprocess.run(["git", "init", "-q", str(repo)], check=True)
    other = tmp_path / "o"; other.mkdir(); subprocess.run(["git", "init", "-q", str(other)], check=True)
    r = CliRunner()
    assert r.invoke(app, ["project-add", "demo", str(repo)]).exit_code == 0
    again = r.invoke(app, ["project-add", "demo", str(repo)])
    assert again.exit_code == 0 and "已经添加过" in again.output
    clash = r.invoke(app, ["project-add", "demo", str(other)])
    assert clash.exit_code != 0 and clash.exception is None or isinstance(clash.exception, SystemExit)
    assert "IntegrityError" not in clash.output
