"""Cross-platform standalone FFmpeg & FFprobe downloader into local .bin/ (no system-wide install)."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

from media_utils import find_binary, get_bin_dir


def _download(url: str, dest: Path) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "FFmpegVideoStudio/1.0"})
    with urllib.request.urlopen(req, timeout=120) as resp, dest.open("wb") as out:
        shutil.copyfileobj(resp, out)


def install_standalone_ffmpeg() -> None:
    bin_dir = get_bin_dir()
    bin_dir.mkdir(parents=True, exist_ok=True)

    if find_binary("ffmpeg") and find_binary("ffprobe"):
        print(f"FFmpeg and FFprobe already available: {find_binary('ffmpeg')}")
        return

    arch = platform.machine().lower()
    if sys.platform == "darwin":
        mac_arch = "arm64" if "arm" in arch or "aarch64" in arch else "amd64"
        urls = {
            "ffmpeg": f"https://ffmpeg.martin-riedl.de/redirect/latest/macos/{mac_arch}/release/ffmpeg.zip",
            "ffprobe": f"https://ffmpeg.martin-riedl.de/redirect/latest/macos/{mac_arch}/release/ffprobe.zip",
        }
        with tempfile.TemporaryDirectory() as tmp:
            for name, url in urls.items():
                zpath = Path(tmp) / f"{name}.zip"
                print(f"Downloading standalone macOS ({mac_arch}) {name} into {bin_dir}...")
                _download(url, zpath)
                with zipfile.ZipFile(zpath, "r") as zf:
                    zf.extractall(bin_dir)
                target = bin_dir / name
                target.chmod(0o755)
                subprocess.run(["xattr", "-dr", "com.apple.quarantine", str(target)], capture_output=True)

    elif sys.platform == "win32":
        win_url = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
        with tempfile.TemporaryDirectory() as tmp:
            zpath = Path(tmp) / "ffmpeg-win.zip"
            print(f"Downloading standalone Windows ffmpeg/ffprobe into {bin_dir}...")
            _download(win_url, zpath)
            with zipfile.ZipFile(zpath, "r") as zf:
                for member in zf.namelist():
                    base = Path(member).name.lower()
                    if base in {"ffmpeg.exe", "ffprobe.exe"}:
                        with zf.open(member) as src, (bin_dir / base).open("wb") as dst:
                            shutil.copyfileobj(src, dst)
    else:
        raise RuntimeError(
            f"Unsupported automatic download platform '{sys.platform}'. "
            "Place ffmpeg and ffprobe binaries in .bin/ or set VIDEO_STUDIO_BIN_DIR."
        )

    print("Standalone binaries ready:")
    print("  ffmpeg :", find_binary("ffmpeg"))
    print("  ffprobe:", find_binary("ffprobe"))


if __name__ == "__main__":
    install_standalone_ffmpeg()
