@echo off
chcp 65001>nul
cd /d "%~dp0"

rem Use python from PATH (activate the env first: conda activate filepilot).
rem If conda activation does not work, set FILEPILOT_PYTHON to the env's python.exe
if defined FILEPILOT_PYTHON (set "PY=%FILEPILOT_PYTHON%") else (set "PY=python")

"%PY%" scripts\ask_agent.py %*
