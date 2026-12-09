"""Defaults shared by every platform, and the single-instance guard."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path


def probe_existing_instance(instance_file: Path) -> str | None:
    """Return the running dashboard URL if an existing instance responds to /health."""
    try:
        info = json.loads(instance_file.read_text(encoding="utf-8"))
        url = str(info.get("url") or "").strip()
    except (OSError, ValueError):
        return None
    if not url.startswith(("http://", "https://")):
        return None
    try:
        with urllib.request.urlopen(f"{url}/health", timeout=0.8) as resp:
            if resp.status == 200:
                return url
    except (OSError, urllib.error.URLError, ValueError):
        return None
    return None


class InstanceGuard:
    """Ensure only one collector instance runs per user session.

    Subclasses provide the OS lock (``acquire`` / ``_release_lock``); the
    ``instance.json`` file next to it records the running instance's URL so a
    second start can open that page instead of starting another collector.
    """

    def __init__(self, instance_file: Path):
        self.instance_file = instance_file
        self.already_running = False
        self.existing_url: str | None = None

    def acquire(self) -> bool:
        raise NotImplementedError

    def _release_lock(self) -> None:
        pass

    def write_instance_info(self, url: str) -> None:
        try:
            self.instance_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.instance_file.with_name(self.instance_file.name + ".tmp")
            tmp.write_text(json.dumps({"pid": os.getpid(), "url": url}) + "\n", encoding="utf-8")
            os.replace(tmp, self.instance_file)
        except OSError:
            pass

    def focus_existing(self) -> bool:
        url = self.existing_url or probe_existing_instance(self.instance_file)
        if url:
            webbrowser.open(url)
            return True
        return False

    def release(self) -> None:
        try:
            if self.instance_file.exists():
                info = json.loads(self.instance_file.read_text(encoding="utf-8"))
                if info.get("pid") == os.getpid():
                    self.instance_file.unlink(missing_ok=True)
        except (OSError, ValueError):
            pass
        self._release_lock()


class PosixInstanceGuard(InstanceGuard):
    """``flock`` on ``instance.lock``; the kernel drops it when the process dies."""

    def __init__(self, instance_file: Path):
        super().__init__(instance_file)
        self.lock_file = instance_file.with_name("instance.lock")
        self._fd: int | None = None

    def acquire(self) -> bool:
        import fcntl

        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_file), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            self.already_running = True
            self.existing_url = probe_existing_instance(self.instance_file)
            return False
        self._fd = fd
        return True

    def _release_lock(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None


class Platform:
    """Behaviour shared by all platforms; subclasses override what differs."""

    name = "generic"
    # A Python tray icon exists (Windows); elsewhere the desktop app provides one.
    supports_tray = False
    # A frozen build keeps settings next to its executable when that folder is
    # writable (the "unzip and run" Windows build). Elsewhere they always go to
    # the per-user data directory, never inside an app bundle.
    portable_settings = False

    def data_dir(self) -> Path:
        return Path.home() / ".madar-dashboard"

    def open_url(self, url: str) -> None:
        webbrowser.open(url)

    def open_folder(self, folder: Path) -> None:
        """Show ``folder`` in the file manager; a no-op where that is unknown."""

    def instance_guard(self, data_dir: Path) -> InstanceGuard:
        return PosixInstanceGuard(data_dir / "instance.json")

    def tray(self, **kwargs):
        raise NotImplementedError(f"no Python tray icon on {self.name}")
