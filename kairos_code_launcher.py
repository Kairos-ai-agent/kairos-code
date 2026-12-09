"""kairos_code launcher: bundled into single-EXE by PyInstaller.

Responsibilities:
  1. Locate the extracted bundle (MEIPASS at runtime, normal dir when
     running from source).
  2. Resolve the data / log directories (use a per-user app dir, not
     the install location, so the EXE doesn't need write access to
     its own folder).
  3. Start the FastAPI app via uvicorn (programmatically, on a free
     port; default 9527).
  4. Open the default browser at the served URL.
  5. Block on Ctrl+C / SIGTERM for clean shutdown.

PyInstaller bundles this file as the EXE entrypoint, plus the
``kairos`` and ``api`` Python packages, the built frontend ``web/dist``
(under ``--add-data``), and the vendored offline wheels (``vendor/``).
"""
from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path


def _bundle_root() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    return Path(__file__).resolve().parent.parent


def _user_app_dir() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home())
        return Path(base) / "kairos-code"
    return Path.home() / ".kairos-code"


def _pick_port(preferred: int) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]


#: Where an ``--shell app`` window keeps its browser profile. Next to the
#: browser.log this module already writes, so everything stays in one place.
_WINDOW_PROFILE = Path.home() / ".kairos-code" / "window-profile"

#: Shown instead of a blank IE11 page when no Chromium browser can be found.
#: IE11 ignores `<script type="module">`, so opening the real UI in it paints
#: nothing — a white screen with no explanation. A static, script-free page
#: tells the user exactly what to install or which flag to pass.
_LEGACY_NOTICE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>Kairos Code - 需要浏览器</title></head>
<body style="font-family:'Microsoft YaHei',sans-serif;max-width:720px;margin:64px auto;line-height:1.8;color:#222">
<h2>Kairos Code 需要 Chromium 内核浏览器</h2>
<p>本机是 Windows Server 2012 R2 / 旧版 Windows，系统自带的 Internet Explorer 无法运行本程序界面（白屏）。</p>
<p>请任选一种方式：</p>
<ol>
  <li>安装 Chrome 或 Edge 浏览器后重新双击本程序；</li>
  <li>若浏览器装在非标准目录，用命令行指定：
    <code>kairos-code.exe --browser-path "C:\\Path\\To\\chrome.exe"</code></li>
