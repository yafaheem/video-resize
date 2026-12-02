"""FFmpeg static region extraction (crop) and redaction (mask, blur, pixelate) planner & frame extractor."""

from __future__ import annotations

import json
import shlex
import subprocess
import uuid
from pathlib import Path
from typing import Any

from media_utils import (
    ensure_app_dirs,
    ensure_unique_path,
    find_binary,
    get_ffmpeg_capabilities,
    get_frame_cache_dir,
    get_output_staging_dir,
    subprocess_kwargs,
)
from optimizer import (
    JOB_MANAGER,
    _select_available_codec,
    append_metadata_and_container_flags,
    append_sync_and_audio_flags,
    append_video_codec_flags,
)


def get_region_preview_dir() -> Path:
    return get_frame_cache_dir() / "region_previews"


def get_display_dimensions(probe: dict[str, Any]) -> tuple[int, int]:
    """Return effective display (width, height) accounting for rotation metadata."""
    v = probe.get("video") or {}
    w = int(v.get("width") or 0)
    h = int(v.get("height") or 0)
    rot = abs(int(v.get("rotation") or 0)) % 360
    if rot in (90, 270):
        return h, w
    return w, h


def _probe_image_dimensions(img_path: Path) -> tuple[int, int] | None:
    ffprobe_bin = find_binary("ffprobe")
    if not ffprobe_bin:
        return None
    proc = subprocess.run(
        [
            ffprobe_bin, "-v", "quiet", "-print_format", "json",
            "-show_streams", str(img_path),
        ],
        capture_output=True,
        text=True,
        timeout=15,
        **subprocess_kwargs(),
    )
    if proc.returncode != 0:
        return None
    streams = json.loads(proc.stdout or "{}").get("streams", [])
    if not streams:
        return None
    return int(streams[0].get("width") or 0), int(streams[0].get("height") or 0)


