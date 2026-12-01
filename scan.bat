@echo off
chcp 65001>nul
cd /d "%~dp0"

rem 默认用 PATH 上的 python（先 conda activate filepilot）。
rem 如果本机的 conda 无法激活，可以设置 FILEPILOT_PYTHON 指向环境里的 python.exe
if defined FILEPILOT_PYTHON (set "PY=%FILEPILOT_PYTHON%") else (set "PY=python")

set "TARGET=workspace\input"
if not "%~1"=="" set "TARGET=%~1"
if "%~2"=="" (
  "%PY%" -m app.main "%TARGET%"
) else (
  "%PY%" -m app.main "%TARGET%" --max-files %~2
)
