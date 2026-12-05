"""R4 system half: pending-count notifications from the desktop shell."""
from ai_dev_team.notify import (
    PendingNotifier,
    count_pending,
    notification_command,
    should_notify,
)


def test_should_notify_only_on_increase_after_baseline():
    assert not should_notify(None, 3)      # first poll is the baseline
    assert not should_notify(2, 2)
    assert not should_notify(2, 1)
    assert should_notify(0, 1)
    assert should_notify(2, 5)


def test_notification_command_per_platform():
    mac = notification_command("T", 'say "hi" \\ now', system="Darwin")
    assert mac[0] == "osascript" and 'say \\"hi\\" \\\\ now' in mac[2]
    assert notification_command("T", "B", system="Windows") is None


def test_count_pending_counts_drafts_and_waiting_acceptance(repo):
    # the repo fixture already provides project p1
    assert count_pending(repo) == 0
    repo.save_plan_draft("p1", "req", {"summary": "s"}, [])
    assert count_pending(repo) == 1


def test_notifier_sends_once_when_count_grows(repo):
    sent = []
    counts = iter([0, 1, 1, 2])
    n = PendingNotifier(repo, count=lambda r: next(counts),
                        send=lambda t, b: sent.append((t, b)))
    for _ in range(4):
        n.poll_once()
    assert [b for _, b in sent] == ["有 1 件事等你处理", "有 2 件事等你处理"]
