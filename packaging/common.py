"""Settings shared by the PyInstaller builds (Windows .exe and the desktop sidecar)."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]  # repository root
WEB_DIR = ROOT / "web"
CORE_DIR = ROOT / "core"
ENTRY_SCRIPT = ROOT / "packaging" / "entrypoint.py"
VERSION_SOURCE = CORE_DIR / "watchmadar" / "__init__.py"
STATIC_ASSETS = ("index.html", "styles.css", "app.js", "logo.png")

# Unused stdlib modules excluded to minimize binary size and startup import overhead.
EXCLUDED_MODULES = (
    "tkinter",
    "_tkinter",
    "unittest",
    "pydoc",
    "doctest",
    "pdb",
    "bdb",
    "ftplib",
    "imaplib",
    "poplib",
    "smtplib",
    "nntplib",
    "telnetlib",
    "xmlrpc",
    "turtle",
    "ensurepip",
    "venv",
    "sqlite3",
    "curses",
    "lib2to3",
    "multiprocessing",
    "concurrent",
    "asyncio",
    "distutils",
    "setuptools",
    "pkg_resources",
    # OpenSSL (~9.5 MB of DLLs): only optionally imported by http.client/urllib.request,
    # and the app only talks plain HTTP to 127.0.0.1. hashlib falls back to the
    # built-in _sha2/_md5 modules when _hashlib is absent.
    "ssl",
    "_ssl",
    "_hashlib",
    # Compression codecs only optionally imported by shutil/zipfile/tarfile.
    "lzma",
    "_lzma",
    "bz2",
    "_bz2",
)


def read_app_version() -> str:
    """Read APP_VERSION from core/watchmadar/__init__.py without importing the package."""
    match = re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', VERSION_SOURCE.read_text(encoding="utf-8"), re.M)
    if not match:
        raise SystemExit(f"APP_VERSION not found in {VERSION_SOURCE}")
    return match.group(1)


def web_data_args(sep: str) -> list[str]:
    """``--add-data`` arguments that put the web UI in the bundle's ``web/`` folder."""
    return [f"--add-data={WEB_DIR / asset}{sep}web" for asset in STATIC_ASSETS]
