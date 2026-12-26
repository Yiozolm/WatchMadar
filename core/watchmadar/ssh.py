"""Run commands on the cluster through the local OpenSSH client.

The dashboard never handles passwords: ``BatchMode=yes`` makes ssh fail
instead of prompting, so only key or agent based logins work. That is the
same on every platform; only where the ``ssh`` binary lives differs
(``/usr/bin/ssh`` on macOS and Linux, ``System32\\OpenSSH`` on Windows).
"""

from __future__ import annotations

import atexit
import os
import queue
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from collections import deque
from pathlib import Path

from . import settings
from .remote import TEST_COMMAND
from .settings import ssh_word

# Keep Windows from flashing a console window for every ssh.exe call.
_SUBPROCESS_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_OCTAL_ESCAPE_RE = re.compile(r"(\\\d{3})+")
_PERSISTENT_IDLE_SECONDS = 600.0
_PERSISTENT_MAX_TIMEOUT = 60.0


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


def _should_use_persistent_ssh() -> bool:
    """Use a persistent read-only ``ssh -T`` shell where OpenSSH lacks ControlMaster."""
    mode = os.environ.get("MADAR_SSH_MULTIPLEX", "").strip().lower()
    if mode in {"0", "false", "no", "off"}:
        return False
    if mode == "persistent":
        return True
    if mode in {"1", "true", "yes", "on"}:
        return os.name == "nt"
    return os.name == "nt" and not settings.CURRENT.ssh_bin


def _ssh_base_args(
    host: str | None = None,
    user: str | None = None,
    port: str | None = None,
    *,
    multiplex_opts: list[str] | None = None,
    disable_tty: bool = False,
) -> tuple[list[str], str]:
    host = settings.CURRENT.ssh_host if host is None else host
    user = settings.CURRENT.ssh_user if user is None else user
    port = settings.CURRENT.ssh_port if port is None else port
    target = f"{user}@{host}" if user else host
    args = [find_ssh()]
    if disable_tty:
        args.append("-T")
    args.extend([
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=10",
        "-o", "ServerAliveInterval=10",
        "-o", "ServerAliveCountMax=2",
        "-o", "StrictHostKeyChecking=accept-new",
    ])
    if multiplex_opts:
        args.extend(multiplex_opts)
    config = Path(settings.CURRENT.ssh_config).expanduser()
    if settings.CURRENT.ssh_config:
        try:
            if config.exists():
                args.extend(["-F", str(config)])
        except OSError:
            pass
    if port:
        args.extend(["-p", port])
    return args, target


def ssh_command(command: str, host: str | None = None, user: str | None = None, port: str | None = None) -> list[str]:
    """Build the ssh argv; ``host``/``user``/``port`` override the saved settings."""
    args, target = _ssh_base_args(host=host, user=user, port=port, multiplex_opts=_multiplex_options())
    args.extend([target, command])
    return args


def ssh_persistent_command(host: str | None = None, user: str | None = None, port: str | None = None) -> list[str]:
    """Build the argv for a persistent non-TTY POSIX shell session over SSH."""
    args, target = _ssh_base_args(host=host, user=user, port=port, disable_tty=True)
    args.extend([target, "exec /bin/sh"])
    return args


