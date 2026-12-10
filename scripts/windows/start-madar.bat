@echo off
rem Madar HPC Monitor, browser version, run from source on Windows.
rem The Tauri desktop installer (GitHub Releases / apps\desktop) needs no Python.
cd /d "%~dp0\..\.."
where py >nul 2>nul && (py -3 server.py --browser --single-instance %*) || (python server.py --browser --single-instance %*)
