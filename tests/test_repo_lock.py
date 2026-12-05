"""The repository lock must serialize separate processes, not just threads."""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

HOLD = '''\
import sys
import time
from pathlib import Path

from ai_dev_team.worktrees import repo_lock

repo, out, tag = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
with repo_lock(repo):
    with out.open("a", encoding="utf-8") as f:
        f.write(f"{tag} start {time.time()}\\n")
    time.sleep(0.6)
    with out.open("a", encoding="utf-8") as f:
        f.write(f"{tag} end {time.time()}\\n")
'''


def test_repo_lock_serializes_separate_processes(tmp_path):
    repo = tmp_path / "checkout"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    script = tmp_path / "hold.py"
    script.write_text(HOLD)
    out = tmp_path / "order.txt"
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"),
           "AI_DEV_TEAM_HOME": str(tmp_path / "home")}
    procs = [subprocess.Popen([sys.executable, str(script), str(repo), str(out), tag],
                              env=env) for tag in ("a", "b")]
    for proc in procs:
        assert proc.wait(timeout=60) == 0

    spans: dict[str, dict[str, float]] = {}
    for line in out.read_text(encoding="utf-8").splitlines():
        tag, edge, stamp = line.split()
        spans.setdefault(tag, {})[edge] = float(stamp)
    a, b = spans["a"], spans["b"]
    assert a["end"] <= b["start"] or b["end"] <= a["start"]
