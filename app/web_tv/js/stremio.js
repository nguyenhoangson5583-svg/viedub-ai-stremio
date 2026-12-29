(function (window) {
  "use strict";

  // Word-boundary regex avoids false positive on "Movie Dubbing" ("vie" inside "Movie")!
  const VI_DUB_RE = /(thuy[eế]t\s*minh|l[oồ]ng\s*ti[eế]ng|\b(?:tm|lt)\b|vietsub\s*\+\s*tm|\bvie(?:tnamese)?[\s._-]*(?:dub|audio|voice)|\bvn[\s._-]*(?:dub|audio)\b)/i;
  const VIETSUB_ONLY_RE = /\bvietsub\b(?!\s*\+\s*(?:tm|thuy[eế]t|l[oồ]ng))/i;

  const BLOCKED_HOST_PATTERNS = [
    "hubcloud.",
    "hubdrive.",
    "gdflix.",
    "filepress.",
    "gdtot.",
    "drive.google.com/file/",
    "pixeldrain.com/u/",
    "video-downloads.googleusercontent.com",
  ];

  const FAST_CDN_PATTERNS = [
    "r2.cloudflarestorage.com",
    "real-debrid.",
    "rdb.so",
    "torbox.",
    "alldebrid.",
    "premiumize.",
    "debrid-link.",
    "easynews",
    "pixeldrain.com/api/file/",
    "workers.dev",
  ];

  const SPOKEN_SUBS = [
    [/\bMr\.?\s+/gi, "Ông "],
    [/\bMrs\.?\s+/gi, "Bà "],
    [/\bMs\.?\s+/gi, "Cô "],
    [/\bDr\.?\s+/gi, "Tiến sĩ "],
    [/\bProf\.?\s+/gi, "Giáo sư "],
    [/\b(?:O\.?K\.?|Okay)\b/gi, "Được rồi"],
    [/\s*(?:\.{2,}|…+)\s*/g, ", "],
  ];

  function polishSpokenVi(text) {
    let out = String(text || "").replace(/\n/g, " ").trim();
    for (const [pat, repl] of SPOKEN_SUBS) {
      out = out.replace(pat, repl);
    }
    out = out.replace(/\s+([,.;!?])/g, "$1");
    out = out.replace(/,\s*$/, ".");
    out = out.replace(/\s+/g, " ").replace(/^[\s,;\-]+|[\s,;\-]+$/g, "");
    return out;
  }

  function detectNativeViDub(stream) {
    const combined = [
      stream && stream.name,
      stream && stream.title,
      stream && stream.description,
      stream && stream.behaviorHints && (stream.behaviorHints.filename || stream.behaviorHints.fileName),
    ]
      .filter(Boolean)
      .join(" | ");
    if (VI_DUB_RE.test(combined)) {
      return { hasDub: true, reason: "Đã phát hiện thuyết minh/lồng tiếng gốc tiếng Việt" };
    }
    if (VIETSUB_ONLY_RE.test(combined)) {
      return { hasDub: false, reason: "Chỉ có Vietsub — tự động thuyết minh AI" };
    }
    return { hasDub: false, reason: "Không có thuyết minh tiếng Việt — sẵn sàng thuyết minh AI" };
  }

  function presignedExpiryTs(url) {
    if (!url || url.toLowerCase().indexOf("x-amz-date=") === -1) return null;
    const md = url.match(/X-Amz-Date=(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z/i);
    const me = url.match(/X-Amz-Expires=(\d+)/i);
    if (!md) return null;
    const dtMs = Date.UTC(
      Number(md[1]),
      Number(md[2]) - 1,
      Number(md[3]),
      Number(md[4]),
      Number(md[5]),
      Number(md[6])
    );
    const expSec = me ? Number(me[1]) : 18000;
    return dtMs / 1000 + expSec;
  }

  function isExpiredUrl(url, marginSec = 120) {
    const exp = presignedExpiryTs(url);
    if (exp === null) return false;
    return exp <= Date.now() / 1000 + marginSec;
  }

  function isBlockedUrl(url) {
    const low = String(url || "").toLowerCase();
    for (const pat of BLOCKED_HOST_PATTERNS) {
      if (low.indexOf(pat) !== -1) return true;
    }
    return isExpiredUrl(url);
  }

  function formatSizeGb(behavior) {
    const vsize = Number((behavior && behavior.videoSize) || 0);
    if (!vsize || vsize <= 0) return "";
    return (vsize / 1073741824).toFixed(1) + "GB";
  }

  function scoreStream(s) {
    const url = String(s.url || "").toLowerCase();
    const bh = s.behaviorHints || {};
    const meta = [s.name, s.title, s.description, bh.filename, bh.fileName].filter(Boolean).join(" ").toLowerCase();
    let score = 0;

    if (url.indexOf("sooti.info/resolve/") !== -1) score += 5;
    else if (FAST_CDN_PATTERNS.some((p) => url.indexOf(p) !== -1)) score += 120;
    else if (url.indexOf(".mp4") !== -1 || url.indexOf(".m3u8") !== -1) score += 105;
    else if (url.indexOf(".mkv") !== -1) score += 85;
    else score += 40;

    if (meta.indexOf("1080p") !== -1 || meta.indexOf("fhd") !== -1) score += 40;
    else if (meta.indexOf("2160p") !== -1 || meta.indexOf("4k") !== -1) score += 30;
    else if (meta.indexOf("720p") !== -1) score += 28;

    if (/(x264|h264|h\.264|avc)/.test(meta)) score += 24;
    else if (/(x265|h265|h\.265|hevc)/.test(meta)) score += 16;

    const vsize = Number(bh.videoSize || 0);
    if (vsize >= 1500000000 && vsize <= 4500000000) score += 35;
    else if (vsize > 4500000000 && vsize <= 10000000000) score += 25;
    else if (vsize > 20000000000) score += 5;

    return score;
  }

  async function fetchJson(url, timeoutMs = 10000) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const res = await fetch(url, { signal: controller.signal });
      if (!res.ok) throw new Error("HTTP " + res.status);
      return await res.json();
    } finally {
      clearTimeout(timer);
    }
  }

  async function fetchText(url, timeoutMs = 10000) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const res = await fetch(url, { signal: controller.signal });
      if (!res.ok) throw new Error("HTTP " + res.status);
      return await res.text();
    } finally {
      clearTimeout(timer);
    }
  }

  async function fetchCatalog(settings, type = "movie", query = "") {
    const base = (settings.cinemetaUrl || "https://v3-cinemeta.strem.io").replace(/\/+$/, "");
    const url = query
      ? `${base}/catalog/${type}/top/search=${encodeURIComponent(query)}.json`
      : `${base}/catalog/${type}/top.json`;
    const data = await fetchJson(url, 12000);
    return Array.isArray(data.metas) ? data.metas.slice(0, 24) : [];
  }

  async function fetchMeta(settings, type, id) {
    const base = (settings.cinemetaUrl || "https://v3-cinemeta.strem.io").replace(/\/+$/, "");
    const data = await fetchJson(`${base}/meta/${type}/${encodeURIComponent(id)}.json`, 12000);
    return (data && data.meta) || null;
  }

  function mergeAndDedupeStreams(lists) {
    const merged = [];
    const indexByKey = new Map();
    for (const lst of lists) {
      if (!Array.isArray(lst)) continue;
      for (const s of lst) {
        if (!s || typeof s !== "object") continue;
        const rawUrl = typeof s.url === "string" ? s.url : "";
        let key = "";
        if (/^https?:\/\//i.test(rawUrl)) {
          key = rawUrl.toLowerCase().indexOf("x-amz-date=") !== -1
            ? "presigned:" + rawUrl.split("?")[0]
            : rawUrl;
        } else {
          key = String(s.infoHash || "");
        }
        if (key && indexByKey.has(key)) {
          const prevIdx = indexByKey.get(key);
          const prevExp = presignedExpiryTs(String(merged[prevIdx].url || "")) || 0;
          const newExp = presignedExpiryTs(rawUrl) || 0;
          if (newExp > prevExp) merged[prevIdx] = s;
          continue;
        }
        if (key) indexByKey.set(key, merged.length);
        merged.push(s);
      }
    }
    return merged;
  }

  async function fetchStreams(settings, type, id) {
    const rawAddons = settings.streamAddons || settings.streamAddonUrl || "";
    const urls = window.VieDubConfig.parseAddonUrls(rawAddons);
    if (!urls.length) return [];

    // Prefer fast same-origin server metadata API when hosted at /tv (0 CORS issues, 0% video proxied!)
    const cloudBase = (settings.cloudBaseUrl || "").replace(/\/+$/, "");
    if (cloudBase) {
      try {
        const qs = "?upstreams=" + encodeURIComponent(urls.join("\n"));
        const data = await fetchJson(`${cloudBase}/api/tv/streams/${type}/${encodeURIComponent(id)}${qs}`, 10000);
        if (data && Array.isArray(data.streams) && data.streams.length) {
          return data.streams;
        }
      } catch (e) {}
    }

    const results = await Promise.all(
      urls.map(async (base) => {
        try {
          const data = await fetchJson(`${base}/stream/${type}/${encodeURIComponent(id)}.json`, 8500);
          return Array.isArray(data.streams) ? data.streams : [];
        } catch (e) {
          return [];
        }
      })
    );

    const merged = mergeAndDedupeStreams(results);
    const nativeDubs = [];
    const httpCandidates = [];
    const torrentNotes = [];

    for (const s of merged) {
      const det = detectNativeViDub(s);
      const isDirect = typeof s.url === "string" && /^https?:\/\//i.test(s.url);
      if (isDirect && isBlockedUrl(s.url)) continue;

      const enriched = Object.assign({}, s, {
        _hasViDub: det.hasDub,
        _dubReason: det.reason,
        _isDirectHttp: isDirect,
        _sizeTag: formatSizeGb(s.behaviorHints),
        _score: isDirect ? scoreStream(s) : 0,
      });

      if (det.hasDub && isDirect) nativeDubs.push(enriched);
      else if (isDirect) httpCandidates.push(enriched);
      else if (s.infoHash && torrentNotes.length < 2) torrentNotes.push(enriched);
    }

    httpCandidates.sort((a, b) => b._score - a._score);
    return nativeDubs.concat(httpCandidates, httpCandidates.length || nativeDubs.length ? [] : torrentNotes);
  }

  const VI_DIACRITICS_RE = /[ăâđêôơưĂÂĐÊÔƠƯáàảãạấầẩẫậắằẳẵặéèẻẽẹếềểễệíìỉĩịóòỏõọốồổỗộớờởỡợúùủũụứừửữựýỳỷỹỵ]/g;

  function hasRealVietnamese(cues) {
    const sample = (cues || []).slice(0, 30).map((c) => c.text || "").join(" ");
    const matches = sample.match(VI_DIACRITICS_RE);
    return Boolean(matches && matches.length >= 8);
  }

  function isViLang(lang) {
    const l = String(lang || "").toLowerCase();
    return l === "vie" || l === "vi" || l === "vn" || l === "vietnamese" || l.startsWith("vi-");
  }

  function isEnLang(lang) {
    const l = String(lang || "").toLowerCase();
    return l === "eng" || l === "en" || l === "english" || l.startsWith("en-");
  }

  async function fetchBestSubtitle(settings, type, id) {
    // Prefer fast same-origin server subtitle API (already parsed & Vietnamese-translated JSON, 0 CORS!)
    const cloudBase = (settings.cloudBaseUrl || "").replace(/\/+$/, "");
    if (cloudBase) {
      try {
        const data = await fetchJson(`${cloudBase}/api/tv/subs/${type}/${encodeURIComponent(id)}`, 18000);
        if (data && Array.isArray(data.cues) && data.cues.length >= 5) {
          return {
            lang: "vie",
            isVietnamese: Boolean(data.isVietnamese),
            url: `${cloudBase}/api/tv/subs/${type}/${id}`,
            cues: data.cues,
          };
        }
      } catch (e) {}
    }

    const base = (settings.opensubtitlesUrl || "https://opensubtitles-v3.strem.io").replace(/\/+$/, "");
    let bestVi = null;
    let bestEn = null;

    try {
      const data = await fetchJson(`${base}/subtitles/${type}/${encodeURIComponent(id)}.json`, 10000);
      const subs = Array.isArray(data.subtitles) ? data.subtitles : [];
      const viList = subs.filter((s) => isViLang(s.lang)).slice(0, 4);
      const enList = subs.filter((s) => isEnLang(s.lang)).slice(0, 3);

      for (const sub of viList) {
        if (!sub || !sub.url) continue;
        try {
          const raw = await fetchText(sub.url, 8000);
          const cues = window.VieDubSrt.parseSrt(raw);
          if (cues.length >= 20 && hasRealVietnamese(cues) && (!bestVi || cues.length > bestVi.cues.length)) {
            bestVi = { lang: sub.lang || "vie", isVietnamese: true, url: sub.url, cues };
          }
          if (bestVi && bestVi.cues.length >= 200) return bestVi;
        } catch (e) {}
      }
      if (bestVi) return bestVi;

      for (const sub of enList) {
        if (!sub || !sub.url) continue;
        try {
          const raw = await fetchText(sub.url, 8000);
          const cues = window.VieDubSrt.parseSrt(raw);
          if (cues.length >= 20 && (!bestEn || cues.length > bestEn.cues.length)) {
            bestEn = { lang: sub.lang || "eng", isVietnamese: false, url: sub.url, cues };
          }
          if (bestEn && bestEn.cues.length >= 200) return bestEn;
        } catch (e) {}
      }
      if (bestEn) return bestEn;
    } catch (e) {}

    if (cloudBase) {
      try {
        const raw = await fetchText(`${cloudBase}/subs/${type}/${encodeURIComponent(id)}.srt`, 15000);
        const cues = window.VieDubSrt.parseSrt(raw);
        if (cues.length >= 5) {
          return {
            lang: "vie",
            isVietnamese: true,
            url: `${cloudBase}/subs/${type}/${id}.srt`,
            cues,
          };
        }
      } catch (e) {}
    }

    return null;
  }

  async function translateBatchGemini(texts, apiKey, contextBefore) {
    const endpoint = `https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key=${encodeURIComponent(apiKey)}`;
    const ctxBlock =
      contextBefore && contextBefore.length
        ? "Ngữ cảnh câu trước (chỉ tham khảo xưng hô, KHÔNG dịch lại):\n" +
          JSON.stringify(contextBefore.slice(-4)) +
          "\n\n"
        : "";
    const prompt =
      "Bạn là biên dịch viên thuyết minh phim Việt Nam chuyên nghiệp.\n" +
      "Dịch sát nghĩa 100%, câu ngắn gọn dứt khoát vừa khẩu hình, không dùng dấu ba chấm (...).\n" +
      "Chỉ trả về DUY NHẤT mảng JSON các chuỗi tiếng Việt cùng số phần tử.\n\n" +
      ctxBlock +
      JSON.stringify(texts);
    const res = await fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        contents: [{ parts: [{ text: prompt }] }],
        generationConfig: { temperature: 0.2, responseMimeType: "application/json" },
      }),
    });
    if (!res.ok) return null;
    const data = await res.json();
    const raw = data && data.candidates && data.candidates[0] && data.candidates[0].content.parts[0].text;
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed) && parsed.length === texts.length) {
      return parsed.map((x, idx) => polishSpokenVi(String(x)) || texts[idx]);
    }
    return null;
  }

  async function translateBatchGtx(texts) {
    if (!texts.length) return [];
    const numbered = texts.map((t, i) => `[${i + 1}] ${String(t).replace(/\n/g, " ").trim()}`);
    const joined = numbered.join("\n");
    const url =
      "https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=vi&dt=t&q=" +
      encodeURIComponent(joined);
    try {
      const res = await fetch(url);
      if (res.ok) {
        const data = await res.json();
        const full = (data[0] || []).map((p) => (p && p[0]) || "").join("");
        const re = /\[\s*(\d+)\s*\]/g;
        const marks = [];
        let m;
        while ((m = re.exec(full)) !== null) {
          marks.push({ num: Number(m[1]), end: re.lastIndex, start: m.index });
        }
        if (marks.length === texts.length) {
          const out = new Array(texts.length);
          for (let i = 0; i < marks.length; i++) {
            const nextStart = i + 1 < marks.length ? marks[i + 1].start : full.length;
            const seg = polishSpokenVi(full.slice(marks[i].end, nextStart));
            if (marks[i].num >= 1 && marks[i].num <= texts.length && seg) {
              out[marks[i].num - 1] = seg;
            }
          }
          if (out.every(Boolean)) return out;
        }
        const lines = full.split("\n").map((l) => l.trim()).filter(Boolean);
        if (lines.length === texts.length) {
          return lines.map((l, i) => polishSpokenVi(l.replace(/^\[\s*\d+\s*\]\s*/, "")) || texts[i]);
        }
      }
    } catch (e) {}
    return texts;
  }

  async function translateSlice(cues, startIdx, count, settings) {
    const a = Math.max(0, startIdx);
    const b = Math.min(cues.length, a + count);
    if (a >= b) return [];
    const chunk = cues.slice(a, b);
    const texts = chunk.map((c) => c.text);
    const ctx = cues.slice(Math.max(0, a - 4), a).map((c) => c.text);

    let translated = null;
    if (settings.geminiApiKey) {
      try {
        translated = await translateBatchGemini(texts, settings.geminiApiKey, ctx);
      } catch (e) {}
    }
    if (!translated) {
      translated = await translateBatchGtx(texts);
    }
    return translated.map((t, i) => t || texts[i]);
  }

  const DEMO_ITEM = {
    id: "viedub-demo",
    type: "movie",
    name: "Demo Thuyết Minh AI & Tua Tức Thì",
    poster: "",
    releaseInfo: "2026",
    description:
      "Video mẫu tích hợp sẵn để thử nghiệm trực tiếp cơ chế Zero-Proxy trên LG webOS: hình ảnh phát thẳng không qua proxy, tự động giảm tiếng gốc khi giọng AI Hoài My thuyết minh tiếng Việt và tua tức thì 0–100%.",
    videoUrl: "https://commondatastorage.googleapis.com/gtv-videos-bucket/sample/ForBiggerBlazes.mp4",
    cues: [
      { id: 1, startMs: 500, endMs: 4100, text: "Chào mừng bạn đến với VieDub TV phiên bản hai trên tivi LG webOS." },
      { id: 2, startMs: 4600, endMs: 9200, text: "Video phát trực tiếp từ nguồn gốc không qua proxy nên tua tức thì và không xoay vòng." },
      { id: 3, startMs: 9800, endMs: 14200, text: "Âm thanh gốc vừa được tự động giảm nhỏ khi giọng thuyết minh tiếng Việt vang lên." },
    ],
  };

  window.VieDubStremio = {
    DEMO_ITEM,
    detectNativeViDub,
    fetchCatalog,
    fetchMeta,
    fetchStreams,
    fetchBestSubtitle,
    translateSlice,
    polishSpokenVi,
  };
})(window);
