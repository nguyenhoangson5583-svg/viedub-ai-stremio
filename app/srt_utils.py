from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable


@dataclass
class SubtitleCue:
    index: int
    start_ms: int
    end_ms: int
    text: str

    @property
    def duration_ms(self) -> int:
        return max(150, self.end_ms - self.start_ms)


_TIME_RE = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
)
_TAG_RE = re.compile(r"<[^>]+>|\{\\[^}]+\}")
_BRACKET_SFX_RE = re.compile(
    r"\[[^\]]{1,55}\]|\((?:music|sfx|sigh|sighs|laugh|laughs|applause|groan|groans|panting|whisper|whispering|crying|shouting|gasps|gasp|clears throat|grunts|screams|cheering|door|phone|gunshot|explosion|tiếng|nhạc)[^)]*\)",
    re.IGNORECASE,
)
_AD_WATERMARK_RE = re.compile(
    r"(?:"
    r"opensubtitles\.org|subscene\.com|phudeviet|subviet|pdv\s*team|yify|addic7ed|"
    r"support\s+us\s+and\s+become\s+vip|advertise\s+your\s+product|"
    r"phụ\s*đề\s*(?:được\s*)?(?:dịch|thực\s*hiện|biên\s*tập)\s*bởi|"
    r"(?:nguồn|dịch\s*giả|biên\s*dịch)\s*:|"
    r"translated\s+by|synced\s+(?:and\s+corrected\s+)?by|ripped\s+by|"
    r"https?://\S+|www\.\S+"
    r")",
    re.IGNORECASE,
)
_WHITESPACE_RE = re.compile(r"\s+")


def _to_ms(h: str, m: str, s: str, ms: str) -> int:
    ms_val = int(ms.ljust(3, "0")[:3])
    return ((int(h) * 3600) + (int(m) * 60) + int(s)) * 1000 + ms_val


def clean_subtitle_text(text: str) -> str:
    """Clean SRT markup, SFX tags, ads, and vowel-dragging ellipses for crisp spoken narration."""
    text = _TAG_RE.sub(" ", text)
    text = _BRACKET_SFX_RE.sub(" ", text)
    text = text.replace("\ufeff", "").replace("\r", " ").replace("\n", " ")
    if _AD_WATERMARK_RE.search(text):
        return ""

    # Remove music symbols & speaker dashes
    text = text.replace("♪", " ").replace("♫", " ")
    text = re.sub(r"^\s*[-–—]+\s*", "", text)
    text = re.sub(r"\s+[-–—]+\s+", ". ", text)

    # Critical for crisp speech: ellipses ("..." / "…") make neural TTS drag out vowels unnaturally!
    text = re.sub(r"\s*(?:\.{2,}|…+)\s*$", ".", text)
    text = re.sub(r"\s*(?:\.{2,}|…+)\s*", ", ", text)

    # Collapse repeated exclamation/question marks and stutters like "I-I-I" or "ơ-ơ"
    text = re.sub(r"([!?]){2,}", r"\1", text)
    text = re.sub(r"\b([A-Za-zÀ-ỹ]{1,2})-\1(?:-\1)*\b", r"\1", text, flags=re.IGNORECASE)

    text = _WHITESPACE_RE.sub(" ", text).strip(" ,;:-–—")
    if not text or not any(ch.isalnum() for ch in text):
        return ""
    return text


def parse_srt(content: str) -> list[SubtitleCue]:
    """
    Parse SRT or WEBVTT content into crisp, non-overlapping SubtitleCue objects.
    Handles malformed double-CRLF (`\\r\\r\\n` -> `\\n\\n`) files from OpenSubtitles v3 where
    every line is separated by a blank line!
    """
    content = content.replace("\r\r\n", "\n").replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    if content.startswith("WEBVTT"):
        parts = content.split("\n\n", 1)
        content = parts[1] if len(parts) > 1 else ""

    matches = list(_TIME_RE.finditer(content))
    cues: list[SubtitleCue] = []
    idx = 1

    for i, match in enumerate(matches):
        start_ms = _to_ms(*match.groups()[:4])
        end_ms = _to_ms(*match.groups()[4:])
        if end_ms <= start_ms:
            end_ms = start_ms + 1400
        if end_ms - start_ms > 7500:
            end_ms = start_ms + 7500

        text_start = match.end()
        if i + 1 < len(matches):
            # Take text up to the next timestamp line, stripping the next cue's trailing numeric index
            raw_chunk = content[text_start : matches[i + 1].start()]
            chunk_lines = [l.strip() for l in raw_chunk.split("\n") if l.strip()]
            if chunk_lines and chunk_lines[-1].isdigit():
                chunk_lines = chunk_lines[:-1]
        else:
            raw_chunk = content[text_start:]
            chunk_lines = [l.strip() for l in raw_chunk.split("\n") if l.strip()]

        raw_text = " ".join(chunk_lines)
        text = clean_subtitle_text(raw_text)
        if not text:
            continue

        cues.append(SubtitleCue(index=idx, start_ms=start_ms, end_ms=end_ms, text=text))
        idx += 1

    return normalize_cues(cues)


def normalize_cues(cues: list[SubtitleCue]) -> list[SubtitleCue]:
    """
    Deduplicate identical consecutive cues WITHOUT merging separate character lines into long run-ons,
    keeping every spoken line punchy, decisive, and locked to each character's lip timing.
    """
    if not cues:
        return []
    cues.sort(key=lambda c: (c.start_ms, c.end_ms))
    out: list[SubtitleCue] = []

    for cue in cues:
        if not out:
            out.append(cue)
            continue
        prev = out[-1]
        if cue.text.lower() == prev.text.lower() and cue.start_ms - prev.end_ms <= 600:
            prev.end_ms = min(prev.start_ms + 7500, max(prev.end_ms, cue.end_ms))
            continue
        # Only merge tiny 1-2 word continuation fragments split across <80ms gap
        if (
            0 <= (cue.start_ms - prev.end_ms) <= 80
            and prev.text[-1:] not in ".!?:"
            and len(prev.text) < 28
            and len(cue.text) < 42
            and (cue.end_ms - prev.start_ms) <= 3800
        ):
            prev.text = f"{prev.text} {cue.text}"
            prev.end_ms = cue.end_ms
            continue

        if cue.start_ms < prev.end_ms:
            prev.end_ms = max(prev.start_ms + 220, cue.start_ms - 50)
        out.append(cue)

    for i, cue in enumerate(out, start=1):
        cue.index = i
    return out


def _ms_to_srt_time(ms: int) -> str:
    ms = max(0, ms)
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, millis = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{millis:03d}"


def format_srt(cues: Iterable[SubtitleCue]) -> str:
    lines: list[str] = []
    for i, cue in enumerate(cues, start=1):
        lines.append(str(i))
        lines.append(f"{_ms_to_srt_time(cue.start_ms)} --> {_ms_to_srt_time(cue.end_ms)}")
        lines.append(cue.text)
        lines.append("")
    return "\n".join(lines)
