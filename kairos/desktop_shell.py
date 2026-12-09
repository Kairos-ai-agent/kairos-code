"""The desktop window: one real window, plus a tray icon that owns its life.

Why this module exists
----------------------
The app used to open as a Chromium ``--app=`` window started by the launcher
(``--shell app``). That looks like a desktop app but is not one: the page has
no handle on its window, so the close button really *closes*, there is no tray
icon to come back to, and quitting means hunting down a process. The requested
behaviour (user feedback) is the desktop-app one:

  1. the window's close button puts the app in the notification area — it does
     not quit, and the session (chat tasks, MCP servers, the local server)
     keeps running;
  2. the tray icon brings it back on double-click (and via its menu);
  3. only "Quit" in the tray menu ends the process.

Everything here is best-effort and returns ``False`` on any failure, so the
launcher can fall back to the browser-window path on a machine where WebView2
or the tray is unavailable. The UI must never be the thing that fails.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Optional

DEFAULT_TITLE = "Kairos Code"
#: Same as the old ``--window-size=1440,900``: the size the layout is tuned for.
#: Wide enough that the workbench docks next to the chat instead of covering it
#: (see WORKBENCH_DOCK_MIN_WIDTH in web/src/styles/theme.ts).
DEFAULT_SIZE = (1440, 900)
MIN_SIZE = (1024, 660)


# --------------------------------------------------------------------------- #
# logging
# --------------------------------------------------------------------------- #
_log_lock = threading.Lock()
#: Fallback channel for the shell log's *own* failures. `logging` is configured
#: with raiseExceptions=False by default, so it can report a problem without
#: being able to raise one — which is exactly what a diagnostics aid needs.
_logger = logging.getLogger("kairos.desktop_shell")


def _log(path: Optional[Path], message: str) -> None:
    """Append one line to the shell log.

    A windowed EXE has no console, so "the window never appeared" is otherwise
    unattributable. Deliberately never raises: a diagnostics aid must not be
    able to break startup (a locked or read-only log file is not a reason to
    refuse to open a window).
    """
    if not path:
        return
    try:
        with _log_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(f"[{stamp}] {message}\n")
    except OSError as exc:
        _logger.warning("shell log %s is not writable (%r); message lost: %s",
                        path, exc, message)


# --------------------------------------------------------------------------- #
# DPI
# --------------------------------------------------------------------------- #
def enable_dpi_awareness(log: Optional[Path] = None) -> None:
    """Opt into per-monitor DPI before any window exists.

    Without it Windows treats the process as DPI-unaware and bitmap-stretches
    the entire window on a scaled display: the UI and every icon in it come out
    soft. This must run before the first window is created, which is why the
    launcher calls it as early as possible.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes

        # PROCESS_PER_MONITOR_DPI_AWARE (Windows 8.1+). Best match for WebView2.
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception as exc:
        # Pre-8.1 Windows has no shcore; fall through to the older API.
        _log(log, f"per-monitor DPI awareness unavailable ({exc!r}); trying the legacy call")
    try:
        import ctypes

        ctypes.windll.user32.SetProcessDPIAware()
    except Exception as exc:  # pragma: no cover - platform dependent
        _log(log, f"dpi awareness unavailable: {exc!r}")


# --------------------------------------------------------------------------- #
# window geometry persistence
# --------------------------------------------------------------------------- #
def _load_state(path: Optional[Path]) -> dict:
    if not path:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(path: Optional[Path], window, log: Optional[Path]) -> None:
    """Remember size/position so reopening lands where the user left it."""
    if not path:
        return
    try:
        state = {
            "width": int(window.width),
            "height": int(window.height),
            "x": int(window.x) if window.x is not None else None,
            "y": int(window.y) if window.y is not None else None,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state), encoding="utf-8")
    except Exception as exc:
        _log(log, f"could not persist window state: {exc!r}")


