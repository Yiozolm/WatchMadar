"""The HTTP API answers exactly like the original single-file server (v1.0.0).

Starts ``server.py`` against the offline fake cluster (tests/fake_cluster),
exercises every endpoint and compares the results with tests/golden, which
were recorded from the original code before the restructuring.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from support.api_capture import capture  # noqa: E402


@unittest.skipIf(os.name == "nt", "the fake cluster's command stubs are bash scripts")
class ApiRegressionTest(unittest.TestCase):
    def test_api_matches_golden_files(self):
        out = Path(tempfile.mkdtemp(prefix="madar-api-"))
        capture(out, [sys.executable, str(ROOT / "server.py"), "--port", "{port}", "--no-browser", "--no-tray"], cwd=str(ROOT))
        golden_files = sorted((ROOT / "tests" / "golden").glob("*.json"))
        self.assertTrue(golden_files)
        for golden in golden_files:
            with self.subTest(file=golden.name):
                expected = json.loads(golden.read_text(encoding="utf-8"))
                actual = json.loads((out / golden.name).read_text(encoding="utf-8"))
                self.assertEqual(actual, expected)


if __name__ == "__main__":
    unittest.main()
