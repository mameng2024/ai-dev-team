"""Usage-log table layout (v10.20): separate cost column, model ellipsis,
task prefix stripped, sticky header, right-aligned numbers, quiet success
rows with a view hint on failures, load-more centred on the visible area,
role icons.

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

from ai_dev_team.db import Database
from ai_dev_team.domain import TaskSpec
from ai_dev_team.repository import TaskRepository
from ai_dev_team.settings_server import make_handler

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "test-token-123"
LONG_MODEL = "deepseek/deepseek-chat-with-a-very-long-suffix-to-force-ellipsis"


def _launch(p):
    try:
        return p.chromium.launch(headless=True)
    except Exception:  # noqa: BLE001 - try the installed Chrome next
        try:
            return p.chromium.launch(channel="chrome", headless=True)
        except Exception as exc:  # noqa: BLE001 - no browser on this machine
            pytest.skip(f"Chrome/Chromium unavailable: {exc}")


def _server(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    cfg = tmp_path / "agents.yaml"
    shutil.copy(ROOT / "tests" / "fixtures" / "agents.yaml", cfg)
    db = Database(tmp_path / "ui.sqlite3")
    db.initialize()
    repo = TaskRepository(db)
    repo_path = tmp_path / "repo"
    repo_path.mkdir(exist_ok=True)
    (repo_path / ".git").mkdir(exist_ok=True)
    repo.create_project("aidt-demo", "Demo", str(repo_path))
    repo.create_task(TaskSpec(id="aidt-demo:T1", project_id="aidt-demo", title="T1",
                             description="x", acceptance_criteria=["ok"]))
    repo.start_run("run-1", "run", project_id="aidt-demo", label="seed")
    repo.add_run_tasks("run-1", ["aidt-demo:T1"])
    repo.finish_run("run-1", "succeeded", 0)
    # 35 calls, newest last: 32 metered/unmetered OK, one FAILED, one
    # planning call (no task), one with a long model id. The first page
    # shows 30, so "load more" appears and every special row is visible.
    for i in range(32):
        repo.record_call(role="developer-a" if i % 2 else "manager", kind="llm",
                         model="deepseek/deepseek-chat", status="OK",
                         project_id="aidt-demo", task_id="aidt-demo:T1",
                         input_text="in", output_text="out " * 10,
                         input_tokens=0 if i == 31 else 1200,
                         output_tokens=0 if i == 31 else 300,
                         duration_ms=800)
    repo.record_call(role="reviewer", kind="llm", model="deepseek/deepseek-chat",
                     status="FAILED", project_id="aidt-demo", task_id="aidt-demo:T1",
                     input_text="in", output_text="boom",
                     input_tokens=100, output_tokens=50, duration_ms=1200)
    repo.record_call(role="manager", kind="llm", model="deepseek/deepseek-chat",
                     status="OK", project_id="aidt-demo", task_id=None,
                     input_text="plan", output_text="planned",
                     input_tokens=500, output_tokens=100, duration_ms=400)
    repo.record_call(role="developer-a", kind="llm", model=LONG_MODEL, status="OK",
                     project_id="aidt-demo", task_id="aidt-demo:T1",
                     input_text="in", output_text="out " * 10,
                     input_tokens=1200, output_tokens=300, duration_ms=800,
                     cache_read_tokens=600)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, TOKEN, db.path))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


@pytest.fixture
def calls_url(tmp_path):
    srv, url = _server(tmp_path / "calls")
    try:
        yield url
    finally:
        srv.shutdown()
        srv.server_close()


_MEASURE_JS = """
() => {
  const out = {headers: [], rows: [], more: null, card: {}};
  out.headers = [...document.querySelectorAll('#pane-calls thead th')].map(th => th.textContent.trim());
  const card = document.querySelector('#pane-calls .table-card');
  out.card = {top: Math.round(card.getBoundingClientRect().top),
              scrollH: card.scrollHeight, clientH: card.clientHeight};
  for (const tr of document.querySelectorAll('#calls tr')) {
    const tds = [...tr.querySelectorAll('td')];
    if (!tds.length) continue;
    const modelTd = tds[2];
    out.rows.push({
      roleIcon: !!tds[1].querySelector('.role-ic'),
      roleIconCls: tds[1].querySelector('.role-ic')?.className || '',
      modelText: modelTd.textContent,
      modelClipped: modelTd.scrollWidth > modelTd.clientWidth,
      modelEllipsis: getComputedStyle(modelTd).textOverflow,
      modelTitle: modelTd.getAttribute('title'),
      taskText: tds[3].textContent,
      statusText: tds[4].textContent,
      tokensText: tds[5].textContent,
      tokensAlign: getComputedStyle(tds[5]).textAlign,
      tokensNum: getComputedStyle(tds[5]).fontVariantNumeric,
      costText: tds[6].textContent,
      costAlign: getComputedStyle(tds[6]).textAlign,
      durAlign: getComputedStyle(tds[7]).textAlign,
      hasViewHint: !!tds[8].querySelector('.call-view-hint'),
      hasCallOk: !!tds[4].querySelector('.call-ok'),
      hasCapsule: !!tds[4].querySelector('.st'),
    });
  }
  const more = document.querySelector('#callsMore button');
  if (more) {
    const r = more.getBoundingClientRect();
    const cr = card.getBoundingClientRect();
    out.more = {cx: Math.round(r.left + r.width / 2), cardCx: Math.round(cr.left + cr.width / 2)};
  }
  return out;
}
"""


def _open(calls_url):
    p = sync_playwright().start()
    browser = _launch(p)
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    page.goto(f"{calls_url}/dashboard?token={TOKEN}")
    page.wait_for_function(
        "document.querySelectorAll('#calls tr').length > 0", timeout=20000)
    page.wait_for_timeout(400)
    return p, browser, page


def test_calls_table_columns(calls_url):
    """3-1: nine columns with a separate cost column; the model id
    ellipsises (full id on hover); the task shows 'T1', not 'aidt-demo:T1';
    tokens carry no cost suffix any more."""
    p, browser, page = _open(calls_url)
    try:
        res = page.evaluate(_MEASURE_JS)
    finally:
        browser.close(); p.stop()
    assert res["headers"] == ["时间", "角色", "模型", "任务", "状态",
                              "令牌 入 / 出", "金额", "耗时", "输出开头"], res["headers"]
    assert len(res["rows"]) == 30, "first page shows 30 of 35 calls"
    long_row = next(r for r in res["rows"] if r["modelTitle"] == LONG_MODEL)
    assert long_row["modelClipped"], "long model id is not truncated"
    # (textContent stays whole — the ellipsis is visual, via CSS.)
    assert long_row["modelEllipsis"] == "ellipsis", (
        f"model cell has no ellipsis style: {long_row['modelEllipsis']!r}")
    assert long_row["taskText"] == "T1", f"task prefix not stripped: {long_row['taskText']!r}"
    assert "缓存 50%" in long_row["tokensText"], long_row["tokensText"]
    assert "$" not in long_row["tokensText"], "cost leaked back into the tokens cell"
    assert long_row["costText"].startswith("$"), f"cost cell: {long_row['costText']!r}"
    planning = next(r for r in res["rows"] if r["taskText"] == "（规划/验收）")
    assert planning["tokensText"].startswith("500 / 100")
    unmetered = next(r for r in res["rows"] if r["tokensText"] == "—")
    assert unmetered["costText"] == "—", "unmetered row must not show $0.0000"


def test_calls_header_sticks_inside_the_card(calls_url):
    """3-2: scrolling the calls table keeps the header pinned to the top
    of the card's scroll area (just inside its padding), at any scroll
    offset."""
    p, browser, page = _open(calls_url)
    try:
        pos = page.evaluate("""() => {
          const card = document.querySelector('#pane-calls .table-card');
          const th = document.querySelector('#pane-calls thead th');
          const cs = getComputedStyle(card);
          const stickTop = card.getBoundingClientRect().top
            + parseFloat(cs.paddingTop) + parseFloat(cs.borderTopWidth);
          const out = {stickTop: Math.round(stickTop), tops: []};
          for (const y of [100, 300]) {
            card.scrollTop = y;
            out.tops.push(Math.round(th.getBoundingClientRect().top));
          }
          return out;
        }""")
    finally:
        browser.close(); p.stop()
    for top in pos["tops"]:
        assert abs(top - pos["stickTop"]) <= 1, (
            f"header not pinned: th {top} vs scroll-area top {pos['stickTop']}")
    assert pos["tops"][0] == pos["tops"][1], "header moved while scrolling"


def test_number_columns_right_aligned(calls_url):
    """3-3: tokens / cost / duration are right-aligned tabular figures."""
    p, browser, page = _open(calls_url)
    try:
        res = page.evaluate(_MEASURE_JS)
    finally:
        browser.close(); p.stop()
    for r in res["rows"]:
        assert r["tokensAlign"] == "right", f"tokens not right-aligned: {r['tokensAlign']}"
        assert r["costAlign"] == "right", f"cost not right-aligned: {r['costAlign']}"
        assert r["durAlign"] == "right", f"duration not right-aligned: {r['durAlign']}"
        assert "tabular-nums" in r["tokensNum"], f"tokens not tabular: {r['tokensNum']}"


def test_success_rows_quiet_and_failed_rows_hinted(calls_url):
    """3-4: success is a small green dot + grey text (no capsule);
    failures keep the red capsule and gain a 'click to view' hint."""
    p, browser, page = _open(calls_url)
    try:
        res = page.evaluate(_MEASURE_JS)
    finally:
        browser.close(); p.stop()
    ok_row = next(r for r in res["rows"] if r["statusText"] == "成功")
    assert ok_row["hasCallOk"], "success row has no quiet dot"
    assert not ok_row["hasCapsule"], "success row still renders a capsule"
    failed_row = next(r for r in res["rows"] if r["statusText"] == "失败")
    assert failed_row["hasCapsule"], "failed row lost its red capsule"
    assert failed_row["hasViewHint"], "failed row has no click hint"


def test_load_more_centred_on_visible_area(calls_url):
    """3-5: 'load more' centres on the card's visible width, not on the
    whole (overflowing) table width."""
    p, browser, page = _open(calls_url)
    try:
        res = page.evaluate(_MEASURE_JS)
    finally:
        browser.close(); p.stop()
    assert res["more"] is not None, "load-more button missing with 35 calls"
    assert abs(res["more"]["cx"] - res["more"]["cardCx"]) <= 10, (
        f"load-more off-centre: button {res['more']['cx']} vs card {res['more']['cardCx']}")


def test_role_icons_present(calls_url):
    """3-6: every role cell carries the small coloured role icon."""
    p, browser, page = _open(calls_url)
    try:
        res = page.evaluate(_MEASURE_JS)
    finally:
        browser.close(); p.stop()
    assert res["rows"], "no call rows rendered"
    for r in res["rows"]:
        assert r["roleIcon"], f"role cell has no icon: {r['roleIconCls']!r}"
    dev_row = next(r for r in res["rows"] if "developer" in r["roleIconCls"])
    assert "developer" in dev_row["roleIconCls"]
    mgr_row = next(r for r in res["rows"] if "manager" in r["roleIconCls"])
    assert "manager" in mgr_row["roleIconCls"]
