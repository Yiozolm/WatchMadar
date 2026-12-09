#!/bin/bash
# Madar HPC Monitor, browser version, for macOS.
#
# Double-click this file in Finder (or run it in Terminal). Keep the window
# open while you use the dashboard; close it or press Ctrl+C to stop.
# Starting it again while it runs just opens the page again.
set -u
cd "$(dirname "$0")/../.." || exit 1

PYTHON=""
for candidate in python3 /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
  if command -v "$candidate" >/dev/null 2>&1 &&
     "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1; then
    PYTHON="$candidate"
    break
  fi
done

if [ -z "$PYTHON" ]; then
  echo "需要 Python 3.9 或更高版本 / Python 3.9 or newer is required."
  echo "在终端运行  xcode-select --install  安装命令行工具（自带 python3），或从 python.org 安装。"
  osascript -e 'display alert "Madar Monitor 需要 Python 3" message "请在终端运行 xcode-select --install 安装命令行工具（自带 python3），然后重新打开本文件。"' >/dev/null 2>&1
  exit 1
fi

echo "Madar HPC Monitor · $("$PYTHON" --version 2>&1) · 关闭此窗口即停止 / close this window to stop"
exec "$PYTHON" server.py --browser --single-instance "$@"
