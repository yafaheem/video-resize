#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
mkdir -p .bin

ARCH="$(uname -m)"
if [ "$ARCH" = "arm64" ]; then
  FFMPEG_URL="https://ffmpeg.martin-riedl.de/redirect/latest/macos/arm64/release/ffmpeg.zip"
  FFPROBE_URL="https://ffmpeg.martin-riedl.de/redirect/latest/macos/arm64/release/ffprobe.zip"
else
  FFMPEG_URL="https://ffmpeg.martin-riedl.de/redirect/latest/macos/amd64/release/ffmpeg.zip"
  FFPROBE_URL="https://ffmpeg.martin-riedl.de/redirect/latest/macos/amd64/release/ffprobe.zip"
fi

echo "Downloading standalone ffmpeg ($ARCH) into .bin/..."
curl -fL "$FFMPEG_URL" -o .bin/ffmpeg.zip
unzip -oq .bin/ffmpeg.zip -d .bin
rm -f .bin/ffmpeg.zip

echo "Downloading standalone ffprobe ($ARCH) into .bin/..."
curl -fL "$FFPROBE_URL" -o .bin/ffprobe.zip
unzip -oq .bin/ffprobe.zip -d .bin
rm -f .bin/ffprobe.zip

chmod +x .bin/ffmpeg .bin/ffprobe
xattr -dr com.apple.quarantine .bin/ffmpeg .bin/ffprobe 2>/dev/null || true

echo "Installed standalone binaries:"
.bin/ffmpeg -version | head -n 1
.bin/ffprobe -version | head -n 1