def extract_region_frame(file_path: str | Path, timestamp_sec: float = 0.0) -> dict[str, Any]:
    """Extract a full-resolution frame at `timestamp_sec` for interactive area selection."""
    ensure_app_dirs()
    ffmpeg_bin = find_binary("ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError("ffmpeg is not installed.")

    src = Path(file_path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Video file not found: {src}")

    out_dir = get_region_preview_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = max(0.0, float(timestamp_sec or 0.0))
    img_name = f"region_{uuid.uuid4().hex[:12]}.jpg"
    img_path = out_dir / img_name

    cmd = [
        ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
        "-ss", f"{ts:.3f}",
        "-i", str(src),
        "-frames:v", "1",
        "-q:v", "2",
        str(img_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=45, **subprocess_kwargs())
    if proc.returncode != 0 or not img_path.exists():
        raise RuntimeError(f"Failed to extract frame: {proc.stderr.strip()}")

    dims = _probe_image_dimensions(img_path)
    return {
        "image_name": img_name,
        "image_url": f"/api/region/asset/{img_name}",
        "timestamp_sec": round(ts, 2),
        "display_width": dims[0] if dims else None,
        "display_height": dims[1] if dims else None,
    }


def normalize_regions(
    raw_regions: list[dict[str, Any]],
    display_w: int,
    display_h: int,
    *,
    snap_even: bool = False,
) -> list[dict[str, int]]:
    """Validate and clamp rectangular regions within [0, display_w] x [0, display_h]."""
    if display_w < 2 or display_h < 2:
        raise ValueError("Video dimensions are too small for region operations.")
    if not raw_regions:
        raise ValueError("Specify at least one rectangular region (x, y, w, h).")

    normalized: list[dict[str, int]] = []
    for idx, r in enumerate(raw_regions):
        try:
            x = int(round(float(r.get("x", 0))))
            y = int(round(float(r.get("y", 0))))
            w = int(round(float(r.get("w", 0))))
            h = int(round(float(r.get("h", 0))))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Region #{idx + 1} has invalid numeric coordinates.") from exc

        x = max(0, min(display_w - 2, x))
        y = max(0, min(display_h - 2, y))
        w = max(2, min(display_w - x, w))
        h = max(2, min(display_h - y, h))

        if snap_even:
            w = max(2, w - (w % 2))
            h = max(2, h - (h % 2))

        normalized.append({"x": x, "y": y, "w": w, "h": h})
    return normalized


def build_region_ffmpeg_plan(
    probe: dict[str, Any],
    options: dict[str, Any],
    source_is_local: bool = True,
) -> dict[str, Any]:
    """Build the FFmpeg command and explanations for static area extraction or redaction."""
    ensure_app_dirs()
    caps = get_ffmpeg_capabilities()
    video_meta = probe.get("video") or {}
    audio_meta = probe.get("audio")
    if not video_meta:
        raise ValueError("Selected file does not contain a video stream.")

    mode = (options.get("mode") or "extract").lower()
    if mode not in {"extract", "redact"}:
        raise ValueError("Mode must be 'extract' or 'redact'.")

    redact_style = (options.get("redact_style") or "mask").lower()
    if redact_style not in {"mask", "blur", "pixelate"}:
        redact_style = "mask"

    blur_sigma = max(5, min(60, int(options.get("blur_sigma") or 24)))
    pixel_size = max(6, min(64, int(options.get("pixel_size") or 18)))

    display_w, display_h = get_display_dimensions(probe)
    raw_regions = options.get("regions")
    if not raw_regions and any(k in options for k in ("x", "y", "w", "h")):
        raw_regions = [{"x": options.get("x", 0), "y": options.get("y", 0), "w": options.get("w", 0), "h": options.get("h", 0)}]

    # Extract always uses 1 primary region; yuv420p requires even width/height
    if mode == "extract":
        regions = normalize_regions((raw_regions or [])[:1], display_w, display_h, snap_even=True)
    else:
        regions = normalize_regions(raw_regions or [], display_w, display_h, snap_even=False)

    # Optional time window for redaction (empty/None = entire video)
    start_sec = options.get("start_sec")
    end_sec = options.get("end_sec")
    has_window = False
    enable_expr = ""
    if mode == "redact" and start_sec is not None and end_sec is not None and str(start_sec) != "" and str(end_sec) != "":
        s_val = max(0.0, float(start_sec))
        e_val = max(s_val + 0.05, float(end_sec))
        has_window = True
        enable_expr = f":enable='between(t,{s_val:.3f},{e_val:.3f})'"

    codec_req = options.get("codec") or "libx265"
    codec, codec_note = _select_available_codec(codec_req, caps)
    crf = int(options.get("crf", 19))
    vt_quality = int(options.get("vt_quality", 68))
    speed_preset = options.get("speed_preset") or "medium"
    container = (options.get("container") or "mp4").lstrip(".").lower()
    if container not in {"mp4", "mov", "mkv"}:
        container = "mp4"
    audio_mode = options.get("audio_mode") or "copy"
    audio_bitrate = options.get("audio_bitrate") or "192k"
    preserve_hdr = bool(options.get("preserve_hdr", True))
    sync_safe = bool(options.get("sync_safe", True))
    save_direct = bool(options.get("save_direct", True)) and source_is_local

    src_path = Path(probe["path"])
    suffix_tag = "extracted" if mode == "extract" else "redacted"
    recommended_source_out = src_path.parent / f"{src_path.stem}_{suffix_tag}.{container}"
    if save_direct:
        output_path = ensure_unique_path(recommended_source_out)
    else:
        output_path = ensure_unique_path(get_output_staging_dir() / recommended_source_out.name)

    ffmpeg_bin = caps.get("ffmpeg_path") or "ffmpeg"
    args: list[str] = [ffmpeg_bin, "-hide_banner", "-y", "-i", str(src_path)]
    explanations: list[dict[str, str]] = [
        {
            "flag": f"-i {shlex.quote(src_path.name)}",
            "category": "Input",
            "title": "Source video input",
            "description": f"Reads '{src_path.name}' ({display_w}×{display_h}) directly from disk.",
        }
    ]

    if mode == "extract":
        r = regions[0]
        crop_filter = f"crop={r['w']}:{r['h']}:{r['x']}:{r['y']}"
        args.extend(["-map", "0:v:0", "-map", "0:a:0?", "-vf", crop_filter])
        explanations.append({
            "flag": f"-vf {crop_filter}",
            "category": "Region Extraction",
            "title": f"Crop to {r['w']}×{r['h']} at ({r['x']}, {r['y']})",
            "description": (
                f"Extracts only the selected {r['w']}×{r['h']} pixel rectangle starting at X={r['x']}, Y={r['y']} "
                "and discards the surrounding frame. Width and height are aligned to even numbers for YUV 4:2:0 compatibility."
            ),
        })
    elif redact_style == "mask":
        boxes = [
            f"drawbox=x={r['x']}:y={r['y']}:w={r['w']}:h={r['h']}:color=black@1.0:t=fill{enable_expr}"
            for r in regions
        ]
        vf_str = ",".join(boxes)
        args.extend(["-map", "0:v:0", "-map", "0:a:0?", "-vf", vf_str])
        explanations.append({
            "flag": f"-vf {vf_str}",
            "category": "Region Redaction",
            "title": f"Solid black mask over {len(regions)} static area(s)",
            "description": (
                "Permanently overwrites pixels inside the selected rectangle(s) with opaque black (`t=fill`) so hidden content cannot be recovered"
                + (" during the specified time range." if has_window else " across the entire video.")
            ),
        })
    else:
        # Gaussian blur or Pixelate via -filter_complex
        n = len(regions)
        fc_parts: list[str] = []
        if n == 1:
            fc_parts.append("[0:v]split=2[base0][crop0]")
        else:
            split_labels = "".join(f"[crop{i}]" for i in range(n))
            fc_parts.append(f"[0:v]split={n + 1}[base0]{split_labels}")

        cur_base = "base0"
        for i, r in enumerate(regions):
            if redact_style == "blur":
                fc_parts.append(f"[crop{i}]crop={r['w']}:{r['h']}:{r['x']}:{r['y']},gblur=sigma={blur_sigma}[eff{i}]")
            else:
                small_w = max(2, r["w"] // pixel_size)
                small_h = max(2, r["h"] // pixel_size)
                fc_parts.append(
                    f"[crop{i}]crop={r['w']}:{r['h']}:{r['x']}:{r['y']},"
                    f"scale={small_w}:{small_h}:flags=neighbor,"
                    f"scale={r['w']}:{r['h']}:flags=neighbor[eff{i}]"
                )
            next_base = "vout" if i == n - 1 else f"base{i + 1}"
            fc_parts.append(f"[{cur_base}][eff{i}]overlay={r['x']}:{r['y']}{enable_expr}[{next_base}]")
            cur_base = next_base

        fc_str = ";".join(fc_parts)
        args.extend(["-filter_complex", fc_str, "-map", "[vout]", "-map", "0:a:0?"])
        style_desc = f"Gaussian blur (sigma={blur_sigma})" if redact_style == "blur" else f"Mosaic pixelation (~{pixel_size}px blocks)"
        explanations.append({
            "flag": f"-filter_complex {shlex.quote(fc_str)} -map [vout]",
            "category": "Region Redaction",
            "title": f"{style_desc} over {n} static area(s)",
            "description": (
                f"Crops each selected region from a split copy of the video, applies {style_desc.lower()}, "
                "and overlays it back onto the full frame at its exact (X, Y) position"
                + (" within the specified time window." if has_window else ".")
            ),
        })

    is_10bit = video_meta.get("bit_depth", 8) >= 10
    is_hdr = bool(video_meta.get("is_hdr"))
    append_video_codec_flags(
        args,
        explanations,
        codec=codec,
        crf=crf,
        vt_quality=vt_quality,
        speed_preset=speed_preset,
        is_10bit=is_10bit,
        is_hdr=is_hdr,
        preserve_hdr=preserve_hdr,
    )
    append_sync_and_audio_flags(
        args,
        explanations,
        video_meta=video_meta,
        audio_meta=audio_meta,
        sync_safe=sync_safe,
        audio_mode=audio_mode,
        audio_bitrate=audio_bitrate,
        container=container,
    )
    append_metadata_and_container_flags(args, explanations, container=container)

    args.append(str(output_path))
    explanations.append({
        "flag": shlex.quote(output_path.name),
        "category": "Output",
        "title": f"Save {suffix_tag} video",
        "description": f"Writes the processed video to `{output_path}`.",
    })

    return {
        "mode": mode,
        "redact_style": redact_style if mode == "redact" else None,
        "regions": regions,
        "display_width": display_w,
        "display_height": display_h,
        "command_args": args,
        "command_str": " ".join(shlex.quote(a) for a in args),
        "explanations": explanations,
        "codec_used": codec,
        "codec_note": codec_note,
        "output_path": str(output_path),
        "output_name": output_path.name,
        "recommended_source_output": str(recommended_source_out),
        "save_direct": save_direct,
        "source_dir": str(src_path.parent),
    }


def start_region_job(probe: dict[str, Any], plan: dict[str, Any]) -> str:
    """Launch a region extract/redact FFmpeg job via the shared JobManager."""
    return JOB_MANAGER.start_optimize_job(probe, plan)
