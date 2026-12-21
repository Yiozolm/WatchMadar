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

    def send_notification(self, title: str, body: str) -> bool:
        try:
            subprocess.Popen(
                [
                    "/usr/bin/osascript",
                    "-e", "on run argv",
                    "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
                    "-e", "end run",
                    "--",
                    title[:120],
                    body[:240],
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except OSError:
            return False
