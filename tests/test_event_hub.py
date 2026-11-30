"""SSE wake-up source: new SQLite events reach subscribers, with replay."""
import queue

from ai_dev_team.event_hub import EventHub


def test_event_hub_streams_new_events_and_replays(repo):
    hub = EventHub(repo.db.path, poll_s=0.05)
    hub.start()
    sub = hub.subscribe()
    assert sub is not None
    repo.add_event("TEST_EVENT", project_id="p1", task_id="p1:T1", value=7)
    got = sub.get(timeout=3)
    assert got["event_type"] == "TEST_EVENT"
    assert got["payload"] == {"value": 7}
    assert got["task_id"] == "p1:T1"
    assert hub.replay(got["id"] - 1)[-1]["id"] == got["id"]
    hub.unsubscribe(sub)
    hub.close()


def test_event_hub_limits_subscribers(repo):
    hub = EventHub(repo.db.path, max_subscribers=1)
    assert hub.subscribe() is not None
    assert hub.subscribe() is None
    hub.close()


def test_publish_does_not_block_on_a_full_queue(repo):
    hub = EventHub(repo.db.path)
    q: queue.Queue = hub.subscribe()
    for i in range(250):
        hub.publish({"id": i, "event_type": "E"})
    assert q.qsize() <= 200
    hub.close()
