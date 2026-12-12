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

# The 2-column grid holds ~420-470px cards here. Below 1100px it collapses
# to one column (v10.20: was 919px — at 950-1100px the cards were 350-430px
# and every row fought for room); above ~1250px the titles fit outright,
# so the bug zone is exactly these widths.
NARROW_WIDTHS = [1150, 1200]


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


# ---------------------------------------------------------------------------
# v10.20 (Fable small review + Sonnet review): provider/reasoning rows,
# model input layout + ellipsis, recommend button, executor wording,
# bottom-pinned action rows, label column, nav width/breakpoint/divider.
# ---------------------------------------------------------------------------

LONG_MODEL = "dashscope/qwen4-max-with-a-very-long-suffix-to-force-ellipsis"


@pytest.fixture
def settings_url_v1020(tmp_path):
    """Settings page with a config that exercises the v10.20 changes:
    developer-a has a long model id whose prefix (dashscope) differs from
    its selected provider (deepseek) — long enough to need the middle
    ellipsis and mismatched enough to trip the provider warning;
    developer-b runs through omp, so its executor hint must say oh-my-pi."""
    import yaml

    cfg = tmp_path / "agents.yaml"
    data = yaml.safe_load((ROOT / "tests" / "fixtures" / "agents.yaml").read_text())
    data["agents"]["developer-a"]["model"] = LONG_MODEL
    data["agents"]["developer-b"]["executor"] = "omp"
    cfg.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, TOKEN))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_port}"
    finally:
        srv.shutdown()
        srv.server_close()


_MEASURE_V1020_JS = """
() => {
  const out = {cards: {}, nav: {}, grid: {}};
  const grid = document.querySelector('#agents');
  out.grid.columns = getComputedStyle(grid).gridTemplateColumns.split(' ').length;
  const nav = document.querySelector('#sideNav');
  out.nav.width = Math.round(nav.getBoundingClientRect().width);
  const longest = [...nav.querySelectorAll('a')].find(a => a.textContent.includes('厂商与 API Key'));
  out.nav.longestClipped = longest.scrollWidth > longest.clientWidth;
  out.nav.linkSize = getComputedStyle(longest).fontSize;
  out.nav.divider = getComputedStyle(nav).borderLeftWidth;
  for (const card of document.querySelectorAll('#agents > .card')) {
    const rows = [...card.querySelectorAll(':scope > .row')];
    const labelOf = (text) => rows.find(r => [...r.querySelectorAll('label')].some(l => l.textContent === text));
    const provRow = labelOf('厂商'), reasRow = labelOf('推理强度');
    const modelInput = card.querySelector('input.model');
    const testBtn = [...card.querySelectorAll('button')].find(b => b.textContent.trim() === '测试');
    const recBtn = [...card.querySelectorAll('button')].find(b => b.textContent.trim() === '推荐模型');
    const subtitle = card.querySelector(':scope > div.hint');
    const execRow = labelOf('执行器');
    const lastRow = rows[rows.length - 1];
    const labels = [...card.querySelectorAll(':scope > .row > label')];
    const warn = card.querySelector('.hint.warn');
    out.cards[card.id] = {
      provY: provRow ? Math.round(provRow.getBoundingClientRect().top) : null,
      reasY: reasRow ? Math.round(reasRow.getBoundingClientRect().top) : null,
      modelInputRight: modelInput ? Math.round(modelInput.getBoundingClientRect().right) : null,
      cardRight: Math.round(card.getBoundingClientRect().right),
      modelValue: modelInput ? modelInput.value : null,
      modelTitle: modelInput ? modelInput.getAttribute('title') : null,
      testH: testBtn ? Math.round(testBtn.getBoundingClientRect().height) : null,
      recH: recBtn ? Math.round(recBtn.getBoundingClientRect().height) : null,
      recIsTextBtn: recBtn ? recBtn.classList.contains('textbtn') : null,
      subtitle: subtitle ? subtitle.textContent : null,
      execHint: execRow && execRow.nextElementSibling?.classList.contains('ctrl-note') ? execRow.nextElementSibling.textContent : null,
      warnVisible: !!warn && warn.offsetParent !== null && warn.textContent.includes('主模型前缀'),
      lastRowY: lastRow ? Math.round(lastRow.getBoundingClientRect().top) : null,
      labelWidths: labels.map(l => l.offsetWidth),
      labelHeights: labels.map(l => l.offsetHeight),
      cardH: Math.round(card.getBoundingClientRect().height),
    };
  }
  return out;
}
"""


def _v1020_page(settings_url_v1020, width):
    p = sync_playwright().start()
    browser = _launch(p)
    page = browser.new_page(viewport={"width": width, "height": 850})
    page.goto(f"{settings_url_v1020}/settings?token={TOKEN}")
    page.wait_for_selector("#ag-card-developer-a", timeout=20000)
    page.wait_for_timeout(600)
    return p, browser, page


