"""Madar HPC Resource Monitor: Slurm GPU, job queue and storage dashboard.

Layers (see docs/ARCHITECTURE.md):

* ``remote``, ``ssh``      what runs on the cluster, and how it gets there
* ``slurm``, ``storage``   pure parsers from command output to JSON
* ``collector``            caching, single-flight and background refresh
* ``http_server``          static web UI + JSON API on 127.0.0.1
* ``platforms``            everything that differs between Windows/macOS/Linux
* ``cli``                  entry point and run modes (browser, tray, sidecar)
"""

APP_NAME = "Madar HPC Resource Monitor"
APP_VERSION = "1.1.0"  # Also used by the Windows .exe version resource and checked against the desktop app
