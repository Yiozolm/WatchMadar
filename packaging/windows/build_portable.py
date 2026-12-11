"""Build the single-file portable Windows executable for Madar Monitor.

Run on Windows from the repository root after building the frozen sidecar:

    python packaging/sidecar/build_sidecar.py
    python packaging/windows/build_portable.py

Or pass ``--build-sidecar`` to build both steps in one command.

Output:
    apps/desktop/src-tauri/target/release/bundle/portable/
        Madar Monitor_<version>_x64-portable.exe

The binary embeds ``watchmadar-core.exe`` directly inside the Tauri shell
(Cargo feature ``embedded-sidecar``). On first launch it extracts the core once
into ``%LOCALAPPDATA%\\io.github.yiozolm.watchmadar\\sidecar`` and verifies its
SHA-256 on subsequent launches, while sharing ``settings.local.json`` in
``%LOCALAPPDATA%\\MadarDashboard`` with the NSIS installer build.
"""

from __future__ import annotations

import argparse
import json
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import ROOT, read_app_version  # noqa: E402

DESKTOP_DIR = ROOT / "apps" / "desktop"
TAURI_DIR = DESKTOP_DIR / "src-tauri"
TAURI_CONF = TAURI_DIR / "tauri.conf.json"
CARGO_TOML = TAURI_DIR / "Cargo.toml"
BINARIES_DIR = TAURI_DIR / "binaries"
SIDECAR_SCRIPT = ROOT / "packaging" / "sidecar" / "build_sidecar.py"
SIDECAR_NAME = "watchmadar-core"
BIN_NAME = "watchmadar-desktop"
PORTABLE_FEATURE = "embedded-sidecar"
# Match `tauri build` so Tauri embeds apps/desktop/ui instead of running in dev mode.
CARGO_FEATURES = ("tauri/custom-protocol", PORTABLE_FEATURE)


def host_target_triple() -> str:
    """Return the Rust host target triple for this Windows machine."""
    try:
        out = subprocess.run(["rustc", "-vV"], capture_output=True, text=True, check=True).stdout
        for line in out.splitlines():
            if line.startswith("host:"):
                return line.split(":", 1)[1].strip()
    except (OSError, subprocess.CalledProcessError):
        pass
    machine = platform.machine().lower()
    arch = {"arm64": "aarch64", "aarch64": "aarch64", "x86_64": "x86_64", "amd64": "x86_64"}.get(machine, machine)
    return f"{arch}-pc-windows-msvc"


def windows_arch_label(target: str) -> str:
    """Map a Rust target triple to Tauri's Windows filename architecture suffix."""
    arch = target.split("-", 1)[0].lower()
    return {
        "x86_64": "x64",
        "aarch64": "arm64",
        "i686": "x86",
    }.get(arch, arch)


def portable_filename(product_name: str, version: str, target: str) -> str:
    """Match Tauri's NSIS naming convention (``<product>_<version>_<arch>-portable.exe``)."""
    return f"{product_name}_{version}_{windows_arch_label(target)}-portable.exe"


def sidecar_path_for(target: str) -> Path:
    return BINARIES_DIR / f"{SIDECAR_NAME}-{target}.exe"


def read_desktop_metadata() -> tuple[str, str]:
    conf = json.loads(TAURI_CONF.read_text(encoding="utf-8"))
    product_name = str(conf["productName"])
    version = str(conf["version"])
    core_version = read_app_version()
    if version != core_version:
        raise SystemExit(
            f"Version mismatch: tauri.conf.json has {version}, core/watchmadar/__init__.py has {core_version}"
        )
    return product_name, version


def build_portable(
    target: str,
    build_sidecar_first: bool = False,
    output_dir: Path | None = None,
    offline: bool = False,
) -> Path:
    if sys.platform != "win32":
        raise SystemExit("Windows portable builds must be run on Windows.")
    if "windows" not in target:
        raise SystemExit(f"Expected a Windows Rust target triple, got {target!r}.")

    product_name, version = read_desktop_metadata()
    sidecar = sidecar_path_for(target)
    if build_sidecar_first:
        completed = subprocess.run(
            [sys.executable, str(SIDECAR_SCRIPT), "--target", target],
            cwd=str(ROOT),
            check=False,
        )
        if completed.returncode != 0:
            raise SystemExit(completed.returncode)
    if not sidecar.is_file() or sidecar.stat().st_size == 0:
        raise SystemExit(
            f"Frozen sidecar not found: {sidecar}\n"
            "Build it first with: python packaging/sidecar/build_sidecar.py\n"
            "Or re-run this script with --build-sidecar."
        )

    host_triple = host_target_triple()
    use_explicit_target = target != host_triple
    cmd = [
        "cargo",
        "build",
        "--manifest-path",
        str(CARGO_TOML),
        "--release",
        "--features",
        ",".join(CARGO_FEATURES),
    ]
    if use_explicit_target:
        cmd += ["--target", target]
    if offline:
        cmd.append("--offline")

    started = time.monotonic()
    print(f"Building {product_name} {version} portable ({target})...")
    completed = subprocess.run(cmd, cwd=str(ROOT), check=False)
    if completed.returncode != 0:
        raise SystemExit(completed.returncode)

    release_dir = TAURI_DIR / "target" / (Path(target) / "release" if use_explicit_target else Path("release"))
    built_exe = release_dir / f"{BIN_NAME}.exe"
    if not built_exe.is_file():
        raise SystemExit(f"Cargo finished but {built_exe} was not produced.")

    sidecar_size = sidecar.stat().st_size
    built_size = built_exe.stat().st_size
    if built_size <= sidecar_size:
        raise SystemExit(
            f"Built binary ({built_size} bytes) is not larger than sidecar ({sidecar_size} bytes); "
            f"check that --features {PORTABLE_FEATURE} was applied."
        )
    with built_exe.open("rb") as fh:
        if fh.read(2) != b"MZ":
            raise SystemExit(f"{built_exe} is not a valid Windows PE executable.")

    dest_dir = output_dir or (release_dir / "bundle" / "portable")
    dest_dir.mkdir(parents=True, exist_ok=True)
    for stale in dest_dir.glob("*-portable.exe"):
        if stale.is_file():
            stale.unlink()

    output = dest_dir / portable_filename(product_name, version, target)
    shutil.copy2(built_exe, output)
    elapsed = time.monotonic() - started
    print(f"Built {output} ({output.stat().st_size / (1024 * 1024):.1f} MB) in {elapsed:.0f}s")
    return output


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Build the single-file Windows portable executable")
    parser.add_argument("--target", default=host_target_triple(), help="Windows Rust target triple")
    parser.add_argument(
        "--build-sidecar",
        action="store_true",
        help="Build the frozen watchmadar-core sidecar before compiling the portable exe",
    )
    parser.add_argument("--output-dir", type=Path, help="Override output directory for the portable exe")
    parser.add_argument("--offline", action="store_true", help="Pass --offline to cargo build")
    args = parser.parse_args(argv)
    build_portable(
        target=args.target,
        build_sidecar_first=args.build_sidecar,
        output_dir=args.output_dir,
        offline=args.offline,
    )


if __name__ == "__main__":
    main()