def test_provider_and_reasoning_on_separate_rows(settings_url_v1020):
    """2-1: provider and reasoning no longer share one flex-wrap row."""
    p, browser, page = _v1020_page(settings_url_v1020, 1150)
    try:
        res = page.evaluate(_MEASURE_V1020_JS)
    finally:
        browser.close(); p.stop()
    for cid, c in res["cards"].items():
        assert c["provY"] is not None and c["reasY"] is not None, f"{cid}: rows missing"
        assert c["reasY"] > c["provY"], f"{cid}: reasoning shares the provider row"


def test_model_input_takes_full_row_and_ellipsises(settings_url_v1020):
    """2-2: the model input spans its own row; a too-long id shows a
    middle ellipsis keeping the tail, the full id on hover, and the full
    id again while editing."""
    p, browser, page = _v1020_page(settings_url_v1020, 1150)
    try:
        res = page.evaluate(_MEASURE_V1020_JS)
        dev_a = res["cards"]["ag-card-developer-a"]
        assert dev_a["cardRight"] - dev_a["modelInputRight"] <= 16, (
            "model input does not reach the card's right edge")
        assert "…" in (dev_a["modelValue"] or ""), (
            f"long model id shows no ellipsis: {dev_a['modelValue']!r}")
        assert (dev_a["modelValue"] or "").endswith("force-ellipsis"), (
            "ellipsis must keep the tail (the distinctive part)")
        assert dev_a["modelTitle"] == LONG_MODEL, "hover must show the full id"
        page.locator("#ag-card-developer-a input.model").click()
        page.wait_for_timeout(200)
        focused = page.locator("#ag-card-developer-a input.model").input_value()
        assert focused == LONG_MODEL, "focusing must restore the full id for editing"
    finally:
        browser.close(); p.stop()


def test_recommend_is_a_real_button_at_test_height(settings_url_v1020):
    """2-3 + 2-8: '推荐模型' is a plain button like '测试' (not the
    underlined .textbtn), at the same height."""
    p, browser, page = _v1020_page(settings_url_v1020, 1150)
    try:
        res = page.evaluate(_MEASURE_V1020_JS)
    finally:
        browser.close(); p.stop()
    for cid, c in res["cards"].items():
        assert c["recH"] is not None, f"{cid}: no 推荐模型 button"
        assert c["recIsTextBtn"] is False, f"{cid}: 推荐模型 is still a text link"
        assert c["testH"] == c["recH"], (
            f"{cid}: 测试 ({c['testH']}px) and 推荐模型 ({c['recH']}px) differ")


def test_executor_wording_follows_executor(settings_url_v1020):
    """2-5 (v10.44 3-3): the executor hint follows the agent's current
    executor — omp says oh-my-pi (a CLI executor), opencode says OpenCode.
    The subtitle no longer carries an executor suffix: it is just the role
    description, so the executor is named exactly once, on the hint's own
    line under the executor row (v10.23 3-2), not in the subtitle."""
    p, browser, page = _v1020_page(settings_url_v1020, 1150)
    try:
        res = page.evaluate(_MEASURE_V1020_JS)
    finally:
        browser.close(); p.stop()
    dev_b = res["cards"]["ag-card-developer-b"]
    assert dev_b["subtitle"] == "写代码", f"omp subtitle: {dev_b['subtitle']!r}"
    assert "oh-my-pi" not in (dev_b["subtitle"] or "")
    assert "oh-my-pi CLI" in (dev_b["execHint"] or ""), f"omp hint: {dev_b['execHint']!r}"
    # Opus ②-5: the subtitle no longer repeats the role name up front —
    # the role is already the card title.
    assert not (dev_b["subtitle"] or "").startswith("开发"), dev_b["subtitle"]
    mgr = res["cards"]["ag-card-manager"]
    assert mgr["subtitle"] == "拆需求/排优先级", mgr["subtitle"]
    dev_a = res["cards"]["ag-card-developer-a"]
    assert dev_a["subtitle"] == "写代码", f"opencode subtitle: {dev_a['subtitle']!r}"
    assert "OpenCode" not in (dev_a["subtitle"] or "")
    assert "OpenCode CLI" in (dev_a["execHint"] or ""), f"opencode hint: {dev_a['execHint']!r}"
    assert "oh-my-pi" not in (dev_a["subtitle"] or "")


