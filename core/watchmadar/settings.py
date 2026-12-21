"""Collector settings: SSH target, timeout and the page's refresh interval.

Defaults come from environment variables. Values saved from the dashboard's
settings page go to ``settings.local.json`` and override the environment on
the next start; delete that file to go back to the environment defaults.
Where the file lives is decided by :func:`watchmadar.paths.resolve_settings_file`.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from .storage import PROJECT_SCAN_DIR_LIMIT, normalize_project_scan_path

REFRESH_MS_CHOICES = (0, 15000, 30000, 60000, 120000, 300000)
NOTIFY_GPU_IDLE_CHOICES = (0, 1, 2, 4, 8)
_SAVED_SETTING_KEYS = (
    "ssh_host",
    "ssh_user",
    "ssh_port",
    "ssh_timeout",
    "refresh_ms",
    "project_scan_dirs",
    "notify_jobs",
    "notify_gpu_idle_min",
    "notify_quota",
)


@dataclass
class Settings:
    ssh_host: str = "madar"
    ssh_user: str = ""
    ssh_port: str = ""
    ssh_timeout: float = 20.0
    ssh_config: str = ""
    ssh_bin: str = ""
    refresh_ms: int = 60000  # browser auto-refresh interval; 0 pauses it
    project_scan_dirs: list[str] = field(default_factory=list)
    notify_jobs: bool = True
    notify_gpu_idle_min: int = 0
    notify_quota: bool = True


def from_environment() -> Settings:
    return Settings(
        ssh_host=os.environ.get("MADAR_SSH_HOST", "madar"),
        ssh_user=os.environ.get("MADAR_SSH_USER", ""),
        ssh_port=os.environ.get("MADAR_SSH_PORT", ""),
        ssh_timeout=float(os.environ.get("MADAR_SSH_TIMEOUT", "20")),
        ssh_config=os.environ.get("MADAR_SSH_CONFIG", str(Path.home() / ".ssh" / "config")),
        ssh_bin=os.environ.get("MADAR_SSH_BIN", ""),
    )


# The settings in use. Other modules read attributes at call time, so a
# change made by apply_settings() is seen everywhere at once.
CURRENT = from_environment()
_settings_file: Path | None = None


def settings_file() -> Path:
    """Path of ``settings.local.json``, resolved on first use."""
    global _settings_file
    if _settings_file is None:
        from . import paths

        _settings_file = paths.resolve_settings_file()
    return _settings_file


def init(path: Path | str | None = None) -> Path:
    """Choose the settings file (``None``: the default) and apply what it holds."""
    global _settings_file
    _settings_file = Path(path).expanduser() if path else None
    resolved = settings_file()
    load_saved_settings()
    return resolved


def connection_key() -> tuple:
    """The settings that decide which cluster account the caches belong to."""
    return (CURRENT.ssh_host, CURRENT.ssh_user, CURRENT.ssh_port, CURRENT.ssh_timeout)


def get_settings() -> dict:
    return {
        "ssh_host": CURRENT.ssh_host,
        "ssh_user": CURRENT.ssh_user,
        "ssh_port": CURRENT.ssh_port,
        "ssh_timeout": CURRENT.ssh_timeout,
        "ssh_config": CURRENT.ssh_config,
        "refresh_ms": CURRENT.refresh_ms,
        "project_scan_dirs": list(CURRENT.project_scan_dirs),
        "notify_jobs": bool(CURRENT.notify_jobs),
        "notify_gpu_idle_min": int(CURRENT.notify_gpu_idle_min),
        "notify_quota": bool(CURRENT.notify_quota),
    }


def ssh_word(value) -> str | None:
    """Return a cleaned SSH host/user, or ``None`` if it is not usable.

    The value becomes part of the ssh destination argument, so a leading
    ``-`` (which ssh would read as an option) or whitespace is rejected.
    """
    word = str(value).strip()
    if word.startswith("-") or any(ch.isspace() for ch in word):
        return None
    return word


def apply_settings(data: dict) -> None:
    """Validate ``data`` and copy the usable values into ``CURRENT``."""
    if "ssh_host" in data:
        host = ssh_word(data["ssh_host"])
        if host:
            CURRENT.ssh_host = host
    if "ssh_user" in data:
        user = ssh_word(data["ssh_user"])
        if user is not None:
            CURRENT.ssh_user = user
    if "ssh_port" in data:
        port = str(data["ssh_port"]).strip()
        if not port or (port.isdigit() and 0 < int(port) < 65536):
            CURRENT.ssh_port = port
    if "ssh_timeout" in data:
        try:
            CURRENT.ssh_timeout = max(2.0, min(60.0, float(data["ssh_timeout"])))
        except (TypeError, ValueError):
            pass
    if "refresh_ms" in data:
        try:
            refresh_ms = int(data["refresh_ms"])
        except (TypeError, ValueError):
            refresh_ms = -1
        if refresh_ms in REFRESH_MS_CHOICES:
            CURRENT.refresh_ms = refresh_ms
    if "project_scan_dirs" in data and isinstance(data["project_scan_dirs"], list):
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in data["project_scan_dirs"]:
            norm = normalize_project_scan_path(item)
            if norm and norm not in seen:
                seen.add(norm)
                cleaned.append(norm)
                if len(cleaned) >= PROJECT_SCAN_DIR_LIMIT:
                    break
        CURRENT.project_scan_dirs = cleaned
    if "notify_jobs" in data and isinstance(data["notify_jobs"], bool):
        CURRENT.notify_jobs = data["notify_jobs"]
    if "notify_gpu_idle_min" in data and not isinstance(data["notify_gpu_idle_min"], bool):
        try:
            idle_min = int(data["notify_gpu_idle_min"])
        except (TypeError, ValueError):
            idle_min = -1
        if idle_min in NOTIFY_GPU_IDLE_CHOICES:
            CURRENT.notify_gpu_idle_min = idle_min
    if "notify_quota" in data and isinstance(data["notify_quota"], bool):
        CURRENT.notify_quota = data["notify_quota"]


def load_saved_settings() -> None:
    """Apply settings saved by an earlier run, if there are any."""
    path = settings_file()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (OSError, ValueError) as exc:
        print(f"[madar-dashboard] ignoring unreadable settings file {path}: {exc}")
        return
    if isinstance(data, dict):
        apply_settings(data)


def save_settings() -> str:
    """Write the current settings to disk; return an error message or ``""``."""
    path = settings_file()
    current = get_settings()
    saved = {key: current[key] for key in _SAVED_SETTING_KEYS}
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(saved, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        print(f"[madar-dashboard] could not save settings to {path}: {exc}")
        return str(exc)
    return ""
