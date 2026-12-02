"""Cross-platform utilities for FFmpeg discovery, ffprobe inspection, filesystem browsing, and renaming."""

from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import string
import subprocess
import sys
from pathlib import Path
from typing import Any

from config import APP_DIR, load_config

VIDEO_EXTENSIONS = {
    ".mov", ".mp4", ".m4v", ".mkv", ".avi", ".webm",
    ".mts", ".m2ts", ".ts", ".flv", ".wmv", ".mpg", ".mpeg", ".3gp",
}


def get_bin_dir(bin_dir_override: str | None = None) -> Path:
    cfg = load_config()
    return Path(bin_dir_override or cfg.get("bin_dir") or (APP_DIR / ".bin")).expanduser()


def get_data_dir() -> Path:
    cfg = load_config()
    return Path(cfg.get("data_dir") or (APP_DIR / ".studio_data")).expanduser()


def get_upload_staging_dir() -> Path:
    return get_data_dir() / "staging_uploads"


def get_output_staging_dir() -> Path:
    return get_data_dir() / "staging_outputs"


def get_frame_cache_dir() -> Path:
    return get_data_dir() / "frame_cache"


def ensure_app_dirs() -> None:
    """Create configured staging and binary directories if they do not exist."""
    get_bin_dir().mkdir(parents=True, exist_ok=True)
    get_upload_staging_dir().mkdir(parents=True, exist_ok=True)
    get_output_staging_dir().mkdir(parents=True, exist_ok=True)
    get_frame_cache_dir().mkdir(parents=True, exist_ok=True)


def subprocess_kwargs() -> dict[str, Any]:
    """Return platform-specific subprocess kwargs (suppresses console popups on Windows)."""
    if sys.platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def find_binary(name: str, bin_dir_override: str | None = None) -> str | None:
    """Locate an executable in configured bin_dir, local .venv, PATH, or OS standard directories."""
    is_win = sys.platform == "win32"
    exe_name = f"{name}.exe" if is_win and not name.lower().endswith(".exe") else name

    bin_dir = get_bin_dir(bin_dir_override)
    venv_bin = APP_DIR / ".venv" / ("Scripts" if is_win else "bin")

    candidate_dirs = [str(bin_dir), str(APP_DIR / ".bin"), str(venv_bin)]
    for directory in candidate_dirs:
        candidate = os.path.join(directory, exe_name)
        if os.path.isfile(candidate) and (is_win or os.access(candidate, os.X_OK)):
            return candidate

    found = shutil.which(exe_name) or shutil.which(name)
    if found:
        return found

    if is_win:
        os_dirs = [
            r"C:\ffmpeg\bin",
            r"C:\Program Files\ffmpeg\bin",
            r"C:\ProgramData\chocolatey\bin",
        ]
    else:
        os_dirs = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]

    for directory in os_dirs:
        candidate = os.path.join(directory, exe_name)
        if os.path.isfile(candidate) and (is_win or os.access(candidate, os.X_OK)):
            return candidate
    return None


def get_ffmpeg_capabilities(bin_dir_override: str | None = None) -> dict[str, Any]:
    """Detect ffmpeg/ffprobe paths, version, CPU/GPU encoders, and quality filters."""
    ffmpeg_bin = find_binary("ffmpeg", bin_dir_override=bin_dir_override)
    ffprobe_bin = find_binary("ffprobe", bin_dir_override=bin_dir_override)
    caps: dict[str, Any] = {
        "ffmpeg_available": bool(ffmpeg_bin),
        "ffprobe_available": bool(ffprobe_bin),
        "ffmpeg_path": ffmpeg_bin,
        "ffprobe_path": ffprobe_bin,
        "version": None,
        "encoders": {},
        "filters": {},
    }
    if not ffmpeg_bin:
        return caps

    sp_kw = subprocess_kwargs()
    try:
        ver_out = subprocess.check_output(
            [ffmpeg_bin, "-version"], stderr=subprocess.STDOUT, text=True, timeout=5, **sp_kw
        )
        caps["version"] = ver_out.splitlines()[0] if ver_out else ""
    except Exception:
        pass

    try:
        enc_out = subprocess.check_output(
            [ffmpeg_bin, "-hide_banner", "-encoders"],
            stderr=subprocess.STDOUT,
            text=True,
            timeout=5,
            **sp_kw,
        )
        target_encoders = [
            "libx265", "libx264", "libsvtav1",
            "hevc_videotoolbox", "h264_videotoolbox",
            "hevc_nvenc", "h264_nvenc",
            "hevc_qsv", "h264_qsv",
            "hevc_amf", "h264_amf",
            "aac", "libopus", "ac3",
        ]
        caps["encoders"] = {
            name: bool(re.search(rf"\b{re.escape(name)}\b", enc_out))
            for name in target_encoders
        }
    except Exception:
        pass

    try:
        flt_out = subprocess.check_output(
            [ffmpeg_bin, "-hide_banner", "-filters"],
            stderr=subprocess.STDOUT,
            text=True,
            timeout=5,
            **sp_kw,
        )
        target_filters = [
            "libvmaf", "ssim", "psnr", "ebur128", "astats",
            "aspectralstats", "silencedetect", "scale2ref",
        ]
        caps["filters"] = {
            name: bool(re.search(rf"\b{re.escape(name)}\b", flt_out))
            for name in target_filters
        }
    except Exception:
        pass

    return caps


