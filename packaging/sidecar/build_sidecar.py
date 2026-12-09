"""Build the dashboard core as the desktop app's sidecar executable.

PyInstaller cannot cross-compile, so run this on the platform you build the
desktop app for, from the repository root:

    python3 packaging/sidecar/build_sidecar.py          # frozen single-file binary (for release builds)
    python3 packaging/sidecar/build_sidecar.py --dev    # tiny launcher that runs ./core from source (macOS/Linux)

Output: apps/desktop/src-tauri/binaries/watchmadar-core-<target-triple>[.exe],
the file name Tauri's ``bundle.externalBin`` looks for. The ``--dev`` launcher
needs ``python3`` (3.9+) at run time and points at this checkout, so use it
only for ``npm run tauri dev`` on your own machine.
"""

from __future__ import annotations

import argparse
import os
import platform
import shlex
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import CORE_DIR, ENTRY_SCRIPT, EXCLUDED_MODULES, ROOT, read_app_version, web_data_args  # noqa: E402

NAME = "watchmadar-core"
BINARIES_DIR = ROOT / "apps" / "desktop" / "src-tauri" / "binaries"
BUILD_DIR = ROOT / "build" / "sidecar"


def host_target_triple() -> str:
    """The Rust target triple of this machine (what Tauri appends to sidecar names)."""
    try:
        out = subprocess.run(["rustc", "-vV"], capture_output=True, text=True, check=True).stdout
        for line in out.splitlines():
            if line.startswith("host:"):
                return line.split(":", 1)[1].strip()
    except (OSError, subprocess.CalledProcessError):
        pass
    machine = platform.machine().lower()
    arch = {"arm64": "aarch64", "aarch64": "aarch64", "x86_64": "x86_64", "amd64": "x86_64"}.get(machine, machine)
    if sys.platform == "darwin":
        return f"{arch}-apple-darwin"
    if sys.platform == "win32":
        return f"{arch}-pc-windows-msvc"
    return f"{arch}-unknown-linux-gnu"


def platform_hidden_imports() -> list[str]:
    """``watchmadar.platforms.current()`` imports its module lazily; name it for PyInstaller."""
    if sys.platform == "win32":
        return ["watchmadar.platforms.windows", "watchmadar.platforms.win32"]
    if sys.platform == "darwin":
        return ["watchmadar.platforms.macos"]
    return ["watchmadar.platforms.linux"]


def output_path(target: str) -> Path:
    suffix = ".exe" if "windows" in target else ""
    return BINARIES_DIR / f"{NAME}-{target}{suffix}"


def build_frozen(target: str, clean: bool) -> Path:
    try:
        import PyInstaller  # noqa: F401
    except ImportError as exc:
        raise SystemExit(
            "PyInstaller is not installed for this Python.\n"
            f"Install it with: {sys.executable} -m pip install pyinstaller"
        ) from exc
    if target != host_target_triple():
        raise SystemExit(
            f"PyInstaller builds for the machine it runs on ({host_target_triple()}), not {target}.\n"
            "Run this script on a matching machine, e.g. a macos-13 runner for x86_64-apple-darwin."
        )

    sep = ";" if os.name == "nt" else ":"
    args = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--onefile",
        # A console program: the desktop app reads the READY line from stdout
        # and hides the window itself (CREATE_NO_WINDOW on Windows).
        "--console",
        "--noupx",
        f"--name={NAME}-{target}",
        f"--paths={CORE_DIR}",
        f"--distpath={BINARIES_DIR}",
        f"--workpath={BUILD_DIR / 'work'}",
        f"--specpath={BUILD_DIR}",
    ]
    if clean:
        args.append("--clean")
    args += [f"--hidden-import={module}" for module in platform_hidden_imports()]
    args += web_data_args(sep)
    args += [f"--exclude-module={module}" for module in EXCLUDED_MODULES]
    args.append(str(ENTRY_SCRIPT))

    started = time.monotonic()
    print(f"Building {NAME} {read_app_version()} for {target}...")
    completed = subprocess.run(args, cwd=str(ROOT), check=False)
    if completed.returncode != 0:
        raise SystemExit(completed.returncode)
    output = output_path(target)
    if not output.exists():
        raise SystemExit(f"PyInstaller finished but {output} was not produced")
    print(f"Built {output} ({output.stat().st_size / (1024 * 1024):.1f} MB) in {time.monotonic() - started:.0f}s")
    return output


def write_dev_launcher(target: str) -> Path:
    if os.name == "nt":
        raise SystemExit("--dev is for macOS/Linux; on Windows build the frozen sidecar instead.")
    output = output_path(target)
    output.parent.mkdir(parents=True, exist_ok=True)
    script = f"""#!/bin/sh
# Development sidecar written by packaging/sidecar/build_sidecar.py --dev.
# Runs the core from this checkout with the system python3; not for release builds.
exec python3 {shlex.quote(str(ROOT / "server.py"))} "$@"
"""
    output.write_text(script, encoding="utf-8")
    output.chmod(0o755)
    print(f"Wrote development launcher {output}")
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description="Build the watchmadar-core sidecar for the desktop app")
    parser.add_argument("--target", default=host_target_triple(), help="Rust target triple (default: this machine)")
    parser.add_argument("--dev", action="store_true", help="Write a launcher that runs ./core from source instead")
    parser.add_argument("--clean", action="store_true", help="Discard PyInstaller's cache first")
    args = parser.parse_args()
    BINARIES_DIR.mkdir(parents=True, exist_ok=True)
    stale = [p for p in BINARIES_DIR.glob(f"{NAME}-{args.target}*") if p.is_file()]
    for path in stale:
        path.unlink()
    if args.dev:
        write_dev_launcher(args.target)
    else:
        build_frozen(args.target, args.clean)


if __name__ == "__main__":
    main()
