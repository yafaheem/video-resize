"""Local HTTP + SSE server for the Video Optimizer & Quality Studio web app."""

from __future__ import annotations

import json
import mimetypes
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from comparator import start_compare_job
from config import APP_DIR, CONFIG_FILE, load_config
from media_utils import (
    batch_rename_files,
    discover_roots,
    ensure_app_dirs,
    ensure_unique_path,
    get_ffmpeg_capabilities,
    get_frame_cache_dir,
    get_upload_staging_dir,
    list_directory,
    probe_media,
    rename_file,
    subprocess_kwargs,
)
from optimizer import JOB_MANAGER, PRESETS, build_ffmpeg_plan
from region_editor import (
    build_region_ffmpeg_plan,
    extract_region_frame,
    get_region_preview_dir,
    start_region_job,
)

STATIC_DIR = APP_DIR / "static"

# Active chunked browser uploads: upload_id -> { path, filename, total_size, received_bytes, lock }
_UPLOADS_LOCK = threading.Lock()
_UPLOADS: dict[str, dict[str, Any]] = {}


def _sanitize_filename(name: str) -> str:
    base = Path(name).name.strip()
    if not base or base in {".", ".."}:
        return f"uploaded_{uuid.uuid4().hex[:8]}.mp4"
    return re.sub(r"[/\\\x00]", "_", base)