# --------------------------------------------------------------------------- #
# tray icon bitmap
# --------------------------------------------------------------------------- #
def _tray_image(icon_path: Optional[Path], log: Optional[Path]):
    """The tray bitmap: the app's own mark, or a drawn stand-in."""
    try:
        from PIL import Image

        if icon_path and Path(icon_path).is_file():
            img = Image.open(icon_path).convert("RGBA")
            # Windows scales the tray icon itself; hand it a 64px source so a
            # 200% display does not upscale a 16px frame.
            if img.size[0] > 64:
                # Pillow >= 10 moved the resampling constants; keep both spellings
                # working across installed versions.
                resample = getattr(Image, "Resampling", Image).LANCZOS
                img = img.resize((64, 64), resample)
            return img
    except Exception as exc:
        _log(log, f"tray icon unavailable ({exc!r}); drawing a fallback")

    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((2, 2, 61, 61), fill=(23, 23, 23, 255))
    draw.line((22, 20, 22, 44), fill=(255, 255, 255, 255), width=6)
    draw.line((22, 32, 40, 20), fill=(255, 255, 255, 255), width=6)
    draw.line((22, 32, 40, 44), fill=(255, 255, 255, 255), width=6)
    return img


def _system_is_chinese() -> bool:
    """Is the OS UI in Chinese?

    ``locale.getdefaultlocale`` is deprecated in 3.11 and gone in 3.13, and on
    Windows it reports the *ANSI code page's* locale rather than the UI
    language anyway (a Chinese Windows frequently answers ``en``). The
    user's UI language is the one thing the tray menu should match, so ask
    Windows directly.
    """
    if sys.platform == "win32":
        try:
            import ctypes

            # LANGID: low byte is the primary language id; 0x04 is Chinese.
            langid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            return (int(langid) & 0xFF) == 0x04
        except Exception as exc:
            _logger.debug("GetUserDefaultUILanguage failed: %r", exc)
    for candidate in (
        os.environ.get("LANG"),
        os.environ.get("LC_ALL"),
        os.environ.get("LANGUAGE"),
    ):
        if candidate:
            return candidate.lower().startswith("zh")
    try:
        import locale

        name = locale.getlocale()[0] or ""
        return name.lower().startswith("zh")
    except Exception:
        return False


def _strings() -> dict:
    """Tray menu labels, in the language the OS is in.

    The launcher has no i18n layer (that lives in the web bundle), and a tray
    menu is two words, so the system language is the right source here.
    """
    if _system_is_chinese():
        return {"show": "显示窗口", "quit": "退出",
                "hint": "Kairos Code 已最小化到托盘，双击图标可重新打开"}
    return {"show": "Show window", "quit": "Quit",
            "hint": "Kairos Code is still running — double-click the tray icon"}


# --------------------------------------------------------------------------- #
# main entry point
# --------------------------------------------------------------------------- #
def _wait_until_serving(url: str, timeout: float, log: Optional[Path]) -> bool:
    """Poll ``/api/health`` until the local server answers.

    Opening the window first would paint the browser's "can't reach this page"
    error and leave it there — the window is a WebView, it does not retry.
    """
    deadline = time.time() + timeout
    health = url.rstrip("/") + "/api/health"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(health, timeout=1.0) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.35)
    _log(log, f"server did not answer {health} within {timeout}s")
    return False


