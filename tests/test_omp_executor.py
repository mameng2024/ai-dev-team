"""omp executor: probe parsing, command construction, end-to-end run against
a fake omp binary, per-Developer routing, and registry/config wiring."""
from __future__ import annotations

import asyncio
import stat
from pathlib import Path

import pytest

from ai_dev_team.config import ModelRegistry
from ai_dev_team.domain import TaskSpec
from ai_dev_team.executors import DryRunExecutor
from ai_dev_team.executors.omp import OmpExecutor, probe
from ai_dev_team.executors.registry import create_executor, list_executors
from ai_dev_team.executors.routing import RoutingExecutor

HELP = """omp - oh-my-pi coding agent
Usage: omp [options] [prompt]
Options:
  -p, --print           non-interactive: run the prompt and exit
      --model <id>      model to use
      --no-session      do not save or resume a session
      --auto-approve    approve all tool calls
"""


def _fake_omp(folder: Path, help_text: str = HELP) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    script = folder / "omp"
    script.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "omp 9.9.9-test"; exit 0; fi\n'
        'if [ "$1" = "--help" ]; then cat <<\'EOF\'\n' + help_text + "EOF\nexit 0; fi\n"
        'pwd > "$FAKE_OMP_RECORD"\n'
        'for a in "$@"; do echo "$a" >> "$FAKE_OMP_RECORD"; done\n'
        'echo "omp did the work"\n',
        encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def _task() -> TaskSpec:
    return TaskSpec(id="T1", project_id="p1", title="Add add()",
                    description="Implement add in calc.py",
                    acceptance_criteria=["add(1, 2) == 3"], owned_files=["calc.py"])


def test_probe_reads_print_flag_and_flags(tmp_path):
    binary = _fake_omp(tmp_path)
    caps = probe(str(binary))
    assert caps.error is None
    assert caps.version.startswith("omp 9.9.9")
    assert caps.print_flag == "--print"
    assert caps.has("--model") and caps.has("--no-session")


def test_probe_without_print_mode_is_an_error(tmp_path):
    binary = _fake_omp(tmp_path, help_text="Usage: omp\nOptions:\n      --model <id>\n")
    caps = probe(str(binary))
    assert caps.error and "print" in caps.error


def test_probe_missing_binary_is_an_error():
    caps = probe("/nonexistent/omp-binary")
    assert caps.error and "not found" in caps.error


def test_command_uses_probed_flags_and_model_map(tmp_path):
    binary = _fake_omp(tmp_path)
    ex = OmpExecutor(binary=str(binary), model_map={"agnes/x": "coarena/y"})
    cmd = ex.command("agnes/x", "do it", tmp_path)
    assert cmd[0] == str(binary)
    assert cmd[1] == "--print"
    assert cmd[cmd.index("--model") + 1] == "coarena/y"
    assert "--no-session" in cmd
    assert "--auto-approve" in cmd  # offered by this build and auto_approve is on
    assert cmd[-1] == "do it"


def test_execute_runs_in_workspace_and_reports(tmp_path, monkeypatch):
    binary = _fake_omp(tmp_path / "bin")
    record = tmp_path / "record.txt"
    monkeypatch.setenv("FAKE_OMP_RECORD", str(record))
    workspace = tmp_path / "wt"
    workspace.mkdir()
    ex = OmpExecutor(binary=str(binary))
    result = asyncio.run(ex.execute(_task(), workspace, "coarena/y", "developer-a"))
    assert result.exit_code == 0
    assert "omp did the work" in result.stdout
    lines = record.read_text(encoding="utf-8").splitlines()
    assert lines[0] == str(workspace)  # the process really ran in the worktree
    assert "--print" in lines and "coarena/y" in lines


def test_routing_delegates_by_worker_and_cancels_owner():
    seen: list[str] = []

    class Stub(DryRunExecutor):
        def __init__(self, tag):
            super().__init__(delay=0)
            self.tag = tag

        async def execute(self, task, workspace, model, worker_id, **kw):
            seen.append(self.tag)
            return await super().execute(task, workspace, model, worker_id, **kw)

        async def cancel(self, execution_id):
            seen.append("cancel:" + self.tag)

    a, b = Stub("A"), Stub("B")
    router = RoutingExecutor({"opencode": a, "omp": b},
                             {"developer-a": "opencode", "developer-b": "omp"},
                             default="opencode")
    task = _task()
    r1 = asyncio.run(router.execute(task, Path("."), "m", "developer-b"))
    assert seen == ["B"]
    asyncio.run(router.execute(task, Path("."), "m", "developer-zzz"))  # unknown -> default
    assert seen == ["B", "A"]
    asyncio.run(router.cancel(r1.execution_id))
    assert seen[-1] == "cancel:B"
    assert "Implement only this task" in router.prepare_prompt(task)


def test_routing_falls_back_when_default_has_no_route():
    """The 002036-class crash: developer-a=omp, developer-b=direct, and the
    hard-coded default "opencode" had no route, so every run died in
    RoutingExecutor.__init__ before any task started. The default now
    falls back to the first route that actually exists."""
    seen: list[str] = []

    class Stub(DryRunExecutor):
        def __init__(self, tag):
            super().__init__(delay=0)
            self.tag = tag

        async def execute(self, task, workspace, model, worker_id, **kw):
            seen.append(self.tag)
            return await super().execute(task, workspace, model, worker_id, **kw)

    a, b = Stub("A"), Stub("B")
    router = RoutingExecutor({"omp": a, "direct": b},
                             {"developer-a": "omp", "developer-b": "direct"},
                             default="opencode")
    assert router.default == "omp"
    task = _task()
    asyncio.run(router.execute(task, Path("."), "m", "developer-a"))
    assert seen == ["A"]
    asyncio.run(router.execute(task, Path("."), "m", "developer-zzz"))  # unknown -> default
    assert seen == ["A", "A"]
    with pytest.raises(ValueError, match="no executor routes"):
        RoutingExecutor({}, {}, default="opencode")


def test_registry_creates_omp_and_lists_availability(tmp_path):
    binary = _fake_omp(tmp_path)
    assert isinstance(create_executor("omp", binary=str(binary)), OmpExecutor)
    entries = {e["name"]: e for e in list_executors("opencode", str(binary))}
    assert entries["omp"]["available"] is True
    assert entries["omp"]["planned"] is False


def test_config_accepts_omp_executor_and_section():
    reg = ModelRegistry.model_validate({
        "providers": {"agnes": {"api_key_env": "AGNES_API_KEY"}},
        "agents": {"manager": {"role": "MANAGER", "provider": "agnes", "model": "agnes/x"},
                   "reviewer": {"role": "REVIEWER", "provider": "agnes", "model": "agnes/y"},
                   "developer-a": {"role": "DEVELOPER", "provider": "agnes",
                                   "model": "agnes/x", "executor": "omp"}},
        "omp": {"model_map": {"agnes/x": "coarena/y"}},
    })
    assert reg.agents["developer-a"].executor == "omp"
    assert reg.omp.model_map == {"agnes/x": "coarena/y"}


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
