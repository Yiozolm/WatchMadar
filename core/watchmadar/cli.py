"""Command-line entry point: ``python -m watchmadar`` (or ``python server.py``).

Modes
-----
default        serve on 127.0.0.1, print the URL; ``--browser`` opens it.
frozen build   (PyInstaller) opens the browser and, on Windows, adds the
               notification-area icon and the single-instance guard.
``--sidecar``  run under a desktop shell (the Tauri app in apps/desktop):
               no browser, no tray, one machine-readable READY line on
               stdout, and exit when the parent closes our stdin.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import signal
import stat
import sys
import threading

from . import APP_NAME, APP_VERSION, paths, platforms, settings
from .collector import trigger_background_refresh
from .http_server import bind_free_port, warm_static_assets

DEFAULT_HOST = os.environ.get("MADAR_DASHBOARD_HOST", "127.0.0.1")
# First port to try; the server probes upward from here until one is free.
DEFAULT_PORT = int(os.environ.get("MADAR_DASHBOARD_PORT", "8766"))
# Prefix of the one stdout line a desktop shell waits for in --sidecar mode.
READY_PREFIX = "WATCHMADAR_READY "


def _open_settings_folder() -> None:
    folder = settings.settings_file().parent
    folder.mkdir(parents=True, exist_ok=True)
    platforms.current().open_folder(folder)


def _parse_cli_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="watchmadar", description=APP_NAME)
    parser.add_argument("--host", default=DEFAULT_HOST, help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Starting port to probe (default: 8766)")
    parser.add_argument("--tray", action="store_true", help="Enable the system tray icon (Windows)")
    parser.add_argument("--no-tray", action="store_true", help="Disable the system tray icon (Windows)")
    parser.add_argument("--browser", action="store_true", help="Open dashboard in browser on startup")
    parser.add_argument("--no-browser", action="store_true", help="Do not open browser on startup")
    parser.add_argument(
        "--single-instance",
        action="store_true",
        help="If the dashboard already runs, open its page instead of starting a second collector",
    )
    parser.add_argument(
        "--sidecar",
        action="store_true",
        help="Run as the background service of the desktop app (no browser/tray, READY line, exit on stdin EOF)",
    )
    parser.add_argument("--settings-file", help="Settings file to use (default: see docs/ARCHITECTURE.md)")
    parser.add_argument("--version", action="version", version=f"%(prog)s {APP_VERSION}")
    return parser.parse_args(argv)


def _shutdown_when_stdin_closes(server) -> bool:
    """Stop serving once the parent closes our stdin, i.e. when the desktop app exits.

    Only a pipe counts: a terminal or /dev/null on stdin is ignored, so
    ``--sidecar`` can still be tried by hand.
    """
    stream = getattr(sys.stdin, "buffer", None)
    if stream is None:
        return False
    try:
        if not stat.S_ISFIFO(os.fstat(stream.fileno()).st_mode):
            return False
    except (OSError, ValueError):
        return False

    def _watch() -> None:
        try:
            read = getattr(stream, "read1", stream.read)
            while read(65536):
                pass
        except (OSError, ValueError):
            pass
        print("[madar-dashboard] parent closed stdin, shutting down", flush=True)
        server.shutdown()

    threading.Thread(target=_watch, name="stdin-watch", daemon=True).start()
    return True


def _stop_on_sigterm(server) -> None:
    """Shut down cleanly on SIGTERM (the handler runs in the serving thread, so use another)."""
    if not hasattr(signal, "SIGTERM") or threading.current_thread() is not threading.main_thread():
        return

    def _handler(signum, frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    try:
        signal.signal(signal.SIGTERM, _handler)
    except (ValueError, OSError):
        pass


def main(argv: list[str] | None = None) -> None:
    paths.configure_stdio_for_gui()
    args = _parse_cli_args(argv)
    if args.sidecar:
        os.environ.setdefault("MADAR_DASHBOARD_QUIET", "1")
        try:
            sys.stdout.reconfigure(line_buffering=True)
        except (AttributeError, ValueError):
            pass
    settings_path = settings.init(args.settings_file)
    plat = platforms.current()

    use_tray = (
        not args.sidecar
        and plat.supports_tray
        and ((paths.IS_FROZEN and not args.no_tray) or args.tray)
    )
    open_browser = not args.sidecar and ((paths.IS_FROZEN and not args.no_browser) or args.browser)
    use_guard = not args.sidecar and (use_tray or args.single_instance)

    guard = None
    if use_guard:
        try:
            guard = plat.instance_guard(paths.DATA_DIR)
            if not guard.acquire():
                if open_browser:
                    guard.focus_existing()
                print(f"Madar dashboard is already running at {guard.existing_url or '(still starting)'}")
                return
        except Exception as exc:
            print(f"[madar-dashboard] single-instance guard disabled: {exc}")
            guard = None

    mimetypes.add_type("application/javascript", ".js")
    warm_static_assets()

    server = bind_free_port(args.host, args.port)
    port = server.server_address[1]
    url = f"http://{args.host}:{port}"
    if guard is not None:
        guard.write_instance_info(url)

    # Pre-warm SSH metrics in the background before the browser finishes loading.
    trigger_background_refresh(force_du=False, force_static=False)

    if port != args.port:
        print(f"Port {args.port} is in use, using {port} instead")
    print(f"Madar dashboard running at {url}")
    print(f"SSH probe host={settings.CURRENT.ssh_host}")
    print(f"Settings file: {settings_path}{'' if settings_path.exists() else ' (not created yet)'}")

    if args.sidecar:
        ready = {
            "url": url,
            "port": port,
            "pid": os.getpid(),
            "version": APP_VERSION,
            "settings_file": str(settings_path),
            "data_dir": str(paths.DATA_DIR),
        }
        print(READY_PREFIX + json.dumps(ready, ensure_ascii=False), flush=True)
        _shutdown_when_stdin_closes(server)

    if open_browser:
        threading.Timer(0.12, lambda: plat.open_url(url)).start()

    if use_tray:
        tray = None
        try:
            icon_path = paths.resource("madar.ico")
            tray = plat.tray(
                url=url,
                icon_path=icon_path if icon_path.exists() else None,
                on_refresh=lambda: trigger_background_refresh(force_du=True, force_static=True),
                on_open_settings_dir=_open_settings_folder,
                on_exit=server.shutdown,
            )
        except Exception as exc:
            print(f"[madar-dashboard] tray mode unavailable, falling back to server loop: {exc}")
        if tray is not None:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                tray.run()
            except Exception as exc:
                print(f"[madar-dashboard] tray stopped unexpectedly: {exc}")
            finally:
                server.shutdown()
                server.server_close()
                if guard is not None:
                    guard.release()
            return

    _stop_on_sigterm(server)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping dashboard")
    finally:
        server.server_close()
        if guard is not None:
            guard.release()
