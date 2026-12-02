"""FFmpeg optimization command builder, flag explainer, and background job runner."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from media_utils import (
    build_optimized_output_path,
    ensure_app_dirs,
    ensure_unique_path,
    find_binary,
    get_ffmpeg_capabilities,
    get_output_staging_dir,
    subprocess_kwargs,
)

PRESETS: dict[str, dict[str, Any]] = {
    "hevc_balanced": {
        "label": "Visually Lossless HEVC (H.265)",
        "badge": "Recommended",
        "description": "Best size reduction (often 50–80% smaller) with virtually identical visual quality. Ideal for iPhone/4K MOVs.",
        "codec": "libx265",
        "crf": 20,
        "speed_preset": "medium",
        "container": "mp4",
        "audio_mode": "smart",
        "audio_bitrate": "192k",
    },
    "gpu_fast_hevc": {
        "label": "GPU Hardware Fast HEVC",
        "badge": "5–10× Faster",
        "description": "Auto-selects Mac VideoToolbox, NVIDIA NVENC, Intel QSV, or AMD AMF hardware encoder for rapid compression.",
        "codec": "auto_gpu_hevc",
        "vt_quality": 65,
        "crf": 20,
        "speed_preset": "medium",
        "container": "mp4",
        "audio_mode": "smart",
        "audio_bitrate": "192k",
    },
    "h264_compat": {
        "label": "Universal Compatibility (H.264)",
        "badge": "Plays Everywhere",
        "description": "Maximum compatibility across all browsers, older TVs, Windows, and Android devices with strong compression.",
        "codec": "libx264",
        "crf": 19,
        "speed_preset": "slow",
        "container": "mp4",
        "audio_mode": "aac",
        "audio_bitrate": "192k",
    },
    "hevc_archival": {
        "label": "Archival Near-Lossless (HEVC CRF 16)",
        "badge": "Max Fidelity",
        "description": "Prioritizes preserving fine film grain and detail over maximum compression; copies original audio bit-for-bit.",
        "codec": "libx265",
        "crf": 16,
        "speed_preset": "slow",
        "container": "mp4",
        "audio_mode": "copy",
        "audio_bitrate": "256k",
    },
    "web_1080p": {
        "label": "Web & Sharing (H.264 1080p Max)",
        "badge": "Fast Upload",
        "description": "Downscales 4K/above to 1080p for rapid sharing and smooth streaming while keeping crisp clarity.",
        "codec": "libx264",
        "crf": 20,
        "speed_preset": "medium",
        "container": "mp4",
        "audio_mode": "aac",
        "audio_bitrate": "160k",
        "max_height": 1080,
    },
}


from config import load_config


def _select_available_codec(requested: str, caps: dict[str, Any]) -> tuple[str, str | None]:
    """Resolve auto GPU encoders and ensure requested encoder exists in ffmpeg; fallback gracefully."""
    encoders = caps.get("encoders") or {}
    cfg = load_config()

    if requested == "auto_gpu_hevc":
        for candidate in cfg.get("preferred_hw_encoders") or [
            "hevc_videotoolbox", "hevc_nvenc", "hevc_qsv", "hevc_amf", "libx265"
        ]:
            if encoders.get(candidate):
                return candidate, (
                    None if candidate != "libx265"
                    else "No GPU HEVC encoder detected on this machine; using high-efficiency CPU libx265."
                )
        return "libx265", "No GPU HEVC encoder detected; using CPU libx265."

    if not encoders or encoders.get(requested, True):
        return requested, None

    fallbacks = {
        "hevc_videotoolbox": "libx265",
        "h264_videotoolbox": "libx264",
        "hevc_nvenc": "libx265",
        "h264_nvenc": "libx264",
        "hevc_qsv": "libx265",
        "h264_qsv": "libx264",
        "hevc_amf": "libx265",
        "h264_amf": "libx264",
        "libx265": "libx264",
        "libsvtav1": "libx265",
    }
    fb = fallbacks.get(requested, "libx264")
    if encoders.get(fb, False):
        return fb, f"Requested encoder '{requested}' is not available; automatically using '{fb}'."
    return requested, None


def append_video_codec_flags(
    args: list[str],
    explanations: list[dict[str, str]],
    *,
    codec: str,
    crf: int,
    vt_quality: int,
    speed_preset: str,
    is_10bit: bool,
    is_hdr: bool,
    preserve_hdr: bool,
) -> None:
    """Append video codec, pixel format, and compatibility flags + explanations."""
    if codec == "libx265":
        args.extend(["-c:v", "libx265", "-crf", str(crf), "-preset", speed_preset])
        explanations.append({
            "flag": f"-c:v libx265 -crf {crf} -preset {speed_preset}",
            "category": "Video Codec",
            "title": "HEVC (H.265) constant-quality encoding",
            "description": (
                f"Uses x265 with CRF {crf} (18–22 is visually transparent) and '{speed_preset}' compression efficiency. "
                "HEVC achieves ~40–50% smaller files than H.264 at identical visual sharpness."
            ),
        })
        if is_10bit and preserve_hdr:
            args.extend(["-pix_fmt", "yuv420p10le"])
            explanations.append({
                "flag": "-pix_fmt yuv420p10le",
                "category": "Color & Bit Depth",
                "title": "Preserve 10-bit color precision",
                "description": "Keeps 10-bit color depth from the source to avoid gradient banding in skies/shadows.",
            })
        else:
            args.extend(["-pix_fmt", "yuv420p"])
            explanations.append({
                "flag": "-pix_fmt yuv420p",
                "category": "Color & Bit Depth",
                "title": "Standard 8-bit 4:2:0 pixel format",
                "description": "Ensures universal hardware playback across browsers, mobile phones, and QuickTime.",
            })

        args.extend(["-tag:v", "hvc1"])
        explanations.append({
            "flag": "-tag:v hvc1",
            "category": "Compatibility",
            "title": "Apple QuickTime / Safari HEVC tag",
            "description": "Sets the MP4 codec tag to `hvc1` instead of `hev1` so macOS Finder, QuickTime, iOS, and Safari play the video natively.",
        })

        x265_params = ["log-level=error"]
        if is_hdr and preserve_hdr:
            x265_params.append("hdr-opt=1")
        args.extend(["-x265-params", ":".join(x265_params)])

    elif codec == "hevc_videotoolbox":
        args.extend(["-c:v", "hevc_videotoolbox", "-q:v", str(vt_quality), "-allow_sw", "1", "-tag:v", "hvc1"])
        args.extend(["-pix_fmt", "p010le" if (is_10bit and preserve_hdr) else "yuv420p"])
        explanations.append({
            "flag": f"-c:v hevc_videotoolbox -q:v {vt_quality} -allow_sw 1 -tag:v hvc1",
            "category": "Video Codec",
            "title": "Apple Silicon GPU HEVC encoding",
            "description": (
                f"Offloads HEVC encoding to Apple's hardware Media Engine with quality factor {vt_quality}/100 (higher = better quality, 60–70 is sweet spot), "
                "`-allow_sw 1` for safe fallback if GPU encoder is busy, and tags as `hvc1` for native macOS/iOS playback."
            ),
        })

    elif codec == "h264_videotoolbox":
        args.extend(["-c:v", "h264_videotoolbox", "-q:v", str(vt_quality), "-allow_sw", "1", "-pix_fmt", "yuv420p"])
        explanations.append({
            "flag": f"-c:v h264_videotoolbox -q:v {vt_quality} -allow_sw 1",
            "category": "Video Codec",
            "title": "Apple Silicon GPU H.264 encoding",
            "description": f"Hardware-accelerated H.264 encoding with quality target {vt_quality}/100, `-allow_sw 1` fallback, and universal yuv420p playback.",
        })

    elif codec in {"hevc_nvenc", "h264_nvenc"}:
        cq_val = max(14, min(36, crf + 2))
        args.extend(["-c:v", codec, "-preset", "p5", "-cq", str(cq_val), "-pix_fmt", "yuv420p"])
        if codec == "hevc_nvenc":
            args.extend(["-tag:v", "hvc1"])
        explanations.append({
            "flag": f"-c:v {codec} -preset p5 -cq {cq_val}",
            "category": "Video Codec",
            "title": f"NVIDIA GPU ({codec}) encoding",
            "description": f"Uses NVIDIA NVENC hardware engine with constant-quality target CQ {cq_val} and high-efficiency p5 preset.",
        })

    elif codec in {"hevc_qsv", "h264_qsv"}:
        args.extend(["-c:v", codec, "-global_quality", str(crf + 2), "-pix_fmt", "nv12"])
        if codec == "hevc_qsv":
            args.extend(["-tag:v", "hvc1"])
        explanations.append({
            "flag": f"-c:v {codec} -global_quality {crf + 2}",
            "category": "Video Codec",
            "title": f"Intel Quick Sync ({codec}) encoding",
            "description": f"Uses Intel QSV hardware acceleration with ICQ quality {crf + 2}.",
        })

    elif codec in {"hevc_amf", "h264_amf"}:
        args.extend(["-c:v", codec, "-quality", "quality", "-qp_i", str(crf), "-qp_p", str(crf + 2), "-pix_fmt", "yuv420p"])
        if codec == "hevc_amf":
            args.extend(["-tag:v", "hvc1"])
        explanations.append({
            "flag": f"-c:v {codec} -quality quality -qp_i {crf} -qp_p {crf + 2}",
            "category": "Video Codec",
            "title": f"AMD AMF ({codec}) GPU encoding",
            "description": "Uses AMD Radeon AMF hardware encoder tuned for visual quality.",
        })

    elif codec == "libsvtav1":
        args.extend(["-c:v", "libsvtav1", "-crf", str(max(18, min(40, crf + 6))), "-preset", "6"])
        args.extend(["-pix_fmt", "yuv420p10le" if is_10bit else "yuv420p"])
        explanations.append({
            "flag": f"-c:v libsvtav1 -crf {max(18, min(40, crf + 6))} -preset 6",
            "category": "Video Codec",
            "title": "AV1 next-gen compression",
            "description": "Uses SVT-AV1 for maximum compression efficiency while preserving detail via 10-bit internal precision.",
        })

    else:
        args.extend(["-c:v", "libx264", "-crf", str(crf), "-preset", speed_preset, "-pix_fmt", "yuv420p"])
        explanations.append({
            "flag": f"-c:v libx264 -crf {crf} -preset {speed_preset} -pix_fmt yuv420p",
            "category": "Video Codec",
            "title": "H.264 (AVC) universal constant-quality encoding",
            "description": (
                f"Uses x264 at CRF {crf} (18–21 is visually transparent) with '{speed_preset}' preset and 8-bit 4:2:0 pixels "
                "for 100% compatibility across every browser, TV, and editor."
            ),
        })


def append_sync_and_audio_flags(
    args: list[str],
    explanations: list[dict[str, str]],
    *,
    video_meta: dict[str, Any],
    audio_meta: dict[str, Any] | None,
    sync_safe: bool,
    audio_mode: str,
    audio_bitrate: str,
    container: str,
) -> None:
    """Append VFR/PTS sync-safety and audio encoding flags + explanations."""
    if sync_safe:
        if video_meta.get("is_vfr"):
            args.extend(["-fps_mode", "passthrough", "-avoid_negative_ts", "make_zero"])
            explanations.append({
                "flag": "-fps_mode passthrough -avoid_negative_ts make_zero",
                "category": "Audio Sync Protection",
                "title": "Preserve VFR timestamps & normalize start PTS",
                "description": (
                    "Source video uses Variable Frame Rate (VFR, common on iPhones). `passthrough` keeps exact frame timestamps instead of dropping/duplicating frames, "
                    "and `make_zero` shifts negative container timestamps to 0 so audio stays locked in sync from start to end."
                ),
            })
        else:
            args.extend(["-avoid_negative_ts", "make_zero"])
            explanations.append({
                "flag": "-avoid_negative_ts make_zero",
                "category": "Audio Sync Protection",
                "title": "Zero-align container timestamps",
                "description": "Normalizes negative PTS/DTS offsets at the start of the stream so audio and video begin cleanly together without priming drift.",
            })

    if audio_meta:
        src_acodec = (audio_meta.get("codec") or "").lower()
        src_abps = audio_meta.get("bitrate") or 0
        use_copy = audio_mode == "copy" or (
            audio_mode == "smart"
            and src_acodec in {"aac", "ac3", "eac3"}
            and (src_abps == 0 or src_abps <= 280_000)
            and container in {"mp4", "mov"}
        )

        if use_copy:
            args.extend(["-c:a", "copy"])
            explanations.append({
                "flag": "-c:a copy",
                "category": "Audio",
                "title": "Bit-exact audio passthrough (zero quality loss)",
                "description": (
                    f"Source audio is already {src_acodec.upper()} ({round(src_abps/1000) if src_abps else 'standard'} kbps). "
                    "Copying bit-for-bit avoids re-compression artifacts and eliminates AAC encoder priming delay that can cause A/V lip-sync shifts."
                ),
            })
        else:
            args.extend(["-c:a", "aac", "-b:a", audio_bitrate, "-af", "aresample=async=1:first_pts=0"])
            explanations.append({
                "flag": f"-c:a aac -b:a {audio_bitrate} -af aresample=async=1:first_pts=0",
                "category": "Audio & Sync",
                "title": f"High-quality AAC {audio_bitrate} with sync-locked resampling",
                "description": (
                    f"Encodes audio to transparent {audio_bitrate} AAC while `aresample=async=1:first_pts=0` stretches/pads sample timestamps "
                    "to stay aligned with the video clock."
                ),
            })


def append_metadata_and_container_flags(
    args: list[str],
    explanations: list[dict[str, str]],
    *,
    container: str,
) -> None:
    """Append metadata preservation and MP4/MOV faststart flags."""
    args.extend(["-map_metadata", "0"])
    explanations.append({
        "flag": "-map_metadata 0",
        "category": "Metadata",
        "title": "Preserve creation date, camera & GPS tags",
        "description": "Copies file-level creation time, camera model, and location tags from the original file.",
    })

    if container in {"mp4", "mov"}:
        args.extend(["-movflags", "+faststart+use_metadata_tags"])
        explanations.append({
            "flag": "-movflags +faststart+use_metadata_tags",
            "category": "Container",
            "title": "Instant web playback & extended metadata",
            "description": "Relocates the MP4/MOV index (`moov` atom) to the beginning of the file so browsers and Google Drive start streaming immediately without buffering the whole file.",
        })


def build_ffmpeg_plan(
    probe: dict[str, Any],
    options: dict[str, Any],
    source_is_local: bool = True,
) -> dict[str, Any]:
    """Construct the exact FFmpeg command, flag explanations, and target output paths."""
    ensure_app_dirs()
    caps = get_ffmpeg_capabilities()
    preset_id = options.get("preset") or "hevc_balanced"
    preset = PRESETS.get(preset_id, PRESETS["hevc_balanced"])

    codec_req = options.get("codec") or preset["codec"]
    codec, codec_note = _select_available_codec(codec_req, caps)

    crf = int(options.get("crf", preset.get("crf", 20)))
    vt_quality = int(options.get("vt_quality", preset.get("vt_quality", 65)))
    speed_preset = options.get("speed_preset") or preset.get("speed_preset", "medium")
    container = (options.get("container") or preset.get("container", "mp4")).lstrip(".").lower()
    if container not in {"mp4", "mov", "mkv"}:
        container = "mp4"

    audio_mode = options.get("audio_mode") or preset.get("audio_mode", "smart")
    audio_bitrate = options.get("audio_bitrate") or preset.get("audio_bitrate", "192k")
    max_height = options.get("max_height", preset.get("max_height"))
    max_height = int(max_height) if max_height else None
    preserve_hdr = bool(options.get("preserve_hdr", True))
    sync_safe = bool(options.get("sync_safe", True))
    save_direct = bool(options.get("save_direct", True)) and source_is_local

    src_path = Path(probe["path"])
    video_meta = probe.get("video") or {}
    audio_meta = probe.get("audio")

    recommended_source_out = build_optimized_output_path(src_path, f".{container}")
    if save_direct:
        output_path = ensure_unique_path(recommended_source_out)
    else:
        output_path = ensure_unique_path(get_output_staging_dir() / recommended_source_out.name)

    ffmpeg_bin = caps.get("ffmpeg_path") or "ffmpeg"
    args: list[str] = [ffmpeg_bin, "-hide_banner", "-y"]
    explanations: list[dict[str, str]] = []

    explanations.append({
        "flag": "-hide_banner -y",
        "category": "General",
        "title": "Clean output & overwrite protection",
        "description": "Hides FFmpeg build header noise and permits writing to the freshly allocated unique target filename.",
    })

    args.extend(["-i", str(src_path)])
    explanations.append({
        "flag": f"-i {shlex.quote(src_path.name)}",
        "category": "Input",
        "title": "Source media input",
        "description": f"Reads '{src_path.name}' directly from its location without intermediate decoding copies.",
    })

    args.extend(["-map", "0:v:0", "-map", "0:a:0?"])
    explanations.append({
        "flag": "-map 0:v:0 -map 0:a:0?",
        "category": "Streams",
        "title": "Select primary video & audio streams",
        "description": "Maps the main video stream and optional audio stream (`?` prevents failure on silent videos), dropping incompatible camera metadata/timecode streams.",
    })

    src_height = video_meta.get("height") or 0
    if max_height and src_height > max_height:
        args.extend(["-vf", f"scale=-2:{max_height}:flags=lanczos"])
        explanations.append({
            "flag": f"-vf scale=-2:{max_height}:flags=lanczos",
            "category": "Resolution",
            "title": f"High-quality Lanczos downscale to {max_height}p",
            "description": f"Source is {src_height}p; scales down to {max_height}p using Lanczos resampling (maintaining aspect ratio and even dimensions).",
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
        "title": f"Output file ({'_optimized naming'})",
        "description": f"Writes the compressed video to `{output_path}`.",
    })

    command_str = " ".join(shlex.quote(a) for a in args)
    # Also display a clean readable command using filename rather than long temp dir if needed
    return {
        "command_args": args,
        "command_str": command_str,
        "explanations": explanations,
        "codec_used": codec,
        "codec_note": codec_note,
        "output_path": str(output_path),
        "output_name": output_path.name,
        "recommended_source_output": str(recommended_source_out),
        "save_direct": save_direct,
        "source_dir": str(src_path.parent),
    }


class JobManager:
    """Thread-safe manager for background FFmpeg optimization and comparison jobs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._procs: dict[str, subprocess.Popen[str]] = {}

    def create_job(self, kind: str, meta: dict[str, Any]) -> str:
        job_id = uuid.uuid4().hex[:12]
        with self._lock:
            self._jobs[job_id] = {
                "id": job_id,
                "kind": kind,
                "status": "queued",
                "progress": 0.0,
                "stage": "Initializing...",
                "eta_seconds": None,
                "speed": None,
                "fps": None,
                "out_time_sec": 0.0,
                "output_size_bytes": 0,
                "logs": [],
                "result": None,
                "error": None,
                "created_at": time.time(),
                "updated_at": time.time(),
                **meta,
            }
        return job_id

    def update_job(self, job_id: str, **fields: Any) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            job.update(fields)
            job["updated_at"] = time.time()

    def append_log(self, job_id: str, line: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            logs = job["logs"]
            logs.append(line)
            if len(logs) > 250:
                del logs[: len(logs) - 250]
            job["updated_at"] = time.time()

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job else None

    def register_proc(self, job_id: str, proc: subprocess.Popen[str]) -> None:
        with self._lock:
            self._procs[job_id] = proc

    def cancel_job(self, job_id: str) -> bool:
        with self._lock:
            proc = self._procs.get(job_id)
            job = self._jobs.get(job_id)
            if not job:
                return False
            if proc and proc.poll() is None:
                proc.terminate()
                job["status"] = "cancelled"
                job["stage"] = "Cancelled by user"
                return True
            return False

    def start_optimize_job(self, probe: dict[str, Any], plan: dict[str, Any]) -> str:
        job_id = self.create_job(
            "optimize",
            {
                "source_path": probe["path"],
                "source_size_bytes": probe["size_bytes"],
                "duration": probe.get("duration") or 0.0,
                "output_path": plan["output_path"],
                "output_name": plan["output_name"],
                "recommended_source_output": plan["recommended_source_output"],
                "save_direct": plan["save_direct"],
                "command_str": plan["command_str"],
                "saved_to_source": plan["save_direct"],
            },
        )
        thread = threading.Thread(
            target=self._run_optimize_worker,
            args=(job_id, probe, plan),
            daemon=True,
        )
        thread.start()
        return job_id

    def _run_optimize_worker(self, job_id: str, probe: dict[str, Any], plan: dict[str, Any]) -> None:
        args = list(plan["command_args"])
        # Insert -progress pipe:1 -nostats right after ffmpeg binary
        run_args = [args[0], "-progress", "pipe:1", "-nostats"] + args[1:]
        duration = float(probe.get("duration") or 0.0)
        output_path = Path(plan["output_path"])
        output_path.parent.mkdir(parents=True, exist_ok=True)

        self.update_job(job_id, status="running", stage="Encoding video with FFmpeg...")
        start_ts = time.time()

        try:
            proc = subprocess.Popen(
                run_args,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                **subprocess_kwargs(),
            )
            self.register_proc(job_id, proc)

            cur_out_sec = 0.0
            cur_speed: str | None = None
            cur_fps: float | None = None
            cur_size = 0

            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue

                if "=" in line and not line.startswith("["):
                    key, _, val = line.partition("=")
                    if key == "out_time_us":
                        try:
                            cur_out_sec = max(0.0, int(val) / 1_000_000.0)
                        except ValueError:
                            pass
                    elif key == "out_time_ms" and cur_out_sec == 0.0:
                        try:
                            cur_out_sec = max(0.0, int(val) / 1_000_000.0)
                        except ValueError:
                            pass
                    elif key == "fps":
                        try:
                            cur_fps = float(val)
                        except ValueError:
                            pass
                    elif key == "speed":
                        cur_speed = val.strip()
                    elif key == "total_size":
                        try:
                            cur_size = int(val)
                        except ValueError:
                            pass
                    elif key == "progress":
                        pct = min(99.5, (cur_out_sec / duration) * 100.0) if duration > 0 else 0.0
                        eta = None
                        if duration > 0 and cur_out_sec > 0.5:
                            elapsed = time.time() - start_ts
                            rate = cur_out_sec / max(elapsed, 0.1)
                            if rate > 0:
                                eta = max(0.0, (duration - cur_out_sec) / rate)
                        if val == "end":
                            pct = 100.0
                            eta = 0.0
                        self.update_job(
                            job_id,
                            progress=round(pct, 1),
                            out_time_sec=round(cur_out_sec, 2),
                            fps=cur_fps,
                            speed=cur_speed,
                            output_size_bytes=cur_size,
                            eta_seconds=round(eta, 1) if eta is not None else None,
                        )
                else:
                    self.append_log(job_id, line)

            rc = proc.wait()
            job_state = self.get_job(job_id)
            if job_state and job_state["status"] == "cancelled":
                if output_path.exists():
                    output_path.unlink(missing_ok=True)
                return

            if rc != 0 or not output_path.exists():
                tail = "\n".join((job_state or {}).get("logs", [])[-10:])
                self.update_job(
                    job_id,
                    status="failed",
                    stage="FFmpeg exited with an error",
                    error=tail or f"FFmpeg return code {rc}",
                )
                return

            final_size = output_path.stat().st_size
            src_size = probe["size_bytes"]
            reduction_pct = round((1.0 - (final_size / src_size)) * 100.0, 2) if src_size > 0 else 0.0
            elapsed_total = round(time.time() - start_ts, 2)

            self.update_job(
                job_id,
                status="completed",
                progress=100.0,
                eta_seconds=0.0,
                output_size_bytes=final_size,
                stage="Optimization complete",
                result={
                    "output_path": str(output_path),
                    "output_name": output_path.name,
                    "source_path": probe["path"],
                    "source_size_bytes": src_size,
                    "output_size_bytes": final_size,
                    "reduction_pct": reduction_pct,
                    "elapsed_seconds": elapsed_total,
                    "saved_to_source": plan["save_direct"],
                    "recommended_source_output": plan["recommended_source_output"],
                },
            )
        except Exception as exc:
            self.update_job(
                job_id,
                status="failed",
                stage="Execution error",
                error=str(exc),
            )

    def save_output_to_source(self, job_id: str, overwrite: bool = False) -> dict[str, Any]:
        """Copy or move a completed staged output to '<name>_optimized.<ext>' next to source."""
        job = self.get_job(job_id)
        if not job or job["status"] != "completed" or not job.get("result"):
            raise ValueError("Job is not completed.")

        res = job["result"]
        current_out = Path(res["output_path"])
        if not current_out.exists():
            raise FileNotFoundError(f"Output file not found: {current_out}")

        target = Path(res["recommended_source_output"])
        if current_out.resolve() == target.resolve():
            return {"saved_path": str(target), "name": target.name, "already_in_source": True}

        if not overwrite:
            target = ensure_unique_path(target)

        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(current_out, target)

        res["output_path"] = str(target)
        res["output_name"] = target.name
        res["saved_to_source"] = True
        self.update_job(job_id, output_path=str(target), output_name=target.name, saved_to_source=True, result=res)
        return {"saved_path": str(target), "name": target.name, "already_in_source": False}


JOB_MANAGER = JobManager()
