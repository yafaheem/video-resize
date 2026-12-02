"""Audio-video sync and progressive drift analyzer using FFmpeg PCM/frame extraction and FFT cross-correlation."""

from __future__ import annotations

import cmath
import math
import shlex
import struct
import subprocess
from pathlib import Path
from typing import Any

from media_utils import find_binary, subprocess_kwargs


def _radix2_fft(x: list[complex], invert: bool = False) -> list[complex]:
    """Iterative Cooley-Tukey radix-2 FFT in pure Python (len(x) must be power of 2)."""
    n = len(x)
    a = list(x)
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            a[i], a[j] = a[j], a[i]

    length = 2
    sign = 1.0 if invert else -1.0
    while length <= n:
        ang = sign * 2.0 * math.pi / length
        wlen = complex(math.cos(ang), math.sin(ang))
        half = length >> 1
        for i in range(0, n, length):
            w = 1.0 + 0.0j
            for k in range(half):
                u = a[i + k]
                v = a[i + k + half] * w
                a[i + k] = u + v
                a[i + k + half] = u - v
                w *= wlen
        length <<= 1

    if invert:
        inv_n = 1.0 / n
        a = [val * inv_n for val in a]
    return a


def _next_pow2(n: int) -> int:
    p = 1
    while p < n:
        p <<= 1
    return p


def _extract_pcm_mono(file_path: str, start_sec: float, dur_sec: float, sample_rate: int = 8000) -> list[float]:
    """Extract normalized mono float samples [-1, 1] using FFmpeg."""
    ffmpeg_bin = find_binary("ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError("ffmpeg not found")

    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel", "error",
        "-ss", f"{max(0.0, start_sec):.3f}",
        "-t", f"{dur_sec:.3f}",
        "-i", file_path,
        "-vn",
        "-ac", "1",
        "-ar", str(sample_rate),
        "-af", "aresample=async=1:first_pts=0",
        "-f", "s16le",
        "pipe:1",
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=60, **subprocess_kwargs())
    raw = proc.stdout
    count = len(raw) // 2
    if count == 0:
        return []
    ints = struct.unpack(f"<{count}h", raw[: count * 2])
    scale = 1.0 / 32768.0
    return [v * scale for v in ints]


def _extract_tiny_gray_frames(file_path: str, start_sec: float, dur_sec: float, fps: int = 10) -> list[list[float]]:
    """Extract 24x14 grayscale frames at `fps` Hz for fast video timeline alignment."""
    ffmpeg_bin = find_binary("ffmpeg")
    if not ffmpeg_bin:
        return []

    w, h = 24, 14
    frame_size = w * h
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel", "error",
        "-ss", f"{max(0.0, start_sec):.3f}",
        "-t", f"{dur_sec:.3f}",
        "-i", file_path,
        "-an",
        "-vf", f"fps={fps},scale={w}:{h}:flags=bilinear,format=gray",
        "-f", "rawvideo",
        "pipe:1",
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=45, **subprocess_kwargs())
    raw = proc.stdout
    n_frames = len(raw) // frame_size
    frames: list[list[float]] = []
    for i in range(n_frames):
        chunk = raw[i * frame_size : (i + 1) * frame_size]
        mean = sum(chunk) / frame_size
        centered = [b - mean for b in chunk]
        norm = math.sqrt(sum(v * v for v in centered)) or 1.0
        frames.append([v / norm for v in centered])
    return frames


