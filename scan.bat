@echo off
chcp 65001>nul
cd /d "%~dp0"
set "PY=python"
set "TARGET=workspace\input"
if not "%~1"=="" set "TARGET=%~1"
if "%~2"=="" (
  "%PY%" -m app.main "%TARGET%"
) else (
  "%PY%" -m app.main "%TARGET%" --max-files %~2
)
