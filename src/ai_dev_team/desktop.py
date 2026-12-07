"""Desktop app entry point: the local page in its own native window, no browser.

Used by the packaged app (PyInstaller) on macOS, Windows and Linux, and by
``ai-dev-team desktop`` from a source install.

- Settings, database and model config live in the per-user app folder
  (macOS ~/Library/Application Support/AI Dev Team, Windows %APPDATA%\\AI Dev Team,
  Linux ~/.local/share/ai-dev-team); API keys stay in ~/.ai-dev-team/secrets.env.
- A first start seeds the model config from the free OpenRouter preset.
- A double-clicked app gets a minimal PATH, so the login shell's PATH and common tool
  folders are added to find opencode and git.
- If no native webview is available, the page opens in the default browser instead.
"""
from __future__ import annotations

import os
import platform
import subprocess
import sys
import threading
from pathlib import Path

APP_NAME = "AI Dev Team"
DEFAULT_PRESET = "openrouter-free"


def app_dir() -> Path:
    system = platform.system()
    if system == "Darwin":
        base = Path.home() / "Library" / "Application Support" / APP_NAME
    elif system == "Windows":
        base = Path(os.getenv("APPDATA", Path.home() / "AppData" / "Roaming")) / APP_NAME
    else:
        base = Path(os.getenv("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "ai-dev-team"
    return Path(os.getenv("AI_DEV_TEAM_APP_DIR", base))


def _login_shell_path() -> str:
    shell = os.getenv("SHELL") or ("/bin/zsh" if platform.system() == "Darwin" else "/bin/bash")
    try:
        out = subprocess.run([shell, "-lic", 'printf "\\n__AIDT_PATH__%s\\n" "$PATH"'],
                             check=False, capture_output=True, text=True, timeout=8).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    for line in reversed(out.splitlines()):
        if line.startswith("__AIDT_PATH__"):
            return line[len("__AIDT_PATH__"):]
    return ""


def fix_path() -> None:
    """Make tools from the user's shell (opencode, git, swift) visible to a GUI app."""
    parts = os.getenv("PATH", "").split(os.pathsep)
    extra: list[str] = []
    if platform.system() != "Windows":
        extra += _login_shell_path().split(os.pathsep)
        home = Path.home()
        extra += ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin",
                  str(home / ".opencode" / "bin"), str(home / ".local" / "bin"),
                  str(home / ".bun" / "bin"), str(home / ".npm-global" / "bin")]
    else:
        appdata = os.getenv("APPDATA", "")
        if appdata:
            extra.append(str(Path(appdata) / "npm"))
    seen = set()
    merged = []
    for p in parts + extra:
        if p and p not in seen:
            seen.add(p)
            merged.append(p)
    os.environ["PATH"] = os.pathsep.join(merged)


def _load_app_env(folder: Path) -> None:
    """Honour app.env written by the older macOS build script (PATH, OPENCODE_BIN)."""
    env = folder / "app.env"
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"')
        if k == "PATH":
            os.environ["PATH"] = os.pathsep.join([os.environ.get("PATH", ""), v])
        else:
            os.environ.setdefault(k, v)


def prepare_environment() -> Path:
    folder = app_dir()
    folder.mkdir(parents=True, exist_ok=True)
    _load_app_env(folder)
    fix_path()
    os.environ.setdefault("AI_DEV_TEAM_CONFIG", str(folder / "agents.yaml"))
    os.environ.setdefault("AI_DEV_TEAM_DB", str(folder / "ai-dev-team.sqlite3"))
    cfg = Path(os.environ["AI_DEV_TEAM_CONFIG"])
    if not cfg.exists():
        from importlib.resources import files
        src = files("ai_dev_team").joinpath("presets", f"{DEFAULT_PRESET}.yaml")
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    return folder


def _init_db() -> None:
    from .config import Settings
    from .db import Database
    from .repository import TaskRepository

    settings = Settings.load()
    settings.database_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        db = Database(settings.database_path)
        db.initialize()
        repo = TaskRepository(db)
        for agent in settings.registry().agents.values():
            repo.register_agent(agent.id, agent.role.value, agent.model)
    except Exception as exc:  # noqa: BLE001 - the page shows config problems itself
        print(f"init skipped: {exc}", file=sys.stderr)


#: Process-wide desktop-shell state. The macOS close veto (below) turns
#: every window close into a hide while the app lives in the menu bar, so
#: the real quit paths — the status menu's Quit entry and the page's own
#: shutdown request — set this flag first; destroy() routes through the
#: same close path and would otherwise veto itself.
_SHELL = {"quitting": False}


def _close_window() -> None:
    """Close the native window after the page asks the server to shut down.

    Browser mode has no pywebview window; there is nothing to close then.
    """
    _SHELL["quitting"] = True
    try:
        import webview  # pywebview
    except ImportError:
        return
    for window in list(getattr(webview, "windows", ())):
        try:
            window.destroy()
        except Exception as exc:  # noqa: BLE001 - the process is quitting anyway
            print(f"close window failed: {exc}", file=sys.stderr)


def _fuse_macos_titlebar(window) -> None:
    """Fuse the native macOS title bar into the page (质感 1, hiddenInset style).

    Runs on the GUI thread just before the window is shown (pywebview's
    before_show is a locking event, and window.native — the NSWindow — is
    already assigned by then). The window keeps its native traffic lights
    with their system hover glyphs and behaviour; the title bar becomes
    transparent, the title text hides, and the content view grows to the
    full window frame, so the buttons visually land on the clearance
    strip the rail reserves at its top (app.css .rail-topspace, revealed
    by app.js only inside this shell). Dragging keeps using the page's
    pywebview-drag-region areas, which pywebview injects for titled
    windows too.

    No new dependency: pywebview's macOS backend itself hard-requires
    pyobjc-framework-Cocoa, so AppKit is always importable where this
    runs. Best-effort throughout: an older pywebview without
    window.native, or any AppKit failure, leaves a standard titled
    window — native buttons included, just unfused.
    """
    try:
        import AppKit

        native = getattr(window, "native", None)
        if native is None:
            return
        try:
            full_size = AppKit.NSWindowStyleMaskFullSizeContentView
        except AttributeError:  # very old pyobjc naming
            full_size = 1 << 15
        try:
            title_hidden = AppKit.NSWindowTitleHidden
        except AttributeError:
            title_hidden = 1
        native.setStyleMask_(native.styleMask() | full_size)
        native.setTitlebarAppearsTransparent_(True)
        native.setTitleVisibility_(title_hidden)
    except Exception as exc:  # noqa: BLE001 - fusion must never block startup
        print(f"titlebar fusion skipped: {exc}", file=sys.stderr)


# ---------------------------------------------------------------------------
# macOS menu bar status item (v10.14): like other resident local tools, the
# app keeps an icon in the system menu bar while it runs. Clicking it opens
# a small status menu; closing the window hides it instead of quitting, and
# only the menu's Quit entry (or the page's own shutdown) ends the process.
# Everything here is Darwin-only and best-effort, on the same terms as the
# title bar fusion above: pyobjc ships with pywebview's macOS backend, and
# any failure just leaves a plain windowed app.
# ---------------------------------------------------------------------------

#: Acceptance statuses the page's status bar counts as waiting on the user
#: (app.js updateStatusBar: AWAITING_HUMAN / GAPS and not stale).
_WAITING_ACCEPTANCE = ("AWAITING_HUMAN", "GAPS")

#: Strong references for the status item objects; AppKit does not retain
#: a menu's delegate or an item's target for us.
_STATUS_ITEM_REFS: list = []
# The built _StatusTarget class, cached by _status_target_class() below.
# The cache must NOT share the factory's name: a module-level variable and
# a def of the same name collide — the def rebinds the global to the
# function itself, the factory's `is not None` guard then sees the function
# and returns it, and the real assignment never runs (v10.17: this shipped
# and the status item died on `'function' object has no attribute 'alloc'`).
_status_target_cls_cache = None


def _status_counts(config_path, db_path) -> tuple[int, int] | None:
    """(pending, running) for the status menu, with the status bar's own
    definitions — no second set of rules.

    pending: projects whose acceptance waits on the user, the exact
    filter updateStatusBar applies to /api/overview (board_service.
    overview, called here directly instead of over HTTP).
    running: roles + developers whose flow state says thinking, from the
    same flow_state /api/flow serves. The page scopes that count to the
    current project because its flow view is project-scoped; the menu
    bar has no current project, so it counts every project.
    None when the read fails; the menu then says so instead of lying.
    """
    try:
        from .board_service import overview
        from .flow import flow_state

        ov = overview(Path(config_path), Path(db_path) if db_path else None)
        pending = 0
        for proj in ov.get("projects") or []:
            acc = proj.get("acceptance") or {}
            if acc.get("status") in _WAITING_ACCEPTANCE and not acc.get("stale"):
                pending += 1
        state = flow_state(db_path, None)
        running = sum(1 for info in (state.get("roles") or {}).values()
                      if info.get("thinking"))
        running += sum(1 for dev in state.get("developers") or []
                       if dev.get("thinking"))
        return pending, running
    except Exception as exc:  # noqa: BLE001 - a broken read must not break the menu
        print(f"status counts unavailable: {exc}", file=sys.stderr)
        return None


def _status_todos(config_path, db_path) -> tuple[list, list] | None:
    """Projects waiting on someone, for the menu's todo rows (v10.20):
    ([(id, name)] waiting on the user, [(id, name)] waiting on Manager).
    Same filters as _status_counts and the status bar: user-waiting is
    AWAITING_HUMAN/GAPS and not stale; Manager-waiting is
    NEEDS_MANAGER_CHECK (the status bar's anyMgr check has no stale
    filter). None when the read fails."""
    try:
        from .board_service import overview

        ov = overview(Path(config_path), Path(db_path) if db_path else None)
        pending, manager = [], []
        for proj in ov.get("projects") or []:
            acc = proj.get("acceptance") or {}
            pid = proj.get("id") or ""
            name = proj.get("name") or pid
            if acc.get("status") in _WAITING_ACCEPTANCE and not acc.get("stale"):
                pending.append((pid, name))
            elif acc.get("status") == "NEEDS_MANAGER_CHECK":
                manager.append((pid, name))
        return pending, manager
    except Exception as exc:  # noqa: BLE001 - a broken read must not break the menu
        print(f"status todos unavailable: {exc}", file=sys.stderr)
        return None


def _status_line(pending: int, running: int, manager_projects=()) -> str:
    """The menu's status line, phrased like the status bar: a count only
    appears when it is non-zero, and both zero reads as idle.

    Manager-waiting projects are listed too, with names — the status bar
    already calls them out ("待 Manager 验收") while the menu used to
    hide them entirely (v10.20). They never count toward the icon badge:
    the badge is the pending count only, set in menuNeedsUpdate_."""
    parts = []
    if pending:
        parts.append(f"待你处理 {pending}")
    names = [n for _, n in (manager_projects or [])]
    if names:
        shown = names if len(names) <= 3 else names[:2]
        suffix = "…" if len(names) > 3 else ""
        parts.append(f"待 Manager 验收 {len(names)}（{'、'.join(shown)}{suffix}）")
    if running:
        parts.append(f"运行中 {running}")
    return " · ".join(parts) if parts else "空闲"


def _veto_close(window) -> bool | None:
    """closing-event handler: while the app lives in the menu bar, a
    window close (red light, Cmd+W, even Cmd+Q — pywebview's app
    delegate consults the same event) hides the window instead of
    quitting. Returning False is pywebview's veto: cocoa's
    windowShouldClose_ honours it. Real quits set _SHELL["quitting"]
    first and pass through.
    """
    if _SHELL["quitting"]:
        return None
    try:
        window.hide()
    except Exception as exc:  # noqa: BLE001 - hide is best-effort, the veto is not
        print(f"hide on close failed: {exc}", file=sys.stderr)
    return False


def _status_icon_image(AppKit):
    """Template glyph for the status item: the app icon's motif — three
    nodes joined into a triangle — drawn monochrome so macOS tints it
    for the light and dark menu bar. Drawn at runtime; no new asset
    file to package, and nothing like the full colour icon shrunk down.
    """
    image = AppKit.NSImage.alloc().initWithSize_((18.0, 18.0))
    image.lockFocus()
    try:
        AppKit.NSColor.blackColor().set()
        centers = [(9.0, 13.4), (4.5, 4.7), (13.5, 4.7)]  # top, lower-left, lower-right
        lines = AppKit.NSBezierPath.bezierPath()
        lines.moveToPoint_(centers[0])
        lines.lineToPoint_(centers[1])
        lines.lineToPoint_(centers[2])
        lines.closePath()
        lines.setLineWidth_(1.4)
        lines.stroke()
        radius = 2.7
        for x, y in centers:
            AppKit.NSBezierPath.bezierPathWithOvalInRect_(
                ((x - radius, y - radius), (2 * radius, 2 * radius))).fill()
    finally:
        image.unlockFocus()
    image.setTemplate_(True)
    return image


def _status_target_class():
    """The NSObject subclass behind the status menu (target + delegate),
    built once. Its methods are Objective-C selectors; every one swallows
    its own errors, because an exception escaping into AppKit's event
    loop would take the whole shell down with it.
    """
    global _status_target_cls_cache
    if _status_target_cls_cache is not None:
        return _status_target_cls_cache
    import Foundation

    class _StatusTarget(Foundation.NSObject):
        def showWindow_(self, sender):
            try:
                self._window.show()
            except Exception:  # noqa: BLE001, S110
                pass

        def quitApp_(self, sender):
            _SHELL["quitting"] = True
            try:
                self._window.destroy()
            except Exception:  # noqa: BLE001, S110
                pass

        def openIssues_(self, sender):
            # A menu todo row: show the window on the issues queue, where
            # both user-pending and Manager-waiting projects sit with
            # their actions. showTab switches in place (no reload); if
            # the page has not defined it yet, fall back to the ?view=
            # deep link. The project id rides on the item for a future
            # per-project focus; the queue itself is the destination.
            #
            # The navigation runs on a background thread, never on the
            # calling thread. pywebview 6.2.1's cocoa evaluate_js blocks
            # its caller on a semaphore that only the main thread's run
            # loop can release (the WKWebView completion handler runs
            # there), and AppKit delivers menu actions on the main
            # thread — so calling evaluate_js here deadlocked the whole
            # app the first time a todo row was clicked (v10.20: the
            # window froze solid on "待验收"/"Manager 验收"). show()
            # is async and evaluate_js marshals itself to the main
            # thread, so from a worker thread both are safe; the menu
            # action itself returns at once and the menu closes.
            def _navigate():
                try:
                    window = self._window
                    window.show()
                    window.evaluate_js(
                        "(function(){"
                        "if(typeof showTab==='function'){showTab('issues');return;}"
                        "var u=new URL(location.href);"
                        "u.searchParams.set('view','issues');"
                        "location.href=u.toString();})()")
                except Exception:  # noqa: BLE001, S110
                    pass

            threading.Thread(target=_navigate, daemon=True).start()

        def _rebuild_todos(self, menu, todos):
            # Todo rows live right under the status line and are rebuilt
            # on every open (v10.20): the waiting set changes between
            # opens, and stale rows would send the user to settled work.
            # No todos at all means no rows — not an empty placeholder.
            for item in getattr(self, "_todo_items", []):
                try:
                    menu.removeItem_(item)
                except Exception:  # noqa: BLE001, S110
                    pass
            self._todo_items = []
            if not todos:
                return
            pending, manager = todos
            rows = ([("待验收 · " + name, pid) for pid, name in pending]
                    + [("Manager 验收 · " + name, pid) for pid, name in manager])
            try:
                import AppKit
            except Exception:  # noqa: BLE001
                return
            for i, (title, pid) in enumerate(rows):
                try:
                    item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                        title, "openIssues:", "")
                    item.setTarget_(self)
                    item.setRepresentedObject_(pid)
                    menu.insertItem_atIndex_(item, 1 + i)
                    self._todo_items.append(item)
                except Exception:  # noqa: BLE001, S110
                    pass

        def menuNeedsUpdate_(self, menu):
            # The menu refreshes its numbers each time it opens (the
            # NSMenuDelegate hook) — no polling anywhere.
            try:
                counts = self._provider()
            except Exception:  # noqa: BLE001
                counts = None
            try:
                todos = self._todos_provider() if self._todos_provider else None
            except Exception:  # noqa: BLE001
                todos = None
            try:
                if counts is None:
                    self._status_item.setTitle_("状态读取失败")
                    badge = ""
                    mgr = ()
                else:
                    pending, running = counts
                    mgr = todos[1] if todos else ()
                    self._status_item.setTitle_(_status_line(pending, running, mgr))
                    badge = f" {pending}" if pending else ""
                self._button.setTitle_(badge)
                self._rebuild_todos(menu, todos)
            except Exception:  # noqa: BLE001, S110
                pass

    _status_target_cls_cache = _StatusTarget
    return _StatusTarget