def test_provider_mismatch_warns_on_the_card(settings_url_v1020):
    """Sonnet: when the model id's prefix names a different provider than
    the dropdown, the card says so — the call follows the prefix."""
    p, browser, page = _v1020_page(settings_url_v1020, 1150)
    try:
        res = page.evaluate(_MEASURE_V1020_JS)
    finally:
        browser.close(); p.stop()
    assert res["cards"]["ag-card-developer-a"]["warnVisible"], (
        "developer-a (deepseek dropdown, dashscope/ model) shows no warning")
    assert not res["cards"]["ag-card-manager"]["warnVisible"], (
        "manager (matching provider and prefix) must not warn")


def test_action_rows_align_at_card_bottom(settings_url_v1020):
    """2-6: cards in one row share a height and their bottom action rows
    pin to it — the '依次测试全部' rows line up even when the content
    above differs. (DOM order puts architect + developer-a in row 1 and
    developer-b + manager in row 2; developer-a carries the mismatch
    warning and an executor row, architect neither.)"""
    p, browser, page = _v1020_page(settings_url_v1020, 1150)
    try:
        res = page.evaluate(_MEASURE_V1020_JS)
    finally:
        browser.close(); p.stop()
    for first, second in (("ag-card-architect", "ag-card-developer-a"),
                          ("ag-card-developer-b", "ag-card-manager")):
        a, b = res["cards"][first], res["cards"][second]
        assert a["cardH"] == b["cardH"], f"{first} vs {second}: heights differ"
        assert abs(a["lastRowY"] - b["lastRowY"]) <= 1, (
            f"{first} vs {second}: action rows misaligned: "
            f"{a['lastRowY']} vs {b['lastRowY']}")


def test_label_column_is_one_width_and_unwrapped(settings_url_v1020):
    """2-8: every label in a card shares one width, and the longest label
    ('主模型（优先）') stays on one line."""
    p, browser, page = _v1020_page(settings_url_v1020, 1150)
    try:
        res = page.evaluate(_MEASURE_V1020_JS)
    finally:
        browser.close(); p.stop()
    for cid, c in res["cards"].items():
        assert len(set(c["labelWidths"])) == 1, f"{cid}: labels differ: {c['labelWidths']}"
        assert max(c["labelHeights"]) <= 24, f"{cid}: a label wraps: {c['labelHeights']}"


def test_nav_width_breakpoint_and_divider(settings_url_v1020):
    """2-4 + 2-7: the nav stays 172px (120px would clip '厂商与 API Key');
    the agent grid goes single-column at 1100px and two-column at 1150px;
    nav links are one size smaller; in embed mode the orphan divider is
    gone (v10.23 2-10 removed the lone left rule)."""
    p, browser, page = _v1020_page(settings_url_v1020, 1150)
    try:
        res = page.evaluate(_MEASURE_V1020_JS)
        assert res["nav"]["width"] == 172, f"nav width moved: {res['nav']['width']}px"
        assert res["nav"]["longestClipped"] is False, "'厂商与 API Key' is clipped"
        assert res["nav"]["linkSize"] == "12px", f"nav link size: {res['nav']['linkSize']}"
        assert res["grid"]["columns"] == 2, "1150px should still be two columns"
        page.set_viewport_size({"width": 1100, "height": 850})
        page.wait_for_timeout(300)
        cols = page.evaluate(
            "() => getComputedStyle(document.querySelector('#agents'))"
            ".gridTemplateColumns.split(' ').length")
        assert cols == 1, "1100px should collapse to one column"
        page.goto(f"{settings_url_v1020}/settings?token={TOKEN}&embed=1")
        page.wait_for_selector("#ag-card-developer-a", timeout=20000)
        page.wait_for_timeout(400)
        divider = page.evaluate(
            "() => getComputedStyle(document.querySelector('#sideNav')).borderLeftWidth")
        assert divider == "0px", f"embed nav divider should be gone (v10.23 2-10): {divider}"
    finally:
        browser.close(); p.stop()


# ---------------------------------------------------------------------------
# v10.49 (user screenshot at 990px): the severity disc and its text were not
# aligned. The disc was an inline box dropped onto the text baseline; rows with
# a disc sat lower than plain rows, and a half-pixel nudge left the "!" below
# the text's first line. Rows are now a mark column + text column, measured on
# the real page with the warning the screenshot shows (Manager/Reviewer from
# one vendor).
# ---------------------------------------------------------------------------

