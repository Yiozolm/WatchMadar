"""Where things live: bundled resources, the web UI, settings and logs.

==================  =========================================================
run from source     web UI in ``<repo>/web``; settings in
                    ``<repo>/settings.local.json`` (git-ignored)
frozen, Windows     web UI inside the .exe; settings next to the .exe when
                    that folder is writable, else in the per-user data folder
frozen, macOS and   web UI inside the binary; settings always in the
Linux               per-user data folder, never inside the app bundle
==================  =========================================================

``MADAR_SETTINGS_FILE`` (or ``--settings-file``) overrides the settings
location and ``MADAR_WEB_ROOT`` the web UI folder.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from . import platforms

IS_FROZEN = bool(getattr(sys, "frozen", False))
# The repository root when running from source (core/watchmadar/paths.py -> repo).
SOURCE_ROOT = Path(__file__).resolve().parents[2]
# Read-only resources: PyInstaller unpacks them to sys._MEIPASS.
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", SOURCE_ROOT))
# The executable's folder when frozen, the repository when run from source.
APP_DIR = Path(sys.executable).resolve().parent if IS_FROZEN else SOURCE_ROOT
# Writable per-user folder for settings (frozen builds), logs and the instance lock.
DATA_DIR = platforms.current().data_dir()


def web_root() -> Path:
    explicit = os.environ.get("MADAR_WEB_ROOT")
    return Path(explicit) if explicit else BUNDLE_DIR / "web"


def resource(name: str) -> Path:
    """A file bundled next to the web UI (e.g. ``madar.ico`` in the Windows build)."""
    return BUNDLE_DIR / name


def _is_dir_writable(directory: Path) -> bool:
    try:
        probe = directory / f".madar_write_test_{os.getpid()}"
        probe.write_text("", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def resolve_settings_file() -> Path:
    explicit = os.environ.get("MADAR_SETTINGS_FILE")
    if explicit:
        return Path(explicit)
    if not IS_FROZEN or platforms.current().portable_settings:
        local_candidate = APP_DIR / "settings.local.json"
        if local_candidate.exists() or _is_dir_writable(APP_DIR):
            return local_candidate
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return DATA_DIR / "settings.local.json"


def configure_stdio_for_gui() -> None:
    """Ensure stdout/stderr are valid streams when running without a console (--noconsole)."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    log_dir = DATA_DIR
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "dashboard.log"
        if log_path.exists() and log_path.stat().st_size > 262_144:
            backup = log_dir / "dashboard.log.old"
            log_path.replace(backup)
        stream = open(log_path, "a", encoding="utf-8", buffering=1)
    except OSError:
        stream = open(os.devnull, "w", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream
