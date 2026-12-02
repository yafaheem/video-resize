"""FFmpeg-powered video and audio quality comparator (1 or 2 files) + visual frame extraction."""

from __future__ import annotations

import re
import shlex
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from config import load_config
from media_utils import (
    ensure_app_dirs,
    find_binary,
    get_ffmpeg_capabilities,
    get_frame_cache_dir,
    probe_media,
    subprocess_kwargs,
)
from optimizer import JOB_MANAGER
from sync_analyzer import analyze_av_sync


def _run_ffmpeg_capture(args: list[str], timeout: int = 300) -> str:
    """Run an FFmpeg analysis command and return combined stdout/stderr text."""
    proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout, **subprocess_kwargs())
    return (proc.stdout or "") + "\n" + (proc.stderr or "")


def _analyze_audio_metrics(file_path: str, sample_dur: float | None = 45.0) -> dict[str, Any]:
    """Run FFmpeg ebur128 + astats on an audio stream and parse structured metrics."""
    ffmpeg_bin = find_binary("ffmpeg")
    if not ffmpeg_bin:
        return {"available": False}

    args = [ffmpeg_bin, "-hide_banner"]
    if sample_dur:
        args.extend(["-t", f"{sample_dur:.2f}"])
    args.extend([
        "-i", file_path,
        "-vn",
        "-af", "ebur128=peak=true,astats=metadata=0:reset=0",
        "-f", "null", "-",
    ])
    output = _run_ffmpeg_capture(args, timeout=120)

    metrics: dict[str, Any] = {
        "available": True,
        "command_str": " ".join(shlex.quote(a) for a in args),
        "integrated_lufs": None,
        "lra_lu": None,
        "true_peak_dbtp": None,
        "rms_level_db": None,
        "peak_level_db": None,
        "crest_factor": None,
        "dc_offset": None,
        "flat_factor": None,
        "bit_depth_effective": None,
    }

    # Parse ebur128 summary block at end of output
    m_i = re.search(r"Integrated loudness:\s*\n\s*I:\s*([-\d.]+)\s*LUFS", output)
    if m_i:
        metrics["integrated_lufs"] = float(m_i.group(1))
    m_lra = re.search(r"Loudness range:\s*\n\s*LRA:\s*([-\d.]+)\s*LU", output)
    if m_lra:
        metrics["lra_lu"] = float(m_lra.group(1))
    m_tp = re.search(r"True peak:\s*\n\s*Peak:\s*([-\d.]+)\s*dBFS", output)
    if m_tp:
        metrics["true_peak_dbtp"] = float(m_tp.group(1))

    # Parse astats Overall block
    overall_idx = output.rfind("Overall")
    astats_tail = output[overall_idx:] if overall_idx != -1 else output

    def _find_stat(label: str) -> float | None:
        m = re.search(rf"{re.escape(label)}:\s*([-\d.]+|inf|-inf|nan)", astats_tail, re.IGNORECASE)
        if not m:
            return None
        val = m.group(1).lower()
        if val in {"inf", "-inf", "nan"}:
            return None
        try:
            return round(float(val), 3)
        except ValueError:
            return None

    metrics["dc_offset"] = _find_stat("DC offset")
    metrics["peak_level_db"] = _find_stat("Peak level dB")
    metrics["rms_level_db"] = _find_stat("RMS level dB")
    metrics["crest_factor"] = _find_stat("Crest factor")
    metrics["flat_factor"] = _find_stat("Flat factor")
    metrics["bit_depth_effective"] = _find_stat("Bit depth")

    return metrics


def _generate_spectrogram(file_path: str, out_png: Path, start_sec: float = 0.0, dur_sec: float = 20.0) -> bool:
    """Render an audio spectrogram image via FFmpeg showspectrumpic."""
    ffmpeg_bin = find_binary("ffmpeg")
    if not ffmpeg_bin:
        return False
    args = [
        ffmpeg_bin,
        "-hide_banner", "-loglevel", "error", "-y",
        "-ss", f"{max(0.0, start_sec):.2f}",
        "-t", f"{dur_sec:.2f}",
        "-i", file_path,
        "-vn",
        "-lavfi", "showspectrumpic=s=760x220:mode=combined:color=magma:legend=1",
        str(out_png),
    ]
    proc = subprocess.run(args, capture_output=True, timeout=45, **subprocess_kwargs())
    return proc.returncode == 0 and out_png.exists()


def _extract_comparison_frames(
    path_a: str,
    path_b: str | None,
    timestamps: list[tuple[str, float]],
    out_dir: Path,
) -> list[dict[str, Any]]:
    """Extract matched JPEG frames at given timestamps for visual before/after slider."""
    ffmpeg_bin = find_binary("ffmpeg")
    if not ffmpeg_bin:
        return []

    out_dir.mkdir(parents=True, exist_ok=True)
    frames: list[dict[str, Any]] = []
    for idx, (label, ts) in enumerate(timestamps):
        img_a = out_dir / f"frame_{idx}_a.jpg"
        cmd_a = [
            ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
            "-ss", f"{max(0.0, ts):.3f}", "-i", path_a,
            "-frames:v", "1", "-vf", "scale='min(1280,iw)':-2", "-q:v", "2",
            str(img_a),
        ]
        subprocess.run(cmd_a, capture_output=True, timeout=30, **subprocess_kwargs())

        img_b_name = None
        if path_b:
            img_b = out_dir / f"frame_{idx}_b.jpg"
            cmd_b = [
                ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
                "-ss", f"{max(0.0, ts):.3f}", "-i", path_b,
                "-frames:v", "1", "-vf", "scale='min(1280,iw)':-2", "-q:v", "2",
                str(img_b),
            ]
            subprocess.run(cmd_b, capture_output=True, timeout=30, **subprocess_kwargs())
            if img_b.exists():
                img_b_name = img_b.name

        if img_a.exists():
            frames.append({
                "label": label,
                "timestamp_sec": round(ts, 2),
                "image_a": img_a.name,
                "image_b": img_b_name,
            })
    return frames