def _install_macos_status_item(window, provider, todos_provider=None) -> bool:
    """Create the menu bar status item; True when it is up.

    Called from before_show like the title bar fusion: the GUI thread,
    with NSApplication already running. provider() returns
    (pending, running) or None; todos_provider() returns
    (pending, manager) project lists or None (v10.20 todo rows — omit it
    and the menu simply has no rows, as before). Any failure — no AppKit,
    no status bar, an AppKit error — is logged in one line and the app
    runs without the icon; it must never block startup.
    """
    try:
        import AppKit

        target = _status_target_class().alloc().init()
        target._window = window
        target._provider = provider
        target._todos_provider = todos_provider
        target._todo_items = []

        menu = AppKit.NSMenu.alloc().init()
        menu.setDelegate_(target)
        status_entry = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            APP_NAME, None, "")
        status_entry.setEnabled_(False)
        menu.addItem_(status_entry)
        target._status_item = status_entry
        menu.addItem_(AppKit.NSMenuItem.separatorItem())
        open_entry = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            f"打开 {APP_NAME}", "showWindow:", "")
        open_entry.setTarget_(target)
        menu.addItem_(open_entry)
        menu.addItem_(AppKit.NSMenuItem.separatorItem())
        quit_entry = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            f"退出 {APP_NAME}", "quitApp:", "")
        quit_entry.setTarget_(target)
        menu.addItem_(quit_entry)

        item = AppKit.NSStatusBar.systemStatusBar().statusItemWithLength_(
            AppKit.NSVariableStatusItemLength)
        item.setMenu_(menu)
        button = item.button()
        button.setImage_(_status_icon_image(AppKit))
        button.setToolTip_(APP_NAME)
        leading = getattr(AppKit, "NSImageLeading", None)
        if leading is not None:  # icon left of the count, on newer AppKit
            button.setImagePosition_(leading)
        target._button = button
        _STATUS_ITEM_REFS.append((item, menu, target))
        return True
    except Exception as exc:  # noqa: BLE001 - the icon must never block startup
        print(f"status item skipped: {exc}", file=sys.stderr)
        return False


