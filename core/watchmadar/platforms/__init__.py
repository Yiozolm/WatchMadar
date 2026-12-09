"""Operating-system integration, one module per platform.

Everything the app needs from the OS goes through the object returned by
:func:`current`: where per-user data lives, how to open a folder, the
single-instance lock and the optional tray icon. Supporting another platform
means adding a module here; the collector and the HTTP layer stay untouched.

==========  ==========================================  =====================
platform    per-user data directory                     tray icon (Python)
==========  ==========================================  =====================
Windows     %LOCALAPPDATA%\\MadarDashboard               yes (win32.py)
macOS       ~/Library/Application Support/MadarDashboard  no: desktop app
Linux       $XDG_CONFIG_HOME/madar-dashboard            no: desktop app
==========  ==========================================  =====================

On macOS and Linux a menu-bar / tray icon comes from the Tauri desktop app in
``apps/desktop``, which runs this package as its background service.
"""

from __future__ import annotations

import sys
from functools import lru_cache

from .base import InstanceGuard, Platform

__all__ = ["InstanceGuard", "Platform", "current"]


@lru_cache(maxsize=None)
def current() -> Platform:
    """The integration for the operating system this process runs on."""
    if sys.platform == "win32":
        from .windows import WindowsPlatform

        return WindowsPlatform()
    if sys.platform == "darwin":
        from .macos import MacPlatform

        return MacPlatform()
    from .linux import LinuxPlatform

    return LinuxPlatform()
