(() => {
  const qs = new URLSearchParams(location.search);
  const preferredEp = qs.get("episode") || "";
  const themeParam = (qs.get("theme") || "").trim().toLowerCase();
  if (themeParam === "light" || themeParam === "dark") {
    document.documentElement.dataset.theme = themeParam;
  }

  const els = {
    epTitle: document.getElementById("epTitle"),
    selA: document.getElementById("selA"),
    selB: document.getElementById("selB"),
    stage: document.getElementById("stage"),
    emptyBanner: document.getElementById("emptyBanner"),
    disconnectBanner: document.getElementById("disconnectBanner"),
    disconnectDetail: document.getElementById("disconnectDetail"),
    slotA: document.getElementById("slotA"),
    slotB: document.getElementById("slotB"),
    vidA: document.getElementById("vidA"),
    vidB: document.getElementById("vidB"),
    badgeA: document.getElementById("badgeA"),
    badgeB: document.getElementById("badgeB"),
    metaA: document.getElementById("metaA"),
    metaB: document.getElementById("metaB"),
    statusA: document.getElementById("statusA"),
    statusB: document.getElementById("statusB"),
    audioA: document.getElementById("audioA"),
    audioB: document.getElementById("audioB"),
    volA: document.getElementById("volA"),
    volB: document.getElementById("volB"),
    pipWinA: document.getElementById("pipWinA"),
    pipCornerBtn: document.getElementById("pipCornerBtn"),
    swapQuickB: document.getElementById("swapQuickB"),
    btnDual: document.getElementById("btnDual"),
    btnDual60: document.getElementById("btnDual60"),
    btnPip: document.getElementById("btnPip"),
    btnSingle: document.getElementById("btnSingle"),
    btnSwap: document.getElementById("btnSwap"),
    btnSync: document.getElementById("btnSync"),
    btnSolo: document.getElementById("btnSolo"),
    btnPlay: document.getElementById("btnPlay"),
    btnBack10: document.getElementById("btnBack10"),
    scrubber: document.getElementById("scrubber"),
    timeReadout: document.getElementById("timeReadout"),
    btnLive: document.getElementById("btnLive"),
    btnFull: document.getElementById("btnFull"),
  };

  const state = {
    streams: [],
    idA: "",
    idB: "",
    layout: "single",
    pipCorner: 0,
    syncLock: true,
    audioSolo: true,
    soundFocus: "A",
    userSelected: false,
    userLayout: false,
    scrubbing: false,
    disconnected: false,
    pollFailures: 0,
    pollSeq: 0,
    pollAbort: null,
    pollTimer: null,
    hudTimer: null,
  };

  const players = {
    A: { hls: null, mode: "", attachedKey: "" },
    B: { hls: null, mode: "", attachedKey: "" },
  };

  function fmtTime(sec) {
    if (!Number.isFinite(sec) || sec < 0) return "00:00";
    const s = Math.floor(sec);
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    const pad = (n) => String(n).padStart(2, "0");
    return h > 0 ? `${h}:${pad(m)}:${pad(r)}` : `${pad(m)}:${pad(r)}`;
  }

  function findStream(id) {
    return state.streams.find((s) => s.stream_id === id) || null;
  }

  function destroyPlayer(slot) {
    const p = players[slot];
    const vid = slot === "A" ? els.vidA : els.vidB;
    if (p.hls) {
      p.hls.destroy();
      p.hls = null;
    }
    p.mode = "";
    p.attachedKey = "";
    vid.removeAttribute("src");
    vid.load();
  }

  function attachPlayer(slot, stream) {
    const p = players[slot];
    const vid = slot === "A" ? els.vidA : els.vidB;
    const statusEl = slot === "A" ? els.statusA : els.statusB;
    if (state.disconnected) {
      if (p.mode || p.attachedKey) destroyPlayer(slot);
      return;
    }
    if (slot === "B" && state.layout === "single") {
      if (p.mode) destroyPlayer("B");
      return;
    }
    if (!stream) {
      destroyPlayer(slot);
      statusEl.textContent = slot === "A" ? "请选择直播镜头" : "未选择第二镜头";
      statusEl.classList.remove("hidden");
      return;
    }
    if (!stream.has_hls) {
      if (p.attachedKey !== "") destroyPlayer(slot);
      statusEl.textContent = `${stream.camera_label} · 等待首个分片写入（已写入 ${(stream.live_bytes / 1048576).toFixed(1)} MB）…`;
      statusEl.classList.remove("hidden");
      return;
    }
    const nextKey = `${stream.stream_id}:${stream.run_gen || ""}`;
    if (p.attachedKey === nextKey && p.mode) {
      return;
    }
    destroyPlayer(slot);
    p.attachedKey = nextKey;
    statusEl.textContent = `正在加载 ${stream.camera_label}…`;
    statusEl.classList.remove("hidden");

    if (window.Hls && window.Hls.isSupported()) {
      const hls = new window.Hls({
        enableWorker: true,
        lowLatencyMode: false,
        liveSyncDurationCount: 3,
        liveMaxLatencyDurationCount: Infinity,
        maxBufferLength: 30,
        backBufferLength: 120,
      });
      hls.loadSource(stream.hls_url);
      hls.attachMedia(vid);
      hls.on(window.Hls.Events.MANIFEST_PARSED, () => {
        statusEl.classList.add("hidden");
        vid.play().catch(() => {});
      });
      hls.on(window.Hls.Events.ERROR, (_ev, data) => {
        if (!data || !data.fatal) return;
        if (data.type === window.Hls.ErrorTypes.NETWORK_ERROR) {
          hls.startLoad();
        } else if (data.type === window.Hls.ErrorTypes.MEDIA_ERROR) {
          hls.recoverMediaError();
        } else {
          statusEl.textContent = `播放异常（${data.details || "fatal"}），正在重试…`;
          statusEl.classList.remove("hidden");
          setTimeout(() => {
            if (players[slot].attachedKey === nextKey) {
              players[slot].attachedKey = "";
              attachPlayer(slot, findStream(stream.stream_id));
            }
          }, 1500);
        }
      });
      p.hls = hls;
      p.mode = "hlsjs";
    } else if (vid.canPlayType("application/vnd.apple.mpegurl")) {
      p.mode = "native";
      vid.src = stream.hls_url;
      vid.play().catch(() => {});
      statusEl.classList.add("hidden");
    } else {
      p.attachedKey = "";
      statusEl.textContent = "当前浏览器不支持 MSE / HLS 播放，请改用 VLC 或 ffplay 打开。";
      statusEl.classList.remove("hidden");
    }
  }

  function applyAudio() {
    if (state.audioSolo) {
      els.vidA.muted = state.soundFocus !== "A";
      els.vidB.muted = state.soundFocus !== "B";
    }
    els.vidA.volume = Number(els.volA.value);
    els.vidB.volume = Number(els.volB.value);
    els.slotA.classList.toggle("audio-focus", !els.vidA.muted);
    els.slotB.classList.toggle("audio-focus", !els.vidB.muted);
    els.audioA.textContent = els.vidA.muted ? "声音: 静音" : "声音: 开";
    els.audioB.textContent = els.vidB.muted ? "声音: 静音" : "声音: 开";
    els.audioA.classList.toggle("sound-on", !els.vidA.muted);
    els.audioB.classList.toggle("sound-on", !els.vidB.muted);
    els.audioA.setAttribute("aria-pressed", String(!els.vidA.muted));
    els.audioB.setAttribute("aria-pressed", String(!els.vidB.muted));
    els.btnSolo.classList.toggle("active", state.audioSolo);
    els.btnSolo.setAttribute("aria-pressed", String(state.audioSolo));
    els.btnSolo.textContent = state.audioSolo ? "防回声: 开" : "防回声: 关";
  }

  function setLayout(mode, manual = false) {
    if (state.disconnected) return;
    if (manual) state.userLayout = true;
    state.layout = mode;
    const corners = ["", "pip-bl", "pip-tl", "pip-tr"];
    els.stage.className = `stage layout-${mode}` + (mode === "pip" && corners[state.pipCorner] ? ` ${corners[state.pipCorner]}` : "");
    els.btnDual.classList.toggle("active", mode === "dual");
    els.btnDual60.classList.toggle("active", mode === "dual-60");
    els.btnPip.classList.toggle("active", mode === "pip");
    els.btnSingle.classList.toggle("active", mode === "single");
    els.btnDual.setAttribute("aria-pressed", String(mode === "dual"));
    els.btnDual60.setAttribute("aria-pressed", String(mode === "dual-60"));
    els.btnPip.setAttribute("aria-pressed", String(mode === "pip"));
    els.btnSingle.setAttribute("aria-pressed", String(mode === "single"));
    els.pipCornerBtn.classList.toggle("hidden", mode !== "pip");
    if (mode === "single") {
      destroyPlayer("B");
      if (state.audioSolo) state.soundFocus = "A";
    } else {
      attachPlayer("B", findStream(state.idB));
    }
    applyAudio();
    updateHud();
  }

  function syncSecondaryToPrimary(forceSeek = false) {
    if (!state.syncLock || state.layout === "single" || !players.B.mode) return;
    const vA = els.vidA;
    const vB = els.vidB;
    if (!vB.seekable || vB.seekable.length === 0) return;
    const hA = players.A.hls;
    const hB = players.B.hls;
    let targetB = null;
    if (hA && hB && hA.playingDate && hB.playingDate) {
      const diffSec = (hA.playingDate.getTime() - hB.playingDate.getTime()) / 1000;
      if (forceSeek || Math.abs(diffSec) > 1.8) {
        targetB = vB.currentTime + diffSec;
      }
    } else if (vA.seekable && vA.seekable.length > 0) {
      const endA = vA.seekable.end(vA.seekable.length - 1);
      const endB = vB.seekable.end(vB.seekable.length - 1);
      const lagA = Math.max(0, endA - vA.currentTime);
      const lagB = Math.max(0, endB - vB.currentTime);
      if (forceSeek || Math.abs(lagA - lagB) > 1.8) {
        targetB = endB - lagA;
      }
    }
    if (targetB !== null && Number.isFinite(targetB)) {
      const minB = vB.seekable.start(0);
      const maxB = vB.seekable.end(vB.seekable.length - 1);
      vB.currentTime = Math.max(minB, Math.min(maxB, targetB));
    }
  }

  function jumpLive() {
    for (const slot of ["A", "B"]) {
      const p = players[slot];
      const v = slot === "A" ? els.vidA : els.vidB;
      if (!p.mode || !v.seekable || v.seekable.length === 0) continue;
      const syncPos = p.hls ? p.hls.liveSyncPosition : NaN;
      const maxPos = v.seekable.end(v.seekable.length - 1);
      v.currentTime = Number.isFinite(syncPos) ? Math.min(maxPos, syncPos) : Math.max(0, maxPos - 2);
      v.play().catch(() => {});
    }
  }

  function renderSelectors() {
    const makeOpts = (sel, current, allowNone) => {
      const prev = sel.value;
      sel.innerHTML = "";
      if (allowNone) {
        const opt = document.createElement("option");
        opt.value = "";
        opt.textContent = "（关闭第二镜头）";
        sel.appendChild(opt);
      }
      for (const s of state.streams) {
        const opt = document.createElement("option");
        opt.value = s.stream_id;
        opt.textContent = `${s.camera_label} · ${s.title || s.episode_id}${s.active ? "" : " (已结束)"}`;
        sel.appendChild(opt);
      }
      sel.value = current || (allowNone ? "" : prev);
    };
    makeOpts(els.selA, state.idA, false);
    makeOpts(els.selB, state.idB, true);
  }

  function updateHud() {
    const sA = findStream(state.idA);
    const sB = findStream(state.idB);
    const hasStreams = !state.disconnected && state.streams.length > 0;
    const overlayActive = state.disconnected || !hasStreams;
    els.disconnectBanner.classList.toggle("hidden", !state.disconnected);
    els.emptyBanner.classList.toggle("hidden", state.disconnected || hasStreams);
    els.slotA.inert = overlayActive;
    els.slotA.setAttribute("aria-hidden", String(overlayActive));
    const slotBHidden = overlayActive || state.layout === "single";
    els.slotB.inert = slotBHidden;
    els.slotB.setAttribute("aria-hidden", String(slotBHidden));
    els.selA.disabled = state.disconnected || !hasStreams;
    els.selB.disabled = state.disconnected || !hasStreams;
    els.btnDual.disabled = state.disconnected;
    els.btnDual60.disabled = state.disconnected;
    els.btnPip.disabled = state.disconnected;
    els.btnSingle.disabled = state.disconnected;
    els.btnSync.disabled = state.disconnected;
    els.btnSolo.disabled = state.disconnected;
    els.btnSwap.disabled = !hasStreams || !state.idB;
    els.btnPlay.disabled = !hasStreams || !sA;
    els.btnBack10.disabled = !hasStreams || !sA;
    els.scrubber.disabled = !hasStreams || !sA;
    els.btnLive.disabled = !hasStreams || !sA;
    if (state.disconnected) {
      els.epTitle.textContent = "本地流服务已断开";
      els.badgeA.textContent = "镜头 A · 已断开";
      els.badgeB.textContent = "镜头 B · 已断开";
      els.badgeA.classList.remove("live");
      els.badgeB.classList.remove("live");
      els.btnLive.classList.remove("active");
      els.btnPlay.textContent = "播放";
      return;
    }
    els.epTitle.textContent = sA ? `${sA.title || "#" + sA.episode_id}` : "等待直播流…";
    els.badgeA.textContent = sA ? `${sA.camera_label}${sA.active ? " · LIVE" : " · 已结束"}` : "镜头 A";
    els.badgeB.textContent = sB ? `${sB.camera_label}${sB.active ? " · LIVE" : " · 已结束"}` : "镜头 B";
    els.badgeA.classList.toggle("live", Boolean(sA && sA.active));
    els.badgeB.classList.toggle("live", Boolean(sB && sB.active));
    const fmtMeta = (s, vid) => {
      if (!s) return "--";
      const res = vid.videoWidth ? `${vid.videoWidth}x${vid.videoHeight}` : "";
      let lag = "";
      if (vid.seekable && vid.seekable.length > 0 && s.active) {
        const end = vid.seekable.end(vid.seekable.length - 1);
        lag = `延迟 ${Math.max(0, end - vid.currentTime).toFixed(1)}s`;
      }
      return [res, lag, `${(s.live_bytes / 1048576).toFixed(1)} MB`].filter(Boolean).join(" · ");
    };
    els.metaA.textContent = fmtMeta(sA, els.vidA);
    els.metaB.textContent = fmtMeta(sB, els.vidB);

    const vA = els.vidA;
    if (vA.seekable && vA.seekable.length > 0 && !state.scrubbing) {
      const start = vA.seekable.start(0);
      const end = vA.seekable.end(vA.seekable.length - 1);
      els.scrubber.min = String(start);
      els.scrubber.max = String(end);
      els.scrubber.value = String(vA.currentTime);
      const lag = Math.max(0, end - vA.currentTime);
      els.timeReadout.textContent = `${fmtTime(vA.currentTime)} / ${fmtTime(end)}`;
      els.btnLive.classList.toggle("active", lag < 9);
    } else if (!hasStreams) {
      els.scrubber.min = "0";
      els.scrubber.max = "0";
      els.scrubber.value = "0";
      els.timeReadout.textContent = "00:00 / 00:00";
      els.btnLive.classList.remove("active");
    }
    els.btnPlay.textContent = vA.paused ? "播放" : "暂停";
  }

  function handlePollFailure(reasonText) {
    state.pollFailures += 1;
    if (!state.disconnected) {
      state.disconnected = true;
      destroyPlayer("A");
      destroyPlayer("B");
    }
    els.disconnectDetail.textContent = reasonText;
    updateHud();
  }

  function pickPreferredStreams() {
    if (!preferredEp) return state.streams;
    const matched = state.streams.filter((s) => s.episode_id === preferredEp);
    return matched.length > 0 ? matched : state.streams;
  }

  async function pollStreams() {
    const mySeq = ++state.pollSeq;
    if (state.pollAbort) {
      try { state.pollAbort.abort(); } catch (_e) {}
    }
    const ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
    state.pollAbort = ctrl;
    const timeoutId = ctrl ? setTimeout(() => { try { ctrl.abort(); } catch (_e) {} }, 1800) : null;
    try {
      const fetchOpts = ctrl ? { cache: "no-store", signal: ctrl.signal } : { cache: "no-store" };
      const resp = await fetch("streams.json", fetchOpts);
      if (mySeq !== state.pollSeq) return;
      if (!resp.ok) {
        handlePollFailure(
          resp.status === 403
            ? "会话令牌已失效或被拒绝（HTTP 403），请重新从桌面端打开实时观看。"
            : `本地流服务返回异常状态（HTTP ${resp.status}），正在等待恢复…`
        );
        return;
      }
      const data = await resp.json();
      if (mySeq !== state.pollSeq) return;
      state.pollFailures = 0;
      state.disconnected = false;
      state.streams = Array.isArray(data.streams) ? data.streams : [];
    } catch (_err) {
      if (mySeq !== state.pollSeq) return;
      handlePollFailure("无法连接到本地只读流服务，请确认录制仍在运行；如桌面端已重启，请重新从桌面端打开实时观看。");
      return;
    } finally {
      if (timeoutId !== null) clearTimeout(timeoutId);
      if (state.pollAbort === ctrl) state.pollAbort = null;
    }

    if (state.streams.length === 0) {
      state.idA = "";
      state.idB = "";
      state.userSelected = false;
      state.userLayout = false;
      if (state.layout !== "single") setLayout("single", false);
    } else if (!state.userSelected) {
      const chosen = pickPreferredStreams();
      const nextA = chosen[0] ? chosen[0].stream_id : "";
      const nextB = chosen[1] ? chosen[1].stream_id : "";
      state.idA = nextA;
      state.idB = nextB;
      if (!state.userLayout) {
        const desired = nextB ? "dual" : "single";
        if (state.layout !== desired) setLayout(desired, false);
      }
    } else {
      if (state.idA && !findStream(state.idA)) state.idA = "";
      if (state.idB && !findStream(state.idB)) state.idB = "";
      if (!state.idA && !state.idB) {
        state.userSelected = false;
        const chosen = pickPreferredStreams();
        state.idA = chosen[0] ? chosen[0].stream_id : "";
        state.idB = chosen[1] ? chosen[1].stream_id : "";
      }
    }

    renderSelectors();
    attachPlayer("A", findStream(state.idA));
    if (state.layout !== "single") {
      attachPlayer("B", findStream(state.idB));
    }
    updateHud();
  }

  function startTimers() {
    if (state.pollTimer === null) {
      state.pollTimer = setInterval(pollStreams, 2000);
    }
    if (state.hudTimer === null) {
      state.hudTimer = setInterval(() => {
        updateHud();
        if (state.syncLock && !els.vidA.paused) syncSecondaryToPrimary(false);
      }, 1000);
    }
  }

  function stopTimers() {
    state.pollSeq += 1;
    if (state.pollTimer !== null) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
    if (state.hudTimer !== null) {
      clearInterval(state.hudTimer);
      state.hudTimer = null;
    }
    if (state.pollAbort) {
      try { state.pollAbort.abort(); } catch (_e) {}
      state.pollAbort = null;
    }
  }

  els.selA.addEventListener("change", () => {
    if (state.disconnected) return;
    state.userSelected = true;
    state.idA = els.selA.value;
    attachPlayer("A", findStream(state.idA));
    updateHud();
  });
  els.selB.addEventListener("change", () => {
    if (state.disconnected) return;
    state.userSelected = true;
    state.idB = els.selB.value;
    if (state.idB && state.layout === "single") setLayout("dual", true);
    if (!state.idB && state.layout !== "single") setLayout("single", true);
    attachPlayer("B", findStream(state.idB));
    updateHud();
  });
  els.btnDual.addEventListener("click", () => setLayout("dual", true));
  els.btnDual60.addEventListener("click", () => setLayout("dual-60", true));
  els.btnPip.addEventListener("click", () => setLayout("pip", true));
  els.btnSingle.addEventListener("click", () => setLayout("single", true));
  els.pipCornerBtn.addEventListener("click", () => {
    if (state.disconnected) return;
    state.pipCorner = (state.pipCorner + 1) % 4;
    setLayout("pip", true);
  });

  function swapSlots() {
    if (state.disconnected || !state.idB) return;
    state.userSelected = true;
    const tmp = state.idA;
    state.idA = state.idB;
    state.idB = tmp;
    if (state.audioSolo) state.soundFocus = "A";
    renderSelectors();
    attachPlayer("A", findStream(state.idA));
    attachPlayer("B", findStream(state.idB));
    applyAudio();
    updateHud();
  }
  els.btnSwap.addEventListener("click", swapSlots);
  els.swapQuickB.addEventListener("click", swapSlots);

  els.btnSync.addEventListener("click", () => {
    state.syncLock = !state.syncLock;
    els.btnSync.classList.toggle("active", state.syncLock);
    els.btnSync.setAttribute("aria-pressed", String(state.syncLock));
    els.btnSync.textContent = state.syncLock ? "同步锁: 开" : "同步锁: 关";
    if (state.syncLock) syncSecondaryToPrimary(true);
  });
  els.btnSolo.addEventListener("click", () => {
    state.audioSolo = !state.audioSolo;
    applyAudio();
  });
  els.audioA.addEventListener("click", () => {
    if (state.audioSolo) {
      state.soundFocus = state.soundFocus === "A" && !els.vidA.muted ? "" : "A";
    } else {
      els.vidA.muted = !els.vidA.muted;
    }
    applyAudio();
  });
  els.audioB.addEventListener("click", () => {
    if (state.audioSolo) {
      state.soundFocus = state.soundFocus === "B" && !els.vidB.muted ? "" : "B";
    } else {
      els.vidB.muted = !els.vidB.muted;
    }
    applyAudio();
  });
  els.volA.addEventListener("input", applyAudio);
  els.volB.addEventListener("input", applyAudio);

  els.btnPlay.addEventListener("click", () => {
    if (els.vidA.paused) {
      els.vidA.play().catch(() => {});
      if (state.syncLock && state.layout !== "single") els.vidB.play().catch(() => {});
    } else {
      els.vidA.pause();
      if (state.syncLock && state.layout !== "single") els.vidB.pause();
    }
    updateHud();
  });
  els.btnBack10.addEventListener("click", () => {
    if (els.vidA.seekable && els.vidA.seekable.length > 0) {
      els.vidA.currentTime = Math.max(els.vidA.seekable.start(0), els.vidA.currentTime - 10);
      syncSecondaryToPrimary(true);
    }
  });
  els.scrubber.addEventListener("input", () => {
    state.scrubbing = true;
    els.vidA.currentTime = Number(els.scrubber.value);
  });
  els.scrubber.addEventListener("change", () => {
    state.scrubbing = false;
    els.vidA.currentTime = Number(els.scrubber.value);
    syncSecondaryToPrimary(true);
  });
  els.btnLive.addEventListener("click", jumpLive);
  els.btnFull.addEventListener("click", () => {
    if (!document.fullscreenElement) document.documentElement.requestFullscreen().catch(() => {});
    else document.exitFullscreen().catch(() => {});
  });
  els.pipWinA.addEventListener("click", () => {
    if (document.pictureInPictureElement) document.exitPictureInPicture().catch(() => {});
    else if (els.vidA.requestPictureInPicture) els.vidA.requestPictureInPicture().catch(() => {});
  });

  document.addEventListener("keydown", (ev) => {
    if (ev.ctrlKey || ev.metaKey || ev.altKey) return;
    const target = ev.target;
    if (
      target &&
      (["INPUT", "SELECT", "TEXTAREA"].includes(target.tagName) || target.isContentEditable)
    ) {
      return;
    }
    if (ev.code === "Space" && target && ["BUTTON", "A"].includes(target.tagName)) {
      return;
    }
    if (ev.key.toLowerCase() === "f") { els.btnFull.click(); return; }
    if (state.disconnected) return;
    if (ev.code === "Space") {
      if (!els.btnPlay.disabled) { ev.preventDefault(); els.btnPlay.click(); }
    } else if (ev.key === "1") setLayout("dual", true);
    else if (ev.key === "2") setLayout("pip", true);
    else if (ev.key === "3") setLayout("single", true);
    else if (ev.key.toLowerCase() === "s") swapSlots();
    else if (ev.key.toLowerCase() === "m") {
      if (!state.streams.length) return;
      if (state.soundFocus === "A") els.audioA.click(); else els.audioB.click();
    } else if (ev.key.toLowerCase() === "l") {
      if (!els.btnLive.disabled) jumpLive();
    }
  });

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      stopTimers();
    } else {
      pollStreams();
      startTimers();
    }
  });

  window.addEventListener("pagehide", () => {
    stopTimers();
    destroyPlayer("A");
    destroyPlayer("B");
  });

  window.addEventListener("pageshow", (ev) => {
    if ((ev && ev.persisted) || (state.pollTimer === null && !document.hidden)) {
      pollStreams();
      startTimers();
    }
  });

  applyAudio();
  if (!document.hidden) {
    pollStreams();
    startTimers();
  }
})();
