"""v10.44: settings group (Fable P1 2-1, 2-2, 2-3, 2-4, 2-5, 2-7, 2-8,
3-2, 3-3, 3-4, 3-5, 3-6, 3-7, 3-8).

Same browser convention as tests/test_v1043.py: real Chromium if
available, installed Chrome next, skip (not fail) when neither exists.

The 2-2/2-3 tests use a separate server whose fixture adds a local
vendor local9 (api_base http://127.0.0.1:9, never reachable) used by
developer-a: its router card is probed on load, the failed probe puts
a warn row in the check list and renders the setup steps.
"""
import shutil
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright

from ai_dev_team.db import Database
from ai_dev_team.repository import TaskRepository
from ai_dev_team.settings_server import make_handler

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "v1044-test"


def _launch(p):
    try:
        return p.chromium.launch(headless=True)
    except Exception:  # noqa: BLE001 - try the installed Chrome next
        try:
            return p.chromium.launch(channel="chrome", headless=True)
        except Exception as exc:  # noqa: BLE001 - no browser on this machine
            pytest.skip(f"Chrome/Chromium unavailable: {exc}")


def _server(base, fixture=None):
    base.mkdir(parents=True, exist_ok=True)
    cfg = base / "agents.yaml"
    if fixture is None:
        shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)
    else:
        cfg.write_text(fixture, encoding="utf-8")
    db = Database(base / "ui.sqlite3")
    db.initialize()
    TaskRepository(db).create_project("p1", "Demo", str(base / "repo"))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, TOKEN, db.path))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def _local9_fixture():
    text = (ROOT / "tests" / "fixtures" / "agents.yaml").read_text(encoding="utf-8")
    text = text.replace(
        "providers:\n  deepseek:",
        "providers:\n  local9:\n    api_key_env: LOCAL9_API_KEY\n"
        "    api_base: http://127.0.0.1:9\n  deepseek:")
    text = text.replace(
        "  developer-a:\n    role: DEVELOPER\n    provider: deepseek\n"
        "    model: deepseek/deepseek-flash",
        "  developer-a:\n    role: DEVELOPER\n    provider: local9\n"
        "    model: local9/test-model")
    return text


def _open_settings(tmp_path, fixture=None, width=1400):
    srv, url = _server(tmp_path, fixture)
    pw = sync_playwright().start()
    browser = _launch(pw)
    page = browser.new_page(viewport={"width": width, "height": 900})
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(f"{url}/settings?token={TOKEN}")
    page.wait_for_selector("#agents .card", timeout=20000)
    return srv, pw, browser, page, errors


def _close(srv, pw, browser):
    browser.close()
    pw.stop()
    srv.shutdown()
    srv.server_close()