def _open_window(url: str, status_provider=None, todos_provider=None) -> bool:
    """Show the page in a native window; False when no webview backend works.

    The window is a normal titled window. On macOS its title bar is fused
    into the page just before it is shown (see _fuse_macos_titlebar), so
    the traffic lights stay the system's own — the page never draws window
    controls itself. Dragging relies on the pywebview-drag-region CSS
    class (rail top strip, brand, status bar), so easy_drag stays off —
    the app is full of text and controls that must not start a drag.
    macOS also gets the menu bar status item, and with it the close veto
    that keeps the app resident when its window is closed.
    """
    try:
        import webview  # pywebview
    except ImportError:
        return False
    try:
        window = webview.create_window(APP_NAME, url, width=1280, height=860,
                                       min_size=(900, 600))
        if platform.system() == "Darwin":
            # pywebview dispatches event handlers by parameter name
            # (webview/event.py): the backends fire before_show/closing
            # with no arguments of their own, and a handler receives the
            # window only when its parameter is literally named "window".
            # Any other name gets the handler called with zero arguments
            # and a TypeError pywebview merely logs — v10.14's status
            # item lambda named its parameter "w" and never ran on a real
            # Mac. Keep the name "window" on every handler here.
            window.events.before_show += _fuse_macos_titlebar
            if status_provider is not None:
                window.events.closing += _veto_close
                window.events.before_show += (
                    lambda window: _install_macos_status_item(
                        window, status_provider, todos_provider))
        webview.start()
        return True
    except Exception as exc:  # noqa: BLE001 - no GUI backend on this machine
        print(f"native window unavailable ({exc}); using the browser", file=sys.stderr)
        return False


