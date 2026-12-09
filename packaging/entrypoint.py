"""PyInstaller entry script shared by every frozen build.

Built with ``--paths core`` so ``watchmadar`` is found; equivalent to
``python -m watchmadar``.
"""

from watchmadar.cli import main

if __name__ == "__main__":
    main()