def test_check_actions_in_header(tmp_path):
    """2-1: the checks card title holds only the heading; the two page
    actions live in the header and do not collide on a narrow window."""
    srv, pw, browser, page, errors = _open_settings(tmp_path / "h", width=700)
    try:
        assert page.locator("#checkbox .title button").count() == 0
        assert page.locator("#checkbox .title b").inner_text() == "检查结果"
        assert page.locator("header #previewDiff").count() == 1
        assert page.locator("header #restoreBackup").count() == 1
        assert page.evaluate("() => document.getElementById('saveState')") is None
        page.evaluate("() => { saveState('test-x', 'hint'); }")
        assert page.locator("#saveStateTop").inner_text() == "test-x"
        # A fresh config has no backup, so the button is hidden: unhide
        # it before measuring, otherwise it has no box at all.
        page.evaluate(
            "() => { document.getElementById('restoreBackup').hidden = false; }")
        boxes = page.evaluate("""() => {
          const a = document.getElementById('previewDiff').getBoundingClientRect();
          const b = document.getElementById('restoreBackup').getBoundingClientRect();
          return {a: [a.left, a.top, a.right, a.bottom],
                  b: [b.left, b.top, b.right, b.bottom]}; }""")
        a, b = boxes["a"], boxes["b"]
        assert a[2] <= 700 and b[2] <= 700, boxes
        assert not (a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]), boxes
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_check_badges_and_contrast(tmp_path):
    """2-2: severity is a badge disc, and the warn row clears 4.5:1 in
    both light and dark themes."""
    srv, pw, browser, page, errors = _open_settings(
        tmp_path / "badge", fixture=_local9_fixture())
    try:
        page.wait_for_selector("#checks li.warn", timeout=20000)
        badge = page.evaluate("""() => {
          const li = document.querySelector('#checks li.warn');
          const b = li.querySelector('.check-badge.warn');
          return b ? b.textContent : null; }""")
        assert badge == "!", badge
        err_badge = page.evaluate("""() => {
          const li = document.querySelector('#checks li.err');
          const b = li && li.querySelector('.check-badge.err');
          return b ? b.textContent : null; }""")
        assert err_badge == "✕", err_badge
        # v10.49: check rows paint nothing of their own (the white band was the
        # defect), so the contrast that matters is the row text against the panel
        # behind it — not against the row's own transparent background.
        ratio = page.evaluate("""() => {
          const li = document.querySelector('#checks li.warn');
          const bg = getComputedStyle(document.getElementById('checkbox'))
            .backgroundColor;
          const lum = (rgb) => {
            const [r, g, b] = rgb.match(/[\\d.]+/g).map(Number)
              .map(v => { v /= 255; return v <= 0.03928 ? v / 12.92
                : Math.pow((v + 0.055) / 1.055, 2.4); });
            return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
          const l1 = lum(getComputedStyle(li).color), l2 = lum(bg);
          return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05); }""")
        assert ratio >= 4.5, ratio
        page.evaluate(
            "() => document.documentElement.setAttribute('data-theme', 'dark')")
        ratio_dark = page.evaluate("""() => {
          const li = document.querySelector('#checks li.warn');
          const bg = getComputedStyle(document.getElementById('checkbox'))
            .backgroundColor;
          const lum = (rgb) => {
            const [r, g, b] = rgb.match(/[\\d.]+/g).map(Number)
              .map(v => { v /= 255; return v <= 0.03928 ? v / 12.92
                : Math.pow((v + 0.055) / 1.055, 2.4); });
            return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
          const l1 = lum(getComputedStyle(li).color), l2 = lum(bg);
          return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05); }""")
        assert ratio_dark >= 4.5, ratio_dark
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_router_steps_no_api_key_step(tmp_path):
    """2-3: no API Key step (it duplicated the Key row below), and the
    steps read at the same size as the key-value facts."""
    srv, pw, browser, page, errors = _open_settings(
        tmp_path / "steps", fixture=_local9_fixture())
    try:
        page.wait_for_selector(".router-steps li", timeout=20000)
        steps = page.evaluate(
            "() => [...document.querySelectorAll('.router-steps li')]"
            ".map(li => li.textContent)")
        assert len(steps) == 2, steps
        assert not any("填写 API Key" in s for s in steps), steps
        sizes = page.evaluate("""() => ({
          step: getComputedStyle(document.querySelector('.router-steps li')).fontSize,
          kv: getComputedStyle(document.querySelector('.kv .mono')).fontSize})""")
        assert sizes["step"] == sizes["kv"] == "12px", sizes
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_row_margin_and_right_edges(tmp_path):
    """2-4: the .row margin shorthand no longer zeroes the .ctrl-note
    offset, and the name input / provider dropdown / model input share
    one right edge."""
    srv, pw, browser, page, errors = _open_settings(tmp_path / "row")
    try:
        margin = page.evaluate(
            "() => getComputedStyle(document.querySelector('.row.ctrl-note'))"
            ".marginLeft")
        assert margin == "100px", margin
        rights = page.evaluate("""() => {
          const card = document.querySelector('#ag-card-manager');
          const namein = card.querySelector('.namein').getBoundingClientRect();
          const sel = [...card.querySelectorAll('.row > select')][0].getBoundingClientRect();
          const model = card.querySelector('input.model').getBoundingClientRect();
          return [namein.right, sel.right, model.right]; }""")
        assert max(rights) - min(rights) <= 1, rights
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_section_desc_width(tmp_path):
    """2-5: section descriptions wrap at 800px, not 600px."""
    srv, pw, browser, page, errors = _open_settings(tmp_path / "desc")
    try:
        assert page.evaluate(
            "() => getComputedStyle(document.querySelector('.sec-desc')).maxWidth"
            ) == "800px"
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_model_input_font_size(tmp_path):
    """2-7: model inputs and fallback textareas read at text-sm."""
    srv, pw, browser, page, errors = _open_settings(tmp_path / "font")
    try:
        sizes = page.evaluate("""() => ({
          model: getComputedStyle(document.querySelector('input.model')).fontSize,
          ta: getComputedStyle(document.querySelector('#agents textarea')).fontSize})""")
        assert sizes == {"model": "12px", "ta": "12px"}, sizes
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_role_icons_on_agent_cards(tmp_path):
    """2-8: every agent card title carries its coloured role icon."""
    srv, pw, browser, page, errors = _open_settings(tmp_path / "icon")
    try:
        icons = page.evaluate("""() => [...document.querySelectorAll('#agents .card .title')]
          .map(t => { const ic = t.querySelector('.role-ic');
            return ic ? {cls: ic.className,
                         bg: getComputedStyle(ic).backgroundColor} : null; })""")
        assert len(icons) == 5, icons
        assert [i["cls"] for i in icons] == [
            "role-ic manager", "role-ic architect", "role-ic developer",
            "role-ic developer", "role-ic reviewer"], icons
        assert all(i["bg"] != "rgba(0, 0, 0, 0)" for i in icons), icons
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_adddev_stretches(tmp_path):
    """The add-Developer slot still stretches to its row height like a card,
    but reads as a ghost slot (v10.50 U-7): dashed outline on a transparent
    fill, not a solid panel whose only content is one centred line."""
    srv, pw, browser, page, errors = _open_settings(tmp_path / "add")
    try:
        m = page.evaluate("""() => {
          const add = document.querySelector('#agents > .adddev');
          const card = document.querySelector('#ag-card-reviewer');
          const cs = getComputedStyle(add), cc = getComputedStyle(card);
          return {addH: add.getBoundingClientRect().height,
                  cardH: card.getBoundingClientRect().height,
                  borderStyle: cs.borderTopStyle,
                  bg: cs.backgroundColor, cardBg: cc.backgroundColor}; }""")
        assert abs(m["addH"] - m["cardH"]) <= 2, m
        assert m["borderStyle"] == "dashed", m
        assert m["bg"] == "rgba(0, 0, 0, 0)", m
        assert m["bg"] != m["cardBg"], m
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_subtitle_single_executor_line(tmp_path):
    """3-3: the subtitle is just the role description; the executor note
    appears exactly once, on its own line."""
    srv, pw, browser, page, errors = _open_settings(tmp_path / "sub")
    try:
        sub = page.evaluate("""() => {
          const card = document.querySelector('#ag-card-developer-a');
          const title = card.querySelector('.title + .hint').textContent;
          const blurb = '通过 OpenCode CLI 在 worktree 里执行';
          const count = card.textContent.split(blurb).length - 1;
          return {title, count}; }""")
        assert "（经" not in sub["title"] and "OpenCode" not in sub["title"], sub
        assert sub["count"] == 1, sub
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_static_markers():
    """Static markers: executorSuffix is gone (3-3), the role-icon set
    and the defaults grid exist in the sources."""
    js = (ROOT / "src" / "ai_dev_team" / "settings.js").read_text(encoding="utf-8")
    css = (ROOT / "src" / "ai_dev_team" / "settings.css").read_text(encoding="utf-8")
    assert "executorSuffix" not in js
    assert "function roleIcon(role, letter)" in js and "ROLE_ICONS" in js
    assert ".defaults-grid" in css and ".def-item" in css
    assert ".check-badge" in css and "margin-block: 8px" in css


