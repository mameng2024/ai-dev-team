"""Narrow-width layout regression for the settings agent cards (v10.18).

At 2-column grid widths (~920-1200px viewport) the agent-card title row
used to shrink its flex items to min-content: the role label stacked
("开/发"), the mono id split at the hyphen ("developer-"/"a"), and the
delete button was pushed past the card edge. The title row is now
nowrap + ellipsis, the display-name input shrinks, and badge/buttons
never shrink.

Same browser convention as tests/test_ui_smoke.py: real Chromium if
available, installed Chrome next, skip (not fail) when neither exists.
"""
import shutil
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright

from ai_dev_team.settings_server import make_handler

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "test-token-123"

# The 2-column grid holds ~350-430px cards here; below 920px it collapses
# to one column (wide cards, never broken) and above ~1250px the titles
# fit outright, so the bug zone is exactly these widths.
NARROW_WIDTHS = [950, 1100]


def _launch(p):
    try:
        return p.chromium.launch(headless=True)
    except Exception:  # noqa: BLE001 - try the installed Chrome next
        try:
            return p.chromium.launch(channel="chrome", headless=True)
        except Exception as exc:  # noqa: BLE001 - no browser on this machine
            pytest.skip(f"Chrome/Chromium unavailable: {exc}")


@pytest.fixture
def settings_url(tmp_path):
    cfg = tmp_path / "agents.yaml"
    shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, TOKEN))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_port}"
    finally:
        srv.shutdown()
        srv.server_close()


_MEASURE_JS = """
() => {
  const out = {pageHScroll: document.documentElement.scrollWidth
      - document.documentElement.clientWidth, cards: []};
  for (const card of document.querySelectorAll('#agents > .card')) {
    const cr = card.getBoundingClientRect();
    const title = card.querySelector('.title');
    const b = title.querySelector('b');
    const mono = title.querySelector('.hint.mono');
    const del = title.querySelector('button.danger');
    const overflow = [...card.querySelectorAll('button')].map(btn => {
      const r = btn.getBoundingClientRect();
      return {label: btn.textContent.trim(), over: r.right - cr.right};
    }).filter(x => x.over > 0);
    out.cards.push({
      id: card.id,
      bH: Math.round(b.getBoundingClientRect().height),
      bTitle: b.getAttribute('title'),
      bText: b.textContent,
      monoH: mono ? Math.round(mono.getBoundingClientRect().height) : null,
      monoTitle: mono ? mono.getAttribute('title') : null,
      monoText: mono ? mono.textContent : null,
      delOver: del ? Math.round(del.getBoundingClientRect().right - cr.right) : null,
      overflow,
    });
  }
  return out;
}
"""


@pytest.mark.parametrize("width", NARROW_WIDTHS)
def test_agent_card_titles_stay_on_one_line(settings_url, width):
    """Title labels/ids never wrap mid-word; delete stays inside the card."""
    with sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": width, "height": 850})
        try:
            page.goto(f"{settings_url}/settings?token={TOKEN}")
            page.wait_for_selector("#ag-card-developer-a", timeout=20000)
            page.wait_for_timeout(600)
            res = page.evaluate(_MEASURE_JS)
        finally:
            browser.close()
    assert res["pageHScroll"] <= 0, "settings page scrolls horizontally"
    assert len(res["cards"]) == 5, "fixture should render all five role cards"
    for c in res["cards"]:
        assert c["bH"] <= 24, f"{c['id']}: role label wrapped ({c['bH']}px)"
        assert c["monoH"] is None or c["monoH"] <= 20, (
            f"{c['id']}: id split across lines ({c['monoH']}px)")
        assert c["delOver"] is None or c["delOver"] <= 0, (
            f"{c['id']}: delete button sticks out {c['delOver']}px")
        assert not c["overflow"], f"{c['id']}: buttons outside card: {c['overflow']}"
        # Ellipsized text must still be discoverable: full label/id on hover.
        assert c["bTitle"] == c["bText"], f"{c['id']}: label has no full-text tooltip"
        if c["monoText"]:
            assert c["monoTitle"] == c["monoText"], f"{c['id']}: id has no tooltip"
