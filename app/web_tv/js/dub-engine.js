(function (window) {
  "use strict";

  /**
   * Zero-Proxy AI Dubbing & Smooth Audio Ducking Engine v2.0 for LG webOS TV.
   * - Plays original video directly in <video> (4K/1080p native speed, instant 0-100% seek!)
   * - 3-Cue Lookahead Blob URL prefetcher -> 0ms network delay when dialogue hits
   * - Adaptive crisp speech rate (1.20x default, up to 1.42x to prevent overlapping lines)
   * - Instant seek recovery triggering priority translation around the seek target
   */
  class DubEngine {
    constructor(videoEl, callbacks) {
      this.video = videoEl;
      this.cb = callbacks || {};
      this.cues = [];
      this.settings = window.VieDubConfig.loadSettings();
      this.enabled = true;
      this.activeCueId = null;
      this.spokenCueIds = new Set();
      this.timer = null;
      this.audioEl = new Audio();
      this.audioEl.preload = "auto";
      this.volumeAnimId = null;
      this.currentTargetVol = 1.0;
      this.isSpeaking = false;
      this.speechVoice = null;

      // 3-cue lookahead Blob URL cache (max 8 entries to protect TV RAM)
      this.audioCache = new Map(); // cueId -> { blobUrl, source }
      this.pendingFetch = new Set();
      this.cacheOrder = [];
      this.MAX_CACHE = 8;
      this._unlocked = false;

      this._bindVideoEvents();
      this._initVoices();
    }

    /**
     * Synchronously unlock `this.audioEl` inside a user click gesture so LG webOS,
     * Safari, and Android Chrome never block Vietnamese dubbing audio with NotAllowedError!
     */
    unlockAudio() {
      if (this._unlocked) return;
      const silentWav =
        "data:audio/wav;base64,UklGRigAAABXQVZFZm10IBIAAAABAAEARKwAAIhYAQACABAAAABkYXRhAgAAAAEA";
      try {
        this.audioEl.muted = false;
        this.audioEl.volume = 1.0;
        this.audioEl.src = silentWav;
        const p = this.audioEl.play();
        if (p && typeof p.then === "function") {
          p.then(() => {
            this._unlocked = true;
            try { this.audioEl.pause(); this.audioEl.currentTime = 0; } catch (e) {}
            if (this.cb.onAudioUnlocked) this.cb.onAudioUnlocked();
          }).catch(() => {});
        } else {
          this._unlocked = true;
        }
      } catch (e) {}
    }

    _initVoices() {
      if (!("speechSynthesis" in window)) return;
      const pick = () => {
        const voices = window.speechSynthesis.getVoices() || [];
        this.speechVoice =
          voices.find((v) => /vi(-|_)VN/i.test(v.lang)) ||
          voices.find((v) => /^vi/i.test(v.lang)) ||
          null;
      };
      pick();
      if (typeof window.speechSynthesis.onvoiceschanged !== "undefined") {
        window.speechSynthesis.onvoiceschanged = pick;
      }
    }

    _bindVideoEvents() {
      this.video.addEventListener("pause", () => this.stopSpeech());
      this.video.addEventListener("ended", () => this.stopSpeech());
      this.video.addEventListener("seeked", () => {
        this.stopSpeech();
        this.spokenCueIds.clear();
        this.activeCueId = null;
        this.rampVolume(this.settings.normalVolume, 100);
        const nowMs = (this.video.currentTime || 0) * 1000;
        if (this.cb.onSeek) this.cb.onSeek(nowMs);
        this._prefetchAhead(nowMs);
      });
    }

    updateSettings(settings) {
      const prevVoice = this.settings.cloudVoice;
      const prevTts = this.settings.cloudTtsUrl;
      this.settings = Object.assign({}, this.settings, settings);
      if (prevVoice !== this.settings.cloudVoice || prevTts !== this.settings.cloudTtsUrl) {
        this._clearAudioCache();
      }
      if (!this.isSpeaking) {
        this.rampVolume(this.settings.normalVolume, 140);
      }
    }

    _clearAudioCache() {
      for (const entry of this.audioCache.values()) {
        try {
          if (entry && entry.blobUrl) URL.revokeObjectURL(entry.blobUrl);
        } catch (e) {}
      }
      this.audioCache.clear();
      this.pendingFetch.clear();
      this.cacheOrder = [];
    }

    loadCues(cues, resetSpoken = true) {
      this.cues = Array.isArray(cues) ? cues : [];
      if (resetSpoken) {
        this.spokenCueIds.clear();
        this.activeCueId = null;
        this._clearAudioCache();
      }
      this._prefetchAhead((this.video.currentTime || 0) * 1000);
    }

    updateCueText(idx, viText) {
      if (idx >= 0 && idx < this.cues.length && viText) {
        const cue = this.cues[idx];
        if (cue.text !== viText || !cue._translated) {
          cue.text = viText;
          cue._translated = true;
          // Invalidate any stale pre-translation cached audio
          const old = this.audioCache.get(cue.id);
          if (old && old.blobUrl) {
            try { URL.revokeObjectURL(old.blobUrl); } catch (e) {}
            this.audioCache.delete(cue.id);
          }
        }
      }
    }

    setEnabled(flag) {
      this.enabled = Boolean(flag);
      if (!this.enabled) {
        this.stopSpeech();
        this.rampVolume(this.settings.normalVolume, 160);
      }
      if (this.cb.onState) this.cb.onState(this.enabled, this.isSpeaking);
    }

    start() {
      if (this.timer) clearInterval(this.timer);
      this.timer = setInterval(() => this._tick(), 100);
    }

    stop() {
      if (this.timer) {
        clearInterval(this.timer);
        this.timer = null;
      }
      this.stopSpeech();
      this._clearAudioCache();
      this.rampVolume(this.settings.normalVolume, 100);
    }

    stopSpeech() {
      this.isSpeaking = false;
      try {
        if ("speechSynthesis" in window) window.speechSynthesis.cancel();
      } catch (e) {}
      try {
        this.audioEl.pause();
        this.audioEl.currentTime = 0;
      } catch (e) {}
      if (this.cb.onState) this.cb.onState(this.enabled, false);
    }

    rampVolume(target, durationMs = 130) {
      const clamped = Math.max(0, Math.min(1, target));
      if (Math.abs(this.currentTargetVol - clamped) < 0.01 && Math.abs(this.video.volume - clamped) < 0.02) {
        return;
      }
      this.currentTargetVol = clamped;
      if (this.volumeAnimId) cancelAnimationFrame(this.volumeAnimId);

      const startVol = this.video.volume;
      const startTime = performance.now();
      const step = (now) => {
        const progress = Math.min(1, (now - startTime) / Math.max(16, durationMs));
        try {
          this.video.volume = startVol + (clamped - startVol) * progress;
        } catch (e) {}
        if (progress < 1) {
          this.volumeAnimId = requestAnimationFrame(step);
        } else {
          this.volumeAnimId = null;
        }
      };
      this.volumeAnimId = requestAnimationFrame(step);
    }

    _buildCloudUrl(text) {
      const base = (this.settings.cloudTtsUrl || "").trim();
      if (!base) return "";
      const sep = base.indexOf("?") !== -1 ? "&" : "?";
      return `${base}${sep}voice=${encodeURIComponent(this.settings.cloudVoice || "vi-VN-HoaiMyNeural")}&text=${encodeURIComponent(text.slice(0, 320))}`;
    }

    _buildGtxUrl(text) {
      return (
        "https://translate.googleapis.com/translate_tts?ie=UTF-8&tl=vi&client=tw-ob&q=" +
        encodeURIComponent(text.slice(0, 190))
      );
    }

    async _fetchAudioBlob(url, timeoutMs = 3500) {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), timeoutMs);
      try {
        const res = await fetch(url, { signal: controller.signal });
        if (!res.ok) throw new Error("HTTP " + res.status);
        const blob = await res.blob();
        if (!blob || blob.size < 200) throw new Error("Empty audio");
        return URL.createObjectURL(blob);
      } finally {
        clearTimeout(timer);
      }
    }

    _storeCache(cueId, blobUrl, source) {
      if (this.audioCache.has(cueId)) {
        try { URL.revokeObjectURL(this.audioCache.get(cueId).blobUrl); } catch (e) {}
      }
      this.audioCache.set(cueId, { blobUrl, source });
      this.cacheOrder.push(cueId);
      while (this.cacheOrder.length > this.MAX_CACHE) {
        const oldest = this.cacheOrder.shift();
        const entry = this.audioCache.get(oldest);
        if (entry && entry.blobUrl) {
          try { URL.revokeObjectURL(entry.blobUrl); } catch (e) {}
        }
        this.audioCache.delete(oldest);
      }
    }

    _prefetchCue(cue) {
      if (!cue || !cue.text || cue._needsTranslate) return;
      if (this.audioCache.has(cue.id) || this.pendingFetch.has(cue.id)) return;
      const mode = this.settings.ttsMode || "auto";
      if (mode === "webspeech") return;

      const cloudUrl = (mode === "cloud" || mode === "auto") ? this._buildCloudUrl(cue.text) : "";
      if (!cloudUrl) return;

      this.pendingFetch.add(cue.id);
      this._fetchAudioBlob(cloudUrl, 3600)
        .then((blobUrl) => {
          this._storeCache(cue.id, blobUrl, "cloud");
        })
        .catch(() => {})
        .finally(() => {
          this.pendingFetch.delete(cue.id);
        });
    }

    _prefetchAhead(nowMs) {
      if (!this.enabled || !this.cues.length) return;
      let count = 0;
      for (let i = 0; i < this.cues.length && count < 3; i++) {
        const c = this.cues[i];
        if (c.endMs > nowMs && !this.spokenCueIds.has(c.id)) {
          this._prefetchCue(c);
          count++;
        }
      }
    }

    _computeWindowMs(cue) {
      const idx = this.cues.indexOf(cue);
      if (idx >= 0 && idx + 1 < this.cues.length) {
        return Math.max(800, Math.min(7500, this.cues[idx + 1].startMs - cue.startMs - 50));
      }
      return Math.max(1200, Math.min(7500, cue.endMs - cue.startMs + 600));
    }

    _tick() {
      if (!this.cues.length) return;
      const nowMs = (this.video.currentTime || 0) * 1000;
      const cue = this.cues.find((c) => nowMs >= c.startMs - 80 && nowMs <= c.endMs + 140);

      if (cue) {
        if (this.activeCueId !== cue.id) {
          this.activeCueId = cue.id;
          if (this.cb.onCue) this.cb.onCue(cue.text);
          this._prefetchAhead(nowMs);
        }
        if (this.enabled && !this.video.paused && !this.spokenCueIds.has(cue.id) && !cue._needsTranslate) {
          this.spokenCueIds.add(cue.id);
          this._speakCue(cue);
        }
      } else {
        if (this.activeCueId !== null) {
          this.activeCueId = null;
          if (this.cb.onCue) this.cb.onCue("");
        }
        if (!this.isSpeaking) {
          this.rampVolume(this.settings.normalVolume, 260);
        }
      }
    }

    _playAudioSrc(src, cue, baseRate, onFail, onDone) {
      this.audioEl.onended = onDone;
      this.audioEl.onerror = onFail;
      this.audioEl.onloadedmetadata = () => {
        try {
          const winSec = this._computeWindowMs(cue) / 1000;
          const dur = this.audioEl.duration;
          let rate = Math.max(0.95, Math.min(1.42, baseRate));
          if (dur && isFinite(dur) && winSec > 0.5 && dur / rate > winSec) {
            rate = Math.min(1.42, Math.max(rate, dur / winSec));
          }
          this.audioEl.playbackRate = rate;
        } catch (e) {}
      };
      this.audioEl.src = src;
      this.audioEl.playbackRate = Math.max(0.95, Math.min(1.42, baseRate));
      const p = this.audioEl.play();
      if (p && typeof p.catch === "function") {
        p.catch((err) => {
          if (err && err.name === "NotAllowedError" && this.cb.onAudioBlocked) {
            this.cb.onAudioBlocked();
          }
          onFail();
        });
      }
    }

    _speakCue(cue) {
      const text = cue.text;
      if (!text) return;
      this.stopSpeech();
      this.isSpeaking = true;
      this.rampVolume(this.settings.duckVolume, 110);
      if (this.cb.onState) this.cb.onState(this.enabled, true);

      const done = () => {
        this.isSpeaking = false;
        this.rampVolume(this.settings.normalVolume, 260);
        if (this.cb.onState) this.cb.onState(this.enabled, false);
      };

      const mode = this.settings.ttsMode || "auto";
      const baseRate = Number(this.settings.voiceRate || 1.20);

      // 0. Instant 0ms playback from 3-cue lookahead Blob URL cache!
      const cached = this.audioCache.get(cue.id);
      if (cached && cached.blobUrl) {
        this._playAudioSrc(
          cached.blobUrl,
          cue,
          baseRate,
          () => this._speakFallback(cue, baseRate, done),
          done
        );
        return;
      }

      // 1. Live Cloud Neural TTS (Hoài My / Nam Minh — crisp Vietnamese voiceover)
      if ((mode === "cloud" || mode === "auto") && this.settings.cloudTtsUrl) {
        const cloudUrl = this._buildCloudUrl(text);
        this._fetchAudioBlob(cloudUrl, 3500)
          .then((blobUrl) => {
            if (!this.isSpeaking || this.activeCueId !== cue.id) {
              try { URL.revokeObjectURL(blobUrl); } catch (e) {}
              return;
            }
            this._storeCache(cue.id, blobUrl, "cloud");
            this._playAudioSrc(
              blobUrl,
              cue,
              baseRate,
              () => this._speakFallback(cue, baseRate, done),
              done
            );
          })
          .catch(() => {
            if (this.isSpeaking) this._speakFallback(cue, baseRate, done);
          });
        return;
      }

      // 2. Web Speech API / Google TTS fallback
      this._speakFallback(cue, baseRate, done);
    }

    _speakFallback(cue, baseRate, done) {
      const mode = this.settings.ttsMode || "auto";
      // STRICT: NEVER use speechSynthesis unless a verified Vietnamese (vi-VN) voice exists!
      // Otherwise an English TV voice reads Vietnamese text out loud in English!
      if ((mode === "webspeech" || mode === "auto") && "speechSynthesis" in window && this.speechVoice !== null) {
        try {
          const utter = new SpeechSynthesisUtterance(cue.text);
          utter.lang = "vi-VN";
          utter.voice = this.speechVoice;
          utter.rate = Math.max(0.95, Math.min(1.42, baseRate));
          utter.volume = 1.0;
          utter.onend = done;
          utter.onerror = () => this._speakGtxAudio(cue, baseRate, done);
          window.speechSynthesis.speak(utter);
          return;
        } catch (e) {}
      }
      this._speakGtxAudio(cue, baseRate, done);
    }

    _speakGtxAudio(cue, baseRate, done) {
      const url = this._buildGtxUrl(cue.text);
      this._playAudioSrc(url, cue, Math.max(1.12, baseRate), done, done);
    }
  }

  window.VieDubEngine = DubEngine;
})(window);