class StudioRequestHandler(BaseHTTPRequestHandler):
    """HTTP handler serving static frontend assets and JSON/SSE media APIs."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Keep terminal logs concise; skip noisy polling logs
        msg = format % args
        if "/api/jobs/" in msg and "GET" in msg:
            return
        print(f"[server] {self.address_string()} - {msg}")

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, message: str, status: int = 400) -> None:
        self._send_json({"error": message}, status=status)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def _serve_file(self, file_path: Path, download_name: str | None = None) -> None:
        if not file_path.is_file():
            self._send_error_json(f"File not found: {file_path}", 404)
            return

        total_size = file_path.stat().st_size
        ctype, _ = mimetypes.guess_type(str(file_path))
        if not ctype:
            ctype = "application/octet-stream"

        range_header = self.headers.get("Range")
        start = 0
        end = total_size - 1
        status = 200

        if range_header and range_header.startswith("bytes="):
            spec = range_header[6:].strip()
            parts = spec.split("-", 1)
            try:
                if parts[0]:
                    start = int(parts[0])
                if parts[1]:
                    end = min(total_size - 1, int(parts[1]))
                if start > end or start >= total_size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{total_size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status = 206
            except ValueError:
                start = 0
                end = total_size - 1

        chunk_total = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(chunk_total))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total_size}")
        if download_name:
            safe_disp = download_name.replace('"', "")
            self.send_header("Content-Disposition", f'attachment; filename="{safe_disp}"')
        self.end_headers()

        if chunk_total == 0:
            return

        buf_size = 1024 * 512
        remaining = chunk_total
        with file_path.open("rb") as fh:
            fh.seek(start)
            while remaining > 0:
                data = fh.read(min(buf_size, remaining))
                if not data:
                    break
                try:
                    self.wfile.write(data)
                except BrokenPipeError:
                    break
                remaining -= len(data)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        try:
            if path == "/api/health":
                caps = get_ffmpeg_capabilities()
                cfg = load_config()
                self._send_json({
                    "ok": True,
                    "workspace": str(APP_DIR),
                    "config": {
                        "platform": cfg.get("platform"),
                        "os_release": cfg.get("os_release"),
                        "bin_dir": cfg.get("bin_dir"),
                        "data_dir": cfg.get("data_dir"),
                        "preferred_preset": cfg.get("preferred_preset"),
                        "detected_hw_encoders": cfg.get("detected_hw_encoders", []),
                        "chunk_size_mb": cfg.get("chunk_size_mb", 16),
                        "config_file": str(CONFIG_FILE),
                    },
                    "capabilities": caps,
                    "presets": PRESETS,
                })
                return

            if path == "/api/fs/roots":
                self._send_json({"roots": discover_roots()})
                return

            if path == "/api/fs/list":
                target = qs.get("path", [str(APP_DIR)])[0]
                include_all = qs.get("all", ["0"])[0] == "1"
                self._send_json(list_directory(target, include_all_files=include_all))
                return

            if path == "/api/probe":
                target = qs.get("path", [""])[0]
                if not target:
                    self._send_error_json("Missing 'path' query parameter.")
                    return
                self._send_json(probe_media(target))
                return

            if path.startswith("/api/jobs/") and path.endswith("/events"):
                job_id = path.split("/")[3]
                self._handle_job_sse(job_id)
                return

            if path.startswith("/api/jobs/"):
                job_id = path.split("/")[3]
                job = JOB_MANAGER.get_job(job_id)
                if not job:
                    self._send_error_json("Job not found", 404)
                    return
                self._send_json(job)
                return

            if path == "/api/download":
                target = qs.get("path", [""])[0]
                if not target:
                    self._send_error_json("Missing path", 400)
                    return
                p = Path(target).expanduser().resolve()
                dl = p.name if qs.get("attachment", ["0"])[0] == "1" else None
                self._serve_file(p, download_name=dl)
                return

            if path.startswith("/api/compare/asset/"):
                parts = path.split("/")
                if len(parts) >= 6:
                    job_id = re.sub(r"[^a-zA-Z0-9_-]", "", parts[4])
                    filename = Path(parts[5]).name
                    asset_path = get_frame_cache_dir() / job_id / filename
                    self._serve_file(asset_path)
                    return
                self._send_error_json("Invalid asset path", 400)
                return

            if path.startswith("/api/region/asset/"):
                filename = Path(path.split("/")[4] if len(path.split("/")) >= 5 else "").name
                if not filename:
                    self._send_error_json("Invalid region asset path", 400)
                    return
                asset_path = get_region_preview_dir() / filename
                self._serve_file(asset_path)
                return

            # Static files
            rel = "index.html" if path in {"", "/"} else path.lstrip("/")
            static_target = (STATIC_DIR / rel).resolve()
            if not str(static_target).startswith(str(STATIC_DIR.resolve())) or not static_target.is_file():
                self._send_error_json("Not found", 404)
                return
            self._serve_file(static_target)
        except FileNotFoundError as exc:
            self._send_error_json(str(exc), 404)
        except PermissionError as exc:
            self._send_error_json(str(exc), 403)
        except Exception as exc:
            self._send_error_json(str(exc), 500)

    def _handle_job_sse(self, job_id: str) -> None:
        job = JOB_MANAGER.get_job(job_id)
        if not job:
            self._send_error_json("Job not found", 404)
            return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        last_sent = 0.0
        while True:
            current = JOB_MANAGER.get_job(job_id)
            if not current:
                break
            if current["updated_at"] != last_sent:
                last_sent = current["updated_at"]
                payload = json.dumps(current)
                try:
                    self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    break
            if current["status"] in {"completed", "failed", "cancelled"}:
                break
            time.sleep(0.35)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        try:
            if path == "/api/upload/chunk":
                self._handle_upload_chunk(qs)
                return

            body = self._read_json_body()

            if path == "/api/upload/init":
                filename = _sanitize_filename(body.get("filename", "video.mp4"))
                total_size = int(body.get("total_size", 0))
                ensure_app_dirs()
                upload_id = uuid.uuid4().hex[:12]
                target = ensure_unique_path(get_upload_staging_dir() / filename)
                target.touch()
                with _UPLOADS_LOCK:
                    _UPLOADS[upload_id] = {
                        "id": upload_id,
                        "path": str(target),
                        "filename": target.name,
                        "original_filename": filename,
                        "total_size": total_size,
                        "received_bytes": 0,
                        "lock": threading.Lock(),
                    }
                self._send_json({"upload_id": upload_id, "path": str(target), "filename": target.name})
                return

            if path == "/api/upload/complete":
                upload_id = body.get("upload_id", "")
                with _UPLOADS_LOCK:
                    info = _UPLOADS.pop(upload_id, None)
                if not info:
                    self._send_error_json("Upload session not found", 404)
                    return
                self._send_json({
                    "path": info["path"],
                    "filename": info["filename"],
                    "size_bytes": Path(info["path"]).stat().st_size,
                })
                return

            if path == "/api/fs/pick-native":
                kind = body.get("kind", "file")
                if sys.platform == "darwin":
                    if kind == "folder":
                        script = 'POSIX path of (choose folder with prompt "Select a local or mounted Google Drive folder:")'
                    else:
                        script = 'POSIX path of (choose file with prompt "Select a video file from local disk or mounted Google Drive:")'
                    proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=120)
                    if proc.returncode != 0:
                        self._send_json({"cancelled": True, "path": None})
                        return
                    chosen = proc.stdout.strip().rstrip("/") if kind == "folder" else proc.stdout.strip()
                    self._send_json({"cancelled": False, "path": chosen})
                    return

                if sys.platform == "win32":
                    if kind == "folder":
                        ps_script = (
                            "Add-Type -AssemblyName System.Windows.Forms; "
                            "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
                            "$d.Description = 'Select a local or mounted Google Drive folder'; "
                            "if ($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $d.SelectedPath }"
                        )
                    else:
                        ps_script = (
                            "Add-Type -AssemblyName System.Windows.Forms; "
                            "$d = New-Object System.Windows.Forms.OpenFileDialog; "
                            "$d.Filter = 'Video Files|*.mov;*.mp4;*.m4v;*.mkv;*.avi;*.webm;*.mts;*.m2ts|All Files|*.*'; "
                            "$d.Title = 'Select a video file from local disk or Google Drive'; "
                            "if ($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $d.FileName }"
                        )
                    proc = subprocess.run(
                        ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
                        capture_output=True,
                        text=True,
                        timeout=120,
                        **subprocess_kwargs(),
                    )
                    chosen = (proc.stdout or "").strip()
                    if proc.returncode != 0 or not chosen:
                        self._send_json({"cancelled": True, "path": None})
                        return
                    self._send_json({"cancelled": False, "path": chosen})
                    return

                self._send_error_json("Native OS picker is supported on macOS and Windows; use the folder browser or Browser File Access.", 400)
                return

            if path == "/api/fs/rename":
                res = rename_file(
                    body["src_path"],
                    body["new_name"],
                    overwrite=bool(body.get("overwrite", False)),
                )
                self._send_json(res)
                return

            if path == "/api/fs/batch-rename":
                ops = body.get("operations", [])
                if not isinstance(ops, list) or not ops:
                    self._send_error_json("Provide a non-empty list of rename operations.")
                    return
                self._send_json(batch_rename_files(ops))
                return

            if path == "/api/optimize/preview":
                src_path = body.get("path", "")
                if not src_path:
                    self._send_error_json("Missing source video path.")
                    return
                probe = probe_media(src_path)
                source_is_local = bool(body.get("source_is_local", True))
                plan = build_ffmpeg_plan(probe, body.get("options") or {}, source_is_local=source_is_local)
                self._send_json({"probe": probe, "plan": plan})
                return

            if path == "/api/optimize/start":
                src_path = body.get("path", "")
                if not src_path:
                    self._send_error_json("Missing source video path.")
                    return
                probe = probe_media(src_path)
                source_is_local = bool(body.get("source_is_local", True))
                plan = build_ffmpeg_plan(probe, body.get("options") or {}, source_is_local=source_is_local)
                job_id = JOB_MANAGER.start_optimize_job(probe, plan)
                self._send_json({"job_id": job_id, "plan": plan, "probe": probe})
                return

            if path.startswith("/api/jobs/") and path.endswith("/cancel"):
                job_id = path.split("/")[3]
                ok = JOB_MANAGER.cancel_job(job_id)
                self._send_json({"cancelled": ok})
                return

            if path.startswith("/api/jobs/") and path.endswith("/save-to-source"):
                job_id = path.split("/")[3]
                overwrite = bool(body.get("overwrite", False))
                res = JOB_MANAGER.save_output_to_source(job_id, overwrite=overwrite)
                self._send_json(res)
                return

            if path == "/api/compare/start":
                path_a = body.get("path_a", "")
                path_b = body.get("path_b") or None
                mode = body.get("mode", "sample")
                if not path_a:
                    self._send_error_json("Select at least one video file (File A) to analyze.")
                    return
                job_id = start_compare_job(path_a, path_b, mode=mode)
                self._send_json({"job_id": job_id})
                return

            if path == "/api/region/frame":
                src_path = body.get("path", "")
                if not src_path:
                    self._send_error_json("Missing source video path.")
                    return
                ts = float(body.get("timestamp_sec") or 0.0)
                self._send_json(extract_region_frame(src_path, timestamp_sec=ts))
                return

            if path == "/api/region/preview":
                src_path = body.get("path", "")
                if not src_path:
                    self._send_error_json("Missing source video path.")
                    return
                probe = probe_media(src_path)
                source_is_local = bool(body.get("source_is_local", True))
                plan = build_region_ffmpeg_plan(probe, body.get("options") or {}, source_is_local=source_is_local)
                self._send_json({"probe": probe, "plan": plan})
                return

            if path == "/api/region/start":
                src_path = body.get("path", "")
                if not src_path:
                    self._send_error_json("Missing source video path.")
                    return
                probe = probe_media(src_path)
                source_is_local = bool(body.get("source_is_local", True))
                plan = build_region_ffmpeg_plan(probe, body.get("options") or {}, source_is_local=source_is_local)
                job_id = start_region_job(probe, plan)
                self._send_json({"job_id": job_id, "plan": plan, "probe": probe})
                return

            if path == "/api/sync/apply-fix":
                opt_path = Path(body["path"]).expanduser().resolve()
                offset_ms = float(body["offset_ms"])
                drift_ms = float(body.get("drift_ms") or 0.0)
                span_sec = float(body.get("span_sec") or 60.0)
                ffmpeg_bin = get_ffmpeg_capabilities().get("ffmpeg_path")
                if not ffmpeg_bin:
                    self._send_error_json("ffmpeg is not installed.", 400)
                    return
                fixed_path = ensure_unique_path(opt_path.with_name(f"{opt_path.stem}_syncfixed{opt_path.suffix}"))
                if abs(drift_ms) >= 35.0:
                    tempo = 1.0 + (drift_ms / 1000.0) / max(1.0, span_sec)
                    cmd = [
                        ffmpeg_bin, "-hide_banner", "-y",
                        "-i", str(opt_path),
                        "-c:v", "copy",
                        "-af", f"atempo={tempo:.6f},aresample=async=1:first_pts=0",
                        "-c:a", "aac", "-b:a", "192k",
                        "-movflags", "+faststart",
                        str(fixed_path),
                    ]
                else:
                    shift_sec = -offset_ms / 1000.0
                    cmd = [
                        ffmpeg_bin, "-hide_banner", "-y",
                        "-i", str(opt_path),
                        "-itsoffset", f"{shift_sec:.3f}",
                        "-i", str(opt_path),
                        "-map", "0:v:0", "-map", "1:a:0",
                        "-c", "copy",
                        "-movflags", "+faststart",
                        str(fixed_path),
                    ]
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600, **subprocess_kwargs())
                if proc.returncode != 0 or not fixed_path.exists():
                    self._send_error_json(f"Sync fix failed: {proc.stderr[-500:]}", 500)
                    return
                self._send_json({
                    "fixed_path": str(fixed_path),
                    "name": fixed_path.name,
                    "size_bytes": fixed_path.stat().st_size,
                })
                return

            self._send_error_json("Unknown endpoint", 404)
        except FileNotFoundError as exc:
            self._send_error_json(str(exc), 404)
        except FileExistsError as exc:
            self._send_error_json(str(exc), 409)
        except ValueError as exc:
            self._send_error_json(str(exc), 400)
        except Exception as exc:
            self._send_error_json(str(exc), 500)

    def _handle_upload_chunk(self, qs: dict[str, list[str]]) -> None:
        upload_id = qs.get("upload_id", [""])[0]
        offset = int(qs.get("offset", ["0"])[0])
        length = int(self.headers.get("Content-Length") or 0)
        with _UPLOADS_LOCK:
            info = _UPLOADS.get(upload_id)
        if not info:
            self._send_error_json("Upload session not found", 404)
            return

        data = self.rfile.read(length) if length > 0 else b""
        target = Path(info["path"])
        with info["lock"]:
            with target.open("r+b") as fh:
                fh.seek(offset)
                fh.write(data)
            info["received_bytes"] += len(data)
            received = info["received_bytes"]

        self._send_json({"upload_id": upload_id, "received_bytes": received})


def run_server(host: str = "127.0.0.1", port: int = 8765) -> None:
    ensure_app_dirs()
    server = ThreadingHTTPServer((host, port), StudioRequestHandler)
    print(f"Video Optimizer Studio running at http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server...")
        server.server_close()


if __name__ == "__main__":
    cfg = load_config()
    port = int(os.environ.get("PORT", cfg.get("port", 8765)))
    host = os.environ.get("HOST", cfg.get("host", "127.0.0.1"))
    run_server(host=host, port=port)