def _parse_fraction(val: str | None) -> float | None:
    if not val or val in ("0/0", "N/A"):
        return None
    if "/" in val:
        parts = val.split("/", 1)
        try:
            num = float(parts[0])
            den = float(parts[1])
            return round(num / den, 4) if den != 0 else None
        except ValueError:
            return None
    try:
        return round(float(val), 4)
    except ValueError:
        return None


def _safe_float(val: Any) -> float | None:
    try:
        if val is None or val == "N/A":
            return None
        return float(val)
    except (TypeError, ValueError):
        return None


def _safe_int(val: Any) -> int | None:
    try:
        if val is None or val == "N/A":
            return None
        return int(float(val))
    except (TypeError, ValueError):
        return None


def probe_media(file_path: str | Path) -> dict[str, Any]:
    """Run ffprobe on a media file and return normalized metadata."""
    path = Path(file_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"File not found: {path}")

    ffprobe_bin = find_binary("ffprobe")
    if not ffprobe_bin:
        raise RuntimeError("ffprobe is not installed. Run setup_ffmpeg.py or configure VIDEO_STUDIO_BIN_DIR.")

    cmd = [
        ffprobe_bin,
        "-v", "quiet",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=45, **subprocess_kwargs())
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed for {path.name}: {proc.stderr.strip()}")

    raw = json.loads(proc.stdout or "{}")
    fmt = raw.get("format", {})
    streams = raw.get("streams", [])

    video_stream = next(
        (s for s in streams if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")),
        None,
    )
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    size_bytes = _safe_int(fmt.get("size")) or path.stat().st_size
    duration = _safe_float(fmt.get("duration"))
    overall_bitrate = _safe_int(fmt.get("bit_rate"))
    if overall_bitrate is None and duration and duration > 0:
        overall_bitrate = int((size_bytes * 8) / duration)

    video_info: dict[str, Any] | None = None
    if video_stream:
        r_fps = _parse_fraction(video_stream.get("r_frame_rate"))
        avg_fps = _parse_fraction(video_stream.get("avg_frame_rate"))
        is_vfr = bool(r_fps and avg_fps and abs(r_fps - avg_fps) > 0.35)
        pix_fmt = video_stream.get("pix_fmt") or ""
        bit_depth = 10 if "10" in pix_fmt else (12 if "12" in pix_fmt else 8)
        color_transfer = video_stream.get("color_transfer") or ""
        is_hdr = color_transfer in {"smpte2084", "arib-std-b67"}

        rotation = 0
        for sd in video_stream.get("side_data_list", []):
            if "rotation" in sd:
                rotation = int(sd["rotation"])
        tags = video_stream.get("tags", {})
        if not rotation and "rotate" in tags:
            try:
                rotation = int(tags["rotate"])
            except ValueError:
                pass

        v_dur = _safe_float(video_stream.get("duration")) or duration
        v_bitrate = _safe_int(video_stream.get("bit_rate"))
        nb_frames = _safe_int(video_stream.get("nb_frames"))

        video_info = {
            "index": video_stream.get("index"),
            "codec": video_stream.get("codec_name"),
            "codec_long": video_stream.get("codec_long_name"),
            "codec_tag": video_stream.get("codec_tag_string"),
            "profile": video_stream.get("profile"),
            "width": _safe_int(video_stream.get("width")),
            "height": _safe_int(video_stream.get("height")),
            "pix_fmt": pix_fmt,
            "bit_depth": bit_depth,
            "color_space": video_stream.get("color_space"),
            "color_transfer": color_transfer or None,
            "color_primaries": video_stream.get("color_primaries"),
            "is_hdr": is_hdr,
            "r_fps": r_fps,
            "avg_fps": avg_fps,
            "is_vfr": is_vfr,
            "bitrate": v_bitrate,
            "start_time": _safe_float(video_stream.get("start_time")) or 0.0,
            "duration": v_dur,
            "nb_frames": nb_frames,
            "rotation": rotation,
        }

    audio_info: dict[str, Any] | None = None
    if audio_stream:
        a_dur = _safe_float(audio_stream.get("duration")) or duration
        audio_info = {
            "index": audio_stream.get("index"),
            "codec": audio_stream.get("codec_name"),
            "codec_long": audio_stream.get("codec_long_name"),
            "profile": audio_stream.get("profile"),
            "sample_rate": _safe_int(audio_stream.get("sample_rate")),
            "channels": _safe_int(audio_stream.get("channels")),
            "channel_layout": audio_stream.get("channel_layout"),
            "bitrate": _safe_int(audio_stream.get("bit_rate")),
            "start_time": _safe_float(audio_stream.get("start_time")) or 0.0,
            "duration": a_dur,
        }

    return {
        "path": str(path),
        "name": path.name,
        "stem": path.stem,
        "ext": path.suffix,
        "parent_dir": str(path.parent),
        "size_bytes": size_bytes,
        "duration": duration,
        "format_name": fmt.get("format_name"),
        "format_long": fmt.get("format_long_name"),
        "overall_bitrate": overall_bitrate,
        "start_time": _safe_float(fmt.get("start_time")) or 0.0,
        "tags": fmt.get("tags", {}),
        "video": video_info,
        "audio": audio_info,
        "stream_count": len(streams),
    }


def _windows_logical_drives() -> list[tuple[str, str]]:
    """Return list of (drive_root, volume_label) on Windows."""
    drives: list[tuple[str, str]] = []
    if sys.platform != "win32":
        return drives
    try:
        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
        for idx, letter in enumerate(string.ascii_uppercase):
            if not (bitmask & (1 << idx)):
                continue
            root = f"{letter}:\\"
            buf = ctypes.create_unicode_buffer(260)
            ok = ctypes.windll.kernel32.GetVolumeInformationW(
                ctypes.c_wchar_p(root), buf, 260, None, None, None, None, 0
            )
            label = buf.value if ok else ""
            drives.append((root, label))
    except Exception:
        pass
    return drives


def discover_roots(extra_roots: list[str] | None = None) -> list[dict[str, Any]]:
    """Discover local media folders and mounted Google Drive / external volumes across macOS & Windows."""
    roots: list[dict[str, Any]] = []
    seen: set[str] = set()
    cfg = load_config()

    def add_root(label: str, path: Path, kind: str) -> None:
        try:
            resolved = str(path.expanduser().resolve())
        except Exception:
            resolved = str(path)
        if resolved in seen:
            return
        if path.exists() and path.is_dir():
            seen.add(resolved)
            roots.append({
                "label": label,
                "path": resolved,
                "kind": kind,
                "accessible": os.access(resolved, os.R_OK),
                "writable": os.access(resolved, os.W_OK),
            })

    add_root("Workspace", APP_DIR, "workspace")

    # Configured extra roots from studio.config.json or VIDEO_STUDIO_MEDIA_ROOTS
    for custom in (extra_roots or cfg.get("extra_media_roots") or []):
        p = Path(custom)
        kind = "gdrive" if "google" in p.name.lower() else "local"
        add_root(p.name or str(p), p, kind)

    if sys.platform == "darwin":
        cloud_storage = Path.home() / "Library" / "CloudStorage"
        if cloud_storage.exists() and cloud_storage.is_dir():
            try:
                for entry in sorted(cloud_storage.iterdir()):
                    if entry.is_dir() and "GoogleDrive" in entry.name:
                        my_drive = entry / "My Drive"
                        target = my_drive if my_drive.exists() else entry
                        acct = entry.name.replace("GoogleDrive-", "")
                        add_root(f"Google Drive ({acct})", target, "gdrive")
            except PermissionError:
                pass

    elif sys.platform == "win32":
        for drive_root, label in _windows_logical_drives():
            drive_path = Path(drive_root)
            is_gdrive = "google" in label.lower() or (drive_path / "My Drive").is_dir()
            if is_gdrive:
                my_drive = drive_path / "My Drive"
                target = my_drive if my_drive.is_dir() else drive_path
                add_root(f"Google Drive ({drive_root.rstrip('\\')})", target, "gdrive")

        win_gdrive = Path.home() / "Google Drive"
        if win_gdrive.is_dir():
            add_root("Google Drive", win_gdrive, "gdrive")

    # Primary local media folder
    home = Path.home()
    local_media = ("Movies", home / "Movies") if sys.platform == "darwin" else ("Videos", home / "Videos")
    add_root(local_media[0], local_media[1], "local")

    return roots


def list_directory(dir_path: str | Path, include_all_files: bool = False) -> dict[str, Any]:
    """List directories and video files inside dir_path."""
    target = Path(dir_path).expanduser()
    if not target.exists():
        raise FileNotFoundError(f"Directory does not exist: {target}")
    if not target.is_dir():
        target = target.parent

    resolved = target.resolve()
    dirs: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []

    try:
        entries = list(resolved.iterdir())
    except PermissionError as exc:
        raise PermissionError(f"Permission denied reading {resolved}: {exc}") from exc

    for entry in entries:
        if entry.name.startswith("."):
            continue
        try:
            stat = entry.stat()
        except OSError:
            continue
        if entry.is_dir():
            dirs.append({
                "name": entry.name,
                "path": str(entry),
                "mtime": stat.st_mtime,
            })
        elif entry.is_file():
            ext = entry.suffix.lower()
            is_video = ext in VIDEO_EXTENSIONS
            if is_video or include_all_files:
                files.append({
                    "name": entry.name,
                    "stem": entry.stem,
                    "ext": entry.suffix,
                    "path": str(entry),
                    "size_bytes": stat.st_size,
                    "mtime": stat.st_mtime,
                    "is_video": is_video,
                })

    dirs.sort(key=lambda d: d["name"].lower())
    files.sort(key=lambda f: f["name"].lower())

    parent = str(resolved.parent) if resolved.parent != resolved else None
    return {
        "path": str(resolved),
        "parent": parent,
        "writable": os.access(resolved, os.W_OK),
        "dirs": dirs,
        "files": files,
    }


def build_optimized_output_path(source_path: str | Path, target_ext: str) -> Path:
    """Return '<source_stem>_optimized<target_ext>' in the same folder as source_path."""
    src = Path(source_path).expanduser().resolve()
    ext = target_ext if target_ext.startswith(".") else f".{target_ext}"
    base_name = f"{src.stem}_optimized{ext}"
    return src.parent / base_name


def ensure_unique_path(path: Path) -> Path:
    """If path already exists, append _2, _3, ... before extension."""
    if not path.exists():
        return path
    idx = 2
    while True:
        candidate = path.with_name(f"{path.stem}_{idx}{path.suffix}")
        if not candidate.exists():
            return candidate
        idx += 1


def validate_new_filename(new_name: str) -> str:
    """Validate that a target filename contains no path separators or invalid chars."""
    cleaned = new_name.strip()
    if not cleaned:
        raise ValueError("New filename cannot be empty.")
    if "/" in cleaned or "\\" in cleaned or cleaned in (".", ".."):
        raise ValueError("New filename must be a plain file name, not a path.")
    if "\x00" in cleaned:
        raise ValueError("Filename contains invalid null byte.")
    return cleaned


def rename_file(src_path: str | Path, new_name: str, overwrite: bool = False) -> dict[str, Any]:
    """Rename a single file or directory safely within its parent directory."""
    src = Path(src_path).expanduser().resolve()
    if not src.exists():
        raise FileNotFoundError(f"Source does not exist: {src}")

    clean_name = validate_new_filename(new_name)
    dst = src.parent / clean_name

    if dst == src:
        return {"old_path": str(src), "new_path": str(dst), "name": dst.name, "changed": False}
    if dst.exists() and not overwrite:
        raise FileExistsError(f"Target already exists: {dst.name}")

    os.replace(src, dst) if overwrite else src.rename(dst)
    return {
        "old_path": str(src),
        "new_path": str(dst),
        "name": dst.name,
        "stem": dst.stem,
        "ext": dst.suffix,
        "changed": True,
    }


def batch_rename_files(operations: list[dict[str, str]]) -> dict[str, Any]:
    """Perform validated batch rename operations safely (two-phase if swaps occur)."""
    planned: list[tuple[Path, Path]] = []
    seen_targets: set[Path] = set()

    for op in operations:
        src = Path(op["src_path"]).expanduser().resolve()
        if not src.exists():
            raise FileNotFoundError(f"Source not found: {src}")
        clean_name = validate_new_filename(op["new_name"])
        dst = src.parent / clean_name
        if dst in seen_targets:
            raise ValueError(f"Duplicate target filename in batch: {dst.name}")
        seen_targets.add(dst)
        planned.append((src, dst))

    src_set = {src for src, _ in planned}
    for src, dst in planned:
        if dst != src and dst.exists() and dst not in src_set:
            raise FileExistsError(f"Destination already exists: {dst}")

    temp_moves: list[tuple[Path, Path, Path]] = []
    results: list[dict[str, Any]] = []
    try:
        for idx, (src, dst) in enumerate(planned):
            if src == dst:
                results.append({"old_path": str(src), "new_path": str(dst), "name": dst.name, "changed": False})
                continue
            tmp = src.with_name(f".__rename_tmp_{os.getpid()}_{idx}_{src.name}")
            src.rename(tmp)
            temp_moves.append((src, tmp, dst))

        for src, tmp, dst in temp_moves:
            tmp.rename(dst)
            results.append({"old_path": str(src), "new_path": str(dst), "name": dst.name, "changed": True})
    except Exception:
        for src, tmp, _dst in temp_moves:
            if tmp.exists() and not src.exists():
                tmp.rename(src)
        raise

    return {"renamed": results, "count": sum(1 for r in results if r["changed"])}
