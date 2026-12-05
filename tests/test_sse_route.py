"""The SSE endpoint must authenticate and push newly inserted events."""
import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer

from ai_dev_team.event_hub import EventHub
from ai_dev_team.settings_server import make_handler

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def test_sse_route_streams_a_new_event(config_path, repo):
    hub = EventHub(repo.db.path, poll_s=0.05)
    hub.start()
    srv = ThreadingHTTPServer(
        ("127.0.0.1", 0), make_handler(config_path, "tk", repo.db.path, hub=hub))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    resp = None
    try:
        base = f"http://127.0.0.1:{srv.server_port}"
        resp = OPENER.open(f"{base}/api/events/stream?token=tk", timeout=5)
        repo.add_event("SSE_TEST", project_id="p1", value=1)
        data = None
        for _ in range(40):
            line = resp.readline().decode("utf-8", "replace")
            if line.startswith("data: "):
                data = json.loads(line[6:])
                break
        assert data is not None and data["event_type"] == "SSE_TEST"
        assert data["payload"] == {"value": 1}
    finally:
        if resp is not None:
            resp.close()
        hub.close()
        srv.shutdown()
        srv.server_close()
