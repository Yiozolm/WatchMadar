#!/bin/sh
# Madar HPC Monitor, browser version, for Linux. Ctrl+C stops it.
cd "$(dirname "$0")/../.." || exit 1
exec python3 server.py --browser --single-instance "$@"
