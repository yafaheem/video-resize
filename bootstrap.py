"""Cross-platform startup discovery script that prepopulates OS-specific settings and launches the app."""

from __future__ import annotations

import argparse
import os
import platform
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any

from config import APP_DIR, CONFIG_FILE, default_platform_values, load_config, save_config
from media_utils import discover_roots, ensure_app_dirs, get_ffmpeg_capabilities


def _find_free_port(host: str, preferred_port: int) -> int:
    """Return preferred_port if available, otherwise scan nearby ports or pick an ephemeral port."""
    for candidate in list(range(preferred_port, preferred_port + 12)) + [0]:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((host, candidate))
                return s.getsockname()[1]
            except OSError:
                continue
    return preferred_port


def discover_and_prepopulate(force_refresh: bool = False) -> dict[str, Any]:
    """Inspect the host OS (Windows vs macOS), hardware encoders, drives, and write studio.config.json."""
    existing: dict[str, Any] = {}
    if CONFIG_FILE.is_file() and not force_refresh:
        existing = load_config()
        cfg = dict(existing)
    else:
        cfg = default_platform_values()

    defaults = default_platform_values()
    cfg["platform"] = defaults["platform"]
    cfg["os_release"] = f"{platform.system()} {platform.release()} ({platform.machine()})"

    # Ensure writable data_dir (fallback to AppData/LocalAppData if workspace is read-only)
    data_dir = Path(cfg["data_dir"])
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        probe_file = data_dir / ".write_test"
        probe_file.write_text("ok", encoding="utf-8")
        probe_file.unlink(missing_ok=True)
    except OSError:
        if sys.platform == "win32":
            fallback = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "FFmpegVideoStudio"
        elif sys.platform == "darwin":
            fallback = Path.home() / "Library" / "Application Support" / "FFmpegVideoStudio"
        else:
            fallback = Path.home() / ".local" / "share" / "FFmpegVideoStudio"
        cfg["data_dir"] = str(fallback)

    # Probe FFmpeg & hardware encoders to prepopulate optimal preset/encoder order
    caps = get_ffmpeg_capabilities(bin_dir_override=cfg.get("bin_dir"))
    encoders = caps.get("encoders") or {}

    if sys.platform == "darwin":
        hw_priority = ["hevc_videotoolbox", "h264_videotoolbox"]
    elif sys.platform == "win32":
        hw_priority = ["hevc_nvenc", "hevc_qsv", "hevc_amf", "h264_nvenc", "h264_qsv", "h264_amf"]
    else:
        hw_priority = ["hevc_nvenc", "hevc_vaapi"]

    detected_hw = [enc for enc in hw_priority if encoders.get(enc)]
    cfg["detected_hw_encoders"] = detected_hw

    # Only set preferred_preset automatically on first generation or forced refresh
    if not existing or force_refresh:
        if "hevc_videotoolbox" in detected_hw:
            cfg["preferred_preset"] = "hevc_balanced"  # Safe CPU quality default, Mac GPU available as 1-click preset
        elif any(e in detected_hw for e in ("hevc_nvenc", "hevc_qsv", "hevc_amf")):
            cfg["preferred_preset"] = "hevc_balanced"

    # Discover mounted Google Drive & local media roots
    roots = discover_roots(extra_roots=cfg.get("extra_media_roots"))
    cfg["discovered_gdrive_roots"] = [r["path"] for r in roots if r["kind"] == "gdrive"]

    save_config(cfg)
    return cfg


def main() -> None:
    parser = argparse.ArgumentParser(description="Environment discovery & launcher for FFmpeg Video Studio")
    parser.add_argument("--refresh-config", action="store_true", help="Regenerate studio.config.json from current OS environment")
    parser.add_argument("--setup-only", action="store_true", help="Only prepopulate studio.config.json without starting the server")
    parser.add_argument("--no-browser", action="store_true", help="Do not open the web browser automatically")
    parser.add_argument("--host", default=None, help="Override bind host")
    parser.add_argument("--port", type=int, default=None, help="Override bind port")
    args = parser.parse_args()

    cfg = discover_and_prepopulate(force_refresh=args.refresh_config)
    ensure_app_dirs()

    print(f"[bootstrap] Platform: {cfg.get('os_release')} ({cfg['platform']})")
    print(f"[bootstrap] Config file: {CONFIG_FILE}")
    print(f"[bootstrap] Bin dir: {cfg['bin_dir']}")
    print(f"[bootstrap] Data dir: {cfg['data_dir']}")
    if cfg.get("detected_hw_encoders"):
        print(f"[bootstrap] Hardware encoders: {', '.join(cfg['detected_hw_encoders'])}")
    if cfg.get("discovered_gdrive_roots"):
        print(f"[bootstrap] Google Drive mounts: {', '.join(cfg['discovered_gdrive_roots'])}")

    if args.setup_only:
        return

    host = args.host or cfg.get("host", "127.0.0.1")
    requested_port = args.port or int(cfg.get("port", 8765))
    port = _find_free_port(host, requested_port)
    if port != requested_port:
        print(f"[bootstrap] Port {requested_port} busy; using free port {port}")

    open_browser = (not args.no_browser) and bool(cfg.get("open_browser", True))
    url = f"http://{host}:{port}"
    if open_browser:
        def _open() -> None:
            time.sleep(0.9)
            webbrowser.open(url)
        threading.Thread(target=_open, daemon=True).start()

    from server import run_server
    run_server(host=host, port=port)


if __name__ == "__main__":
    main()
