@echo off
chcp 65001>nul
cd /d "%~dp0"

rem Choose the interpreter.
rem Use python from PATH (activate the env first: conda activate filepilot).
rem If conda activation does not work, set FILEPILOT_PYTHON to the env's python.exe
if not defined FILEPILOT_PYTHON set "FILEPILOT_PYTHON=python"

"%FILEPILOT_PYTHON%" scripts\ask_agent.py %*
