"""Cross-file consistency: versions, sidecar name, bundled web assets."""

from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core"))
sys.path.insert(0, str(ROOT / "packaging"))

import common  # noqa: E402  (packaging/common.py)
from watchmadar import APP_VERSION  # noqa: E402

DESKTOP = ROOT / "apps" / "desktop"


class ProjectLayoutTest(unittest.TestCase):
    def test_versions_match(self):
        tauri_conf = json.loads((DESKTOP / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8"))
        package = json.loads((DESKTOP / "package.json").read_text(encoding="utf-8"))
        cargo = re.search(r'^version\s*=\s*"([^"]+)"', (DESKTOP / "src-tauri" / "Cargo.toml").read_text(encoding="utf-8"), re.M)
        self.assertEqual(common.read_app_version(), APP_VERSION)
        self.assertEqual(tauri_conf["version"], APP_VERSION)
        self.assertEqual(package["version"], APP_VERSION)
        self.assertEqual(cargo.group(1), APP_VERSION)

    def test_sidecar_name_matches_build_script(self):
        tauri_conf = json.loads((DESKTOP / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8"))
        sidecar_rs = (DESKTOP / "src-tauri" / "src" / "sidecar.rs").read_text(encoding="utf-8")
        build_script = (ROOT / "packaging" / "sidecar" / "build_sidecar.py").read_text(encoding="utf-8")
        self.assertEqual(tauri_conf["bundle"]["externalBin"], ["binaries/watchmadar-core"])
        self.assertIn('const SIDECAR: &str = "watchmadar-core";', sidecar_rs)
        self.assertIn('NAME = "watchmadar-core"', build_script)
        self.assertIn('const READY_PREFIX: &str = "WATCHMADAR_READY ";', sidecar_rs)

    def test_adhoc_macos_build_has_no_hardened_runtime(self):
        """Hardened runtime turns on library validation, and an ad-hoc signed process may then
        load only Apple's libraries, so the core could not load its bundled Python (1.1.0-1.1.2).
        Turn it back on only together with a Developer ID signature for notarisation."""
        macos = json.loads((DESKTOP / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8"))["bundle"]["macOS"]
        if macos.get("signingIdentity") == "-":
            self.assertIs(macos.get("hardenedRuntime"), False)

    def test_ready_prefix_matches_core(self):
        from watchmadar import cli

        sidecar_rs = (DESKTOP / "src-tauri" / "src" / "sidecar.rs").read_text(encoding="utf-8")
        self.assertIn(f'const READY_PREFIX: &str = "{cli.READY_PREFIX}";', sidecar_rs)

    def test_web_assets_exist_and_are_referenced(self):
        index = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        for asset in common.STATIC_ASSETS:
            self.assertTrue((ROOT / "web" / asset).is_file(), asset)
        for ref in ("app.js", "styles.css", "logo.png"):
            self.assertIn(ref, index)

    def test_desktop_icons_present(self):
        icons = DESKTOP / "src-tauri" / "icons"
        tauri_conf = json.loads((DESKTOP / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8"))
        for icon in tauri_conf["bundle"]["icon"]:
            self.assertTrue((DESKTOP / "src-tauri" / icon).is_file(), icon)
        for name in ("tray-template.png", "tray.png"):
            self.assertTrue((icons / name).is_file(), name)

    def test_windows_portable_config_matches_desktop_crate(self):
        sys.path.insert(0, str(ROOT / "packaging" / "windows"))
        import build_portable  # noqa: E402

        cargo_toml = (DESKTOP / "src-tauri" / "Cargo.toml").read_text(encoding="utf-8")
        build_rs = (DESKTOP / "src-tauri" / "build.rs").read_text(encoding="utf-8")
        self.assertIn(f"{build_portable.PORTABLE_FEATURE} = []", cargo_toml)
        self.assertIn(f'feature = "{build_portable.PORTABLE_FEATURE}"', build_rs)
        self.assertIn("tauri/custom-protocol", build_portable.CARGO_FEATURES)
        self.assertIn(f'name = "{build_portable.BIN_NAME}"', cargo_toml)
        self.assertEqual(build_portable.windows_arch_label("x86_64-pc-windows-msvc"), "x64")
        self.assertEqual(build_portable.windows_arch_label("aarch64-pc-windows-msvc"), "arm64")
        self.assertEqual(
            build_portable.portable_filename("Madar Monitor", APP_VERSION, "x86_64-pc-windows-msvc"),
            f"Madar Monitor_{APP_VERSION}_x64-portable.exe",
        )


if __name__ == "__main__":
    unittest.main()
