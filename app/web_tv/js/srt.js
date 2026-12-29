(function (window) {
  "use strict";

  const TIME_RE_G = /(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})/g;
  const TAG_RE = /<[^>]+>|\{\\[^}]+\}/g;
  const SFX_RE = /\[[^\]]{1,45}\]|\((?:music|sfx|sighs|laughs|applause|groans|panting|whispering|crying|shouting|cheering|snoring|coughing|screams|grunts)[^)]*\)/gi;
  const AD_LINE_RE = /(opensubtitles|subscene|yify|subdl|addic7ed|podnapisi|titlovi|www\.|https?:\/\/|encoded\s+by|synced\s+by|corrected\s+by|subtitle\s+by|translated\s+by|ripped\s+by|support\s+us\s+and\s+become\s+vip)/i;

  function toMs(h, m, s, ms) {
    const padded = (String(ms) + "000").slice(0, 3);
    return (Number(h) * 3600 + Number(m) * 60 + Number(s)) * 1000 + Number(padded);
  }

  function cleanText(text) {
    let out = String(text || "")
      .replace(/\ufeff/g, "")
      .replace(TAG_RE, "")
      .replace(SFX_RE, "")
      .replace(/\r|\n/g, " ")
      .replace(/^\s*-\s*/, "")
      .replace(/\s+-\s+/g, ", ")
      // Strip vowel-dragging ellipses for crisp, decisive Vietnamese narration
      .replace(/\s*(?:\.{2,}|…+)\s*$/g, ".")
      .replace(/\s*(?:\.{2,}|…+)\s*/g, ", ")
      .replace(/[♪♫#*_~`]/g, " ")
      .replace(/\s+([,.;!?])/g, "$1")
      .replace(/\s+/g, " ")
      .replace(/^[\s,;\-–—]+|[\s,;\-–—]+$/g, "");
    return out;
  }

  /**
   * Robust SRT/WebVTT parser scanning directly by timestamp regex so OpenSubtitles v3
   * files with double-CRLF (\r\r\n) or irregular blank lines parse 100% of cues!
   */
  function parseSrt(content) {
    let text = String(content || "")
      .replace(/\ufeff/g, "")
      .replace(/\r\r\n/g, "\n")
      .replace(/\r\n/g, "\n")
      .replace(/\r/g, "\n");

    const matches = [];
    TIME_RE_G.lastIndex = 0;
    let m;
    while ((m = TIME_RE_G.exec(text)) !== null) {
      matches.push({
        startIdx: m.index,
        endIdx: TIME_RE_G.lastIndex,
        startMs: toMs(m[1], m[2], m[3], m[4]),
        endMs: toMs(m[5], m[6], m[7], m[8]),
      });
    }

    const cues = [];
    for (let i = 0; i < matches.length; i++) {
      const cur = matches[i];
      const nextStart = i + 1 < matches.length ? matches[i + 1].startIdx : text.length;
      let rawBody = text.slice(cur.endIdx, nextStart);

      // Strip trailing WebVTT cue settings on the timestamp line (e.g., align:start position:0%)
      const firstNl = rawBody.indexOf("\n");
      if (firstNl !== -1) {
        const firstLine = rawBody.slice(0, firstNl);
        if (/^(?:align|position|size|line|vertical):/i.test(firstLine.trim()) || firstLine.trim() === "") {
          rawBody = rawBody.slice(firstNl + 1);
        }
      }

      // Drop trailing numeric cue index belonging to the NEXT subtitle block
      const rawLines = rawBody.split("\n");
      while (rawLines.length && rawLines[rawLines.length - 1].trim() === "") rawLines.pop();
      if (rawLines.length > 1 && /^\d{1,6}$/.test(rawLines[rawLines.length - 1].trim())) {
        rawLines.pop();
      }
      while (rawLines.length && rawLines[rawLines.length - 1].trim() === "") rawLines.pop();

      const filteredLines = rawLines
        .map((l) => l.trim())
        .filter((l) => l && !AD_LINE_RE.test(l));
      if (!filteredLines.length) continue;

      const cleaned = cleanText(filteredLines.join(" "));
      if (!cleaned || /^[.,!?\-\s]+$/.test(cleaned)) continue;
      if (cleaned.length <= 1 && !/[a-zA-Z0-9\u00C0-\u1EF9]/.test(cleaned)) continue;

      let endMs = cur.endMs;
      if (endMs <= cur.startMs) endMs = cur.startMs + 1400;

      cues.push({
        id: cues.length + 1,
        startMs: cur.startMs,
        endMs,
        text: cleaned,
      });
    }

    // Sort & prevent overlapping timestamps
    cues.sort((a, b) => a.startMs - b.startMs);
    for (let i = 1; i < cues.length; i++) {
      if (cues[i].startMs < cues[i - 1].endMs) {
        cues[i - 1].endMs = Math.max(cues[i - 1].startMs + 250, cues[i].startMs - 50);
      }
    }
    for (let i = 0; i < cues.length; i++) cues[i].id = i + 1;
    return cues;
  }

  window.VieDubSrt = { parseSrt, cleanText };
})(window);