class _PersistentSshSession:
    """Serialize fast read-only probes over a single ``ssh -T exec /bin/sh`` channel.

    Uses fresh child pipes (detached from the sidecar's watched stdin pipe),
    random framing markers, a reader thread for exact per-command timeouts on
    Windows, and clean teardown on errors or connection settings changes.

    ``_run_lock`` is held for a whole command, up to its timeout. ``_lock`` only
    guards the fields and is never held while waiting for the cluster, so
    :meth:`reset` and :meth:`stats` return at once even when a command hangs.
    """

    def __init__(self) -> None:
        self._run_lock = threading.Lock()
        self._lock = threading.Lock()
        self._resets = 0
        self._proc: subprocess.Popen[bytes] | None = None
        self._key: tuple | None = None
        self._stdout_q: queue.Queue[bytes | None] | None = None
        self._stderr_lock = threading.Lock()
        self._stderr_lines: deque[str] = deque(maxlen=80)
        self._last_used = 0.0
        self._connect_count = 0
        self._reused_calls = 0
        self._fallback_count = 0

    def _session_key(self) -> tuple:
        return (
            find_ssh(),
            settings.CURRENT.ssh_host,
            settings.CURRENT.ssh_user,
            settings.CURRENT.ssh_port,
            settings.CURRENT.ssh_config,
        )

    def _detach_locked(self) -> subprocess.Popen[bytes] | None:
        proc = self._proc
        self._proc = None
        self._key = None
        self._stdout_q = None
        self._last_used = 0.0
        return proc

    @staticmethod
    def _stop(proc: subprocess.Popen[bytes] | None) -> None:
        """End the ssh process. Its reader threads see EOF then and close their pipes."""
        if proc is None:
            return
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                    proc.wait(timeout=1.5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        # Only now: closing it first could wait for a write that is still blocked.
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass

    def _discard(self, proc: subprocess.Popen[bytes]) -> None:
        with self._lock:
            if self._proc is proc:
                self._detach_locked()
        self._stop(proc)

    def reset(self) -> None:
        """Close the session at once; a command running in it fails and is not repeated."""
        with self._lock:
            self._resets += 1
            out_q = self._stdout_q
            proc = self._detach_locked()
        self._stop(proc)
        if out_q is not None:
            out_q.put(None)  # EOF for the waiting command, even if a child of ssh keeps the pipe open

    def stats(self) -> dict:
        with self._lock:
            return {
                "active": bool(self._proc is not None and self._proc.poll() is None),
                "connect_count": self._connect_count,
                "reused_calls": self._reused_calls,
                "fallback_count": self._fallback_count,
            }

    def record_fallback(self) -> None:
        with self._lock:
            self._fallback_count += 1

    def _spawn_locked(self, key: tuple) -> tuple[subprocess.Popen[bytes], queue.Queue[bytes | None]]:
        with self._stderr_lock:
            self._stderr_lines.clear()
        proc = subprocess.Popen(
            ssh_persistent_command(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=-1,
            creationflags=_SUBPROCESS_FLAGS,
        )
        out_q: queue.Queue[bytes | None] = queue.Queue()

        def _read_stdout() -> None:
            try:
                assert proc.stdout is not None
                while True:
                    line = proc.stdout.readline()
                    if not line:
                        break
                    out_q.put(line)
            except (OSError, ValueError):
                pass
            finally:
                out_q.put(None)
                proc.stdout.close()

        def _read_stderr() -> None:
            try:
                assert proc.stderr is not None
                while True:
                    line = proc.stderr.readline()
                    if not line:
                        break
                    text = line.decode("utf-8", errors="replace").rstrip("\r\n")
                    if text:
                        with self._stderr_lock:
                            self._stderr_lines.append(text)
            except (OSError, ValueError):
                pass
            finally:
                proc.stderr.close()

        threading.Thread(target=_read_stdout, name="ssh-mux-out", daemon=True).start()
        threading.Thread(target=_read_stderr, name="ssh-mux-err", daemon=True).start()
        self._proc = proc
        self._key = key
        self._stdout_q = out_q
        self._last_used = time.monotonic()
        self._connect_count += 1
        return proc, out_q

    def _drain_stderr(self) -> str:
        with self._stderr_lock:
            detail = " ".join(self._stderr_lines)
            self._stderr_lines.clear()
        return _OCTAL_ESCAPE_RE.sub("", detail).strip(" :")

    def _execute_once(
        self, proc: subprocess.Popen[bytes], out_q: queue.Queue[bytes | None], command: str, timeout: float
    ) -> tuple[str | None, int | None, bool, str]:
        assert proc.stdin is not None
        token = secrets.token_hex(12)
        begin = f"__WM_BEGIN_{token}__"
        end = f"__WM_END_{token}__"
        heredoc = f"__WM_CMD_{token}__"
        cmd_text = command.replace("\r\n", "\n").rstrip("\n")
        frame = (
            f"__wm_cmd=$(cat <<'{heredoc}'\n"
            f"{cmd_text}\n"
            f"{heredoc}\n"
            f")\n"
            f"printf '%s\\n' '{begin}'\n"
            f"( eval \"$__wm_cmd\" ) </dev/null\n"
            f"__wm_rc=$?\n"
            f"printf '\\n%s:%d\\n' '{end}' \"$__wm_rc\"\n"
            f"unset __wm_cmd __wm_rc\n"
        )
        with self._stderr_lock:
            self._stderr_lines.clear()

        try:
            proc.stdin.write(frame.encode("utf-8"))
            proc.stdin.flush()
        except (OSError, ValueError) as exc:  # ValueError: reset() closed the pipe
            detail = self._drain_stderr() or str(exc)
            self._discard(proc)
            return None, None, False, detail

        deadline = time.monotonic() + timeout
        saw_begin = False
        captured: list[str] = []
        end_prefix = end + ":"
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._discard(proc)
                raise subprocess.TimeoutExpired(cmd=["ssh", settings.CURRENT.ssh_host], timeout=timeout)
            try:
                raw_line = out_q.get(timeout=remaining)
            except queue.Empty:
                self._discard(proc)
                raise subprocess.TimeoutExpired(cmd=["ssh", settings.CURRENT.ssh_host], timeout=timeout)
            if raw_line is None:
                time.sleep(0.02)
                detail = self._drain_stderr()
                self._discard(proc)
                return None, None, saw_begin, detail
            line = raw_line.decode("utf-8", errors="replace")
            stripped = line.rstrip("\r\n")
            if not saw_begin:
                if stripped == begin:
                    saw_begin = True
                continue
            if stripped.startswith(end_prefix):
                try:
                    rc = int(stripped[len(end_prefix):].strip())
                except ValueError:
                    rc = 1
                with self._lock:
                    if self._proc is proc:
                        self._last_used = time.monotonic()
                out = "".join(captured)
                # Strip exactly the single '\n' prepended before the end marker.
                if out.endswith("\n"):
                    out = out[:-1]
                if rc != 0:
                    # Wait briefly so the stderr reader thread can flush lines written right before exit.
                    with self._stderr_lock:
                        need_wait = not self._stderr_lines
                    if need_wait:
                        time.sleep(0.03)
                return out, rc, True, self._drain_stderr()
            captured.append(line)

    def _acquire(self, resets: int) -> tuple[subprocess.Popen[bytes], queue.Queue[bytes | None], bool]:
        """The process to use, its output queue, and whether it was already running."""
        key = self._session_key()
        with self._lock:
            self._check_not_reset_locked(resets)
            now = time.monotonic()
            if (
                self._proc is not None
                and self._stdout_q is not None
                and self._proc.poll() is None
                and self._key == key
                and (self._last_used == 0.0 or (now - self._last_used) < _PERSISTENT_IDLE_SECONDS)
            ):
                self._reused_calls += 1
                return self._proc, self._stdout_q, True
            stale = self._detach_locked()
        self._stop(stale)
        with self._lock:
            self._check_not_reset_locked(resets)
            proc, out_q = self._spawn_locked(key)
        return proc, out_q, False

    def _check_not_reset_locked(self, resets: int) -> None:
        # Repeating the command now would send it to the newly saved host.
        if resets != self._resets:
            raise RuntimeError("SSH session was closed: the connection settings changed")

    def run(self, command: str, timeout: float) -> tuple[bool, str]:
        with self._run_lock:
            with self._lock:
                resets = self._resets
            for attempt in range(2):
                proc, out_q, alive = self._acquire(resets)
                stdout, rc, saw_begin, detail = self._execute_once(proc, out_q, command, timeout)
                if rc is not None and stdout is not None:
                    if rc != 0:
                        msg = detail or stdout.strip().replace("\n", " ")
                        raise RuntimeError(f"SSH command failed ({rc}): {msg[:240]}")
                    return False, stdout
                with self._lock:
                    self._check_not_reset_locked(resets)
                if alive and attempt == 0:
                    continue
                if not saw_begin and classify_ssh_error(detail) == "other":
                    self.record_fallback()
                    return True, ""
                raise RuntimeError(f"SSH command failed (255): {detail[:240]}")
        return True, ""


_PERSISTENT_SESSION = _PersistentSshSession()


def reset_sessions() -> None:
    """Close any cached persistent SSH session (on exit or connection change)."""
    _PERSISTENT_SESSION.reset()


def transport_stats() -> dict:
    """Return lightweight metadata about the active SSH multiplexing mode."""
    if _should_use_persistent_ssh():
        mode = "persistent"
    elif _multiplex_options():
        mode = "controlmaster"
    else:
        mode = "oneshot"
    return {"mode": mode, **_PERSISTENT_SESSION.stats()}


atexit.register(reset_sessions)


def _run_oneshot(command: str, timeout: float) -> str:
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
        timeout=timeout,
        check=False,
        creationflags=_SUBPROCESS_FLAGS,
    )
    if completed.returncode:
        detail = (completed.stderr or completed.stdout).strip().replace("\n", " ")
        raise RuntimeError(f"SSH command failed ({completed.returncode}): {detail[:240]}")
    return completed.stdout


def run_remote(command: str, timeout: float | None = None, *, persistent: bool = True) -> str:
    effective_timeout = float(timeout or settings.CURRENT.ssh_timeout)
    if persistent and effective_timeout <= _PERSISTENT_MAX_TIMEOUT and _should_use_persistent_ssh():
        try:
            need_fallback, stdout = _PERSISTENT_SESSION.run(command, effective_timeout)
            if not need_fallback:
                return stdout
        except OSError:
            _PERSISTENT_SESSION.record_fallback()
    return _run_oneshot(command, effective_timeout)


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
