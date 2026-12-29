(function () {
  "use strict";

  const Config = window.VieDubConfig;
  const Stremio = window.VieDubStremio;
  const DubEngine = window.VieDubEngine;

  let settings = Config.loadSettings();
  let currentMeta = null;
  let currentSubIsVi = true;
  let currentRawCues = [];
  let translatedIndices = new Set();
  let translationGen = 0;
  let hudHideTimer = null;
  let hlsInstance = null;
  let activeStreamObj = null;
  let activePlayMeta = null;
  let isBakedHlsMode = false;

  const $ = (id) => document.getElementById(id);

  const movieGrid = $("movieGrid");
  const catalogTitle = $("catalogTitle");
  const statusPill = $("statusPill");
  const searchBar = $("searchBar");
  const searchInput = $("searchInput");
  const detailModal = $("detailModal");
  const seriesSelector = $("seriesSelector");
  const seasonSelect = $("seasonSelect");
  const episodeList = $("episodeList");
  const settingsModal = $("settingsModal");
  const playerView = $("playerView");
  const videoPlayer = $("videoPlayer");
  const subtitleOverlay = $("subtitleOverlay");
  const dubBadge = $("dubBadge");
  const playerToast = $("playerToast");
  const seekBar = $("seekBar");
  const seekFill = $("seekFill");
  const seekBuffered = $("seekBuffered");
  const seekThumb = $("seekThumb");
  const timeCurrent = $("timeCurrent");
  const timeTotal = $("timeTotal");
  const btnPlayPause = $("btnPlayPause");
  const btnToggleSub = $("btnToggleSub");
  const btnUnlockAudio = $("btnUnlockAudio");

  const engine = new DubEngine(videoPlayer, {
    onCue(text) {
      subtitleOverlay.textContent = settings.showSubtitles ? text : "";
    },
    onState(enabled, speaking) {
      if (isBakedHlsMode) {
        dubBadge.textContent = "🎙️ Giọng Việt đã trộn sẵn trong luồng TV";
        dubBadge.classList.add("speaking");
        return;
      }
      if (!enabled) {
        dubBadge.textContent = "🔇 Thuyết Minh AI: TẮT (Tiếng gốc 100%)";
        dubBadge.classList.remove("speaking");
      } else if (speaking) {
        dubBadge.textContent = `🎙️ Đang thuyết minh • Tiếng gốc ${Math.round(settings.duckVolume * 100)}%`;
        dubBadge.classList.add("speaking");
      } else {
        dubBadge.textContent = "🎙️ Thuyết Minh AI: BẬT (Chờ thoại)";
        dubBadge.classList.remove("speaking");
      }
    },
    onSeek(nowMs) {
      if (!isBakedHlsMode && !currentSubIsVi && currentRawCues.length) {
        prioritizeTranslateFrom(nowMs);
      }
    },
    onAudioBlocked() {
      if (!isBakedHlsMode) {
        btnUnlockAudio.classList.remove("hidden");
      }
    },
    onAudioUnlocked() {
      btnUnlockAudio.classList.add("hidden");
    },
  });

  function formatTime(sec) {
    if (!isFinite(sec) || sec < 0) return "00:00";
    const s = Math.floor(sec);
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    const mm = String(m).padStart(2, "0");
    const rr = String(r).padStart(2, "0");
    return h > 0 ? `${h}:${mm}:${rr}` : `${mm}:${rr}`;
  }

  function showToast(msg, ms = 2600) {
    playerToast.textContent = msg;
    playerToast.classList.remove("hidden");
    clearTimeout(showToast._t);
    showToast._t = setTimeout(() => playerToast.classList.add("hidden"), ms);
  }

  function revealHud() {
    playerView.classList.remove("hud-hidden");
    clearTimeout(hudHideTimer);
    if (!videoPlayer.paused) {
      hudHideTimer = setTimeout(() => {
        if (!playerView.classList.contains("hidden") && !videoPlayer.paused) {
          playerView.classList.add("hud-hidden");
        }
      }, 4200);
    }
  }

  function updateProgressUi() {
    const dur = videoPlayer.duration || 0;
    const cur = videoPlayer.currentTime || 0;
    timeCurrent.textContent = formatTime(cur);
    timeTotal.textContent = formatTime(dur);
    if (dur > 0) {
      const pct = Math.max(0, Math.min(100, (cur / dur) * 100));
      seekFill.style.width = pct + "%";
      seekThumb.style.left = pct + "%";
      if (videoPlayer.buffered && videoPlayer.buffered.length > 0) {
        const end = videoPlayer.buffered.end(videoPlayer.buffered.length - 1);
        seekBuffered.style.width = Math.min(100, (end / dur) * 100) + "%";
      }
    } else {
      seekFill.style.width = "0%";
      seekThumb.style.left = "0%";
      seekBuffered.style.width = "0%";
    }
    btnPlayPause.textContent = videoPlayer.paused ? "▶ Phát tiếp" : "⏯ Tạm dừng";
  }

  function seekToSec(targetSec) {
    const dur = videoPlayer.duration;
    if (!isFinite(dur) || dur <= 0) return;
    const clamped = Math.max(0, Math.min(dur - 0.5, targetSec));
    videoPlayer.currentTime = clamped;
    updateProgressUi();
    revealHud();
  }

  function jumpPercent(pct) {
    const dur = videoPlayer.duration;
    if (!isFinite(dur) || dur <= 0) {
      showToast("Video đang tải thời lượng, chờ 1 giây...");
      return;
    }
    seekToSec(dur * pct);
    showToast(`⏩ Đã tua tới ${Math.round(pct * 100)}% (${formatTime(dur * pct)})`, 1800);
  }

  async function translateRange(gen, startIdx, count) {
    if (gen !== translationGen || !currentRawCues.length) return;
    const end = Math.min(currentRawCues.length, startIdx + count);
    let needsAny = false;
    for (let i = startIdx; i < end; i++) {
      if (!translatedIndices.has(i)) {
        needsAny = true;
        break;
      }
    }
    if (!needsAny) return;
    const out = await Stremio.translateSlice(currentRawCues, startIdx, count, settings);
    if (gen !== translationGen) return;
    for (let i = 0; i < out.length; i++) {
      const idx = startIdx + i;
      if (idx < currentRawCues.length) {
        currentRawCues[idx]._needsTranslate = false;
        translatedIndices.add(idx);
        engine.updateCueText(idx, out[i]);
      }
    }
  }

  async function prioritizeTranslateFrom(nowMs) {
    const gen = ++translationGen;
    const total = currentRawCues.length;
    if (!total) return;

    let firstIdx = currentRawCues.findIndex((c) => c.endMs > nowMs);
    if (firstIdx < 0) firstIdx = 0;

    // 1. Immediately translate 15 lines at the current playback/seek target (<0.5s)!
    const headCount = 15;
    await translateRange(gen, firstIdx, headCount);
    if (gen !== translationGen) return;
    engine._prefetchAhead(nowMs);
    showToast(`🎙️ Đã sẵn sàng thuyết minh từ ${formatTime(nowMs / 1000)}!`, 1800);

    // 2. Translate remaining slices in parallel (4 workers) forward, then wrap around
    const step = 20;
    const slices = [];
    for (let a = firstIdx + headCount; a < total; a += step) slices.push(a);
    for (let a = 0; a < firstIdx; a += step) slices.push(a);

    let cursor = 0;
    const workers = Array.from({ length: 4 }, async () => {
      while (cursor < slices.length && gen === translationGen) {
        const a = slices[cursor++];
        const len = a < firstIdx ? Math.min(step, firstIdx - a) : step;
        await translateRange(gen, a, len);
      }
    });
    await Promise.all(workers);
  }

  function renderCatalog(items) {
    movieGrid.innerHTML = "";
    const allItems = [Stremio.DEMO_ITEM].concat(items || []);
    for (const item of allItems) {
      const btn = document.createElement("button");
      btn.className = "movie-card focusable";
      const isDemo = item.id === Stremio.DEMO_ITEM.id;
      const posterHtml = isDemo
        ? `<div class="demo-poster">🎙️<span>CHẠY THỬ NGAY</span></div>`
        : `<img src="${item.poster || ""}" alt="" loading="lazy" />`;
      btn.innerHTML = `
        ${posterHtml}
        <div class="movie-card-body">
          <div class="movie-card-title">${item.name || item.id}</div>
          <div class="movie-card-year">${item.releaseInfo || (item.type === "series" ? "Phim bộ" : "Phim lẻ")}</div>
        </div>`;
      btn.addEventListener("click", () => {
        if (isDemo) openDemoPlayer();
        else openDetail(item);
      });
      movieGrid.appendChild(btn);
    }
  }

  async function loadCatalog(type, query = "") {
    statusPill.textContent = "Đang tải danh sách phim từ Stremio...";
    catalogTitle.textContent = query
      ? `Kết quả tìm kiếm: "${query}"`
      : type === "series"
      ? "Phim bộ nổi bật từ Stremio"
      : "Phim lẻ nổi bật từ Stremio";
    try {
      const items = await Stremio.fetchCatalog(settings, type, query);
      renderCatalog(items);
      statusPill.textContent = `Đã tải ${items.length} phim • Zero-Proxy trực tiếp trên TV`;
    } catch (e) {
      renderCatalog([]);
      statusPill.textContent = "Không kết nối được Cinemeta — dùng thẻ Demo để thử";
    }
  }

  async function loadStreamsFor(type, videoId, displayTitle) {
    const streamList = $("streamList");
    streamList.innerHTML = `<div class="muted">⏳ Đang rà soát nguồn phim trực tiếp từ các addon...</div>`;
    try {
      const streams = await Stremio.fetchStreams(settings, type, videoId);
      if (!streams.length) {
        streamList.innerHTML = `<div class="muted">Không tìm thấy nguồn HTTP trực tiếp (link R2 cũ có thể đã hết hạn). Bạn có thể dán thêm TorBox/Real-Debrid/HDHub trong ⚙ Cài đặt.</div>`;
        return;
      }
      streamList.innerHTML = "";
      streams.slice(0, 12).forEach((s) => {
        const box = document.createElement("div");
        box.className = "stream-card-box";
        const tag = s._hasViDub
          ? "✅ Thuyết Minh Gốc"
          : s.tv720Url
          ? "📺 TV Siêu Nhẹ 720p"
          : s._isDirectHttp
          ? "⚡ Zero-Proxy + TM AI"
          : "ℹ️ Cần HTTP/Debrid";
        const sz = s._sizeTag ? ` • ${s._sizeTag}` : "";
        box.innerHTML = `
          <div class="stream-item-name">${tag} — ${(s.name || "Nguồn phát").replace(/\n/g, " ")}${sz}</div>
          <div class="stream-item-desc">${s.title || s.description || ""}\n${s._dubReason || ""}</div>
          <div class="stream-actions"></div>`;
        const actions = box.querySelector(".stream-actions");

        if (s.tv720Url) {
          const b720 = document.createElement("button");
          b720.className = "stream-act-btn primary focusable";
          b720.textContent = "📺 TV Siêu Nhẹ 720p (Chắc chắn mở được + Giọng Việt)";
          b720.addEventListener("click", () => {
            engine.unlockAudio();
            startMoviePlayer(displayTitle, type, videoId, s, "tv720");
          });
          actions.appendChild(b720);
        }

        if (s.hlsUrl && !s._hasViDub) {
          const bhls = document.createElement("button");
          bhls.className = "stream-act-btn focusable" + (!s.tv720Url ? " primary" : "");
          bhls.textContent = "📺 Chuẩn TV HLS (Đã trộn sẵn giọng Việt)";
          bhls.addEventListener("click", () => {
            engine.unlockAudio();
            startMoviePlayer(displayTitle, type, videoId, s, "hls");
          });
          actions.appendChild(bhls);
        }

        if (s._isDirectHttp) {
          const bdir = document.createElement("button");
          bdir.className = "stream-act-btn focusable" + (!s.tv720Url && !s.hlsUrl ? " primary" : "");
          bdir.textContent = s._hasViDub ? "▶ Phát bản Thuyết Minh Gốc" : "⚡ Trực Tiếp (Zero-Proxy)";
          bdir.addEventListener("click", () => {
            engine.unlockAudio();
            startMoviePlayer(displayTitle, type, videoId, s, "direct");
          });
          actions.appendChild(bdir);
        } else {
          const bnote = document.createElement("span");
          bnote.className = "muted";
          bnote.textContent = "Torrent thuần không mở trực tiếp trên trình duyệt TV.";
          actions.appendChild(bnote);
        }

        streamList.appendChild(box);
      });
    } catch (e) {
      streamList.innerHTML = `<div class="muted">Lỗi gọi addon nguồn phim: ${e.message}. Kiểm tra lại URL trong ⚙ Cài đặt.</div>`;
    }
  }

  function renderEpisodeButtons(type, meta, seasonNum, bySeason) {
    episodeList.innerHTML = "";
    const eps = bySeason.get(seasonNum) || [];
    eps.forEach((ep, idx) => {
      const btn = document.createElement("button");
      btn.className = "ep-btn focusable" + (idx === 0 ? " active" : "");
      const epNum = ep.episode || ep.number || idx + 1;
      btn.textContent = `Tập ${epNum}: ${ep.title || ep.name || ""}`;
      btn.addEventListener("click", () => {
        episodeList.querySelectorAll(".ep-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        loadStreamsFor(type, ep.id, `${meta.name} — S${seasonNum}E${epNum}`);
      });
      episodeList.appendChild(btn);
    });
    if (eps.length > 0) {
      const first = eps[0];
      const epNum = first.episode || first.number || 1;
      loadStreamsFor(type, first.id, `${meta.name} — S${seasonNum}E${epNum}`);
    }
  }

  async function openDetail(meta) {
    currentMeta = meta;
    const type = meta.type || "movie";
    $("detailTitle").textContent = meta.name || meta.id;
    $("detailMeta").textContent = `${type === "series" ? "Phim bộ" : "Phim lẻ"} • ${meta.releaseInfo || ""}`;
    $("detailDesc").textContent = meta.description || "Bấm chọn nguồn phát ⚡ Zero-Proxy bên dưới để phát trực tiếp 100% tốc độ gốc.";
    $("detailPoster").src = meta.poster || "";
    seriesSelector.classList.add("hidden");
    detailModal.classList.remove("hidden");

    if (type === "series") {
      $("streamList").innerHTML = `<div class="muted">⏳ Đang tải danh sách tập phim...</div>`;
      try {
        const fullMeta = await Stremio.fetchMeta(settings, "series", meta.id);
        const videos = (fullMeta && Array.isArray(fullMeta.videos) ? fullMeta.videos : [])
          .filter((v) => v && v.id && Number(v.season || 1) >= 1);
        if (videos.length) {
          const bySeason = new Map();
          for (const v of videos) {
            const sn = Number(v.season || 1);
            if (!bySeason.has(sn)) bySeason.set(sn, []);
            bySeason.get(sn).push(v);
          }
          const seasons = Array.from(bySeason.keys()).sort((a, b) => a - b);
          for (const sn of seasons) {
            bySeason.get(sn).sort((a, b) => Number(a.episode || a.number || 0) - Number(b.episode || b.number || 0));
          }
          seasonSelect.innerHTML = seasons.map((sn) => `<option value="${sn}">Mùa ${sn}</option>`).join("");
          seasonSelect.onchange = () => renderEpisodeButtons("series", meta, Number(seasonSelect.value), bySeason);
          seriesSelector.classList.remove("hidden");
          renderEpisodeButtons("series", meta, seasons[0], bySeason);
          return;
        }
      } catch (e) {}
    }

    loadStreamsFor(type, meta.id, meta.name || meta.id);
  }

  function destroyHls() {
    if (hlsInstance) {
      try { hlsInstance.destroy(); } catch (e) {}
      hlsInstance = null;
    }
  }

  function attachHlsOrDirect(url, bakedHls) {
    destroyHls();
    isBakedHlsMode = Boolean(bakedHls);
    btnUnlockAudio.classList.add("hidden");

    const isM3u8 = String(url || "").toLowerCase().indexOf(".m3u8") !== -1;
    if (isM3u8) {
      if (window.Hls && window.Hls.isSupported()) {
        hlsInstance = new window.Hls({ maxBufferLength: 30, enableWorker: true });
        hlsInstance.loadSource(url);
        hlsInstance.attachMedia(videoPlayer);
      } else {
        videoPlayer.src = url;
      }
    } else {
      videoPlayer.src = url;
    }

    if (bakedHls) {
      engine.loadCues([], true);
      engine.setEnabled(false);
      dubBadge.textContent = "🎙️ Giọng Việt đã trộn sẵn trong luồng TV";
      dubBadge.classList.add("speaking");
    }
  }

  function openDemoPlayer() {
    engine.unlockAudio();
    translationGen++;
    currentSubIsVi = true;
    activeStreamObj = null;
    activePlayMeta = null;
    currentRawCues = Stremio.DEMO_ITEM.cues.map((c) => Object.assign({}, c));
    translatedIndices.clear();
    playerView.classList.remove("hidden");
    $("playerTitle").textContent = Stremio.DEMO_ITEM.name;
    subtitleOverlay.textContent = "";
    attachHlsOrDirect(Stremio.DEMO_ITEM.videoUrl, false);
    engine.updateSettings(settings);
    engine.loadCues(currentRawCues, true);
    engine.setEnabled(true);
    engine.start();
    videoPlayer.play().catch(() => {});
    revealHud();
    showToast("Đã bật Demo Zero-Proxy: tự hạ tiếng gốc khi AI thuyết minh!");
  }

  async function startMoviePlayer(displayTitle, type, videoId, stream, preferredMode) {
    engine.unlockAudio();
    translationGen++;
    currentSubIsVi = true;
    currentRawCues = [];
    translatedIndices.clear();
    activeStreamObj = stream;
    activePlayMeta = { displayTitle, type, videoId };

    detailModal.classList.add("hidden");
    playerView.classList.remove("hidden");
    $("playerTitle").textContent = displayTitle;
    subtitleOverlay.textContent = "";
    engine.updateSettings(settings);
    revealHud();

    const isLightM3u8 = String(stream.url || "").toLowerCase().indexOf(".m3u8") !== -1;
    const mode = preferredMode || (isLightM3u8 ? "direct" : (stream.tv720Url ? "tv720" : "direct"));

    if (mode === "tv720" && stream.tv720Url) {
      attachHlsOrDirect(stream.tv720Url, true);
      videoPlayer.play().catch(() => {});
      showToast("📺 Đang phát TV Siêu Nhẹ 720p H.264+AAC (giọng Việt đã trộn sẵn)...", 4000);
      return;
    }

    if (mode === "hls" && stream.hlsUrl) {
      attachHlsOrDirect(stream.hlsUrl, true);
      videoPlayer.play().catch(() => {});
      showToast("📺 Đang phát chuẩn TV HLS (giọng Việt đã trộn sẵn)...", 4000);
      return;
    }

    attachHlsOrDirect(stream.url, false);

    if (stream._hasViDub) {
      engine.loadCues([], true);
      engine.setEnabled(false);
      showToast("✅ Phim đã có thuyết minh gốc tiếng Việt!");
      videoPlayer.play().catch(() => {});
      return;
    }

    engine.setEnabled(settings.autoEnableAiDub);
    engine.start();
    videoPlayer.play().catch(() => {});
    showToast("⏳ Đang tải phụ đề để tạo thuyết minh tiếng Việt AI...", 3200);

    try {
      const sub = await Stremio.fetchBestSubtitle(settings, type, videoId);
      if (!sub || !sub.cues.length) {
        showToast("Không tìm thấy phụ đề (Việt/Anh) cho phim này.");
        return;
      }
      currentSubIsVi = Boolean(sub.isVietnamese);
      currentRawCues = sub.cues.map((c) =>
        Object.assign({}, c, { _needsTranslate: !currentSubIsVi, _translated: currentSubIsVi })
      );
      engine.loadCues(currentRawCues, true);

      if (currentSubIsVi) {
        showToast(`🎙️ Đã bật thuyết minh tiếng Việt (${currentRawCues.length} câu)!`, 2600);
      } else {
        showToast(`⏳ Đang ưu tiên dịch 15 câu tiếng Việt đầu (${currentRawCues.length} câu)...`, 2600);
        prioritizeTranslateFrom((videoPlayer.currentTime || 0) * 1000);
      }
    } catch (e) {
      showToast("Không tải được phụ đề: " + e.message);
    }
  }

  function exitPlayer() {
    translationGen++;
    clearTimeout(hudHideTimer);
    destroyHls();
    isBakedHlsMode = false;
    activeStreamObj = null;
    activePlayMeta = null;
    btnUnlockAudio.classList.add("hidden");
    engine.stop();
    videoPlayer.pause();
    videoPlayer.src = "";
    subtitleOverlay.textContent = "";
    playerView.classList.add("hidden");
    playerView.classList.remove("hud-hidden");
  }

  function openSettings() {
    $("cfgStreamAddons").value = settings.streamAddons || "";
    $("cfgTtsMode").value = settings.ttsMode || "auto";
    $("cfgCloudVoice").value = settings.cloudVoice || "vi-VN-HoaiMyNeural";
    $("cfgDuckVol").value = Math.round((settings.duckVolume || 0.20) * 100);
    $("cfgVoiceRate").value = settings.voiceRate || 1.20;
    $("cfgCloudTts").value = settings.cloudTtsUrl || "";
    $("cfgGeminiKey").value = settings.geminiApiKey || "";
    $("settingsSavedMsg").textContent = "";
    settingsModal.classList.remove("hidden");
  }

  function saveSettingsFromForm() {
    settings = Config.saveSettings({
      streamAddons: $("cfgStreamAddons").value.trim(),
      ttsMode: $("cfgTtsMode").value,
      cloudVoice: $("cfgCloudVoice").value,
      duckVolume: Math.max(0.05, Math.min(0.75, Number($("cfgDuckVol").value || 20) / 100)),
      voiceRate: Math.max(0.95, Math.min(1.4, Number($("cfgVoiceRate").value || 1.20))),
      cloudTtsUrl: $("cfgCloudTts").value.trim().replace(/\/+$/, ""),
      geminiApiKey: $("cfgGeminiKey").value.trim(),
    });
    engine.updateSettings(settings);
    $("settingsSavedMsg").textContent = "✅ Đã lưu cài đặt v2.0 trên TV!";
  }

  function resetSettingsToDefault() {
    settings = Config.saveSettings(Config.DEFAULT_SETTINGS);
    engine.updateSettings(settings);
    openSettings();
    $("settingsSavedMsg").textContent = "Đã khôi phục cấu hình mặc định!";
  }

  // Spatial D-Pad navigation for TV remote
  function moveFocus(dir) {
    const scope = !playerView.classList.contains("hidden")
      ? playerView
      : !settingsModal.classList.contains("hidden")
      ? settingsModal
      : !detailModal.classList.contains("hidden")
      ? detailModal
      : document;
    const els = Array.from(scope.querySelectorAll(".focusable")).filter((el) => el.offsetParent !== null);
    if (!els.length) return;
    const active = document.activeElement;
    if (!els.includes(active)) {
      els[0].focus();
      return;
    }
    const ar = active.getBoundingClientRect();
    const ax = ar.left + ar.width / 2;
    const ay = ar.top + ar.height / 2;
    let best = null;
    let bestScore = Infinity;
    for (const el of els) {
      if (el === active) continue;
      const r = el.getBoundingClientRect();
      const dx = r.left + r.width / 2 - ax;
      const dy = r.top + r.height / 2 - ay;
      if (dir === "left" && dx >= -10) continue;
      if (dir === "right" && dx <= 10) continue;
      if (dir === "up" && dy >= -10) continue;
      if (dir === "down" && dy <= 10) continue;
      const primary = dir === "left" || dir === "right" ? Math.abs(dx) : Math.abs(dy);
      const secondary = dir === "left" || dir === "right" ? Math.abs(dy) : Math.abs(dx);
      const score = primary + secondary * 2.5;
      if (score < bestScore) {
        bestScore = score;
        best = el;
      }
    }
    if (best) best.focus();
  }

  // Video & HUD events
  videoPlayer.addEventListener("error", () => {
    // Auto-fallback: if direct MKV/HEVC fails on LG webOS browser, switch seamlessly to TV HLS!
    if (!isBakedHlsMode && activeStreamObj && (activeStreamObj.tv720Url || activeStreamObj.hlsUrl)) {
      const fbUrl = activeStreamObj.tv720Url || activeStreamObj.hlsUrl;
      showToast("📺 TV không mở được file MKV trực tiếp — tự chuyển sang chế độ TV HLS (giọng Việt trộn sẵn)...", 4500);
      attachHlsOrDirect(fbUrl, true);
      videoPlayer.play().catch(() => {});
    } else if (activeStreamObj) {
      showToast("⚠️ TV không giải mã được video này. Hãy chọn bản nhẹ 1080p/720p H.264 hoặc triển khai Oracle Cloud 720p.", 5000);
    }
  });
  btnUnlockAudio.addEventListener("click", () => {
    engine.unlockAudio();
    btnUnlockAudio.classList.add("hidden");
    showToast("🔊 Đã bật giọng thuyết minh Tiếng Việt AI!", 2000);
  });
  videoPlayer.addEventListener("timeupdate", updateProgressUi);
  videoPlayer.addEventListener("loadedmetadata", updateProgressUi);
  videoPlayer.addEventListener("play", () => { updateProgressUi(); revealHud(); });
  videoPlayer.addEventListener("pause", () => { updateProgressUi(); revealHud(); });
  playerView.addEventListener("mousemove", revealHud);
  playerView.addEventListener("click", (e) => {
    if (e.target === videoPlayer) {
      if (playerView.classList.contains("hud-hidden")) revealHud();
      else {
        if (videoPlayer.paused) videoPlayer.play().catch(() => {});
        else videoPlayer.pause();
      }
    }
  });

  seekBar.addEventListener("click", (e) => {
    const rect = seekBar.getBoundingClientRect();
    if (rect.width <= 0) return;
    const pct = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
    jumpPercent(pct);
  });

  $("btnRewind15").addEventListener("click", () => { seekToSec((videoPlayer.currentTime || 0) - 15); showToast("⏪ -15 giây", 1200); });
  $("btnForward15").addEventListener("click", () => { seekToSec((videoPlayer.currentTime || 0) + 15); showToast("⏩ +15 giây", 1200); });
  $("btnPlayPause").addEventListener("click", () => {
    if (videoPlayer.paused) videoPlayer.play().catch(() => {});
    else videoPlayer.pause();
  });
  $("btnJump25").addEventListener("click", () => jumpPercent(0.25));
  $("btnJump50").addEventListener("click", () => jumpPercent(0.50));
  $("btnJump75").addEventListener("click", () => jumpPercent(0.75));
  btnToggleSub.addEventListener("click", () => {
    settings.showSubtitles = !settings.showSubtitles;
    Config.saveSettings(settings);
    btnToggleSub.textContent = settings.showSubtitles ? "Phụ đề: BẬT" : "Phụ đề: TẮT";
    if (!settings.showSubtitles) subtitleOverlay.textContent = "";
  });

  // Navigation buttons
  document.querySelectorAll(".nav-btn[data-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".nav-btn[data-tab]").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      const tab = btn.dataset.tab;
      if (tab === "search") {
        searchBar.classList.remove("hidden");
        searchInput.focus();
      } else {
        searchBar.classList.add("hidden");
        loadCatalog(tab);
      }
    });
  });

  $("btnDoSearch").addEventListener("click", () => {
    const q = searchInput.value.trim();
    if (q) loadCatalog("movie", q);
  });
  searchInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") $("btnDoSearch").click();
  });

  $("btnDemo").addEventListener("click", openDemoPlayer);
  $("btnSettings").addEventListener("click", openSettings);
  $("btnCloseDetail").addEventListener("click", () => detailModal.classList.add("hidden"));
  $("btnCloseSettings").addEventListener("click", () => settingsModal.classList.add("hidden"));
  $("btnSaveSettings").addEventListener("click", saveSettingsFromForm);
  $("btnResetSettings").addEventListener("click", resetSettingsToDefault);
  $("btnExitPlayer").addEventListener("click", exitPlayer);
  $("btnToggleDub").addEventListener("click", () => {
    engine.setEnabled(!engine.enabled);
    showToast(engine.enabled ? "🎙️ Đã bật thuyết minh AI" : "🔇 Đã tắt thuyết minh AI");
  });

  // LG webOS Magic Remote keys
  document.addEventListener("keydown", (e) => {
    const inPlayer = !playerView.classList.contains("hidden");
    const kc = e.keyCode;

    if (kc === 461 || e.key === "Escape") {
      if (inPlayer) { e.preventDefault(); exitPlayer(); }
      else if (!detailModal.classList.contains("hidden")) { e.preventDefault(); detailModal.classList.add("hidden"); }
      else if (!settingsModal.classList.contains("hidden")) { e.preventDefault(); settingsModal.classList.add("hidden"); }
      return;
    }

    if (inPlayer) {
      revealHud();
      if (kc === 415) { e.preventDefault(); videoPlayer.play().catch(() => {}); } // Play
      else if (kc === 19) { e.preventDefault(); videoPlayer.pause(); } // Pause
      else if (e.key === " ") {
        e.preventDefault();
        if (videoPlayer.paused) videoPlayer.play().catch(() => {});
        else videoPlayer.pause();
      } else if (kc === 412 || (e.key === "ArrowLeft" && playerView.classList.contains("hud-hidden"))) {
        e.preventDefault();
        seekToSec((videoPlayer.currentTime || 0) - 15);
        showToast("⏪ -15 giây", 1200);
      } else if (kc === 417 || (e.key === "ArrowRight" && playerView.classList.contains("hud-hidden"))) {
        e.preventDefault();
        seekToSec((videoPlayer.currentTime || 0) + 15);
        showToast("⏩ +15 giây", 1200);
      } else if (e.key === "ArrowLeft") { moveFocus("left"); }
      else if (e.key === "ArrowRight") { moveFocus("right"); }
      else if (e.key === "ArrowUp") { moveFocus("up"); }
      else if (e.key === "ArrowDown") { moveFocus("down"); }
      return;
    }

    if (document.activeElement && (document.activeElement.tagName === "INPUT" || document.activeElement.tagName === "TEXTAREA")) {
      return;
    }
    if (e.key === "ArrowLeft") { e.preventDefault(); moveFocus("left"); }
    else if (e.key === "ArrowRight") { e.preventDefault(); moveFocus("right"); }
    else if (e.key === "ArrowUp") { e.preventDefault(); moveFocus("up"); }
    else if (e.key === "ArrowDown") { e.preventDefault(); moveFocus("down"); }
  });

  // Silent Cloud Neural TTS warmup on boot so Render is awake before user hits Play
  if (settings.cloudBaseUrl) {
    fetch(settings.cloudBaseUrl.replace(/\/+$/, "") + "/healthz").catch(() => {});
  }

  // Boot catalog
  loadCatalog("movie");
})();