def test_defaults_grid(tmp_path):
    """3-4: run parameters form a 2-column grid of label + 90px inputs;
    at 700px the labels and inputs still do not overlap."""
    srv, pw, browser, page, errors = _open_settings(tmp_path / "def", width=700)
    try:
        count = page.locator("#defaults .def-item").count()
        assert count == 4, count
        assert page.locator("#defaults .defaults-grid").count() == 1
        overlap = page.evaluate("""() => [...document.querySelectorAll('#defaults .def-item')]
          .map(d => { const l = d.querySelector('label').getBoundingClientRect();
            const i = d.querySelector('input').getBoundingClientRect();
            return l.right <= i.left + 1; })""")
        assert all(overlap), overlap
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_executor_heading_and_textarea(tmp_path):
    """3-5: executor headings read larger, blocks breathe, and the
    mapping textareas do not resize."""
    srv, pw, browser, page, errors = _open_settings(tmp_path / "exec")
    try:
        m = page.evaluate("""() => {
          const heads = [...document.querySelectorAll('.exec-head b')];
          const second = document.querySelectorAll('.exec-block')[1];
          const cs = getComputedStyle(second);
          const ta = document.querySelector('.exec-block textarea');
          return {size: getComputedStyle(heads[0]).fontSize,
                  margin: cs.marginTop, pad: cs.paddingTop,
                  resize: getComputedStyle(ta).resize}; }""")
        assert m["size"] == "15px", m
        assert m["margin"] == "12px" and m["pad"] == "4px", m
        assert m["resize"] == "none", m
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_provider_hint_below_row(tmp_path):
    """3-6: the long Key-storage hint sits below the add-vendor row, and
    the vendors table's fourth column is headed 操作."""
    srv, pw, browser, page, errors = _open_settings(tmp_path / "prov")
    try:
        hint = page.evaluate("""() => {
          const row = document.getElementById('newProvider').closest('.row');
          const hint = [...document.querySelectorAll('.hint')]
            .find(h => h.textContent.includes('Key 只保存在本机'));
          return {inRow: row.contains(hint),
                  below: hint.previousElementSibling === row,
                  th4: document.querySelector('#providers')
                    ?.closest('.card').querySelector('thead th:nth-child(4)')
                    .textContent}; }""")
        assert hint["inRow"] is False and hint["below"] is True, hint
        assert hint["th4"] == "操作", hint
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_details_chevron(tmp_path):
    """3-7: the two disclosure summaries use an SVG chevron, not the
    native triangle, and it rotates open."""
    srv, pw, browser, page, errors = _open_settings(tmp_path / "chev")
    try:
        assert page.locator("details.adv > summary .chev svg").count() == 1
        assert page.locator("details.hint > summary .chev svg").count() == 1
        assert page.locator("#diffWrap > summary .chev").count() == 0
        marker = page.evaluate(
            "() => getComputedStyle(document.querySelector('details.adv > summary'),"
            " '::marker').content")
        assert marker == "none", marker
        page.click("details.adv > summary")
        page.wait_for_selector("details.adv[open]", timeout=5000)
        rotated = page.evaluate(
            "() => getComputedStyle(document.querySelector('details.adv .chev'))"
            ".transform")
        assert rotated != "none", rotated
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_about_version_not_mono(tmp_path):
    """3-8: the version line reads in body type; the paths stay mono."""
    srv, pw, browser, page, errors = _open_settings(tmp_path / "about")
    try:
        page.wait_for_selector("#aboutCard .row", timeout=20000)
        fonts = page.evaluate("""() => {
          const rows = [...document.querySelectorAll('#aboutCard .row')];
          return rows.slice(0, 2).map(r =>
            getComputedStyle(r.querySelector('span')).fontFamily); }""")
        assert len(fonts) == 2, fonts
        assert "monospace" not in fonts[0].lower()
        assert "monospace" in fonts[1].lower()
        assert not errors
    finally:
        _close(srv, pw, browser)
