"""Compatibility launcher: ``python server.py`` keeps working on every platform.

The application lives in the ``watchmadar`` package under ``core/``; this file
only puts that folder on ``sys.path`` and runs it. It is the same as running
``python -m watchmadar`` from inside ``core/``. Run ``python server.py --help``
for the options.
"""

import sys
from pathlib import Path

if sys.version_info < (3, 9):
    sys.exit("Madar dashboard needs Python 3.9 or newer (found %d.%d)." % sys.version_info[:2])

sys.path.insert(0, str(Path(__file__).resolve().parent / "core"))

from watchmadar.cli import main  # noqa: E402

if __name__ == "__main__":
    main()
