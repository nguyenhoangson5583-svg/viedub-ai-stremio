(function (window) {
  "use strict";

  const STORAGE_KEY = "viedub_tv_settings_v6";

  const DETECTED_ORIGIN =
    typeof window !== "undefined" &&
    window.location &&
    /^https?:\/\//i.test(window.location.origin || "")
      ? window.location.origin.replace(/\/+$/, "")
      : "https://viedub-ai-stremio.onrender.com";

  const DEFAULT_STREAM_ADDONS = [
    "https://hdhub.thevolecitor.qzz.io/eyJ0b3Jib3giOiJ1bnNldCIsInF1YWxpdGllcyI6IjIxNjBwLDEwODBwIiwic29ydCI6ImRlc2MiLCJjYXRhbG9ncyI6IiJ9",
    "https://kr-thuyetminh-nuvio-addon.onrender.com",
    "https://aiostreams.stremio.ru/stremio/e2015721-78af-475b-b579-333e6a2934f8/eyJpIjoiTytPa1o2cktLbVljN0FnZllFVy83dz09IiwiZSI6IjgzM2gxNkdlVFdILy9VNXBLaEtvMFo0NzR4b0dRSEUxRDBwR3dGTmwxTGc9IiwidCI6ImEifQ",
  ].join("\n");

  const DEFAULT_SETTINGS = {
    cinemetaUrl: "https://v3-cinemeta.strem.io",
    opensubtitlesUrl: "https://opensubtitles-v3.strem.io",
    cloudBaseUrl: DETECTED_ORIGIN,
    cloudTtsUrl: DETECTED_ORIGIN + "/api/tts",
    cloudVoice: "vi-VN-HoaiMyNeural",
    streamAddons: DEFAULT_STREAM_ADDONS,
    ttsMode: "auto", // "auto" | "cloud" | "gtx" | "webspeech"
    geminiApiKey: "",
    duckVolume: 0.20,
    normalVolume: 1.0,
    voiceRate: 1.15,
    showSubtitles: true,
    autoEnableAiDub: true,
  };

  function parseAddonUrls(raw) {
    const out = [];
    const seen = new Set();
    const parts = String(raw || "")
      .replace(/\r/g, "\n")
      .replace(/[;,]/g, "\n")
      .split("\n");
    for (const part of parts) {
      let cleaned = part.trim().replace(/\/+$/, "");
      if (cleaned.toLowerCase().endsWith("/manifest.json")) {
        cleaned = cleaned.slice(0, -"/manifest.json".length).replace(/\/+$/, "");
      }
      if (/^https?:\/\//i.test(cleaned) && !seen.has(cleaned)) {
        seen.add(cleaned);
        out.push(cleaned);
      }
    }
    return out;
  }

  function loadSettings() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      if (!raw) return Object.assign({}, DEFAULT_SETTINGS);
      const parsed = JSON.parse(raw);
      return Object.assign({}, DEFAULT_SETTINGS, parsed);
    } catch (e) {
      return Object.assign({}, DEFAULT_SETTINGS);
    }
  }

  function saveSettings(next) {
    const merged = Object.assign({}, DEFAULT_SETTINGS, next);
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(merged));
    } catch (e) {}
    return merged;
  }

  window.VieDubConfig = {
    DEFAULT_SETTINGS,
    DEFAULT_STREAM_ADDONS,
    parseAddonUrls,
    loadSettings,
    saveSettings,
  };
})(window);
