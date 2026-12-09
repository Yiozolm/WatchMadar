"""Windows: %LOCALAPPDATA% for data, a named mutex, and the notification-area icon."""

from __future__ import annotations

import os
from pathlib import Path

from .base import InstanceGuard, Platform


class WindowsPlatform(Platform):
    name = "windows"
    supports_tray = True
    portable_settings = True

    def data_dir(self) -> Path:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "MadarDashboard"

    def open_folder(self, folder: Path) -> None:
        os.startfile(str(folder))  # type: ignore[attr-defined]

    def instance_guard(self, data_dir: Path) -> InstanceGuard:
        from .win32 import SingleInstanceGuard

        return SingleInstanceGuard(data_dir / "instance.json")

    def tray(self, **kwargs):
        from .win32 import TrayController

        return TrayController(**kwargs)
