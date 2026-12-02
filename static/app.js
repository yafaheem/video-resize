(() => {
  "use strict";

  const state = {
    capabilities: null,
    config: null,
    presets: {},
    chunkSizeBytes: 16 * 1024 * 1024,
    roots: [],
    currentDir: "",
    dirData: null,
    // Selected source for Optimization
    optSource: null, // { path, name, size_bytes, isLocal, fileHandle? }
    optProbe: null,
    optPlan: null,
    optPresetId: "hevc_balanced",
    optJobId: null,
    optEventSource: null,
    // Compare slots
    slotA: null,
    slotB: null,
    cmpJobId: null,
    cmpEventSource: null,
    cmpResult: null,
    activeFrameIdx: 0,
    // Rename state
    renameTargetItem: null,
    renameSelectedPaths: new Set(),
  };

  // ---------- Helpers ----------
  const $ = (id) => document.getElementById(id);

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatBytes(bytes) {
    if (bytes === null || bytes === undefined || isNaN(bytes)) return "—";
    if (bytes === 0) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    const idx = Math.min(units.length - 1, Math.floor(Math.log(bytes) / Math.log(1024)));
    return `${(bytes / Math.pow(1024, idx)).toFixed(idx >= 2 ? 2 : 1)} ${units[idx]}`;
  }

  function formatDuration(sec) {
    if (sec === null || sec === undefined || isNaN(sec)) return "—";
    const s = Math.max(0, Math.floor(sec));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const rem = s % 60;
    return h > 0
      ? `${h}:${String(m).padStart(2, "0")}:${String(rem).padStart(2, "0")}`
      : `${m}:${String(rem).padStart(2, "0")}`;
  }

  function formatBitrate(bps) {
    if (!bps) return "—";
    if (bps >= 1_000_000) return `${(bps / 1_000_000).toFixed(2)} Mbps`;
    return `${Math.round(bps / 1000)} kbps`;
  }

  async function apiJson(url, options = {}) {
    const res = await fetch(url, options);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.error || `Request failed (${res.status})`);
    }
    return data;
  }

  // ---------- Tabs ----------
  function switchTab(tabName) {
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      const active = btn.dataset.tab === tabName;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.classList.toggle("active", panel.id === `tab-${tabName}`);
    });
    if (tabName === "rename") {
      renderBatchRenameTable();
    }
  }

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  // ---------- Health & Capabilities ----------
  async function checkHealth() {
    const pill = $("ffmpegStatusPill");
    const banner = $("ffmpegMissingBanner");
    try {
      const data = await apiJson("/api/health");
      state.capabilities = data.capabilities;
      state.config = data.config || {};
      state.presets = data.presets || {};
      if (state.config.chunk_size_mb) {
        state.chunkSizeBytes = Math.max(1, Number(state.config.chunk_size_mb)) * 1024 * 1024;
      }
      if (state.config.preferred_preset && state.presets[state.config.preferred_preset]) {
        state.optPresetId = state.config.preferred_preset;
      }

      const ok = data.capabilities.ffmpeg_available && data.capabilities.ffprobe_available;
      if (ok) {
        const osTag = state.config.platform === "windows" ? "Win" : (state.config.platform === "macos" ? "Mac" : (state.config.platform || ""));
        const hasVmaf = data.capabilities.filters?.libvmaf ? " + VMAF" : "";
        const enc = data.capabilities.encoders || {};
        const gpuLabel = enc.hevc_videotoolbox
          ? " + Mac GPU"
          : (enc.hevc_nvenc ? " + NVIDIA" : (enc.hevc_qsv ? " + Intel QSV" : (enc.hevc_amf ? " + AMD AMF" : "")));
        pill.textContent = `${osTag ? osTag + " · " : ""}FFmpeg Ready${gpuLabel}${hasVmaf}`;
        pill.title = `Config: ${state.config.config_file || ""}\nData Dir: ${state.config.data_dir || ""}`;
        pill.className = "status-pill ok";
        banner.classList.add("hidden");
      } else {
        pill.textContent = "FFmpeg Missing";
        pill.className = "status-pill err";
        banner.classList.remove("hidden");
      }
      syncAvailableCodecOptions();
      renderPresets();
    } catch (err) {
      pill.textContent = "Server Error";
      pill.className = "status-pill err";
    }
  }

  $("retryHealthBtn").addEventListener("click", checkHealth);

  // ---------- Roots & File Browser ----------
  async function loadRoots() {
    const data = await apiJson("/api/fs/roots");
    state.roots = data.roots || [];
    const container = $("rootsList");
    container.innerHTML = "";

    state.roots.forEach((root) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `root-chip ${root.kind === "gdrive" ? "gdrive" : ""}`;
      btn.textContent = root.kind === "gdrive" ? `☁ ${root.label}` : root.label;
      btn.title = root.path;
      btn.addEventListener("click", () => loadDirectory(root.path));
      container.appendChild(btn);
    });

    if (state.roots.length > 0 && !state.currentDir) {
      await loadDirectory(state.roots[0].path);
    }
  }

  async function loadDirectory(dirPath) {
    const includeAll = $("showAllFilesChk").checked ? "1" : "0";
    try {
      const data = await apiJson(`/api/fs/list?path=${encodeURIComponent(dirPath)}&all=${includeAll}`);
      state.currentDir = data.path;
      state.dirData = data;
      $("currentPathInput").value = data.path;
      $("renameDirLabel").textContent = data.path;

      // Highlight active root chip
      document.querySelectorAll(".root-chip").forEach((chip) => {
        chip.classList.toggle("active", chip.title === data.path);
      });

      // Reset rename selection to all files in current dir
      state.renameSelectedPaths = new Set((data.files || []).map((f) => f.path));

      renderFileList(data);
      renderBatchRenameTable();
    } catch (err) {
      $("fileBrowserList").innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
    }
  }

  function renderFileList(data) {
    const list = $("fileBrowserList");
    list.innerHTML = "";

    const dirs = data.dirs || [];
    const files = data.files || [];
    if (dirs.length === 0 && files.length === 0) {
      list.innerHTML = `<div class="empty-state">No video files in this folder.</div>`;
      return;
    }

    dirs.forEach((d) => {
      const row = document.createElement("div");
      row.className = "fs-item";
      row.innerHTML = `
        <div class="fs-item-top">
          <div class="fs-name" title="${escapeHtml(d.path)}">
            <span>📁</span>
            <span>${escapeHtml(d.name)}</span>
          </div>
          <button type="button" class="btn btn-xs btn-ghost rename-item-btn">Rename</button>
        </div>
      `;
      row.querySelector(".fs-name").addEventListener("click", () => loadDirectory(d.path));
      row.querySelector(".rename-item-btn").addEventListener("click", () => openSingleRenameModal(d.path, d.name));
      list.appendChild(row);
    });

    files.forEach((f) => {
      const row = document.createElement("div");
      row.className = "fs-item";
      row.innerHTML = `
        <div class="fs-item-top">
          <div class="fs-name" title="${escapeHtml(f.path)}">
            <span>${f.is_video ? "🎬" : "📄"}</span>
            <span>${escapeHtml(f.name)}</span>
          </div>
          <span class="fs-size">${formatBytes(f.size_bytes)}</span>
        </div>
        <div class="fs-actions">
          <button type="button" class="btn btn-xs btn-primary opt-pick-btn">Optimize</button>
          <button type="button" class="btn btn-xs btn-secondary seta-btn">Set A</button>
          <button type="button" class="btn btn-xs btn-secondary setb-btn">Set B</button>
          <button type="button" class="btn btn-xs btn-ghost rename-item-btn">Rename</button>
        </div>
      `;

      row.querySelector(".fs-name").addEventListener("click", () => selectForOptimize({
        path: f.path, name: f.name, size_bytes: f.size_bytes, isLocal: true,
      }));
      row.querySelector(".opt-pick-btn").addEventListener("click", () => {
        selectForOptimize({ path: f.path, name: f.name, size_bytes: f.size_bytes, isLocal: true });
        switchTab("optimize");
      });
      row.querySelector(".seta-btn").addEventListener("click", () => {
        setCompareSlot("A", { path: f.path, name: f.name, size_bytes: f.size_bytes });
        switchTab("compare");
      });
      row.querySelector(".setb-btn").addEventListener("click", () => {
        setCompareSlot("B", { path: f.path, name: f.name, size_bytes: f.size_bytes });
        switchTab("compare");
      });
      row.querySelector(".rename-item-btn").addEventListener("click", () => openSingleRenameModal(f.path, f.name));
      list.appendChild(row);
    });
  }

  $("pathJumpForm").addEventListener("submit", (e) => {
    e.preventDefault();
    const val = $("currentPathInput").value.trim();
    if (val) loadDirectory(val);
  });

  $("upDirBtn").addEventListener("click", () => {
    if (state.dirData?.parent) loadDirectory(state.dirData.parent);
  });

  $("refreshDirBtn").addEventListener("click", () => {
    if (state.currentDir) loadDirectory(state.currentDir);
  });

  $("showAllFilesChk").addEventListener("change", () => {
    if (state.currentDir) loadDirectory(state.currentDir);
  });

  // Native macOS Finder Picker
  $("nativePickerBtn").addEventListener("click", async (e) => {
    e.stopPropagation();
    try {
      const res = await apiJson("/api/fs/pick-native", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ kind: "file" }),
      });
      if (!res.cancelled && res.path) {
        const probe = await apiJson(`/api/probe?path=${encodeURIComponent(res.path)}`);
        await selectForOptimize({
          path: probe.path,
          name: probe.name,
          size_bytes: probe.size_bytes,
          isLocal: true,
        });
        const parentDir = probe.parent_dir;
        if (parentDir) loadDirectory(parentDir);
      }
    } catch (err) {
      alert(`Finder picker error: ${err.message}`);
    }
  });

  // ---------- Browser Drag & Drop + Chunked Streaming Upload ----------
  const dropZone = $("dropZone");
  const fileInput = $("browserFileInput");

  dropZone.addEventListener("click", (e) => {
    if (e.target.closest("button")) return;
    fileInput.click();
  });

  dropZone.addEventListener("dragover", (e) => {
    e.preventDefault();
    dropZone.classList.add("dragover");
  });
  dropZone.addEventListener("dragleave", () => dropZone.classList.remove("dragover"));
  dropZone.addEventListener("drop", async (e) => {
    e.preventDefault();
    dropZone.classList.remove("dragover");
    const files = Array.from(e.dataTransfer?.files || []);
    if (files.length > 0) await handleBrowserFiles(files.map((file) => ({ file, handle: null })));
  });

  fileInput.addEventListener("change", async () => {
    const files = Array.from(fileInput.files || []);
    if (files.length > 0) await handleBrowserFiles(files.map((file) => ({ file, handle: null })));
    fileInput.value = "";
  });

  $("fsPickerBtn").addEventListener("click", async (e) => {
    e.stopPropagation();
    if (!window.showOpenFilePicker) {
      fileInput.click();
      return;
    }
    try {
      const handles = await window.showOpenFilePicker({
        multiple: true,
        types: [
          {
            description: "Video files",
            accept: { "video/*": [".mov", ".mp4", ".m4v", ".mkv", ".avi", ".webm", ".mts", ".m2ts"] },
          },
        ],
      });
      const items = await Promise.all(
        handles.map(async (h) => ({ file: await h.getFile(), handle: h }))
      );
      if (items.length > 0) await handleBrowserFiles(items);
    } catch (err) {
      if (err.name !== "AbortError") alert(err.message);
    }
  });

  async function uploadFileChunked(file) {
    const box = $("uploadProgressBox");
    const fill = $("uploadFill");
    const pctEl = $("uploadPct");
    const nameEl = $("uploadFileName");
    const metaEl = $("uploadMeta");

    box.classList.remove("hidden");
    nameEl.textContent = `Uploading: ${file.name}`;
    pctEl.textContent = "0%";
    fill.style.width = "0%";

    const init = await apiJson("/api/upload/init", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ filename: file.name, total_size: file.size }),
    });

    const chunkSize = state.chunkSizeBytes || (16 * 1024 * 1024);
    let offset = 0;
    const startTs = performance.now();

    while (offset < file.size) {
      const slice = file.slice(offset, Math.min(file.size, offset + chunkSize));
      const res = await fetch(
        `/api/upload/chunk?upload_id=${encodeURIComponent(init.upload_id)}&offset=${offset}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/octet-stream" },
          body: slice,
        }
      );
      if (!res.ok) throw new Error("Chunk upload failed");
      offset += slice.size;
      const pct = file.size > 0 ? Math.min(100, Math.round((offset / file.size) * 100)) : 100;
      const elapsedSec = Math.max(0.1, (performance.now() - startTs) / 1000);
      const mbps = (offset / (1024 * 1024)) / elapsedSec;
      fill.style.width = `${pct}%`;
      pctEl.textContent = `${pct}%`;
      metaEl.textContent = `${formatBytes(offset)} / ${formatBytes(file.size)} (${mbps.toFixed(1)} MB/s)`;
    }

    const done = await apiJson("/api/upload/complete", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ upload_id: init.upload_id }),
    });

    setTimeout(() => box.classList.add("hidden"), 1500);
    return done;
  }

  async function handleBrowserFiles(items) {
    try {
      for (let i = 0; i < items.length; i++) {
        const { file, handle } = items[i];
        const uploaded = await uploadFileChunked(file);
        const fileObj = {
          path: uploaded.path,
          name: uploaded.filename,
          size_bytes: uploaded.size_bytes,
          isLocal: false,
          fileHandle: handle || null,
          originalBrowserName: file.name,
        };
        if (i === 0) {
          await selectForOptimize(fileObj);
          if (!state.slotA) setCompareSlot("A", fileObj);
        } else if (i === 1) {
          setCompareSlot("B", fileObj);
        }
      }
    } catch (err) {
      alert(`Upload failed: ${err.message}`);
      $("uploadProgressBox").classList.add("hidden");
    }
  }

  // ---------- Tab 1: Optimize & Compress ----------
  function renderPresets() {
    const grid = $("presetCards");
    grid.innerHTML = "";
    Object.entries(state.presets).forEach(([id, p]) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `preset-card ${state.optPresetId === id ? "selected" : ""}`;
      btn.innerHTML = `
        <div class="preset-head">
          <span>${escapeHtml(p.label)}</span>
          <span class="badge badge-accent">${escapeHtml(p.badge || "")}</span>
        </div>
        <div class="preset-desc">${escapeHtml(p.description)}</div>
      `;
      btn.addEventListener("click", () => applyPreset(id));
      grid.appendChild(btn);
    });
  }

  function applyPreset(presetId) {
    const p = state.presets[presetId];
    if (!p) return;
    state.optPresetId = presetId;
    $("optCodec").value = p.codec;
    if (p.crf) $("optCrf").value = p.crf;
    if (p.vt_quality) $("optVtQuality").value = p.vt_quality;
    $("optSpeedPreset").value = p.speed_preset || "medium";
    $("optMaxHeight").value = p.max_height ? String(p.max_height) : "";
    $("optAudioMode").value = p.audio_mode || "smart";
    $("optContainer").value = p.container || "mp4";
    renderPresets();
    syncCodecControlVisibility();
    refreshOptimizePreview();
  }

  function syncAvailableCodecOptions() {
    const encoders = state.capabilities?.encoders || {};
    const select = $("optCodec");
    if (!select) return;
    Array.from(select.options).forEach((opt) => {
      if (opt.value === "auto_gpu_hevc") {
        const hw = state.config?.detected_hw_encoders || [];
        opt.textContent = hw.length > 0
          ? `Auto GPU HEVC (${hw[0]})`
          : "Auto GPU HEVC (falls back to libx265 CPU)";
        return;
      }
      const supported = encoders[opt.value];
      if (supported === false) {
        opt.disabled = true;
        if (!opt.textContent.includes("[unavailable]")) {
          opt.textContent += " [unavailable]";
        }
      } else {
        opt.disabled = false;
      }
    });
  }

  function syncCodecControlVisibility() {
    const codec = $("optCodec").value;
    const hwList = state.config?.detected_hw_encoders || [];
    const effectiveCodec = codec === "auto_gpu_hevc" ? (hwList[0] || "libx265") : codec;
    const isVt = effectiveCodec.includes("videotoolbox");
    $("crfField").classList.toggle("hidden", isVt);
    $("vtQualityField").classList.toggle("hidden", !isVt);
    $("speedPresetField").classList.toggle("hidden", isVt);
    $("crfValueLabel").textContent = `CRF ${$("optCrf").value}`;
    $("vtQualityLabel").textContent = $("optVtQuality").value;
  }

  async function selectForOptimize(sourceObj) {
    state.optSource = sourceObj;
    $("optSourceBadge").textContent = sourceObj.isLocal ? "Direct Disk / Mount" : "Browser Upload";
    $("optSourceBadge").className = `badge ${sourceObj.isLocal ? "badge-ok" : "badge-accent"}`;

    try {
      const probe = await apiJson(`/api/probe?path=${encodeURIComponent(sourceObj.path)}`);
      state.optProbe = probe;
      $("optEmptyState").classList.add("hidden");
      $("optWorkspace").classList.remove("hidden");
      $("optResultCard").classList.add("hidden");
      $("optProgressSection").classList.add("hidden");

      const v = probe.video || {};
      const a = probe.audio || {};
      $("optProbeGrid").innerHTML = `
        <div class="metric-box">
          <div class="metric-label">File Size &amp; Duration</div>
          <div class="metric-val">${formatBytes(probe.size_bytes)}</div>
          <div class="metric-sub">${formatDuration(probe.duration)} · ${formatBitrate(probe.overall_bitrate)}</div>
        </div>
        <div class="metric-box">
          <div class="metric-label">Video Stream</div>
          <div class="metric-val">${escapeHtml((v.codec || "none").toUpperCase())} ${v.width || "?"}×${v.height || "?"}</div>
          <div class="metric-sub">${v.avg_fps || "?"} fps ${v.is_vfr ? "· VFR (Variable)" : "· CFR"} · ${v.bit_depth || 8}-bit ${v.is_hdr ? "HDR" : ""}</div>
        </div>
        <div class="metric-box">
          <div class="metric-label">Audio Stream</div>
          <div class="metric-val">${a.codec ? escapeHtml(a.codec.toUpperCase()) : "No Audio"}</div>
          <div class="metric-sub">${a.sample_rate ? `${a.sample_rate} Hz · ${a.channels} ch · ${formatBitrate(a.bitrate)}` : "—"}</div>
        </div>
        <div class="metric-box">
          <div class="metric-label">Pixel Format</div>
          <div class="metric-val mono">${escapeHtml(v.pix_fmt || "—")}</div>
          <div class="metric-sub">${escapeHtml(probe.format_name || "")}</div>
        </div>
      `;

      $("optSourcePathText").textContent = sourceObj.isLocal ? probe.path : `Uploaded from browser (${sourceObj.originalBrowserName || probe.name})`;
      $("optSaveDirectWrap").classList.toggle("hidden", !sourceObj.isLocal);
      $("optSaveDirect").checked = Boolean(sourceObj.isLocal);

      // Update source preview video element lazily when expanded
      $("optSourceVideo").src = `/api/download?path=${encodeURIComponent(probe.path)}`;
      $("optSourceVideoWrap").classList.add("hidden");

      await refreshOptimizePreview();
    } catch (err) {
      alert(`Could not inspect video: ${err.message}`);
    }
  }

  $("toggleSourcePreviewBtn").addEventListener("click", () => {
    $("optSourceVideoWrap").classList.toggle("hidden");
  });

  function gatherOptimizeOptions() {
    return {
      preset: state.optPresetId,
      codec: $("optCodec").value,
      crf: Number($("optCrf").value),
      vt_quality: Number($("optVtQuality").value),
      speed_preset: $("optSpeedPreset").value,
      max_height: $("optMaxHeight").value ? Number($("optMaxHeight").value) : null,
      audio_mode: $("optAudioMode").value,
      container: $("optContainer").value,
      sync_safe: $("optSyncSafe").checked,
      preserve_hdr: $("optPreserveHdr").checked,
      save_direct: Boolean(state.optSource?.isLocal && $("optSaveDirect").checked),
    };
  }

  async function refreshOptimizePreview() {
    if (!state.optSource) return;
    syncCodecControlVisibility();
    const options = gatherOptimizeOptions();
    const stem = state.optProbe?.stem || "video";
    $("optOutputPreviewName").textContent = `${stem}_optimized.${options.container}`;

    try {
      const data = await apiJson("/api/optimize/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          path: state.optSource.path,
          source_is_local: Boolean(state.optSource.isLocal),
          options,
        }),
      });
      state.optPlan = data.plan;
      $("ffmpegCommandBox").textContent = data.plan.command_str;

      const noteEl = $("codecNoteBanner");
      if (data.plan.codec_note) {
        noteEl.textContent = data.plan.codec_note;
        noteEl.classList.remove("hidden");
      } else {
        noteEl.classList.add("hidden");
      }

      const expList = $("ffmpegExplanations");
      expList.innerHTML = "";
      data.plan.explanations.forEach((item) => {
        const div = document.createElement("div");
        div.className = "explain-item";
        div.innerHTML = `
          <div class="explain-top">
            <span class="explain-flag">${escapeHtml(item.flag)}</span>
            <span class="badge badge-muted">${escapeHtml(item.category)}</span>
          </div>
          <div class="explain-title">${escapeHtml(item.title)}</div>
          <div class="explain-desc">${escapeHtml(item.description)}</div>
        `;
        expList.appendChild(div);
      });
    } catch (err) {
      $("ffmpegCommandBox").textContent = `Error building command: ${err.message}`;
    }
  }

  [
    "optCodec", "optCrf", "optVtQuality", "optSpeedPreset", "optMaxHeight",
    "optAudioMode", "optContainer", "optSyncSafe", "optPreserveHdr", "optSaveDirect",
  ].forEach((id) => {
    $(id).addEventListener("input", refreshOptimizePreview);
    $(id).addEventListener("change", refreshOptimizePreview);
  });

  $("copyCmdBtn").addEventListener("click", async () => {
    const cmd = $("ffmpegCommandBox").textContent;
    if (!cmd) return;
    await navigator.clipboard.writeText(cmd);
    $("copyCmdBtn").textContent = "Copied!";
    setTimeout(() => ($("copyCmdBtn").textContent = "Copy Command"), 1400);
  });

  $("startOptimizeBtn").addEventListener("click", async () => {
    if (!state.optSource) return;
    $("startOptimizeBtn").disabled = true;
    $("cancelOptimizeBtn").classList.remove("hidden");
    $("optProgressSection").classList.remove("hidden");
    $("optResultCard").classList.add("hidden");
    $("optProgressFill").style.width = "0%";
    $("optPctText").textContent = "0%";
    $("optStageText").textContent = "Starting FFmpeg...";
    $("optLogsPre").textContent = "";

    try {
      const res = await apiJson("/api/optimize/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          path: state.optSource.path,
          source_is_local: Boolean(state.optSource.isLocal),
          options: gatherOptimizeOptions(),
        }),
      });
      state.optJobId = res.job_id;
      listenToOptimizeJob(res.job_id);
    } catch (err) {
      $("startOptimizeBtn").disabled = false;
      $("cancelOptimizeBtn").classList.add("hidden");
      alert(err.message);
    }
  });

  $("cancelOptimizeBtn").addEventListener("click", async () => {
    if (!state.optJobId) return;
    await apiJson(`/api/jobs/${state.optJobId}/cancel`, { method: "POST" });
  });

  function listenToOptimizeJob(jobId) {
    if (state.optEventSource) state.optEventSource.close();
    const es = new EventSource(`/api/jobs/${jobId}/events`);
    state.optEventSource = es;

    es.onmessage = (ev) => {
      const job = JSON.parse(ev.data);
      $("optStageText").textContent = job.stage || job.status;
      $("optPctText").textContent = `${job.progress || 0}%`;
      $("optProgressFill").style.width = `${job.progress || 0}%`;

      const parts = [];
      if (job.speed) parts.push(`Speed: ${job.speed}`);
      if (job.fps) parts.push(`FPS: ${job.fps}`);
      if (job.output_size_bytes) parts.push(`Output so far: ${formatBytes(job.output_size_bytes)}`);
      if (job.eta_seconds !== null && job.eta_seconds !== undefined) parts.push(`ETA: ${formatDuration(job.eta_seconds)}`);
      $("optTelemetry").textContent = parts.join("   |   ");

      if (job.logs?.length) {
        $("optLogsPre").textContent = job.logs.join("\n");
      }

      if (["completed", "failed", "cancelled"].includes(job.status)) {
        es.close();
        state.optEventSource = null;
        $("startOptimizeBtn").disabled = false;
        $("cancelOptimizeBtn").classList.add("hidden");
        renderOptimizeResult(job);
      }
    };

    es.onerror = () => {
      es.close();
    };
  }

  function renderOptimizeResult(job) {
    const card = $("optResultCard");
    card.classList.remove("hidden", "error");

    if (job.status !== "completed" || !job.result) {
      card.classList.add("error");
      card.innerHTML = `<strong>${escapeHtml(job.stage || "Job failed")}</strong><pre class="cmd-box" style="margin-top:8px">${escapeHtml(job.error || "Cancelled")}</pre>`;
      return;
    }

    const r = job.result;
    const savedLabel = r.reduction_pct >= 0
      ? `${r.reduction_pct}% smaller`
      : `${Math.abs(r.reduction_pct)}% larger`;

    const canSaveToSource = state.optSource?.isLocal && !r.saved_to_source;
    const canSaveWithBrowserHandle = !state.optSource?.isLocal && window.showSaveFilePicker;

    card.innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px">
        <div>
          <strong style="font-size:1rem">Optimization Complete: ${escapeHtml(r.output_name)}</strong>
          <div class="muted-sm">
            ${formatBytes(r.source_size_bytes)} → <strong>${formatBytes(r.output_size_bytes)}</strong> (${savedLabel}) in ${r.elapsed_seconds}s
          </div>
          <div class="mono muted-xs" style="margin-top:4px">${escapeHtml(r.output_path)}</div>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap">
          ${canSaveToSource ? `<button type="button" id="saveToSourceBtn" class="btn btn-sm btn-primary">Save as ${escapeHtml(r.output_name)} in Source Folder</button>` : ""}
          ${canSaveWithBrowserHandle ? `<button type="button" id="saveBrowserPickerBtn" class="btn btn-sm btn-primary">Save to Same Folder (Browser)...</button>` : ""}
          <a class="btn btn-sm btn-secondary" href="/api/download?path=${encodeURIComponent(r.output_path)}&attachment=1">Download</a>
          <button type="button" id="compareAfterOptBtn" class="btn btn-sm btn-primary">Compare Quality &amp; Audio Sync →</button>
        </div>
      </div>
    `;

    if (r.saved_to_source && state.currentDir) {
      loadDirectory(state.currentDir);
    }

    $("saveToSourceBtn")?.addEventListener("click", async () => {
      try {
        const saved = await apiJson(`/api/jobs/${job.id}/save-to-source`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ overwrite: false }),
        });
        alert(`Saved to source folder: ${saved.saved_path}`);
        if (state.currentDir) loadDirectory(state.currentDir);
      } catch (err) {
        alert(err.message);
      }
    });

    $("saveBrowserPickerBtn")?.addEventListener("click", async () => {
      try {
        const opts = { suggestedName: r.output_name };
        if (state.optSource?.fileHandle) opts.startIn = state.optSource.fileHandle;
        const saveHandle = await window.showSaveFilePicker(opts);
        const writable = await saveHandle.createWritable();
        const resp = await fetch(`/api/download?path=${encodeURIComponent(r.output_path)}`);
        await resp.body.pipeTo(writable);
        alert(`Saved ${saveHandle.name} to selected location!`);
      } catch (err) {
        if (err.name !== "AbortError") alert(err.message);
      }
    });

    $("compareAfterOptBtn").addEventListener("click", () => {
      setCompareSlot("A", { path: r.source_path, name: state.optProbe?.name || "Original", size_bytes: r.source_size_bytes });
      setCompareSlot("B", { path: r.output_path, name: r.output_name, size_bytes: r.output_size_bytes });
      switchTab("compare");
      $("runCompareBtn").click();
    });
  }

  // ---------- Tab 2: Quality & Sync Compare ----------
  function setCompareSlot(slot, fileObj) {
    if (slot === "A") state.slotA = fileObj;
    else state.slotB = fileObj;
    renderCompareSlots();
  }

  function renderCompareSlots() {
    const aEl = $("slotAInfo");
    const bEl = $("slotBInfo");

    if (state.slotA) {
      aEl.className = "slot-info";
      aEl.innerHTML = `<strong>${escapeHtml(state.slotA.name)}</strong><div class="muted-xs mono truncate">${escapeHtml(state.slotA.path)}</div><div class="muted-xs">${formatBytes(state.slotA.size_bytes)}</div>`;
      $("clearSlotABtn").classList.remove("hidden");
    } else {
      aEl.className = "slot-info empty";
      aEl.innerHTML = `Select a file from the left panel and click <strong>Set A</strong>`;
      $("clearSlotABtn").classList.add("hidden");
    }

    if (state.slotB) {
      bEl.className = "slot-info";
      bEl.innerHTML = `<strong>${escapeHtml(state.slotB.name)}</strong><div class="muted-xs mono truncate">${escapeHtml(state.slotB.path)}</div><div class="muted-xs">${formatBytes(state.slotB.size_bytes)}</div>`;
      $("clearSlotBBtn").classList.remove("hidden");
    } else {
      bEl.className = "slot-info empty";
      bEl.innerHTML = `Select a second file and click <strong>Set B</strong> (or leave empty for 1-file audit)`;
      $("clearSlotBBtn").classList.add("hidden");
    }

    $("runCompareBtn").disabled = !state.slotA;
  }

  $("clearSlotABtn").addEventListener("click", () => setCompareSlot("A", null));
  $("clearSlotBBtn").addEventListener("click", () => setCompareSlot("B", null));
  $("swapCompareBtn").addEventListener("click", () => {
    const tmp = state.slotA;
    state.slotA = state.slotB;
    state.slotB = tmp;
    renderCompareSlots();
  });

  $("runCompareBtn").addEventListener("click", async () => {
    if (!state.slotA) return;
    $("runCompareBtn").disabled = true;
    $("cmpProgressSection").classList.remove("hidden");
    $("cmpResults").classList.add("hidden");
    $("cmpProgressFill").style.width = "5%";
    $("cmpPctText").textContent = "5%";
    $("cmpStageText").textContent = "Launching FFmpeg quality & sync analysis...";

    try {
      const res = await apiJson("/api/compare/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          path_a: state.slotA.path,
          path_b: state.slotB ? state.slotB.path : null,
          mode: $("compareMode").value,
        }),
      });
      state.cmpJobId = res.job_id;
      listenToCompareJob(res.job_id);
    } catch (err) {
      $("runCompareBtn").disabled = false;
      alert(err.message);
    }
  });

  function listenToCompareJob(jobId) {
    if (state.cmpEventSource) state.cmpEventSource.close();
    const es = new EventSource(`/api/jobs/${jobId}/events`);
    state.cmpEventSource = es;

    es.onmessage = (ev) => {
      const job = JSON.parse(ev.data);
      $("cmpStageText").textContent = job.stage || job.status;
      $("cmpPctText").textContent = `${job.progress || 0}%`;
      $("cmpProgressFill").style.width = `${job.progress || 0}%`;

      if (["completed", "failed", "cancelled"].includes(job.status)) {
        es.close();
        state.cmpEventSource = null;
        $("runCompareBtn").disabled = false;
        if (job.status === "completed" && job.result) {
          state.cmpResult = job.result;
          state.activeFrameIdx = 0;
          renderCompareResults(job.id, job.result);
        } else {
          $("cmpResults").classList.remove("hidden");
          $("cmpResults").innerHTML = `<div class="result-card error"><strong>Comparison Failed:</strong> ${escapeHtml(job.error || "Unknown error")}</div>`;
        }
      }
    };
  }

  function renderCompareResults(jobId, res) {
    const out = $("cmpResults");
    out.classList.remove("hidden");

    if (res.file_count === 1) {
      const p = res.probe_a;
      const v = p.video || {};
      const a = p.audio || {};
      const am = res.audio_a || {};
      out.innerHTML = `
        <div class="cmp-section">
          <h3>Single-File Quality &amp; Stream Audit — ${escapeHtml(p.name)}</h3>
          <div class="probe-grid">
            <div class="metric-box"><div class="metric-label">Size &amp; Bitrate</div><div class="metric-val">${formatBytes(p.size_bytes)}</div><div class="metric-sub">${formatDuration(p.duration)} · ${formatBitrate(p.overall_bitrate)}</div></div>
            <div class="metric-box"><div class="metric-label">Video</div><div class="metric-val">${escapeHtml((v.codec || "none").toUpperCase())} ${v.width}×${v.height}</div><div class="metric-sub">${v.avg_fps} fps (${v.is_vfr ? "VFR" : "CFR"}) · ${v.pix_fmt}</div></div>
            <div class="metric-box"><div class="metric-label">Audio Loudness</div><div class="metric-val">${am.integrated_lufs ?? "—"} LUFS</div><div class="metric-sub">LRA ${am.lra_lu ?? "—"} LU · True Peak ${am.true_peak_dbtp ?? "—"} dBTP</div></div>
            <div class="metric-box"><div class="metric-label">Audio Dynamics</div><div class="metric-val">RMS ${am.rms_level_db ?? "—"} dB</div><div class="metric-sub">Crest ${am.crest_factor ?? "—"} · ${a.sample_rate || "—"} Hz</div></div>
          </div>
          ${res.spectrogram_a ? `<div class="spec-card"><h4>Audio Frequency Spectrogram</h4><img src="/api/compare/asset/${jobId}/${res.spectrogram_a}" alt="Audio spectrogram" /></div>` : ""}
        </div>
      `;
      return;
    }

    const s = res.summary;
    const pa = res.probe_a;
    const pb = res.probe_b;
    const va = pa.video || {};
    const vb = pb.video || {};
    const aa = pa.audio || {};
    const ab = pb.audio || {};
    const sync = res.sync || {};

    const syncClass = sync.severity === "error" ? "error" : (sync.severity === "warning" ? "warning" : "ok");
    const verdictBadge = s.video_verdict.tone === "ok" ? "badge-ok" : (s.video_verdict.tone === "warning" ? "badge-warn" : "badge-err");

    out.innerHTML = `
      <!-- 1. Audio Sync & Drift Section (High Priority) -->
      <div class="cmp-section">
        <div class="section-header-row">
          <h3>Audio Sync &amp; Drift Diagnostics</h3>
          <span class="badge ${syncClass === "ok" ? "badge-ok" : (syncClass === "warning" ? "badge-warn" : "badge-err")}">
            ${escapeHtml((sync.status || "unknown").replace(/_/g, " ").toUpperCase())}
          </span>
        </div>
        ${sync.available ? `
          <div class="sync-banner ${syncClass}">
            <strong>${escapeHtml(sync.summary)}</strong>
          </div>
          <div class="probe-grid">
            <div class="metric-box">
              <div class="metric-label">Mean Audio Offset</div>
              <div class="metric-val">${sync.mean_offset_ms !== null ? `${sync.mean_offset_ms > 0 ? "+" : ""}${sync.mean_offset_ms} ms` : "—"}</div>
              <div class="metric-sub">${sync.offset_frames !== undefined ? `${sync.offset_frames > 0 ? "+" : ""}${sync.offset_frames} video frames` : ""}</div>
            </div>
            <div class="metric-box">
              <div class="metric-label">Start → End Drift</div>
              <div class="metric-val">${sync.drift_ms !== null ? `${sync.drift_ms > 0 ? "+" : ""}${sync.drift_ms} ms` : "—"}</div>
              <div class="metric-sub">${sync.container_audit?.vfr_to_cfr_conversion ? "VFR→CFR conversion detected" : "Clock stability check"}</div>
            </div>
            <div class="metric-box">
              <div class="metric-label">Container A/V Start Δ</div>
              <div class="metric-val">A: ${sync.container_audit?.ref_av_start_delta_ms ?? 0} ms · B: ${sync.container_audit?.opt_av_start_delta_ms ?? 0} ms</div>
              <div class="metric-sub">Audio vs Video stream start_time</div>
            </div>
            <div class="metric-box">
              <div class="metric-label">Duration Δ (Audio−Video)</div>
              <div class="metric-val">A: ${sync.container_audit?.ref_av_duration_delta_ms ?? 0} ms · B: ${sync.container_audit?.opt_av_duration_delta_ms ?? 0} ms</div>
              <div class="metric-sub">Checks audio truncation/padding</div>
            </div>
          </div>

          <table class="data-table" style="margin-top:8px">
            <thead>
              <tr>
                <th>Timeline Point</th>
                <th>Audio Lag (ms)</th>
                <th>Video Shift (ms)</th>
                <th>Net A/V Desync (ms)</th>
                <th>Confidence</th>
                <th>Method</th>
              </tr>
            </thead>
            <tbody>
              ${(sync.points || []).map((pt) => `
                <tr>
                  <td><strong>${escapeHtml(pt.label)}</strong> <span class="muted-xs">(@ ${pt.timestamp_sec}s)</span></td>
                  <td class="mono">${pt.valid ? `${pt.audio_lag_ms > 0 ? "+" : ""}${pt.audio_lag_ms} ms` : escapeHtml(pt.reason || "N/A")}</td>
                  <td class="mono">${pt.valid ? `${pt.video_shift_ms > 0 ? "+" : ""}${pt.video_shift_ms} ms` : "—"}</td>
                  <td class="mono"><strong>${pt.valid ? `${pt.net_av_desync_ms > 0 ? "+" : ""}${pt.net_av_desync_ms} ms` : "—"}</strong></td>
                  <td>${pt.confidence !== null && pt.confidence !== undefined ? `${Math.round(pt.confidence * 100)}%` : "—"}</td>
                  <td class="muted-xs mono">${escapeHtml(pt.method || "—")}</td>
                </tr>
              `).join("")}
            </tbody>
          </table>

          ${sync.fix_command ? `
            <div style="margin-top:12px">
              <div class="section-header-row">
                <strong>Recommended FFmpeg Sync Fix Command</strong>
                <button type="button" id="applySyncFixBtn" class="btn btn-xs btn-primary">Apply Sync Fix to File B</button>
              </div>
              <pre class="cmd-box">${escapeHtml(sync.fix_command)}</pre>
              <div class="muted-sm">${escapeHtml(sync.fix_explanation || "")}</div>
              <div id="syncFixResult" class="muted-sm" style="margin-top:6px"></div>
            </div>
          ` : ""}
        ` : `<div class="muted-sm">${escapeHtml(sync.reason || "Sync check unavailable.")}</div>`}
      </div>

      <!-- 2. Video Quality Metrics -->
      <div class="cmp-section">
        <div class="section-header-row">
          <h3>Video Quality Comparison (FFmpeg)</h3>
          <span class="badge ${verdictBadge}">${escapeHtml(s.video_verdict.verdict)}</span>
        </div>
        <p class="muted-sm" style="margin-bottom:10px">${escapeHtml(s.video_verdict.detail)}</p>
        <div class="probe-grid">
          <div class="metric-box">
            <div class="metric-label">File Size Change</div>
            <div class="metric-val">${formatBytes(s.size_a)} → ${formatBytes(s.size_b)}</div>
            <div class="metric-sub">${s.size_diff_pct}% size · ${s.bitrate_diff_pct}% bitrate</div>
          </div>
          <div class="metric-box">
            <div class="metric-label">VMAF (Perceptual 0–100)</div>
            <div class="metric-val">${s.vmaf_avg !== null ? s.vmaf_avg : (s.vmaf_supported ? "—" : "Not compiled")}</div>
            <div class="metric-sub">&ge;93 visually lossless · 85–93 high</div>
          </div>
          <div class="metric-box">
            <div class="metric-label">SSIM (Structural 0–1)</div>
            <div class="metric-val">${s.ssim_avg ?? "—"}</div>
            <div class="metric-sub">&ge;0.97 excellent similarity</div>
          </div>
          <div class="metric-box">
            <div class="metric-label">PSNR (Signal dB)</div>
            <div class="metric-val">${s.psnr_avg !== null ? `${s.psnr_avg} dB` : "—"}</div>
            <div class="metric-sub">&ge;38 dB high fidelity</div>
          </div>
        </div>

        <table class="data-table" style="margin-top:10px">
          <thead>
            <tr>
              <th>Property</th>
              <th>File A: ${escapeHtml(pa.name)}</th>
              <th>File B: ${escapeHtml(pb.name)}</th>
            </tr>
          </thead>
          <tbody>
            <tr><td>Size / Bitrate</td><td>${formatBytes(pa.size_bytes)} (${formatBitrate(pa.overall_bitrate)})</td><td>${formatBytes(pb.size_bytes)} (${formatBitrate(pb.overall_bitrate)})</td></tr>
            <tr><td>Video Codec &amp; Profile</td><td>${escapeHtml(va.codec || "—")} (${escapeHtml(va.profile || "—")})</td><td>${escapeHtml(vb.codec || "—")} (${escapeHtml(vb.profile || "—")})</td></tr>
            <tr><td>Resolution &amp; Aspect</td><td>${va.width || "?"} × ${va.height || "?"}</td><td>${vb.width || "?"} × ${vb.height || "?"}</td></tr>
            <tr><td>Frame Rate &amp; Mode</td><td>${va.avg_fps || "?"} fps (${va.is_vfr ? "VFR" : "CFR"})</td><td>${vb.avg_fps || "?"} fps (${vb.is_vfr ? "VFR" : "CFR"})</td></tr>
            <tr><td>Color / Bit Depth</td><td>${escapeHtml(va.pix_fmt || "—")} (${va.bit_depth || 8}-bit${va.is_hdr ? " HDR" : ""})</td><td>${escapeHtml(vb.pix_fmt || "—")} (${vb.bit_depth || 8}-bit${vb.is_hdr ? " HDR" : ""})</td></tr>
            <tr><td>Audio Stream</td><td>${escapeHtml(aa.codec || "none")} · ${aa.sample_rate || "—"} Hz · ${aa.channels || "—"} ch · ${formatBitrate(aa.bitrate)}</td><td>${escapeHtml(ab.codec || "none")} · ${ab.sample_rate || "—"} Hz · ${ab.channels || "—"} ch · ${formatBitrate(ab.bitrate)}</td></tr>
          </tbody>
        </table>

        ${res.video_segments?.length ? `
          <details class="log-drawer" style="margin-top:10px">
            <summary>Per-Segment FFmpeg Video Metrics (${res.video_segments.length} segments) &amp; Command</summary>
            <table class="data-table" style="margin-top:6px">
              <thead><tr><th>Segment</th><th>SSIM</th><th>PSNR Avg</th><th>VMAF</th></tr></thead>
              <tbody>
                ${res.video_segments.map((seg) => `
                  <tr>
                    <td>${escapeHtml(seg.label)}</td>
                    <td class="mono">${seg.ssim_all ?? "—"}</td>
                    <td class="mono">${seg.psnr_avg !== null ? `${seg.psnr_avg} dB` : "—"}</td>
                    <td class="mono">${seg.vmaf ?? "—"}</td>
                  </tr>
                `).join("")}
              </tbody>
            </table>
            <pre style="margin-top:8px">${escapeHtml(res.video_segments[0].command_str || "")}</pre>
          </details>
        ` : ""}
      </div>

      <!-- 3. Visual Frame Diff Slider -->
      ${res.frames?.length ? `
        <div class="cmp-section">
          <div class="section-header-row">
            <h3>Visual Frame Comparison (Drag Slider: Original vs Optimized)</h3>
            <div style="display:flex;gap:6px">
              ${res.frames.map((fr, idx) => `
                <button type="button" class="btn btn-xs ${idx === 0 ? "btn-primary" : "btn-secondary"} frame-switch-btn" data-idx="${idx}">
                  ${escapeHtml(fr.label)} (${fr.timestamp_sec}s)
                </button>
              `).join("")}
            </div>
          </div>
          <div class="diff-slider-wrap" id="diffSliderWrap">
            <img id="diffImgB" src="/api/compare/asset/${jobId}/${res.frames[0].image_b || res.frames[0].image_a}" alt="Optimized frame" />
            <div class="diff-overlay" id="diffOverlay">
              <img id="diffImgA" src="/api/compare/asset/${jobId}/${res.frames[0].image_a}" alt="Original frame" />
            </div>
            <div class="diff-divider" id="diffDivider"></div>
          </div>
          <input type="range" min="0" max="100" value="50" id="diffRangeInput" class="diff-range" aria-label="Before and after split position" />
          <div class="diff-labels"><span>◀ File A (Reference)</span><span>File B (Optimized) ▶</span></div>
        </div>
      ` : ""}

      <!-- 4. Audio Quality Comparison & Spectrograms -->
      <div class="cmp-section">
        <h3>Audio Quality &amp; Spectral Comparison (ebur128 + astats)</h3>
        ${(res.audio_a?.available && res.audio_b?.available) ? `
          <table class="data-table">
            <thead>
              <tr><th>Audio Metric</th><th>File A (Reference)</th><th>File B (Optimized)</th><th>Difference</th></tr>
            </thead>
            <tbody>
              ${renderAudioDiffRow("Integrated Loudness (LUFS)", res.audio_a.integrated_lufs, res.audio_b.integrated_lufs, " LUFS")}
              ${renderAudioDiffRow("Loudness Range (LRA)", res.audio_a.lra_lu, res.audio_b.lra_lu, " LU")}
              ${renderAudioDiffRow("True Peak (dBTP)", res.audio_a.true_peak_dbtp, res.audio_b.true_peak_dbtp, " dBTP")}
              ${renderAudioDiffRow("RMS Level", res.audio_a.rms_level_db, res.audio_b.rms_level_db, " dB")}
              ${renderAudioDiffRow("Dynamic Crest Factor", res.audio_a.crest_factor, res.audio_b.crest_factor, "")}
              ${renderAudioDiffRow("Clipping / Flat Factor", res.audio_a.flat_factor, res.audio_b.flat_factor, "")}
            </tbody>
          </table>
          <div class="spec-grid">
            ${res.spectrogram_a ? `<div class="spec-card"><div class="muted-xs" style="margin-bottom:4px">File A Spectrogram</div><img src="/api/compare/asset/${jobId}/${res.spectrogram_a}" alt="File A audio spectrogram" /></div>` : ""}
            ${res.spectrogram_b ? `<div class="spec-card"><div class="muted-xs" style="margin-bottom:4px">File B Spectrogram</div><img src="/api/compare/asset/${jobId}/${res.spectrogram_b}" alt="File B audio spectrogram" /></div>` : ""}
          </div>
        ` : `<div class="muted-sm">One or both files do not contain an audio stream.</div>`}
      </div>
    `;

    // Wire Visual Diff Slider & Frame Buttons
    const rangeInput = $("diffRangeInput");
    if (rangeInput) {
      const updateSplit = (pct) => {
        $("diffOverlay").style.clipPath = `inset(0 ${100 - pct}% 0 0)`;
        $("diffDivider").style.left = `${pct}%`;
      };
      rangeInput.addEventListener("input", () => updateSplit(Number(rangeInput.value)));

      document.querySelectorAll(".frame-switch-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
          const idx = Number(btn.dataset.idx);
          const fr = res.frames[idx];
          $("diffImgA").src = `/api/compare/asset/${jobId}/${fr.image_a}`;
          $("diffImgB").src = `/api/compare/asset/${jobId}/${fr.image_b || fr.image_a}`;
          document.querySelectorAll(".frame-switch-btn").forEach((b) => {
            b.className = `btn btn-xs ${Number(b.dataset.idx) === idx ? "btn-primary" : "btn-secondary"} frame-switch-btn`;
          });
        });
      });
    }

    // Wire One-Click Sync Fix
    $("applySyncFixBtn")?.addEventListener("click", async () => {
      const btn = $("applySyncFixBtn");
      btn.disabled = true;
      btn.textContent = "Fixing sync...";
      try {
        const span = (sync.points && sync.points.length >= 2)
          ? (sync.points[sync.points.length - 1].timestamp_sec - sync.points[0].timestamp_sec)
          : 60;
        const fixRes = await apiJson("/api/sync/apply-fix", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            path: pb.path,
            offset_ms: sync.mean_offset_ms,
            drift_ms: sync.drift_ms,
            span_sec: span,
          }),
        });
        $("syncFixResult").innerHTML = `Created sync-fixed file: <strong class="mono">${escapeHtml(fixRes.fixed_path)}</strong> (${formatBytes(fixRes.size_bytes)})`;
        if (state.currentDir) loadDirectory(state.currentDir);
      } catch (err) {
        $("syncFixResult").textContent = `Sync fix error: ${err.message}`;
      } finally {
        btn.disabled = false;
        btn.textContent = "Apply Sync Fix to File B";
      }
    });
  }

  function renderAudioDiffRow(label, a, b, unit) {
    const aStr = a !== null && a !== undefined ? `${a}${unit}` : "—";
    const bStr = b !== null && b !== undefined ? `${b}${unit}` : "—";
    let diffStr = "—";
    if (a !== null && a !== undefined && b !== null && b !== undefined) {
      const d = (b - a).toFixed(2);
      diffStr = `${Number(d) > 0 ? "+" : ""}${d}${unit}`;
    }
    return `<tr><td>${escapeHtml(label)}</td><td class="mono">${aStr}</td><td class="mono">${bStr}</td><td class="mono">${diffStr}</td></tr>`;
  }

  // ---------- Tab 3 & Modal: Rename Files ----------
  const renameDialog = $("singleRenameDialog");

  function openSingleRenameModal(path, currentName) {
    state.renameTargetItem = { path, currentName };
    $("singleRenameOld").textContent = path;
    $("singleRenameInput").value = currentName;
    $("singleRenameError").classList.add("hidden");
    renameDialog.showModal();
    $("singleRenameInput").focus();
    const dotIdx = currentName.lastIndexOf(".");
    if (dotIdx > 0) $("singleRenameInput").setSelectionRange(0, dotIdx);
  }

  $("singleRenameCancelBtn").addEventListener("click", () => renameDialog.close());

  $("singleRenameForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!state.renameTargetItem) return;
    const newName = $("singleRenameInput").value.trim();
    try {
      const res = await apiJson("/api/fs/rename", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ src_path: state.renameTargetItem.path, new_name: newName }),
      });
      renameDialog.close();
      // Keep active references updated if a loaded file was renamed
      syncRenamedPath(res.old_path, res.new_path, res.name);
      if (state.currentDir) await loadDirectory(state.currentDir);
    } catch (err) {
      $("singleRenameError").textContent = err.message;
      $("singleRenameError").classList.remove("hidden");
    }
  });

  function syncRenamedPath(oldPath, newPath, newName) {
    if (state.optSource?.path === oldPath) {
      state.optSource.path = newPath;
      state.optSource.name = newName;
      selectForOptimize(state.optSource);
    }
    if (state.slotA?.path === oldPath) {
      state.slotA.path = newPath;
      state.slotA.name = newName;
      renderCompareSlots();
    }
    if (state.slotB?.path === oldPath) {
      state.slotB.path = newPath;
      state.slotB.name = newName;
      renderCompareSlots();
    }
  }

  function computeNewFilename(file, seqIdx) {
    let stem = file.stem;
    const ext = file.ext;
    const findVal = $("rnFind").value;
    const replaceVal = $("rnReplace").value;
    const prefix = $("rnPrefix").value;
    const suffix = $("rnSuffix").value;
    const caseMode = $("rnCase").value;
    const seqMode = $("rnSeq").value;
    const useRegex = $("rnRegex").checked;

    if (findVal) {
      if (useRegex) {
        try {
          stem = stem.replace(new RegExp(findVal, "g"), replaceVal);
        } catch {
          // Ignore incomplete regex while typing
        }
      } else {
        stem = stem.split(findVal).join(replaceVal);
      }
    }

    if (caseMode === "lower") stem = stem.toLowerCase();
    else if (caseMode === "upper") stem = stem.toUpperCase();
    else if (caseMode === "slug") stem = stem.trim().replace(/\s+/g, "_");

    stem = `${prefix}${stem}${suffix}`;

    const pad = String(seqIdx).padStart(3, "0");
    if (seqMode === "suffix") stem = `${stem}_${pad}`;
    else if (seqMode === "prefix") stem = `${pad}_${stem}`;

    return `${stem}${ext}`;
  }

  function renderBatchRenameTable() {
    const tbody = $("renameTableBody");
    const files = state.dirData?.files || [];
    tbody.innerHTML = "";
    if (files.length === 0) {
      tbody.innerHTML = `<tr><td colspan="4" class="muted-sm">No files in the current folder.</td></tr>`;
      return;
    }

    const plannedNames = new Map();
    let seq = 1;
    const rows = files.map((f) => {
      const checked = state.renameSelectedPaths.has(f.path);
      const newName = checked ? computeNewFilename(f, seq++) : f.name;
      plannedNames.set(newName, (plannedNames.get(newName) || 0) + 1);
      return { file: f, checked, newName };
    });

    rows.forEach(({ file, checked, newName }) => {
      const changed = checked && newName !== file.name;
      const collision = (plannedNames.get(newName) || 0) > 1;
      let statusHtml = `<span class="badge badge-muted">Unchanged</span>`;
      if (collision) statusHtml = `<span class="badge badge-err">Name collision</span>`;
      else if (changed) statusHtml = `<span class="badge badge-accent">Will rename</span>`;

      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td><input type="checkbox" class="rn-row-chk" ${checked ? "checked" : ""} /></td>
        <td class="mono">${escapeHtml(file.name)}</td>
        <td class="mono">${escapeHtml(newName)}</td>
        <td>${statusHtml}</td>
      `;
      tr.querySelector(".rn-row-chk").addEventListener("change", (ev) => {
        if (ev.target.checked) state.renameSelectedPaths.add(file.path);
        else state.renameSelectedPaths.delete(file.path);
        renderBatchRenameTable();
      });
      tbody.appendChild(tr);
    });
  }

  ["rnFind", "rnReplace", "rnPrefix", "rnSuffix", "rnCase", "rnSeq", "rnRegex"].forEach((id) => {
    $(id).addEventListener("input", renderBatchRenameTable);
    $(id).addEventListener("change", renderBatchRenameTable);
  });

  $("rnMasterChk").addEventListener("change", (e) => {
    const files = state.dirData?.files || [];
    if (e.target.checked) files.forEach((f) => state.renameSelectedPaths.add(f.path));
    else state.renameSelectedPaths.clear();
    renderBatchRenameTable();
  });
  $("rnSelectAllBtn").addEventListener("click", () => {
    (state.dirData?.files || []).forEach((f) => state.renameSelectedPaths.add(f.path));
    $("rnMasterChk").checked = true;
    renderBatchRenameTable();
  });
  $("rnSelectNoneBtn").addEventListener("click", () => {
    state.renameSelectedPaths.clear();
    $("rnMasterChk").checked = false;
    renderBatchRenameTable();
  });

  $("applyBatchRenameBtn").addEventListener("click", async () => {
    const files = state.dirData?.files || [];
    const ops = [];
    let seq = 1;
    for (const f of files) {
      if (!state.renameSelectedPaths.has(f.path)) continue;
      const newName = computeNewFilename(f, seq++);
      if (newName !== f.name) {
        ops.push({ src_path: f.path, new_name: newName });
      }
    }
    if (ops.length === 0) {
      $("renameResultMsg").textContent = "No filename changes to apply.";
      return;
    }
    try {
      const res = await apiJson("/api/fs/batch-rename", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ operations: ops }),
      });
      res.renamed.forEach((item) => {
        if (item.changed) syncRenamedPath(item.old_path, item.new_path, item.name);
      });
      $("renameResultMsg").textContent = `Successfully renamed ${res.count} file(s).`;
      await loadDirectory(state.currentDir);
    } catch (err) {
      $("renameResultMsg").textContent = `Rename error: ${err.message}`;
    }
  });

  // ---------- Init ----------
  checkHealth();
  loadRoots();
})();