</ol>
<p>本地服务已在本机运行，地址是 <a href="{url}">{url}</a>。若已安装浏览器，也可手动复制到地址栏打开。</p>
</body></html>"""


def _open_legacy_notice(url: str) -> None:
    """Write and open a script-free notice page when no Chromium is available."""
    path = Path.home() / ".kairos-code" / "browser-required.html"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_LEGACY_NOTICE.format(url=url), encoding="utf-8")
        webbrowser.open(path.resolve().as_uri())
    except Exception:
        pass


def _is_webview2_era_os() -> bool:
    """Can this Windows ship a supported WebView2 Runtime?

    WebView2 Runtime 110+ (the only supported line) requires NT 10.0 —
    Windows 10 / Server 2016 and newer. NT 6.3 (Windows 8.1 / Server 2012
    R2) topped out at the EOL Runtime 109, and pythonnet's edgechromium
    backend additionally needs .NET Framework 4.6.2+, which Server 2012 R2
    does not ship. On such a machine the native `window` shell cannot work,
    so the launcher goes straight to the Chromium app window instead of
    burning the startup budget on a WebView it cannot create.

    Unknown / non-Windows platforms keep the current default — detection
    must never make a working machine worse.
    """
    if sys.platform != "win32":
        return True
    try:
        v = sys.getwindowsversion()
        return (v.major, v.minor) >= (10, 0)
    except Exception:
        return True


def _find_app_shell(explicit: str | None = None):
    """Path to a Chromium-family browser we can drive as a chrome-less window.

    ``explicit`` (``--browser-path``) wins outright: on Server 2012 R2 the
    user often has a manually installed Chrome/Edge 109 in a non-standard
    folder, and auto-discovery cannot guess it. An explicit path that does
    not exist is ignored (never launched), so a typo degrades to discovery
    instead of crashing startup.

    Edge ships with Windows 10+ and Chrome with most desktop Linux installs.
    On a machine with neither, return None and the caller falls back to the
    legacy notice -- the UI must never depend on which browser is installed.
    """
    import shutil

    if explicit:
        candidate = Path(explicit).expanduser()
        if candidate.is_file():
            return str(candidate)

    candidates = []
    if sys.platform == "win32":
        for base in (os.environ.get("PROGRAMFILES(X86)"), os.environ.get("PROGRAMFILES"),
                     os.environ.get("LOCALAPPDATA")):
            if base:
                candidates.append(str(Path(base) / "Microsoft" / "Edge"
                                      / "Application" / "msedge.exe"))
                candidates.append(str(Path(base) / "Google" / "Chrome"
                                      / "Application" / "chrome.exe"))
        # Per-user Chrome installs are common on locked-down Servers where the
        # user cannot write to Program Files — the machine-wide probe above
        # misses them entirely.
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(str(Path(local) / "Google" / "Chrome"
                                  / "Application" / "chrome.exe"))
    elif sys.platform == "darwin":
        candidates.append("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")
        candidates.append("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    for name in ("msedge", "microsoft-edge", "google-chrome", "chromium",
                 "chromium-browser"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    for path in candidates:
        if path and Path(path).is_file():
            return path
    return None


def _open_app_window(url: str, browser_path: str | None = None) -> bool:
    """Open *url* as its own window: no tabs, no address bar, own taskbar entry.

    ``--app=`` is the whole trick -- Chromium draws a plain window around the
    page and nothing else, which is what "looks like a desktop app" means in
    practice. The window gets a dedicated profile so it starts clean (no
    extensions, no history) and does not care which browser the user has as
    default. Returns False when no Chromium-family browser is available, or
    when the launch itself failed.
    """
    import subprocess

    from kairos.platform_flags import hidden_kwargs

    exe = _find_app_shell(browser_path)
    if not exe:
        return False
    cmd = [
        exe,
        f"--app={url}",
        f"--user-data-dir={_WINDOW_PROFILE}",
        "--no-first-run",
        "--no-default-browser-check",
        "--window-size=1440,900",
    ]
    try:
        _WINDOW_PROFILE.mkdir(parents=True, exist_ok=True)
        _flags = (subprocess.DETACHED_PROCESS
                  | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
        subprocess.Popen(
            cmd,
            close_fds=True,
            **hidden_kwargs({"creationflags": _flags}),
        )
        return True
    except Exception:
        return False


def _open_browser_when_ready(url: str, timeout: float = 30.0, shell: str = "app",
                             browser_path: str | None = None) -> None:
    """Open the UI once the HTTP server is actually serving.

    ``shell="app"`` opens it as its own window (no tabs, no address bar);
    ``shell="browser"`` keeps the old behaviour -- a tab in the default
    browser. Both paths fall back to ``webbrowser.open`` so the UI still comes
    up on a machine without Edge or Chrome.

    uvicorn's ``Server.run()`` blocks the main thread, so the browser must
    be opened from a daemon thread. We poll ``/api/health`` until it returns
    200 (the app is truly up) instead of waiting on a ``ready`` Event that
    was never set. The old code waited 15s on the Event, gave up, and the
    browser never opened — so a double-click ran the server fine but produced
    no visible window (\"no response\").

    Writes a small log under the user app dir so the behaviour is inspectable
    post-mortem even though a windowed EXE has no console.
    """
    import urllib.request
    _log = os.environ.get("KAIROS_BROWSER_LOG",
                          str(Path.home() / ".kairos-code" / "browser.log"))
    try:
        with open(_log, "w", encoding="utf-8") as _f:
            _f.write("browser thread started\n")
    except Exception:
        pass
    deadline = time.time() + timeout
    reached = False
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(
                    url.rstrip("/") + "/api/health", timeout=1.0) as _r:
                if _r.status == 200:
                    reached = True
                    break
        except Exception:
            time.sleep(0.5)
    opened = False
    if shell == "app":
        try:
            opened = _open_app_window(url, browser_path)
        except Exception:
            opened = False
    try:
        with open(_log, "a", encoding="utf-8") as _f:
            _f.write(f"server ready={reached}, shell={shell}, "
                     f"app_window={opened}, browser_path={browser_path!r}, opening {url}\n")
    except Exception:
        pass
    if opened:
        return
    # On an OS too old for WebView2, opening the real UI in the default
    # browser means IE11 — which ignores ES modules and paints a blank page.
    # Show a script-free "install a browser" page instead of that white screen.
    if not _is_webview2_era_os():
        _log_fallback(_log, "legacy OS + no Chromium: opening the browser-required notice")
        _open_legacy_notice(url)
        return
    try:
        webbrowser.open(url)
    except Exception:
        try:
            os.startfile(url)  # Windows fallback, works inside GUI apps
        except Exception:
            pass


def _log_fallback(log_path: str, message: str) -> None:
    """Append one line to the browser log; never let diagnostics break startup."""
    try:
        with open(log_path, "a", encoding="utf-8") as _f:
            _f.write(message + "\n")
    except Exception:
        pass


def _reattach_std_streams() -> bool:
    """Point sys.stdin/stdout/stderr at the descriptors we were actually given.

    A windowed EXE has no console, and PyInstaller's bootloader leaves
    ``sys.stdout``/``sys.stderr`` unusable even when fd 1/2 are perfectly good
    pipes -- which they are here, because this process *is* an MCP server
    spawned with ``stdout=PIPE``. The MCP SDK wraps ``sys.stdout`` and flushes it
    for every JSON-RPC message, so the bootloader's dead object surfaced as

        OSError: [Errno 22] Invalid argument

    inside anyio's stdout_writer, took the TaskGroup down, and the server died
    with an ExceptionGroup traceback. Reopen the inherited descriptors instead
    of trusting those objects. Returns True when stdout can carry the protocol.
    """
    for name, fd, mode in (("stdin", 0, "r"), ("stdout", 1, "w"),
                           ("stderr", 2, "w")):
        stream = getattr(sys, name, None)
        if stream is not None:
            try:
                # The bootloader's shim is exactly the thing that failed with
                # EINVAL on flush; a working stream (or a test harness's
                # capture object) passes and is left alone.
                if mode == "w":
                    stream.flush()
                else:
                    stream.readable()
                continue
            except Exception:
                pass
        try:
            setattr(sys, name, os.fdopen(fd, mode, encoding="utf-8",
                                         errors="replace", buffering=1))
        except OSError:
            setattr(sys, name, None)
    return getattr(sys, "stdout", None) is not None


def _serve_bundled_mcp(argv: list) -> int:
    """Become one of the bundled MCP servers, on stdio, in this executable.

    The app launches its bundled servers as ``kairos-code --mcp-serve <name>``
    (see ``kairos.mcp_local_servers.bundled_mcp_command``): a frozen build has no
    ``python -m``, so the executable itself has to be able to turn into the
    server. Without this branch the "server" is a second copy of the whole app,
    which never answers ``initialize`` — and every configured server then costs
    a full request timeout before the UI even comes up.
    """
    # Must happen before any server object exists: the protocol *is* stdio, and
    # under a windowed EXE the inherited descriptors are the only usable ones.
    if not _reattach_std_streams():
        # No stdout means no protocol. Say so in one line (the parent captures
        # our stderr and shows it in the MCP status) instead of dying inside
        # anyio with an ExceptionGroup the user cannot act on.
        try:
            sys.stderr.write(
                "kairos-code --mcp-serve: no usable stdout; "
                "this process must be started with stdout=PIPE\n")
            sys.stderr.flush()
        except Exception:
            pass
        return 2

    name = argv[argv.index("--mcp-serve") + 1]
    root = Path(argv[argv.index("--root") + 1]) if "--root" in argv else Path.cwd()

    # Nothing below may raise into the bootloader: a windowed EXE turns any
    # escaping exception into a modal "Failed to execute script" dialog, which
    # is how a parent closing the pipe showed up as a crash on the desktop.
    # run_stdio_server classifies that as a clean exit and reports anything
    # else as one stderr line, which the parent already captures per server.
    from kairos.mcp_stdio_guard import run_stdio_server

    label = f"kairos-code --mcp-serve {name}"
    if name == "filesystem":
        from kairos.mcp_filesystem_server import _serve_async as _serve_filesystem
        return run_stdio_server(lambda: _serve_filesystem(root), label=label)
    from kairos.mcp_local_servers import _serve_async as _serve_local
    return run_stdio_server(lambda: _serve_local(name, root), label=label)


def main() -> int:
    # Must come before argparse: this is a different program (a stdio MCP server)
    # wearing the same executable.
    if "--mcp-serve" in sys.argv:
        return _serve_bundled_mcp(sys.argv)

    parser = argparse.ArgumentParser(prog="kairos-code")
    parser.add_argument("--port", type=int, default=9527)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument(
        "--shell", choices=("window", "app", "browser"), default="window",
        help="window: native WebView2 window with a tray icon (default); "
             "app: chrome-less Chromium window (no tray); "
             "browser: a tab in your default browser",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument(
        "--browser-path", default=None,
        help="path to a Chromium-family browser (chrome.exe / msedge.exe); "
             "for machines where auto-discovery fails (e.g. Server 2012 R2)",
    )
    args = parser.parse_args()

    # Server 2012 R2 / Win8.1 cannot run a supported WebView2, and pythonnet's
    # backend there also lacks .NET 4.6.2+. Skip straight to the Chromium app
    # window so startup does not burn 180s on a WebView that cannot appear.
    # An explicit --shell is a deliberate override and is always respected.
    shell = args.shell
    if shell == "window" and not _is_webview2_era_os():
        shell = "app"
        try:
            print("WebView2 unsupported on this Windows version; using Chromium app window")
        except Exception:
            pass

    # DPI must be claimed before the first window exists. Without it Windows
    # bitmap-stretches the whole window on a scaled display, which is one of
    # the two reasons the app looked soft next to native windows.
    try:
        from kairos.desktop_shell import enable_dpi_awareness
        enable_dpi_awareness()
    except Exception:
        pass

    bundle = _bundle_root()
    user_dir = _user_app_dir()
    user_dir.mkdir(parents=True, exist_ok=True)
    data_dir = user_dir / "data"
    log_dir = user_dir / "logs"
    data_dir.mkdir(exist_ok=True)
    log_dir.mkdir(exist_ok=True)

    _dist_candidate = bundle / "web" / "dist"
    frontend_dist: Path | None = _dist_candidate if _dist_candidate.is_dir() else None

    os.environ["KAIROS_DATA_DIR"] = str(data_dir)
    os.environ.setdefault("KAIROS_LOG_DIR", str(log_dir))
    os.environ["KAIROS_FRONTEND_DIST"] = str(frontend_dist) if frontend_dist else ""

    port = _pick_port(args.port)
    url = f"http://{args.host}:{port}"

    # R38.6.4 packaging: under windowed EXE sys.stdout can be None, so a
    # plain print() raises ValueError. Use a tiny helper that routes to
    # stderr when stdout is unavailable.
    def _emit(line: str) -> None:
        try:
            print(line)
            return
        except Exception:
            pass
        try:
            if sys.stderr is not None:
                sys.stderr.write(line + "\n")
                sys.stderr.flush()
        except Exception:
            pass

    _emit("==================================================")
    _emit(" Kairos Code")
    _emit(f"  data:  {data_dir}")
    _emit(f"  logs:  {log_dir}")
    _emit(f"  web:   http://{args.host}:{port}")
    _emit("==================================================")
    _emit("  Press Ctrl+C to stop.\n")

    # Only the browser-backed shells open themselves from a side thread. The
    # native `window` shell owns the main thread and opens its own WebView, so
    # spawning this thread would give the user two windows.
    browser_window_shell = shell in ("app", "browser")
    if browser_window_shell and not args.no_browser:
        # The budget has to outlast a slow first start. Servers the user
        # configured can each spend a slice of the MCP start budget, and the
        # old 30s gave up before the port was open -- so the browser landed
        # on "127.0.0.1 refused to connect" while the app was still coming
        # up. The thread still opens the browser when the budget expires,
        # so a genuinely broken start is visible rather than silent.
        threading.Thread(target=_open_browser_when_ready,
                         args=(url, 180.0, shell, args.browser_path),
                         daemon=True).start()

    # R38.6.4 packaging: pre-load kairos submodules (with per-module
    # try/except + a log file the user can inspect post-mortem;
    # windowed EXE has no stderr so any failure is silent).
    import importlib as _il
    import traceback as _tb
    _preload_log = os.environ.get("KAIROS_PRELOAD_LOG",
        str(Path.home() / ".kairos-code" / "preload.log"))
    try:
        os.makedirs(os.path.dirname(_preload_log), exist_ok=True)
    except Exception:
        pass
    with open(_preload_log, "w", encoding="utf-8") as _f:
        for _mod in [
            "kairos.agents.base",
            "kairos.agents.roles.coder",
            "kairos.agents.roles.design",
            "kairos.agents.roles.docs",
            "kairos.agents.roles.perf",
            "kairos.agents.roles.refactor",
            "kairos.agents.roles.reviewer",
            "kairos.agents.roles.security",
            "kairos.agents.roles.test",
            "kairos.llm.base",
            "kairos.llm.providers.openai_provider",
            "kairos.llm.providers.anthropic_provider",
            "kairos.tools",
        ]:
            try:
                _il.import_module(_mod)
                _f.write(f"OK   {_mod}\n")
            except Exception as _exc:
                _f.write(f"FAIL {_mod}: {_exc!r}\n")
                _f.write(_tb.format_exc())

    import uvicorn  # noqa: E402

    from api.app import app  # noqa: E402

    # R38.6.4 packaging: disable uvicorn's auto-open-browser
    # feature. The default fallback tries the stdlib ``webbrowser``
    # module and, if that fails (e.g. headless / no DISPLAY),
    # falls back to ``playwright``. We don't ship playwright inside
    # the EXE (it would add ~200 MB of headless browser), so the
    # fallback prints ``Browser manager failed to start: No module
    # named 'playwright'`` at startup. The API is unaffected
    # (uvicorn still serves requests on the chosen port); this is
    # just a startup warning. The launcher opens the browser
    # itself when ``--no-browser`` is NOT set, so the uvicorn
    # auto-opener is redundant anyway.
    os.environ.setdefault("UVICORN_NO_BROWSER_OPEN", "1")

    # R38.6.4 packaging: uvicorn's default log_config points the
    # "default" formatter at uvicorn.logging.DefaultFormatter, whose
    # __init__ does ``sys.stdout.isatty()`` to decide colour. Under
    # a windowed EXE (runw.exe) sys.stdout is None, so the formatter
    # blows up with ``AttributeError: 'NoneType' object has no
    # attribute 'isatty'`` and uvicorn then aborts with
    # ``ValueError: Unable to configure formatter 'default'``.
    #
    # Fix: ship our own log_config that:
    #   1. forces DefaultFormatter(use_colors=False) so the isatty
    #      probe is never reached;
    #   2. routes the "default" + "access" handlers at sys.stderr if
    #      it exists, otherwise at a no-op file under the user log
    #      dir, so the EXE never crashes even with no console.
    def _build_log_config() -> dict:
        if sys.stderr is not None:
            stream = "ext://sys.stderr"
        else:
            # windowed EXE: write uvicorn chatter to a log file the
            # user can grep if they need to (default never happens
            # in this branch because we point it at /devnull-style).
            fallback = log_dir / "uvicorn.log"
            try:
                fallback.parent.mkdir(parents=True, exist_ok=True)
            except Exception:
                pass
            stream = str(fallback)
        return {
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {
                "default": {
                    "()": "uvicorn.logging.DefaultFormatter",
                    "fmt": "%(levelprefix)s %(message)s",
                    "use_colors": False,
                },
                "access": {
                    "()": "uvicorn.logging.AccessFormatter",
                    "fmt": '%(levelprefix)s %(client_addr)s - '
                           '"%(request_line)s" %(status_code)s',
                    "use_colors": False,
                },
            },
            "handlers": {
                "default": {
                    "formatter": "default",
                    "class": "logging.StreamHandler",
                    "stream": stream,
                },
                "access": {
                    "formatter": "access",
                    "class": "logging.StreamHandler",
                    "stream": stream,
                },
            },
            "loggers": {
                "uvicorn": {"handlers": ["default"], "level": "INFO", "propagate": False},
                "uvicorn.error": {"level": "INFO"},
                "uvicorn.access": {"handlers": ["access"], "level": "INFO", "propagate": False},
            },
        }

    config = uvicorn.Config(
        app, host=args.host, port=port,
        log_level="info", access_log=False,
        log_config=_build_log_config(),
    )
    server = uvicorn.Server(config)

    if args.no_browser or browser_window_shell:
        try:
            server.run()
        finally:
            pass
        return 0

    # ----- native window shell ------------------------------------------ #
    # uvicorn moves to a worker thread: pywebview's WinForms backend needs the
    # main thread for its message loop, and that loop is what keeps
    # "close → tray, tray → quit" honest. uvicorn skips signal-handler
    # installation off the main thread by itself, so this is a supported
    # placement, not a workaround.
    from kairos.desktop_shell import run_desktop_window, resolve_icon

    server_thread = threading.Thread(target=server.run, name="kairos-server",
                                     daemon=True)
    server_thread.start()
    _emit("  shell: native window (close minimises to the tray)\n")

    window_ok = run_desktop_window(
        url,
        icon_path=resolve_icon(frontend_dist),
        state_path=user_dir / "window.json",
        log_path=log_dir / "shell.log",
    )

    if window_ok:
        server.should_exit = True
        server_thread.join(timeout=15)
        return 0

    # No WebView2, no pywebview, or no tray: fall back to the browser-backed
    # window rather than leave the user with no UI at all.
    _emit("  native window unavailable - falling back to a browser window\n")
    _open_browser_when_ready(url, 180.0, "app", args.browser_path)
    server_thread.join()
    return 0


if __name__ == "__main__":
    sys.exit(main())