def _run_video_quality_segment(
    path_a: str,
    path_b: str,
    start_sec: float,
    dur_sec: float | None,
    use_vmaf: bool,
    ref_fps: float,
) -> dict[str, Any]:
    """Run SSIM, PSNR, and optional libvmaf between File A (ref) and File B (distorted) on a segment."""
    ffmpeg_bin = find_binary("ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError("ffmpeg not found")

    args: list[str] = [ffmpeg_bin, "-hide_banner"]
    # Input 0: Reference (File A), Input 1: Distorted/Optimized (File B)
    for p in (path_a, path_b):
        if start_sec > 0:
            args.extend(["-ss", f"{start_sec:.3f}"])
        if dur_sec is not None:
            args.extend(["-t", f"{dur_sec:.3f}"])
        args.extend(["-i", p])

    # Normalize timestamps & dimensions cleanly so VFR/1080p-vs-4K comparisons never fail.
    # scale2ref scales [1:v] (distorted) to match [0:v] (reference) resolution.
    threads = int(load_config().get("max_threads") or min(12, max(2, os.cpu_count() or 4)))
    fps_cap = min(30.0, ref_fps) if ref_fps and ref_fps > 0 else 30.0
    if use_vmaf:
        filter_complex = (
            f"[0:v]fps={fps_cap:.3f},setpts=PTS-STARTPTS,format=yuv420p[ref_base];"
            f"[1:v]fps={fps_cap:.3f},setpts=PTS-STARTPTS,format=yuv420p[dist_base];"
            "[dist_base][ref_base]scale2ref=flags=bicubic[dist_scaled][ref_scaled];"
            "[dist_scaled]split=3[d1][d2][d3];"
            "[ref_scaled]split=3[r1][r2][r3];"
            "[d1][r1]ssim;"
            "[d2][r2]psnr;"
            f"[d3][r3]libvmaf=n_threads={threads}"
        )
    else:
        filter_complex = (
            f"[0:v]fps={fps_cap:.3f},setpts=PTS-STARTPTS,format=yuv420p[ref_base];"
            f"[1:v]fps={fps_cap:.3f},setpts=PTS-STARTPTS,format=yuv420p[dist_base];"
            "[dist_base][ref_base]scale2ref=flags=bicubic[dist_scaled][ref_scaled];"
            "[dist_scaled]split=2[d1][d2];"
            "[ref_scaled]split=2[r1][r2];"
            "[d1][r1]ssim;"
            "[d2][r2]psnr"
        )

    args.extend(["-an", "-filter_complex", filter_complex, "-f", "null", "-"])
    output = _run_ffmpeg_capture(args, timeout=360)

    res: dict[str, Any] = {
        "command_str": " ".join(shlex.quote(a) for a in args),
        "ssim_all": None,
        "ssim_db": None,
        "psnr_avg": None,
        "psnr_min": None,
        "psnr_max": None,
        "vmaf": None,
    }

    # Parse SSIM: [Parsed_ssim...] SSIM Y:0.985 (18.2) U:0.991 (20.4) V:0.992 (21.0) All:0.987 (18.92)
    m_ssim = re.search(r"SSIM\s+.*?All:([\d.]+)\s+\(([\d.inf]+)\)", output)
    if m_ssim:
        res["ssim_all"] = round(float(m_ssim.group(1)), 5)
        try:
            res["ssim_db"] = round(float(m_ssim.group(2)), 2)
        except ValueError:
            res["ssim_db"] = 100.0

    # Parse PSNR: PSNR y:42.10 u:45.20 v:46.10 average:43.05 min:38.12 max:52.40
    m_psnr = re.search(r"PSNR\s+y:([\d.inf]+)\s+u:([\d.inf]+)\s+v:([\d.inf]+)\s+average:([\d.inf]+)\s+min:([\d.inf]+)\s+max:([\d.inf]+)", output)
    if m_psnr:
        def _pnum(s: str) -> float | None:
            try:
                return round(float(s), 2) if "inf" not in s.lower() else 100.0
            except ValueError:
                return None

        res["psnr_avg"] = _pnum(m_psnr.group(4))
        res["psnr_min"] = _pnum(m_psnr.group(5))
        res["psnr_max"] = _pnum(m_psnr.group(6))

    # Parse VMAF: VMAF score: 96.4218
    m_vmaf = re.search(r"VMAF score:\s*([\d.]+)", output)
    if m_vmaf:
        res["vmaf"] = round(float(m_vmaf.group(1)), 2)

    return res


def _interpret_video_quality(ssim: float | None, psnr: float | None, vmaf: float | None) -> dict[str, str]:
    if vmaf is not None:
        if vmaf >= 93:
            return {"verdict": "Visually Indistinguishable", "tone": "ok", "detail": f"VMAF {vmaf}/100 means human viewers cannot reliably tell the compressed video apart from the original."}
        if vmaf >= 85:
            return {"verdict": "High Quality", "tone": "ok", "detail": f"VMAF {vmaf}/100 preserves crisp detail with minor imperceptible compression."}
        if vmaf >= 75:
            return {"verdict": "Noticeable Compression", "tone": "warning", "detail": f"VMAF {vmaf}/100 shows softening or block artifacts in fast motion."}
        return {"verdict": "Significant Quality Loss", "tone": "error", "detail": f"VMAF {vmaf}/100 indicates heavy compression degradation."}

    if ssim is not None:
        if ssim >= 0.975:
            return {"verdict": "Visually Indistinguishable", "tone": "ok", "detail": f"SSIM {ssim:.4f} (and PSNR {psnr or 'N/A'} dB) shows near-identical structural fidelity."}
        if ssim >= 0.94:
            return {"verdict": "Very Good Quality", "tone": "ok", "detail": f"SSIM {ssim:.4f} maintains strong structural sharpness."}
        if ssim >= 0.88:
            return {"verdict": "Moderate Compression", "tone": "warning", "detail": f"SSIM {ssim:.4f} indicates visible softening compared to reference."}
        return {"verdict": "Significant Quality Loss", "tone": "error", "detail": f"SSIM {ssim:.4f} shows heavy structural loss."}

    return {"verdict": "Metadata Audit Only", "tone": "neutral", "detail": "Objective frame metrics were unavailable."}


def start_compare_job(path_a: str, path_b: str | None = None, mode: str = "sample") -> str:
    """Create and launch a background comparison job for 1 or 2 files."""
    ensure_app_dirs()
    job_id = JOB_MANAGER.create_job(
        "compare",
        {
            "path_a": path_a,
            "path_b": path_b,
            "mode": mode,
        },
    )
    thread = threading.Thread(
        target=_run_compare_worker,
        args=(job_id, path_a, path_b, mode),
        daemon=True,
    )
    thread.start()
    return job_id


def _run_compare_worker(job_id: str, path_a: str, path_b: str | None, mode: str) -> None:
    start_ts = time.time()
    try:
        JOB_MANAGER.update_job(job_id, status="running", progress=8.0, stage="Probing media streams with ffprobe...")
        caps = get_ffmpeg_capabilities()
        probe_a = probe_media(path_a)
        probe_b = probe_media(path_b) if path_b else None

        # Choose timestamps for visual thumbnails & sample segments
        dur_a = float(probe_a.get("duration") or 0.0)
        dur_b = float(probe_b.get("duration") or 0.0) if probe_b else dur_a
        overlap = min(dur_a, dur_b) if probe_b else dur_a

        frame_dir = get_frame_cache_dir() / job_id
        frame_dir.mkdir(parents=True, exist_ok=True)

        thumb_times: list[tuple[str, float]] = [("Start", min(1.0, overlap * 0.1))]
        if overlap > 12.0:
            thumb_times.append(("Middle", overlap * 0.5))
            thumb_times.append(("End", max(0.0, overlap * 0.88)))

        JOB_MANAGER.update_job(job_id, progress=20.0, stage="Extracting visual comparison frames...")
        frames = _extract_comparison_frames(path_a, path_b, thumb_times, frame_dir)

        # Single-file audit mode
        if not probe_b:
            JOB_MANAGER.update_job(job_id, progress=55.0, stage="Measuring audio loudness, dynamics & spectrum...")
            audio_a = _analyze_audio_metrics(path_a, sample_dur=60.0 if mode == "sample" else None) if probe_a.get("audio") else {"available": False}
            spec_a = _generate_spectrogram(path_a, frame_dir / "spec_a.png", 0.0, min(25.0, overlap or 25.0)) if probe_a.get("audio") else False

            JOB_MANAGER.update_job(
                job_id,
                status="completed",
                progress=100.0,
                stage="Single-file quality audit complete",
                result={
                    "file_count": 1,
                    "probe_a": probe_a,
                    "audio_a": audio_a,
                    "spectrogram_a": "spec_a.png" if spec_a else None,
                    "frames": frames,
                    "elapsed_seconds": round(time.time() - start_ts, 2),
                },
            )
            return

        # Dual-file comparison mode
        assert path_b is not None
        use_vmaf = bool((caps.get("filters") or {}).get("libvmaf"))
        va = probe_a.get("video") or {}
        vb = probe_b.get("video") or {}
        ref_fps = float(va.get("avg_fps") or vb.get("avg_fps") or 30.0)

        JOB_MANAGER.update_job(
            job_id,
            progress=35.0,
            stage=f"Computing video quality ({'VMAF + ' if use_vmaf else ''}SSIM + PSNR)...",
        )

        segments_out: list[dict[str, Any]] = []
        if mode == "full" or overlap <= 25.0:
            seg = _run_video_quality_segment(path_a, path_b, 0.0, None if mode == "full" else overlap, use_vmaf, ref_fps)
            seg["label"] = "Full Video" if mode == "full" else f"Full Clip ({overlap:.1f}s)"
            segments_out.append(seg)
        else:
            seg_len = 8.0
            sample_points = [
                ("Start", 0.0),
                ("Middle", max(0.0, overlap * 0.5 - seg_len * 0.5)),
                ("End", max(0.0, overlap - seg_len - 1.0)),
            ]
            for idx, (lbl, t_start) in enumerate(sample_points):
                JOB_MANAGER.update_job(
                    job_id,
                    progress=35.0 + idx * 10.0,
                    stage=f"Computing video quality on {lbl} segment ({t_start:.1f}s)...",
                )
                seg = _run_video_quality_segment(path_a, path_b, t_start, seg_len, use_vmaf, ref_fps)
                seg["label"] = f"{lbl} (@ {t_start:.1f}s)"
                segments_out.append(seg)

        def _avg(key: str) -> float | None:
            vals = [s[key] for s in segments_out if s.get(key) is not None]
            return round(sum(vals) / len(vals), 4 if "ssim" in key else 2) if vals else None

        avg_ssim = _avg("ssim_all")
        avg_psnr = _avg("psnr_avg")
        avg_vmaf = _avg("vmaf")
        video_verdict = _interpret_video_quality(avg_ssim, avg_psnr, avg_vmaf)

        JOB_MANAGER.update_job(job_id, progress=68.0, stage="Analyzing audio loudness, dynamics & spectrograms...")
        sample_audio_dur = 60.0 if mode == "sample" else None
        audio_a = _analyze_audio_metrics(path_a, sample_dur=sample_audio_dur) if probe_a.get("audio") else {"available": False}
        audio_b = _analyze_audio_metrics(path_b, sample_dur=sample_audio_dur) if probe_b.get("audio") else {"available": False}

        spec_a = _generate_spectrogram(path_a, frame_dir / "spec_a.png", 0.0, min(25.0, overlap or 25.0)) if probe_a.get("audio") else False
        spec_b = _generate_spectrogram(path_b, frame_dir / "spec_b.png", 0.0, min(25.0, overlap or 25.0)) if probe_b.get("audio") else False

        JOB_MANAGER.update_job(job_id, progress=84.0, stage="Detecting audio sync offset & progressive drift...")
        sync_report = analyze_av_sync(probe_a, probe_b)

        size_a = probe_a["size_bytes"]
        size_b = probe_b["size_bytes"]
        size_diff_pct = round(((size_b - size_a) / size_a) * 100.0, 2) if size_a > 0 else 0.0

        br_a = probe_a.get("overall_bitrate") or 0
        br_b = probe_b.get("overall_bitrate") or 0
        bitrate_diff_pct = round(((br_b - br_a) / br_a) * 100.0, 2) if br_a > 0 else 0.0

        JOB_MANAGER.update_job(
            job_id,
            status="completed",
            progress=100.0,
            stage="Comparison complete",
            result={
                "file_count": 2,
                "mode": mode,
                "probe_a": probe_a,
                "probe_b": probe_b,
                "summary": {
                    "size_a": size_a,
                    "size_b": size_b,
                    "size_diff_pct": size_diff_pct,
                    "bitrate_diff_pct": bitrate_diff_pct,
                    "ssim_avg": avg_ssim,
                    "psnr_avg": avg_psnr,
                    "vmaf_avg": avg_vmaf,
                    "vmaf_supported": use_vmaf,
                    "video_verdict": video_verdict,
                },
                "video_segments": segments_out,
                "audio_a": audio_a,
                "audio_b": audio_b,
                "spectrogram_a": "spec_a.png" if spec_a else None,
                "spectrogram_b": "spec_b.png" if spec_b else None,
                "sync": sync_report,
                "frames": frames,
                "elapsed_seconds": round(time.time() - start_ts, 2),
            },
        )
    except Exception as exc:
        JOB_MANAGER.update_job(
            job_id,
            status="failed",
            stage="Comparison failed",
            error=str(exc),
        )
