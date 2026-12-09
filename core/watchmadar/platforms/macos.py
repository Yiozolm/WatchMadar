"""macOS: Application Support for data, ``open`` for Finder."""

from __future__ import annotations

import subprocess
from pathlib import Path

from .base import Platform


class MacPlatform(Platform):
    name = "macos"

    def data_dir(self) -> Path:
        return Path.home() / "Library" / "Application Support" / "MadarDashboard"

    def open_folder(self, folder: Path) -> None:
        subprocess.Popen(["/usr/bin/open", str(folder)])
