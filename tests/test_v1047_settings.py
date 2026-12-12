"""v10.47, settings page (Fable 3-1, 3-2, 3-3, 3-4).

3-1  Run-parameter labels are a fixed 160px with the inputs left-aligned;
     the two columns sit 32px apart; under 640px the grid is one column.
3-2  Check rows are plain text on white, divided by fine lines; severity
     lives only in the badge disc; the row text is body ink.
3-3  Check rows group by severity: all red (err) rows before all yellow
     (warn) rows.
3-4  A router-down row's body text reads like any other row; only
     "→ 查看" is a link.

Helpers are copied from tests/test_v1044_settings.py per repo convention
(each test file carries its own _server/_launch/_open_*). The 3-2/3-3/3-4
tests use the local9 fixture there: a local vendor (api_base
http://127.0.0.1:9, never reachable) used by developer-a, whose failed
probe puts a warn row in the check list.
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
TOKEN = "test-token"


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


def test_defaults_labels_fixed_width(tmp_path):
    """3-1: every run-parameter label is 160px wide with its 90px input
    left-aligned 8px after it; the two columns sit 32px apart."""
    srv, pw, browser, page, errors = _open_settings(tmp_path / "defs")
    try:
        page.wait_for_selector(".defaults-grid .def-item", timeout=20000)
        m = page.evaluate("""() => {
          const items = [...document.querySelectorAll('.defaults-grid .def-item')];
          const r = e => { const b = e.getBoundingClientRect();
            return {left: Math.round(b.left), right: Math.round(b.right),
                    top: Math.round(b.top), bottom: Math.round(b.bottom)}; };
          return items.map(it => {
            const lab = it.querySelector('label'), inp = it.querySelector('input');
            const l = r(lab), i = r(inp);
            return {labelW: l.right - l.left, inputOff: i.left - l.left}; }); }""")
        assert len(m) == 4, m
        for row in m:
            assert row["labelW"] == 160, m
            assert row["inputOff"] == 168, m  # 160px label + 8px gap
        gap = page.evaluate("""() => {
          const items = [...document.querySelectorAll('.defaults-grid .def-item')];
          const a = items[0].getBoundingClientRect(), b = items[1].getBoundingClientRect();
          return Math.round(b.left - a.right); }""")
        assert gap == 32, gap
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_defaults_grid_single_column_when_narrow(tmp_path):
    """3-1: under 640px the parameter grid drops to one column so label +
    input never overflow."""
    srv, pw, browser, page, errors = _open_settings(tmp_path / "defs-narrow",
                                                    width=600)
    try:
        page.wait_for_selector(".defaults-grid .def-item", timeout=20000)
        m = page.evaluate("""() => {
          const items = [...document.querySelectorAll('.defaults-grid .def-item')];
          return items.map(it => { const b = it.getBoundingClientRect();
            return {left: Math.round(b.left), top: Math.round(b.top),
                    bottom: Math.round(b.bottom)}; }); }""")
        assert len(m) == 4, m
        assert len({row["left"] for row in m}) == 1, m
        for i in range(len(m) - 1):
            assert m[i + 1]["top"] > m[i]["bottom"], m
        assert not errors
    finally:
        _close(srv, pw, browser)


def _open_local9_checks(tmp_path, name):
    srv, pw, browser, page, errors = _open_settings(
        tmp_path / name, fixture=_local9_fixture())
    # The anchor row appears only after the router probe fails, which is
    # after validation has rendered the warnings — so it proves the list
    # has settled.
    page.wait_for_selector("#checks li.warn a", timeout=30000)
    return srv, pw, browser, page, errors


def test_check_rows_are_plain_text_with_badge_severity(tmp_path):
    """3-2: check rows are ink text on white with a fine divider between
    them; severity lives only in the badge disc."""
    srv, pw, browser, page, errors = _open_local9_checks(tmp_path, "rows")
    try:
        m = page.evaluate("""() => {
          const probe = (prop, c) => { const s = document.createElement('span');
            s.style[prop] = c; document.body.appendChild(s);
            const v = getComputedStyle(s)[prop]; s.remove(); return v; };
          const err = document.querySelector('#checks li.err');
          const warn = document.querySelector('#checks li.warn');
          const rows = [...document.querySelectorAll('#checks li')];
          const ce = getComputedStyle(err), cw = getComputedStyle(warn);
          const be = getComputedStyle(err.querySelector('.check-badge.err'));
          const bw = getComputedStyle(warn.querySelector('.check-badge.warn'));
          return {errColor: ce.color, errBg: ce.backgroundColor,
                  warnColor: cw.color, warnBg: cw.backgroundColor,
                  ink: probe('color', 'var(--ink)'),
                  card: probe('backgroundColor', 'var(--card)'),
                  surface2: probe('backgroundColor', 'var(--surface-2)'),
                  panelBg: getComputedStyle(
                    document.getElementById('checkbox')).backgroundColor,
                  errDisc: be.backgroundColor,
                  warnDisc: bw.backgroundColor,
                  errRed: probe('color', 'var(--err)'),
                  secondBorder: rows.length > 1
                    ? getComputedStyle(rows[1]).borderTopWidth : null,
                  n: rows.length}; }""")
        assert m["errColor"] == m["ink"], m
        assert m["warnColor"] == m["ink"], m
        # v10.49 (user screenshot): the rows paint nothing, so they show the
        # section panel behind them instead of a lighter white band.
        assert m["errBg"] == "rgba(0, 0, 0, 0)", m
        assert m["warnBg"] == "rgba(0, 0, 0, 0)", m
        assert m["panelBg"] == m["surface2"], m
        assert m["panelBg"] != m["card"], m
        assert m["errDisc"] == m["errRed"], m
        assert m["warnDisc"] == "rgb(138, 82, 0)", m  # #8a5200 disc kept
        assert m["secondBorder"] == "1px", m
        # Dark mode: the warn row's colour override follows the text to ink.
        page.evaluate(
            "() => document.documentElement.setAttribute('data-theme', 'dark')")
        dark = page.evaluate("""() => {
          const warn = document.querySelector('#checks li.warn');
          const probe = c => { const s = document.createElement('span');
            s.style.color = c; document.body.appendChild(s);
            const v = getComputedStyle(s).color; s.remove(); return v; };
          return {warnColor: getComputedStyle(warn).color,
                  ink: probe('var(--ink)')}; }""")
        assert dark["warnColor"] == dark["ink"], dark
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_checks_grouped_red_before_yellow(tmp_path):
    """3-3: all err rows come before all warn rows — a plain warning can
    no longer sit above warnings promoted to error severity, and the
    router-down warn row no longer trails the list after the reds."""
    srv, pw, browser, page, errors = _open_local9_checks(tmp_path, "order")
    try:
        classes = page.evaluate(
            "() => [...document.querySelectorAll('#checks li')]"
            ".map(e => e.className)")
        assert classes, classes
        assert set(classes) <= {"err", "warn", "ok"}, classes
        errs = classes.count("err")
        warns = classes.count("warn")
        assert errs >= 1 and warns >= 2, classes  # non-vacuous: both kinds
        assert classes == ["err"] * errs + ["warn"] * warns, classes
        assert not errors
    finally:
        _close(srv, pw, browser)


def test_router_down_row_links_only_view(tmp_path):
    """3-4: the router-down row's body text reads like any other row;
    only "→ 查看" is a link."""
    srv, pw, browser, page, errors = _open_local9_checks(tmp_path, "anchor")
    try:
        m = page.evaluate("""() => {
          const probe = c => { const s = document.createElement('span');
            s.style.color = c; document.body.appendChild(s);
            const v = getComputedStyle(s).color; s.remove(); return v; };
          const li = [...document.querySelectorAll('#checks li')]
            .find(e => e.querySelector('a'));
          const a = li.querySelector('a');
          // v10.49: the badge sits in its own mark column, so the body text is the
          // text column's own text nodes.
          const body = [...(li.querySelector('.check-text') || li).childNodes]
            .filter(n => n.nodeType === Node.TEXT_NODE)
            .map(n => n.textContent).join('').trim();
          return {linkText: a.textContent, linkHref: a.getAttribute('href'),
                  body, liColor: getComputedStyle(li).color,
                  linkColor: getComputedStyle(a).color,
                  ink: probe('var(--ink)'),
                  accent: probe('var(--accent)')}; }""")
        assert m["linkText"] == "→ 查看", m
        assert m["linkHref"] == "#router-card-local9", m
        assert m["body"] == "local9 未连接", m
        assert not m["body"].endswith("→ 查看"), m
        assert m["liColor"] == m["ink"], m
        assert m["linkColor"] == m["accent"], m
        assert m["liColor"] != m["accent"], m
        assert not errors
    finally:
        _close(srv, pw, browser)