def _correlate_video_frames(
    frames_a: list[list[float]],
    frames_b: list[list[float]],
    fps: int = 10,
    max_lag_sec: float = 2.0,
) -> tuple[float, float]:
    """Return (shift_ms, confidence) where positive shift_ms means B video occurs later than A."""
    if len(frames_a) < 15 or len(frames_b) < 15:
        return 0.0, 0.0
    max_lag = min(int(max_lag_sec * fps), len(frames_a) // 3, len(frames_b) // 3)
    best_lag = 0
    best_score = -1.0

    for lag in range(-max_lag, max_lag + 1):
        start_a = max(0, -lag)
        start_b = max(0, lag)
        overlap = min(len(frames_a) - start_a, len(frames_b) - start_b)
        if overlap < 10:
            continue
        acc = 0.0
        for k in range(overlap):
            fa = frames_a[start_a + k]
            fb = frames_b[start_b + k]
            acc += sum(x * y for x, y in zip(fa, fb))
        score = acc / overlap
        if score > best_score:
            best_score = score
            best_lag = lag

    return round((best_lag / fps) * 1000.0, 1), round(best_score, 3)


def _envelope_500hz(samples: list[float], sample_rate: int = 8000) -> list[float]:
    """Convert 8kHz waveform to zero-mean 500 Hz amplitude envelope (2 ms/bin)."""
    step = max(1, sample_rate // 500)
    env: list[float] = []
    for i in range(0, len(samples) - step + 1, step):
        seg = samples[i : i + step]
        env.append(sum(abs(v) for v in seg) / step)
    if not env:
        return []
    mean = sum(env) / len(env)
    return [v - mean for v in env]


def _correlate_window_ms(
    pcm_a: list[float],
    pcm_b: list[float],
    sample_rate: int = 8000,
    max_lag_ms: int = 3500,
) -> dict[str, Any]:
    """Two-stage (500Hz FFT envelope + 8kHz fine Pearson) lag estimator.

    Convention: lag_ms > 0 means B's audio occurs LATER than A's audio (audio delayed in B).
    """
    if len(pcm_a) < sample_rate * 2 or len(pcm_b) < sample_rate * 2:
        return {"valid": False, "reason": "Segment too short for correlation"}

    rms_a = math.sqrt(sum(v * v for v in pcm_a) / len(pcm_a))
    rms_b = math.sqrt(sum(v * v for v in pcm_b) / len(pcm_b))
    if rms_a < 0.0004 or rms_b < 0.0004:
        return {"valid": False, "reason": "Audio segment is near-silent"}

    # Stage 1: Coarse 500 Hz envelope FFT cross-correlation
    env_a = _envelope_500hz(pcm_a, sample_rate)
    env_b = _envelope_500hz(pcm_b, sample_rate)
    n_fft = _next_pow2(len(env_a) + len(env_b))

    fa = _radix2_fft([complex(v, 0.0) for v in env_a] + [0.0j] * (n_fft - len(env_a)))
    fb = _radix2_fft([complex(v, 0.0) for v in env_b] + [0.0j] * (n_fft - len(env_b)))
    # Cross-correlation C[k] = sum_n B[n+k] * A[n] -> IFFT(FB * conj(FA))
    prod = [fb[i] * fa[i].conjugate() for i in range(n_fft)]
    corr = _radix2_fft(prod, invert=True)

    max_bin = min(int(max_lag_ms / 2), len(env_a) // 2, len(env_b) // 2)
    norm_env = math.sqrt(sum(v * v for v in env_a) * sum(v * v for v in env_b)) or 1.0

    best_bin = 0
    best_env_score = -1.0
    for k in range(-max_bin, max_bin + 1):
        idx = k % n_fft
        val = corr[idx].real / norm_env
        if val > best_env_score:
            best_env_score = val
            best_bin = k

    coarse_ms = best_bin * 2.0

    # Stage 2: Fine 8000 Hz waveform correlation on highest-energy 5s sub-slice
    slice_len = min(sample_rate * 5, len(pcm_a) // 2)
    best_start = 0
    best_energy = -1.0
    hop = sample_rate // 2
    search_limit = max(1, len(pcm_a) - slice_len - int(abs(coarse_ms) * sample_rate / 1000) - sample_rate)
    for s in range(0, search_limit, hop):
        e = sum(v * v for v in pcm_a[s : s + slice_len : 8])
        if e > best_energy:
            best_energy = e
            best_start = s

    # Center sub-slice safely inside bounds so ±120ms lag search stays valid
    margin = int(0.15 * sample_rate) + abs(int(coarse_ms * sample_rate / 1000))
    if best_start < margin:
        best_start = min(margin, max(0, len(pcm_a) - slice_len - 1))

    center_lag = int(round(coarse_ms * sample_rate / 1000.0))
    fine_radius = int(0.08 * sample_rate)  # ±80 ms around coarse peak

    seg_a = pcm_a[best_start : best_start + slice_len]
    mean_a = sum(seg_a) / len(seg_a)
    seg_a_zm = [v - mean_a for v in seg_a]
    norm_a = math.sqrt(sum(v * v for v in seg_a_zm)) or 1.0

    scores: list[tuple[int, float]] = []
    # Step by 2 samples (0.25 ms) first, then refine 1-sample around peak for speed
    for lag in range(center_lag - fine_radius, center_lag + fine_radius + 1, 2):
        b_start = best_start + lag
        b_end = b_start + slice_len
        if b_start < 0 or b_end > len(pcm_b):
            continue
        seg_b = pcm_b[b_start:b_end]
        dot = sum(x * y for x, y in zip(seg_a_zm, seg_b))
        norm_b = math.sqrt(sum(y * y for y in seg_b)) or 1.0
        scores.append((lag, dot / (norm_a * norm_b)))

    if not scores:
        return {
            "valid": True,
            "lag_ms": round(coarse_ms, 1),
            "confidence": round(max(0.0, best_env_score), 3),
            "method": "envelope",
        }

    peak_lag, peak_r = max(scores, key=lambda item: item[1])

    # 1-sample refinement around peak_lag
    fine_scores: dict[int, float] = {}
    for lag in range(peak_lag - 3, peak_lag + 4):
        b_start = best_start + lag
        b_end = b_start + slice_len
        if b_start < 0 or b_end > len(pcm_b):
            continue
        seg_b = pcm_b[b_start:b_end]
        dot = sum(x * y for x, y in zip(seg_a_zm, seg_b))
        norm_b = math.sqrt(sum(y * y for y in seg_b)) or 1.0
        fine_scores[lag] = dot / (norm_a * norm_b)

    if fine_scores:
        best_lag = max(fine_scores, key=lambda k: fine_scores[k])
        best_r = fine_scores[best_lag]
    else:
        best_lag = peak_lag
        best_r = peak_r

    # Parabolic sub-sample interpolation
    sub_lag = float(best_lag)
    if (best_lag - 1) in fine_scores and (best_lag + 1) in fine_scores:
        y1 = fine_scores[best_lag - 1]
        y2 = fine_scores[best_lag]
        y3 = fine_scores[best_lag + 1]
        denom = 2.0 * (y1 - 2.0 * y2 + y3)
        if abs(denom) > 1e-9:
            delta = (y1 - y3) / denom
            if abs(delta) <= 1.0:
                sub_lag += delta

    # If phase-inverted or heavily re-encoded audio lowers waveform correlation, trust envelope if stronger
    if best_r < 0.15 and best_env_score > 0.35:
        final_ms = coarse_ms
        confidence = best_env_score
        method = "envelope-fallback"
    else:
        final_ms = (sub_lag / sample_rate) * 1000.0
        confidence = max(best_r, best_env_score)
        method = "waveform-8khz"

    return {
        "valid": True,
        "lag_ms": round(final_ms, 2),
        "confidence": round(min(1.0, max(0.0, confidence)), 3),
        "envelope_corr": round(best_env_score, 3),
        "waveform_corr": round(best_r, 3),
        "method": method,
    }


def analyze_av_sync(probe_a: dict[str, Any], probe_b: dict[str, Any]) -> dict[str, Any]:
    """Detect constant audio offset and progressive A/V drift in File B relative to File A."""
    path_a = probe_a["path"]
    path_b = probe_b["path"]

    va = probe_a.get("video") or {}
    aa = probe_a.get("audio") or {}
    vb = probe_b.get("video") or {}
    ab = probe_b.get("audio") or {}

    # 1. Container metadata timing audit
    meta_a_av_start_ms = round(((aa.get("start_time") or 0.0) - (va.get("start_time") or 0.0)) * 1000.0, 2)
    meta_b_av_start_ms = round(((ab.get("start_time") or 0.0) - (vb.get("start_time") or 0.0)) * 1000.0, 2)

    dur_a_v = va.get("duration") or probe_a.get("duration") or 0.0
    dur_a_a = aa.get("duration") or probe_a.get("duration") or 0.0
    dur_b_v = vb.get("duration") or probe_b.get("duration") or 0.0
    dur_b_a = ab.get("duration") or probe_b.get("duration") or 0.0

    container_audit = {
        "ref_av_start_delta_ms": meta_a_av_start_ms,
        "opt_av_start_delta_ms": meta_b_av_start_ms,
        "ref_av_duration_delta_ms": round((dur_a_a - dur_a_v) * 1000.0, 2),
        "opt_av_duration_delta_ms": round((dur_b_a - dur_b_v) * 1000.0, 2),
        "ref_is_vfr": bool(va.get("is_vfr")),
        "opt_is_vfr": bool(vb.get("is_vfr")),
        "vfr_to_cfr_conversion": bool(va.get("is_vfr") and not vb.get("is_vfr")),
    }

    if not probe_a.get("audio") or not probe_b.get("audio"):
        return {
            "available": False,
            "reason": "Both videos must contain an audio stream for audio sync detection.",
            "container_audit": container_audit,
        }

    overlap_dur = min(dur_a_v or 0.0, dur_b_v or 0.0, dur_a_a or 0.0, dur_b_a or 0.0)
    if overlap_dur < 3.0:
        return {
            "available": False,
            "reason": "Videos are shorter than 3 seconds; not enough audio for reliable sync analysis.",
            "container_audit": container_audit,
        }

    # 2. Multi-point windows (Start, Middle, End)
    win_dur = min(18.0, overlap_dur)
    windows: list[tuple[str, float, float]] = [("Start", 0.0, win_dur)]
    if overlap_dur >= 40.0:
        mid_t = max(0.0, (overlap_dur * 0.5) - (win_dur * 0.5))
        end_t = max(0.0, overlap_dur - win_dur - 1.5)
        windows.append(("Middle", round(mid_t, 2), win_dur))
        windows.append(("End", round(end_t, 2), win_dur))
    elif overlap_dur >= 18.0:
        end_t = max(0.0, overlap_dur - win_dur)
        if end_t > 2.0:
            windows.append(("End", round(end_t, 2), win_dur))

    # Check video frame alignment at Start (and End if long) to separate clip trimming from true A/V desync
    frames_a_start = _extract_tiny_gray_frames(path_a, 0.0, min(10.0, overlap_dur), fps=10)
    frames_b_start = _extract_tiny_gray_frames(path_b, 0.0, min(10.0, overlap_dur), fps=10)
    video_shift_start_ms, video_corr_start = _correlate_video_frames(frames_a_start, frames_b_start, fps=10)

    points: list[dict[str, Any]] = []
    valid_offsets: list[tuple[float, float]] = []  # (timestamp_sec, net_av_desync_ms)

    for label, start_t, w_dur in windows:
        pcm_a = _extract_pcm_mono(path_a, start_t, w_dur, sample_rate=8000)
        pcm_b = _extract_pcm_mono(path_b, start_t, w_dur, sample_rate=8000)
        corr = _correlate_window_ms(pcm_a, pcm_b, sample_rate=8000)

        v_shift_ms = video_shift_start_ms if video_corr_start >= 0.45 else 0.0
        if label != "Start" and overlap_dur >= 40.0:
            fa = _extract_tiny_gray_frames(path_a, start_t, min(8.0, w_dur), fps=10)
            fb = _extract_tiny_gray_frames(path_b, start_t, min(8.0, w_dur), fps=10)
            v_shift_tmp, v_corr_tmp = _correlate_video_frames(fa, fb, fps=10)
            if v_corr_tmp >= 0.45:
                v_shift_ms = v_shift_tmp

        net_desync_ms = None
        if corr.get("valid"):
            net_desync_ms = round(corr["lag_ms"] - v_shift_ms, 2)
            if corr.get("confidence", 0.0) >= 0.2:
                valid_offsets.append((start_t, net_desync_ms))

        points.append({
            "label": label,
            "timestamp_sec": start_t,
            "window_sec": w_dur,
            "audio_lag_ms": corr.get("lag_ms"),
            "video_shift_ms": v_shift_ms,
            "net_av_desync_ms": net_desync_ms,
            "confidence": corr.get("confidence"),
            "method": corr.get("method"),
            "valid": corr.get("valid", False),
            "reason": corr.get("reason"),
        })

    # 3. Synthesize diagnosis
    if not valid_offsets:
        return {
            "available": True,
            "status": "inconclusive",
            "severity": "warning",
            "summary": "Could not find enough correlated non-silent audio between the two files to measure sync reliably.",
            "points": points,
            "container_audit": container_audit,
            "mean_offset_ms": None,
            "drift_ms": None,
            "fix_command": None,
        }

    offsets_only = [o for _, o in valid_offsets]
    mean_offset_ms = round(sum(offsets_only) / len(offsets_only), 1)
    drift_ms = round(valid_offsets[-1][1] - valid_offsets[0][1], 1) if len(valid_offsets) >= 2 else 0.0

    fps_ref = vb.get("avg_fps") or va.get("avg_fps") or 30.0
    frame_duration_ms = 1000.0 / fps_ref if fps_ref else 33.33
    offset_frames = round(mean_offset_ms / frame_duration_ms, 2)

    abs_mean = abs(mean_offset_ms)
    abs_drift = abs(drift_ms)

    if abs_drift >= 35.0:
        status = "progressive_drift"
        severity = "error"
        direction = "drifting later (lagging)" if drift_ms > 0 else "drifting earlier (leading)"
        summary = (
            f"Progressive A/V drift detected: audio shifts by {drift_ms:+.1f} ms from Start to End ({direction}). "
            + ("Source is VFR converted to CFR, which commonly causes timebase drift." if container_audit["vfr_to_cfr_conversion"] else "Audio/video clock rates diverge over time.")
        )
    elif abs_mean >= 45.0:
        status = "constant_desync"
        severity = "error"
        direction = "late (behind video)" if mean_offset_ms > 0 else "early (ahead of video)"
        summary = (
            f"Noticeable audio sync issue detected: optimized audio is {abs_mean:.1f} ms {direction} "
            f"(~{abs(offset_frames):.1f} frames at {fps_ref:.2f} fps)."
        )
    elif abs_mean >= 20.0:
        status = "minor_offset"
        severity = "warning"
        direction = "late" if mean_offset_ms > 0 else "early"
        summary = (
            f"Minor audio offset of {mean_offset_ms:+.1f} ms ({direction}, ~{abs(offset_frames):.1f} frames). "
            "Generally below human lip-sync threshold (~45 ms), likely AAC encoder priming delay."
        )
    else:
        status = "in_sync"
        severity = "ok"
        summary = (
            f"Audio and video are tightly synchronized (mean offset {mean_offset_ms:+.1f} ms, drift {drift_ms:+.1f} ms — well within ±20 ms imperceptible threshold)."
        )

    # Generate actionable FFmpeg fix command if issue detected
    fix_command = None
    fix_explanation = None
    ffmpeg_bin = find_binary("ffmpeg") or "ffmpeg"
    opt_p = Path(path_b)
    fixed_name = f"{opt_p.stem}_syncfixed{opt_p.suffix}"

    if status in {"constant_desync", "minor_offset"} and abs_mean >= 20.0:
        # If audio is +150ms late, shift audio by -0.150s (-itsoffset -0.150 on second input)
        shift_sec = -mean_offset_ms / 1000.0
        fix_args = [
            ffmpeg_bin,
            "-i", str(opt_p),
            "-itsoffset", f"{shift_sec:.3f}",
            "-i", str(opt_p),
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-c", "copy",
            "-movflags", "+faststart",
            str(opt_p.with_name(fixed_name)),
        ]
        fix_command = " ".join(shlex.quote(a) for a in fix_args)
        fix_explanation = (
            f"Reads `{opt_p.name}` twice: takes video untouched from input 0 (`-map 0:v:0`), "
            f"shifts audio timestamps by `{shift_sec:+.3f}s` via `-itsoffset` on input 1 (`-map 1:a:0`), "
            "and stream-copies both (`-c copy`) instantaneously with zero re-encoding loss."
        )
    elif status == "progressive_drift":
        span_sec = max(1.0, valid_offsets[-1][0] - valid_offsets[0][0])
        tempo_factor = 1.0 + (drift_ms / 1000.0) / span_sec
        fix_args = [
            ffmpeg_bin,
            "-i", str(opt_p),
            "-c:v", "copy",
            "-af", f"atempo={tempo_factor:.6f},aresample=async=1:first_pts=0",
            "-c:a", "aac",
            "-b:a", "192k",
            str(opt_p.with_name(fixed_name)),
        ]
        fix_command = " ".join(shlex.quote(a) for a in fix_args)
        fix_explanation = (
            f"Keeps the optimized video stream untouched (`-c:v copy`) and adjusts audio playback speed by `atempo={tempo_factor:.6f}` "
            f"to eliminate the {drift_ms:+.1f} ms drift across the video duration. Alternatively, re-optimize from the original using `-fps_mode passthrough`."
        )

    return {
        "available": True,
        "status": status,
        "severity": severity,
        "summary": summary,
        "mean_offset_ms": mean_offset_ms,
        "offset_frames": offset_frames,
        "drift_ms": drift_ms,
        "points": points,
        "container_audit": container_audit,
        "fix_command": fix_command,
        "fix_explanation": fix_explanation,
    }