def run_desktop_window(
    url: str,
    *,
    title: str = DEFAULT_TITLE,
    icon_path: Optional[Path] = None,
    state_path: Optional[Path] = None,
    log_path: Optional[Path] = None,
    ready_timeout: float = 180.0,
) -> bool:
    """Open the app in a WebView2 window with a tray icon.

    Returns True when the window ran (i.e. the user closed it via the tray),
    False when the shell could not be created at all — the caller then falls
    back to a plain browser window.
    """
    try:
        import webview
    except Exception as exc:
        _log(log_path, f"pywebview unavailable: {exc!r}")
        return False
    try:
        from pystray import Icon, Menu, MenuItem
    except Exception as exc:
        _log(log_path, f"pystray unavailable: {exc!r}")
        return False

    if not _wait_until_serving(url, ready_timeout, log_path):
        # Not fatal: show the window anyway, the user can hit reload. A window
        # with a visible error beats no window at all.
        _log(log_path, "proceeding without a healthy server")

    state = _load_state(state_path)
    width = int(state.get("width") or DEFAULT_SIZE[0])
    height = int(state.get("height") or DEFAULT_SIZE[1])
    x = state.get("x")
    y = state.get("y")

    try:
        window = webview.create_window(
            title,
            url,
            width=width,
            height=height,
            x=x,
            y=y,
            min_size=MIN_SIZE,
            text_select=True,
        )
    except Exception as exc:
        _log(log_path, f"create_window failed: {exc!r}")
        return False
    if window is None:  # pragma: no cover - stubs model a None return
        _log(log_path, "create_window returned no window")
        return False

    labels = _strings()
    quitting = threading.Event()
    hinted = threading.Event()
    tray_ref: dict = {}

    def on_closing() -> bool:
        """Close button → hide. The process only ends from the tray.

        When there is no tray icon the hide would strand the user, so the close
        is allowed through instead: an app that quits is annoying, an app that
        vanishes with no way back is broken.
        """
        _save_state(state_path, window, log_path)
        if quitting.is_set():
            return True
        if tray_ref.get("icon") is None:
            _log(log_path, "no tray icon; letting the close quit the app")
            return True
        try:
            window.hide()
        except Exception as exc:
            _log(log_path, f"hide failed, closing instead: {exc!r}")
            return True
        if not hinted.is_set():
            hinted.set()
            try:
                tray_ref["icon"].notify(labels["hint"], title)
            except Exception as exc:
                # Balloon tips are best-effort: Windows lets the user switch
                # them off entirely, and a silent failure here would look like
                # "the app vanished with no hint at all".
                _log(log_path, f"tray notification failed: {exc!r}")
        return False

    def show_window(icon=None, item=None) -> None:
        try:
            window.show()
        except Exception as exc:
            _log(log_path, f"show failed: {exc!r}")

    def quit_app(icon=None, item=None) -> None:
        quitting.set()
        _save_state(state_path, window, log_path)
        icon = tray_ref.get("icon")
        if icon is not None:
            try:
                icon.stop()
            except Exception as exc:
                _log(log_path, f"tray stop failed during quit: {exc!r}")
        try:
            window.destroy()
        except Exception as exc:
            _log(log_path, f"destroy failed: {exc!r}")

    window.events.closing += on_closing

    # Build the tray before the window, synchronously: if there is no tray,
    # "close" must stay a real close (hiding a window with no way back is a
    # trap), and that decision has to be made *before* the user can click X.
    tray = None
    try:
        tray = Icon(
            "kairos-code",
            _tray_image(icon_path, log_path),
            title,
            menu=Menu(
                MenuItem(labels["show"], show_window, default=True),
                Menu.SEPARATOR,
                MenuItem(labels["quit"], quit_app),
            ),
        )
        tray_ref["icon"] = tray
    except Exception as exc:
        _log(log_path, f"tray icon unavailable ({exc!r}); close will quit")

    if tray is not None:
        def _run_tray() -> None:
            try:
                tray.run()
            except Exception as exc:
                # The icon exists but never showed: the window can still be
                # reached through the taskbar, so this is a degradation, not a
                # failure. Log it and keep the app usable.
                _log(log_path, f"tray loop failed: {exc!r}")

        threading.Thread(target=_run_tray, name="kairos-tray", daemon=True).start()

    started = False
    try:
        _log(log_path, f"opening window {url}")
        webview.start(gui="edgechromium", debug=False)
        started = True
    except Exception as exc:
        _log(log_path, f"webview.start failed: {exc!r}")
        started = False
    finally:
        quitting.set()
        if tray is not None:
            try:
                tray.stop()
            except Exception as exc:
                # The process is leaving anyway; log it so a tray icon that
                # lingers after quit can be diagnosed instead of guessed at.
                _log(log_path, f"tray stop failed while closing: {exc!r}")
    _log(log_path, "window closed")
    return started


def resolve_icon(frontend_dist: Optional[Path]) -> Optional[Path]:
    """Find the app mark inside the bundled web assets, if there is one."""
    candidates = []
    if frontend_dist:
        candidates.append(Path(frontend_dist) / "branding" / "favicon.png")
        candidates.append(Path(frontend_dist) / "branding" / "favicon.ico")
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        candidates.append(Path(bundle) / "web" / "dist" / "branding" / "favicon.png")
    for path in candidates:
        try:
            if path.is_file():
                return path
        except Exception:
            continue
    return None
