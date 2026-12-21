"""Windows: %LOCALAPPDATA% for data and a named mutex for single-instance mode."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from .base import InstanceGuard, Platform

_WIN_TOAST_PS = (
    "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
    "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null; "
    "$xml = [Windows.Data.Xml.Dom.XmlDocument]::new(); "
    "$xml.LoadXml('<toast><visual><binding template=\"ToastGeneric\"><text id=\"1\"></text><text id=\"2\"></text></binding></visual></toast>'); "
    "$texts = $xml.GetElementsByTagName('text'); "
    "$texts.Item(0).AppendChild($xml.CreateTextNode($env:WM_NOTIFY_TITLE)) > $null; "
    "$texts.Item(1).AppendChild($xml.CreateTextNode($env:WM_NOTIFY_BODY)) > $null; "
    "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml); "
    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
    "'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe').Show($toast)"
)


class WindowsPlatform(Platform):
    name = "windows"

    def data_dir(self) -> Path:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "MadarDashboard"

    def open_folder(self, folder: Path) -> None:
        os.startfile(str(folder))  # type: ignore[attr-defined]

    def send_notification(self, title: str, body: str) -> bool:
        env = dict(os.environ, WM_NOTIFY_TITLE=title[:120], WM_NOTIFY_BODY=body[:240])
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _WIN_TOAST_PS],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                creationflags=flags,
            )
            return True
        except OSError:
            return False

    def instance_guard(self, data_dir: Path) -> InstanceGuard:
        from .win32 import SingleInstanceGuard

        return SingleInstanceGuard(data_dir / "instance.json")