SAME_VENDOR_JS = """
() => {
  const rows = [...document.querySelectorAll('#checks li')];
  return rows.map(li => {
    const badge = li.querySelector('.check-badge');
    const liR = li.getBoundingClientRect();
    if (!badge) return {cls: li.className, h: liR.height, off: null};
    const bR = badge.getBoundingClientRect();
    // First text line box, skipping the badge glyph itself.
    const skip = n => (n.parentElement.closest('.check-badge')
                       || n.parentElement.closest('.check-mark'))
      ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT;
    const tw = document.createTreeWalker(li, NodeFilter.SHOW_TEXT, {acceptNode: skip});
    let text = null, line = null;
    while ((text = tw.nextNode())) {
      if (!text.textContent.trim()) continue;
      const range = document.createRange(); range.selectNodeContents(text);
      const rects = range.getClientRects();
      if (rects.length) { line = rects[0]; break; }
    }
    return {cls: li.className, h: liR.height,
            off: line ? (bR.top + bR.height / 2) - (line.top + line.height / 2) : null,
            text: text ? text.textContent : '',
            lineTop: line ? line.top - liR.top : null,
            badgeTop: bR.top - liR.top};
  });
}
"""


@pytest.fixture
def settings_url_same_vendor(tmp_path):
    """Manager and Reviewer on the same vendor — the warning in the screenshot."""
    import yaml

    from ai_dev_team.config_service import check

    cfg = tmp_path / "agents.yaml"
    data = yaml.safe_load((ROOT / "tests" / "fixtures" / "agents.yaml").read_text())
    data["agents"]["reviewer"]["model"] = data["agents"]["manager"]["model"]
    cfg.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    assert any("建议用不同厂商" in w for w in check(data)[1]), (
        "fixture must produce the vendor-independence warning")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, TOKEN))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_port}"
    finally:
        srv.shutdown()
        srv.server_close()


def test_check_badge_sits_on_the_first_text_line(settings_url_same_vendor):
    with sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 990, "height": 900})
        try:
            page.goto(f"{settings_url_same_vendor}/settings?token={TOKEN}")
            page.wait_for_selector("#checks li .check-badge", timeout=20000)
            page.wait_for_timeout(600)
            rows = page.evaluate(SAME_VENDOR_JS)
        finally:
            browser.close()
    badges = [r for r in rows if r["off"] is not None]
    assert badges, "no check row rendered a severity badge"
    # The OpenCode row carries a one-click action group, which legitimately makes
    # it taller; only plain rows must share one height.
    joint = [r for r in badges if "opencode.json" in r["text"]]
    shared = [r for r in badges if "opencode.json" not in r["text"]]
    assert any("建议用不同厂商" in r["text"] for r in badges), (
        "the same-vendor warning is missing from the rendered checks")
    for r in badges:
        assert abs(r["off"]) <= 1, (
            f"{r['cls']} row: badge centre is {r['off']:.2f}px off the first text line")
        # The disc starts level with the text line, not a line below it.
        assert r["badgeTop"] <= r["lineTop"] + 6, (
            f"{r['cls']} row: badge starts {r['badgeTop'] - r['lineTop']:.1f}px below the text")
    assert joint and shared, "expected both a plain row and the OpenCode action row"
    heights = {round(r["h"]) for r in shared}
    # The action buttons live in the text column, not under the badge.
    assert all(r["h"] > shared[0]["h"] for r in joint)
    # One line of text must stay one line high: a badge row may not grow because of
    # its mark (the old inline disc made every badge row taller than plain rows).
    assert max(heights) - min(heights) <= 2, f"badge rows differ in height: {sorted(heights)}"
    print("shared rows", [(r["h"], r["text"]) for r in shared])



def test_short_rows_do_not_stretch_to_the_tallest_row(settings_url):
    """v10.50 U-1: agent rows size to their own content.

    grid-auto-rows:1fr made every row as tall as the tallest row, so the
    manager/architect pair carried ~150px of dead space with its action
    button pinned far below. Cross-row equality is gone; cards inside one
    row still share a height and their action rows still line up.
    """
    with sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1200, "height": 900})
        try:
            page.goto(f"{settings_url}/settings?token={TOKEN}")
            page.wait_for_selector("#ag-card-manager", timeout=20000)
            m = page.evaluate("""() => {
              const h = id => document.getElementById(id).getBoundingClientRect().height;
              const lastRowY = id => {
                const rows = [...document.querySelectorAll('#' + id + ' .row')];
                return rows[rows.length - 1].getBoundingClientRect().top;
              };
              return {mgr: h('ag-card-manager'), arch: h('ag-card-architect'),
                      devA: h('ag-card-developer-a'),
                      mgrRow: lastRowY('ag-card-manager'),
                      archRow: lastRowY('ag-card-architect')};}""")
        finally:
            browser.close()
    assert abs(m["mgr"] - m["arch"]) <= 2, m        # row-mates still share a height
    assert abs(m["mgrRow"] - m["archRow"]) <= 1, m  # their action rows still align
    assert m["devA"] - m["mgr"] >= 60, (
        f"the short row still stretches to the tallest: developer {m['devA']}px "
        f"vs manager {m['mgr']}px")
