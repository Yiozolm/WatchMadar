The desktop app's background service goes here, built per platform by

    python3 packaging/sidecar/build_sidecar.py          # release: frozen single file (PyInstaller)
    python3 packaging/sidecar/build_sidecar.py --dev    # development: runs ./core with python3

It is named `watchmadar-core-<rust-target-triple>` (plus `.exe` on Windows),
for example `watchmadar-core-aarch64-apple-darwin`, which is what Tauri's
`bundle.externalBin` expects. The files are not committed.
