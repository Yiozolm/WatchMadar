"""Runs the web app's own tests (tests/web) with Node."""

from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")


@unittest.skipUnless(NODE, "Node.js is not installed")
class WebAppTest(unittest.TestCase):
    def test_app_js(self):
        run = subprocess.run(
            [NODE, str(ROOT / "tests" / "web" / "app.test.js")],
            capture_output=True, text=True, encoding="utf-8", timeout=120,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)


if __name__ == "__main__":
    unittest.main()
