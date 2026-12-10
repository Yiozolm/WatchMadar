"""Start a built watchmadar-core and wait for its READY line, as the desktop app does.

    python packaging/sidecar/smoke_test.py PATH/TO/watchmadar-core

CI runs this on the signed copy inside the packaged macOS app. Signing problems
only show up once that copy is launched: in 1.1.0-1.1.2, hardened runtime on an
ad-hoc signature made macOS refuse the Python runtime the core unpacks, so the
app opened but its background service never started.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

from watchmadar.cli import READY_PREFIX  # noqa: E402

TIMEOUT = 120  # seconds; the onefile core unpacks itself on first start


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    binary = argv[1]
    proc = subprocess.Popen(
        [binary, "--sidecar", "--port", "18766"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    output: list[str] = []
    ready: list[str] = []

    def read_output() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            output.append(line.rstrip("\n"))
            if line.startswith(READY_PREFIX) and not ready:
                ready.append(line[len(READY_PREFIX):])

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    deadline = time.monotonic() + TIMEOUT
    while not ready and proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.2)

    if not ready:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        reader.join(timeout=5)
        print(f"FAIL: no {READY_PREFIX.strip()} line from {binary} (exit code {proc.returncode})")
        print("\n".join(output[-60:]))
        return 1

    info = json.loads(ready[0])
    print(f"OK: core {info.get('version')} ready at {info.get('url')} (pid {info.get('pid')})")
    # The core stops by itself once its stdin closes, as when the desktop app exits.
    assert proc.stdin is not None
    proc.stdin.close()
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        print("FAIL: the core did not exit after stdin was closed")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
