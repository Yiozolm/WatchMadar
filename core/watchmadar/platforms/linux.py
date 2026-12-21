"""Linux and other POSIX systems: XDG config directory, ``xdg-open``."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from .base import Platform


class LinuxPlatform(Platform):
    name = "linux"

    def data_dir(self) -> Path:
        return Path(os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")) / "madar-dashboard"

    def open_folder(self, folder: Path) -> None:
        opener = shutil.which("xdg-open")
        if opener:
            subprocess.Popen([opener, str(folder)])

    def send_notification(self, title: str, body: str) -> bool:
        sender = shutil.which("notify-send")
        if not sender:
            return False
        try:
            subprocess.Popen(
                [sender, "-a", "Madar Monitor", title[:120], body[:240]],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except OSError:
            return False
