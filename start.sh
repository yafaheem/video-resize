#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

# Ensure isolated project-local virtual environment (no global installs)
if [ ! -x ".venv/bin/python" ]; then
  python3 -m venv .venv
fi
PYTHON_BIN=".venv/bin/python"

# Download standalone FFmpeg/FFprobe into .bin/ if not yet present
if [ ! -x ".bin/ffmpeg" ] && ! command -v ffmpeg >/dev/null 2>&1; then
  "$PYTHON_BIN" setup_ffmpeg.py
fi

# Discover macOS environment, prepopulate studio.config.json, and launch server + browser
exec "$PYTHON_BIN" bootstrap.py "$@"
