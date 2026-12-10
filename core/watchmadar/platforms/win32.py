"""Windows single-instance named mutex (pure ctypes).

Loaded only on Windows, through :class:`watchmadar.platforms.windows.WindowsPlatform`.
The desktop tray icon lives in the cross-platform Tauri app (``apps/desktop``).
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path

from .base import InstanceGuard, probe_existing_instance

if os.name != "nt":
    raise ImportError("win32 is only supported on Windows")

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

ERROR_ALREADY_EXISTS = 183


class SingleInstanceGuard(InstanceGuard):
    """Named mutex per user session; Windows frees it when the process ends."""

    def __init__(self, instance_file: Path, mutex_name: str = "Local\\MadarDashboardSingleton"):
        super().__init__(instance_file)
        self.mutex_name = mutex_name
        self._handle: wintypes.HANDLE | None = None

    def acquire(self) -> bool:
        ctypes.set_last_error(0)
        handle = kernel32.CreateMutexW(None, False, self.mutex_name)
        err = ctypes.get_last_error()
        if handle and err == ERROR_ALREADY_EXISTS:
            self.already_running = True
            self.existing_url = probe_existing_instance(self.instance_file)
            kernel32.CloseHandle(handle)
            return False
        self._handle = handle
        return True

    def _release_lock(self) -> None:
        if self._handle:
            kernel32.CloseHandle(self._handle)
            self._handle = None
