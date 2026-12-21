"""Run commands on the cluster through the local OpenSSH client.

The dashboard never handles passwords: ``BatchMode=yes`` makes ssh fail
instead of prompting, so only key or agent based logins work. That is the
same on every platform; only where the ``ssh`` binary lives differs
(``/usr/bin/ssh`` on macOS and Linux, ``System32\\OpenSSH`` on Windows).
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from . import settings
from .remote import TEST_COMMAND
from .settings import ssh_word

# Keep Windows from flashing a console window for every ssh.exe call.
_SUBPROCESS_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_OCTAL_ESCAPE_RE = re.compile(r"(\\\d{3})+")


def find_ssh() -> str:
    if settings.CURRENT.ssh_bin:
        return settings.CURRENT.ssh_bin
    if os.name == "nt":
        system_ssh = Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "OpenSSH" / "ssh.exe"
        if system_ssh.exists():
            return str(system_ssh)
    return shutil.which("ssh") or "ssh"


def _control_socket_dir() -> Path | None:
    """Return a private (0700) directory short enough for OpenSSH Unix control sockets."""
    candidates: list[Path] = []
    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg_runtime:
        candidates.append(Path(xdg_runtime) / "wm-ssh")
    uid_fn = getattr(os, "getuid", None)
    uid_tag = str(uid_fn()) if callable(uid_fn) else "user"
    candidates.append(Path("/tmp") / f"wm-ssh-{uid_tag}")
    candidates.append(Path(tempfile.gettempdir()) / f"wm-ssh-{uid_tag}")

    for folder in candidates:
        # %C expands to a 40-char hash; stay well below the 104-byte macOS sun_path limit.
        if len(str(folder)) + 44 >= 100:
            continue
        try:
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            st = folder.lstat()
            if not stat.S_ISDIR(st.st_mode):
                continue
            if callable(uid_fn) and st.st_uid != uid_fn():
                continue
            if st.st_mode & 0o077:
                os.chmod(folder, 0o700)
            return folder
        except OSError:
            continue
    return None


def _multiplex_options() -> list[str]:
    """Return OpenSSH ControlMaster options on POSIX when using a real OpenSSH client."""
    mode = os.environ.get("MADAR_SSH_MULTIPLEX", "").strip().lower()
    if mode in {"0", "false", "no", "off"}:
        return []
    force_enable = mode in {"1", "true", "yes", "on"}
    if not force_enable and (os.name != "posix" or settings.CURRENT.ssh_bin):
        return []
    sock_dir = _control_socket_dir()
    if sock_dir is None:
        return []
    control_path = sock_dir / "%C"
    return [
        "-o", "ControlMaster=auto",
        "-o", "ControlPersist=120",
        "-o", f"ControlPath={control_path}",
    ]


def ssh_command(command: str, host: str | None = None, user: str | None = None, port: str | None = None) -> list[str]:
    """Build the ssh argv; ``host``/``user``/``port`` override the saved settings."""
    host = settings.CURRENT.ssh_host if host is None else host
    user = settings.CURRENT.ssh_user if user is None else user
    port = settings.CURRENT.ssh_port if port is None else port
    target = f"{user}@{host}" if user else host
    args = [
        find_ssh(),
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=10",
        "-o", "ServerAliveInterval=10",
        "-o", "ServerAliveCountMax=2",
        "-o", "StrictHostKeyChecking=accept-new",
    ]
    args.extend(_multiplex_options())
    config = Path(settings.CURRENT.ssh_config).expanduser()
    if settings.CURRENT.ssh_config:
        try:
            if config.exists():
                args.extend(["-F", str(config)])
        except OSError:
            pass
    if port:
        args.extend(["-p", port])
    args.extend([target, command])
    return args


def run_remote(command: str, timeout: float | None = None) -> str:
    completed = subprocess.run(
        ssh_command(command),
        # Never inherit stdin: in --sidecar mode stdin is an open pipe watched
        # by a reader thread, and on Windows inheriting that pipe into ssh.exe
        # deadlocks on the synchronous pipe lock until timeout.
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout or settings.CURRENT.ssh_timeout,
        check=False,
        creationflags=_SUBPROCESS_FLAGS,
    )
    if completed.returncode:
        detail = (completed.stderr or completed.stdout).strip().replace("\n", " ")
        raise RuntimeError(f"SSH command failed ({completed.returncode}): {detail[:240]}")
    return completed.stdout


def clean_login_name(value: str) -> str:
    """Return ``value`` if it looks like a login name, else ``""``."""
    name = (value or "").strip()
    if not name or "|" in name or any(ch.isspace() for ch in name):
        return ""
    return name


# stderr fragments (lower case) -> error kind shown by the dashboard
_SSH_ERROR_KINDS = (
    ("permission denied", "auth"),
    ("too many authentication failures", "auth"),
    ("host key verification failed", "hostkey"),
    ("could not resolve hostname", "dns"),
    ("connection refused", "refused"),
    ("timed out", "timeout"),
    ("no route to host", "unreachable"),
    ("network is unreachable", "unreachable"),
)


def classify_ssh_error(detail: str) -> str:
    lowered = detail.lower()
    for fragment, kind in _SSH_ERROR_KINDS:
        if fragment in lowered:
            return kind
    return "other"


def test_connection(data: dict) -> dict:
    """Try an SSH login with the settings in ``data`` without saving them.

    Missing keys fall back to the settings in use, so the form can be tested
    before it is saved.
    """
    def failure(kind: str, detail: str = "", elapsed_ms: int = 0) -> dict:
        return {"ok": False, "error_kind": kind, "error": detail[:300], "elapsed_ms": elapsed_ms}

    host = ssh_word(data.get("ssh_host", settings.CURRENT.ssh_host))
    user = ssh_word(data.get("ssh_user", settings.CURRENT.ssh_user))
    port = str(data.get("ssh_port", settings.CURRENT.ssh_port)).strip()
    if not host or user is None:
        return failure("invalid", "host or user name is empty or not allowed")
    if port and not (port.isdigit() and 0 < int(port) < 65536):
        return failure("invalid", "port must be a number between 1 and 65535")
    try:
        timeout = max(2.0, min(60.0, float(data.get("ssh_timeout", settings.CURRENT.ssh_timeout))))
    except (TypeError, ValueError):
        timeout = settings.CURRENT.ssh_timeout

    started = time.monotonic()

    def elapsed_ms() -> int:
        return round((time.monotonic() - started) * 1000)

    try:
        completed = subprocess.run(
            ssh_command(TEST_COMMAND, host=host, user=user, port=port),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            creationflags=_SUBPROCESS_FLAGS,
        )
    except subprocess.TimeoutExpired:
        return failure("timeout", f"no answer within {timeout:g}s", elapsed_ms())
    except OSError as exc:
        return failure("ssh_missing", str(exc), elapsed_ms())

    if completed.returncode:
        detail = " ".join((completed.stderr or completed.stdout).split())
        # Windows ssh prints localized system messages as octal escapes.
        detail = _OCTAL_ESCAPE_RE.sub("", detail).strip(" :")
        return failure(classify_ssh_error(detail), detail, elapsed_ms())

    fields = dict(line.split("|", 1) for line in completed.stdout.splitlines() if "|" in line)
    return {
        "ok": True,
        "elapsed_ms": elapsed_ms(),
        "user": clean_login_name(fields.get("USER", "")),
        "hostname": fields.get("HOST", "").strip(),
        "slurm": fields.get("SLURM", "").strip() == "yes",
    }
