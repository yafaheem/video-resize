@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

REM Ensure isolated project-local virtual environment (no global installs)
if not exist ".venv\Scripts\python.exe" (
  where py >nul 2>nul
  if %errorlevel%==0 (
    py -3 -m venv .venv
  ) else (
    python -m venv .venv
  )
  if errorlevel 1 exit /b 1
)
set "PYTHON_BIN=.venv\Scripts\python.exe"

if not exist ".bin\ffmpeg.exe" (
  where ffmpeg.exe >nul 2>nul
  if errorlevel 1 (
    "%PYTHON_BIN%" setup_ffmpeg.py
    if errorlevel 1 exit /b 1
  )
)

REM Discover Windows environment, prepopulate studio.config.json, and launch server + browser
"%PYTHON_BIN%" bootstrap.py %*
