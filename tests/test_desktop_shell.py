"""The desktop window's contract: close minimises, only the tray quits.

The native shell (``kairos/desktop_shell.py``) is what makes the app behave
like a desktop app instead of a browser page:

  * the window's close button hides the window — the local server, the chat
    tasks and the MCP servers keep running;
  * the tray icon brings it back (double click / menu) and owns the Quit item;
  * nothing else is allowed to end the process.

These tests drive ``run_desktop_window`` against a fake ``webview`` /
``pystray`` so the wiring is asserted without a real GUI, plus a couple of
source-level checks for the parts that only exist in the launcher.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import kairos.desktop_shell as ds  # noqa: E402


# --------------------------------------------------------------------------- #
# fakes
# --------------------------------------------------------------------------- #
class _Event:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, fn):
        self.handlers.append(fn)
        return self

    def fire(self):
        """Return True when any handler asked to cancel (pywebview semantics)."""
        return any(fn() is False for fn in self.handlers)


class _Events:
    def __init__(self):
        self.closing = _Event()


class _FakeWindow:
    def __init__(self, kwargs):
        self.kwargs = kwargs
        self.width = kwargs.get("width")
        self.height = kwargs.get("height")
        self.x = kwargs.get("x")
        self.y = kwargs.get("y")
        self.events = _Events()
        self.calls = []

    def hide(self):
        self.calls.append("hide")

    def show(self):
        self.calls.append("show")

    def destroy(self):
        self.calls.append("destroy")


class _FakeWebview:
    def __init__(self):
        self.created = []
        self.started = []
        self.window = None
        #: Called from inside start(), i.e. while the window is "alive". The
        #: real start() blocks until the window is closed, so anything a user
        #: does to the window belongs in here.
        self.during_start = None

    def create_window(self, *args, **kwargs):
        self.window = _FakeWindow(kwargs)
        self.created.append((args, kwargs))
        return self.window

    def start(self, **kwargs):
        self.started.append(kwargs)
        if self.during_start:
            self.during_start()
        return None


class _FakeMenuItem:
    def __init__(self, text, action=None, default=False):
        self.text = text
        self.action = action
        self.default = default


class _FakeMenu:
    SEPARATOR = "---"

    def __init__(self, *items):
        self.items = items


class _FakeIcon:
    instances = []

    def __init__(self, name, image, title, menu=None):
        self.name = name
        self.title = title
        self.menu = menu
        self.stopped = False
        self.notified = []
        _FakeIcon.instances.append(self)

    def run(self):
        return None

    def stop(self):
        self.stopped = True

    def notify(self, message, title):
        self.notified.append((title, message))


class _FakePystray:
    Icon = _FakeIcon
    Menu = _FakeMenu
    MenuItem = _FakeMenuItem


def _install(monkeypatch):
    """Wire the fakes in and make the health poll succeed immediately."""
    fake_webview = _FakeWebview()
    fake_pystray = _FakePystray()
    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    monkeypatch.setitem(sys.modules, "pystray", fake_pystray)
    monkeypatch.setattr(ds, "_wait_until_serving", lambda url, timeout, log: True)
    _FakeIcon.instances = []
    return fake_webview, fake_pystray


# --------------------------------------------------------------------------- #
# the close button
# --------------------------------------------------------------------------- #
def test_close_hides_the_window_and_cancels_the_close(monkeypatch, tmp_path):
    fake_webview, _ = _install(monkeypatch)
    seen = {}

    def user_clicks_x():
        window = fake_webview.window
        assert window.events.closing.handlers, "no closing handler was registered"
        seen["cancelled"] = window.events.closing.fire()

    fake_webview.during_start = user_clicks_x

    assert ds.run_desktop_window(
        "http://127.0.0.1:9", state_path=tmp_path / "window.json",
        log_path=tmp_path / "shell.log",
    ) is True

    assert seen["cancelled"] is True, (
        "the close was allowed through — the app would quit instead of "
        "minimising to the tray"
    )
    assert fake_webview.window.calls == ["hide"], "the window was not hidden"


def test_close_quits_when_there_is_no_tray_to_come_back_from(monkeypatch, tmp_path):
    """A window hidden with no tray icon can never be reopened."""
    fake_webview, _ = _install(monkeypatch)

    class _BrokenIcon(_FakeIcon):
        def __init__(self, *a, **kw):
            raise RuntimeError("no notification area")

    monkeypatch.setattr(_FakePystray, "Icon", _BrokenIcon)
    seen = {}

    def user_clicks_x():
        seen["cancelled"] = fake_webview.window.events.closing.fire()

    fake_webview.during_start = user_clicks_x
    ds.run_desktop_window("http://127.0.0.1:9", state_path=tmp_path / "window.json",
                          log_path=tmp_path / "shell.log")

    assert seen["cancelled"] is False, "the window was hidden with no way back"
    assert "hide" not in fake_webview.window.calls


def test_quit_from_the_tray_really_closes(monkeypatch, tmp_path):
    fake_webview, _ = _install(monkeypatch)
    seen = {}

    def user_quits():
        icon = _FakeIcon.instances[-1]
        quit_item = [i for i in icon.menu.items
                     if isinstance(i, _FakeMenuItem) and i.text == ds._strings()["quit"]]
        assert quit_item, "the tray menu has no Quit item"
        quit_item[0].action()
        seen["cancelled"] = fake_webview.window.events.closing.fire()

    fake_webview.during_start = user_quits
    ds.run_desktop_window("http://127.0.0.1:9", state_path=tmp_path / "window.json",
                          log_path=tmp_path / "shell.log")

    window = fake_webview.window
    icon = _FakeIcon.instances[-1]
    assert "destroy" in window.calls, "Quit did not destroy the window"
    assert icon.stopped, "Quit left the tray icon behind"
    # Once quitting, a close must NOT be cancelled again.
    assert seen["cancelled"] is False


def test_the_tray_icon_can_bring_the_window_back(monkeypatch, tmp_path):
    fake_webview, _ = _install(monkeypatch)

    def user_double_clicks_the_tray():
        icon = _FakeIcon.instances[-1]
        show_item = [i for i in icon.menu.items
                     if isinstance(i, _FakeMenuItem) and i.text == ds._strings()["show"]]
        assert show_item, "the tray menu has no Show item"
        assert show_item[0].default is True, "double-clicking the tray must restore"
        show_item[0].action()

    fake_webview.during_start = user_double_clicks_the_tray
    ds.run_desktop_window("http://127.0.0.1:9", state_path=tmp_path / "window.json",
                          log_path=tmp_path / "shell.log")

    assert "show" in fake_webview.window.calls


def test_the_window_remembers_its_geometry(monkeypatch, tmp_path):
    fake_webview, _ = _install(monkeypatch)
    state = tmp_path / "window.json"

    def resize_then_close():
        window = fake_webview.window
        window.width, window.height, window.x, window.y = 1100, 700, 40, 60
        window.events.closing.fire()

    fake_webview.during_start = resize_then_close
    ds.run_desktop_window("http://127.0.0.1:9", state_path=state,
                          log_path=tmp_path / "shell.log")

    assert state.is_file(), "the window geometry was not persisted"
    saved = __import__("json").loads(state.read_text(encoding="utf-8"))
    assert (saved["width"], saved["height"]) == (1100, 700)

    fake_webview2, _ = _install(monkeypatch)
    ds.run_desktop_window("http://127.0.0.1:9", state_path=state,
                          log_path=tmp_path / "shell.log")
    kwargs = fake_webview2.created[0][1]
    assert (kwargs["width"], kwargs["height"]) == (1100, 700), (
        "reopening ignored the saved size"
    )


# --------------------------------------------------------------------------- #
# degradation
# --------------------------------------------------------------------------- #
def test_without_pywebview_it_reports_failure_instead_of_raising(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "webview", None)  # import webview -> ImportError
    assert ds.run_desktop_window(
        "http://127.0.0.1:9", log_path=tmp_path / "shell.log",
    ) is False


def test_resolve_icon_finds_the_bundled_mark(tmp_path):
    branding = tmp_path / "branding"
    branding.mkdir()
    (branding / "favicon.png").write_bytes(b"png")
    assert ds.resolve_icon(tmp_path) == branding / "favicon.png"
    assert ds.resolve_icon(None) is None or ds.resolve_icon(None).is_file()


# --------------------------------------------------------------------------- #
# launcher wiring
# --------------------------------------------------------------------------- #
def test_the_native_window_is_the_default_shell():
    text = (ROOT / "kairos_code_launcher.py").read_text(encoding="utf-8")
    assert 'choices=("window", "app", "browser"), default="window"' in text, (
        "the native window (with the tray) must stay the default"
    )


def test_the_window_shell_owns_the_main_thread():
    """pywebview needs the main thread; uvicorn has to move off it."""
    text = (ROOT / "kairos_code_launcher.py").read_text(encoding="utf-8")
    assert 'target=server.run, name="kairos-server"' in text, (
        "the server still blocks the main thread, so no window can open"
    )
    assert "run_desktop_window(" in text


def test_the_launcher_falls_back_when_the_window_cannot_open():
    text = (ROOT / "kairos_code_launcher.py").read_text(encoding="utf-8")
    assert "falling back to a browser window" in text, (
        "a machine without WebView2 would have no UI at all"
    )


def test_dpi_awareness_is_claimed_before_any_window_exists():
    text = (ROOT / "kairos_code_launcher.py").read_text(encoding="utf-8")
    i_dpi = text.index("enable_dpi_awareness()")
    i_window = text.index("run_desktop_window(")
    assert i_dpi < i_window, "DPI awareness was claimed after the window opened"


def test_tray_labels_follow_the_os_language(monkeypatch):
    monkeypatch.setattr(ds, "_system_is_chinese", lambda: True)
    assert ds._strings()["quit"] == "退出"
    monkeypatch.setattr(ds, "_system_is_chinese", lambda: False)
    assert ds._strings()["quit"] == "Quit"
