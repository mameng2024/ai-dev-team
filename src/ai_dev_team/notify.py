"""System notifications for work that starts waiting on the user (R4).

The desktop shell polls the same two signals the issues queue is built
from — a plan draft awaiting approval, and a project whose overall
acceptance is AWAITING_HUMAN or GAPS — and fires one OS notification
whenever their total *increases*.  Everything here is best-effort: a
failed notification must never disturb the app, so the watcher swallows
its own errors and keeps polling.
"""
from __future__ import annotations

import logging
import platform
import shutil
import subprocess
import threading

log = logging.getLogger(__name__)

WAITING_STATUSES = ("AWAITING_HUMAN", "GAPS")


def count_pending(repo) -> int:
    """Items waiting on the user across all projects (drafts + acceptances)."""
    from .acceptance import state as acceptance_state

    with repo.db.connect() as conn:
        project_ids = [r[0] for r in conn.execute("SELECT id FROM projects")]
    total = 0
    for pid in project_ids:
        try:
            if repo.plan_draft(pid) is not None:
                total += 1
            if acceptance_state(repo, pid).get("status") in WAITING_STATUSES:
                total += 1
        except Exception as exc:  # noqa: BLE001 - one bad project must not mute the rest
            log.debug("count_pending: project %s failed: %s", pid, exc)
            continue
    return total


def should_notify(previous: int | None, current: int) -> bool:
    """Notify only on an increase; the first poll just sets the baseline,
    so starting the app with things already waiting stays quiet."""
    return previous is not None and current > previous


def _escape_applescript(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def notification_command(title: str, body: str, system: str | None = None) -> list[str] | None:
    """The OS command for a desktop notification, or None where unsupported."""
    system = system or platform.system()
    if system == "Darwin":
        script = (f'display notification "{_escape_applescript(body)}" '
                  f'with title "{_escape_applescript(title)}"')
        return ["osascript", "-e", script]
    if system == "Linux" and shutil.which("notify-send"):
        return ["notify-send", title, body]
    return None


def send_notification(title: str, body: str, runner=subprocess.run) -> bool:
    cmd = notification_command(title, body)
    if cmd is None:
        return False
    try:
        runner(cmd, check=False, capture_output=True, timeout=10)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


class PendingNotifier(threading.Thread):
    """Daemon thread: poll the pending count, notify when it grows."""

    def __init__(self, repo, interval: float = 20.0, count=count_pending,
                 send=send_notification):
        super().__init__(daemon=True, name="pending-notifier")
        self.repo = repo
        self.interval = interval
        self._count = count
        self._send = send
        self._stop = threading.Event()
        self._previous: int | None = None

    def stop(self) -> None:
        self._stop.set()

    def poll_once(self) -> None:
        try:
            current = self._count(self.repo)
        except Exception:  # noqa: BLE001 - a broken read retries next round
            return
        if should_notify(self._previous, current):
            self._send("AI Dev Team", f"有 {current} 件事等你处理")
        self._previous = current

    def run(self) -> None:
        while not self._stop.wait(self.interval):
            self.poll_once()
