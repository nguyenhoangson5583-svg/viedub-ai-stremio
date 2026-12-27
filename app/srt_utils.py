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
        return max(100, self.end_ms - self.start_ms)


_TIME_RE = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
)
_TAG_RE = re.compile(r"<[^>]+>|\{\\[^}]+\}")
_BRACKET_SFX_RE = re.compile(r"\[[^\]]{1,40}\]|\((?:music|sfx|sighs|laughs|applause|groans|panting|whispering|crying|shouting)[^)]*\)", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")


def _to_ms(h: str, m: str, s: str, ms: str) -> int:
    ms_val = int(ms.ljust(3, "0")[:3])
    return ((int(h) * 3600) + (int(m) * 60) + int(s)) * 1000 + ms_val


def clean_subtitle_text(text: str) -> str:
    text = _TAG_RE.sub("", text)
    text = _BRACKET_SFX_RE.sub("", text)
    text = text.replace("\ufeff", "").replace("\r", " ").replace("\n", " ")
    # Remove speaker-dash artifacts like "- Xin chào - Chào bạn"
    text = re.sub(r"^\s*-\s*", "", text)
    text = re.sub(r"\s+-\s+", ", ", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    # Skip pure music notes
    if not text or set(text) <= {"♪", "♫", "-", ".", ",", "!", "?", " "}:
        return ""
    return text


def parse_srt(content: str) -> list[SubtitleCue]:
    """Parse SRT or WEBVTT content into clean SubtitleCue objects."""
    content = content.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    if content.startswith("WEBVTT"):
        parts = content.split("\n\n", 1)
        content = parts[1] if len(parts) > 1 else ""

    blocks = re.split(r"\n{2,}", content.strip())
    cues: list[SubtitleCue] = []
    idx = 1

    for block in blocks:
        lines = [line.strip() for line in block.split("\n") if line.strip()]
        if not lines:
            continue
        time_line_idx = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if time_line_idx is None:
            continue
        match = _TIME_RE.search(lines[time_line_idx])
        if not match:
            continue
        start_ms = _to_ms(*match.groups()[:4])
        end_ms = _to_ms(*match.groups()[4:])
        if end_ms <= start_ms:
            end_ms = start_ms + 1200

        raw_text = " ".join(lines[time_line_idx + 1 :])
        text = clean_subtitle_text(raw_text)
        if not text:
            continue

        cues.append(SubtitleCue(index=idx, start_ms=start_ms, end_ms=end_ms, text=text))
        idx += 1

    return merge_close_cues(cues)


def merge_close_cues(cues: list[SubtitleCue], max_gap_ms: int = 120, max_duration_ms: int = 8500) -> list[SubtitleCue]:
    """Merge identical or very tight duplicate cues to keep AI narration smooth."""
    if not cues:
        return []
    merged: list[SubtitleCue] = []
    for cue in cues:
        if not merged:
            merged.append(cue)
            continue
        prev = merged[-1]
        if cue.text.lower() == prev.text.lower() and cue.start_ms - prev.end_ms <= 500:
            prev.end_ms = max(prev.end_ms, cue.end_ms)
            continue
        if (
            cue.start_ms - prev.end_ms <= max_gap_ms
            and prev.text[-1:] not in ".!?…"
            and (cue.end_ms - prev.start_ms) <= max_duration_ms
            and len(prev.text) + len(cue.text) < 140
        ):
            prev.text = f"{prev.text} {cue.text}"
            prev.end_ms = cue.end_ms
            continue
        # Ensure no negative overlap
        if cue.start_ms < prev.end_ms:
            prev.end_ms = max(prev.start_ms + 250, cue.start_ms - 40)
        merged.append(cue)

    for i, cue in enumerate(merged, start=1):
        cue.index = i
    return merged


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