def _run_module(argv: list[str]) -> int:
    """The packaged app has no separate Python: background jobs re-launch the app itself as
    `<app> -m ai_dev_team <command>` (job runner) or `<app> -m ai_dev_team.review_worker`
    (reviewer process), mirroring `python -m`."""
    module, rest = (argv[0], argv[1:]) if argv else ("", [])
    if module == "ai_dev_team":
        prepare_environment()
        from .cli import app
        app(args=rest, prog_name="ai-dev-team")
        return 0
    if module == "ai_dev_team.review_worker":
        prepare_environment()
        from . import review_worker
        sys.argv = ["ai_dev_team.review_worker", *rest]
        return review_worker.main()
    print(f"{APP_NAME}: unsupported module {module!r}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    from .obs import setup_logging

    setup_logging()
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["-m"]:
        return _run_module(argv[1:])
    if argv and argv[0] not in ("--smoke", "--browser"):
        # Packaged app used as a CLI: `AI Dev Team.exe status`, etc.
        prepare_environment()
        from .cli import app
        app(args=argv, prog_name="ai-dev-team")
        return 0

    prepare_environment()
    _init_db()
    from .config import Settings
    from .settings_server import start_server, stop_server

    settings = Settings.load()
    server, url, jobs = start_server(settings.config_path, port=8765,
                                     db_path=settings.database_path,
                                     on_shutdown=_close_window)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # R4: one OS notification whenever something new starts waiting on
        # the user (plan draft or overall acceptance). Best-effort only.
        from .db import Database
        from .notify import PendingNotifier
        from .repository import TaskRepository

        PendingNotifier(TaskRepository(Database(settings.database_path))).start()
    except Exception as exc:  # noqa: BLE001 - notifications must never block startup
        print(f"notifier unavailable: {exc}", file=sys.stderr)

    if argv and argv[0] == "--smoke":
        # Packaging check: the server answers and the heavy imports resolve.
        import urllib.request

        import litellm  # noqa: F401
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # skip proxies
        with direct.open(url, timeout=10) as r:
            ok = r.status == 200
        stop_server(server, jobs)
        # A windowed Windows build has no stdout, so the result also goes to a file.
        result = "smoke ok" if ok else "smoke FAILED"
        (app_dir() / "smoke.txt").write_text(result, encoding="utf-8")
        print(result)
        return 0 if ok else 1

    shown = False if (argv and argv[0] == "--browser") else _open_window(
        url, status_provider=lambda: _status_counts(settings.config_path,
                                                    settings.database_path),
        todos_provider=lambda: _status_todos(settings.config_path,
                                             settings.database_path))
    if not shown:
        import webbrowser
        print(f"{APP_NAME}: {url}\nCtrl+C to stop.", flush=True)
        webbrowser.open(url)
        try:
            thread.join()
        except KeyboardInterrupt:
            pass
    stop_server(server, jobs)
    return 0


if __name__ == "__main__":
    sys.exit(main())
