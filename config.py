"""Cross-platform configuration loader with environment-variable and startup-discovery overrides."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

APP_DIR = Path(__file__).resolve().parent
CONFIG_FILE = APP_DIR / "studio.config.json"


def default_platform_values() -> dict[str, Any]:
    """Return baseline defaults tailored to the current operating system."""
    is_win = sys.platform == "win32"
    is_mac = sys.platform == "darwin"

    if is_win:
        default_data_dir = str(APP_DIR / ".studio_data")
        default_media_dir = str(Path.home() / "Videos")
        default_hw_order = ["hevc_nvenc", "hevc_qsv", "hevc_amf", "libx265"]
        platform_name = "windows"
    elif is_mac:
        default_data_dir = str(APP_DIR / ".studio_data")
        default_media_dir = str(Path.home() / "Movies")
        default_hw_order = ["hevc_videotoolbox", "libx265"]
        platform_name = "macos"
    else:
        default_data_dir = str(APP_DIR / ".studio_data")
        default_media_dir = str(Path.home() / "Videos")
        default_hw_order = ["libx265"]
        platform_name = sys.platform

    return {
        "platform": platform_name,
        "host": "127.0.0.1",
        "port": 8765,
        "open_browser": True,
        "bin_dir": str(APP_DIR / ".bin"),
        "data_dir": default_data_dir,
        "default_media_dir": default_media_dir,
        "extra_media_roots": [],
        "preferred_preset": "hevc_balanced",
        "preferred_hw_encoders": default_hw_order,
        "max_threads": min(12, max(2, os.cpu_count() or 4)),
        "chunk_size_mb": 16,
    }


def load_config() -> dict[str, Any]:
    """Load effective configuration: OS defaults -> studio.config.json -> environment variables."""
    cfg = default_platform_values()

    if CONFIG_FILE.is_file():
        try:
            saved = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                for k, v in saved.items():
                    if v is not None and v != "":
                        cfg[k] = v
        except Exception:
            pass

    # Explicit environment variable overrides always win
    env_map = {
        "HOST": ("host", str),
        "PORT": ("port", int),
        "VIDEO_STUDIO_OPEN_BROWSER": ("open_browser", lambda s: s.lower() in {"1", "true", "yes"}),
        "VIDEO_STUDIO_BIN_DIR": ("bin_dir", str),
        "VIDEO_STUDIO_DATA_DIR": ("data_dir", str),
        "VIDEO_STUDIO_DEFAULT_PRESET": ("preferred_preset", str),
        "VIDEO_STUDIO_MAX_THREADS": ("max_threads", int),
        "VIDEO_STUDIO_CHUNK_SIZE_MB": ("chunk_size_mb", int),
    }
    for env_key, (cfg_key, caster) in env_map.items():
        val = os.environ.get(env_key)
        if val is not None and val.strip() != "":
            try:
                cfg[cfg_key] = caster(val.strip())
            except ValueError:
                pass

    extra_roots = os.environ.get("VIDEO_STUDIO_MEDIA_ROOTS")
    if extra_roots:
        sep = ";" if sys.platform == "win32" else ":"
        parsed = [p.strip() for p in extra_roots.split(sep) if p.strip()]
        if parsed:
            cfg["extra_media_roots"] = parsed

    return cfg


def save_config(cfg: dict[str, Any]) -> Path:
    """Persist discovered configuration to studio.config.json."""
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    return CONFIG_FILE
