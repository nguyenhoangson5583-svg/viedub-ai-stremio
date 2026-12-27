from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass

from app.config import find_ffprobe

# Regex matching Vietnamese dubbed / voiceover tags in filenames and stream titles
_VI_DUB_PATTERNS = re.compile(
    r"(?:"
    r"thuy[eế]t\s*minh|"
    r"l[oồ]ng\s*ti[eế]ng|"
    r"\b(?:tm|lt)\b|"
    r"vietsub\s*\+\s*tm|"
    r"\bvie(?:tnamese)?[\s._-]*(?:dub|audio|voice)\b|"
    r"\bvn[\s._-]*(?:dub|audio)\b|"
    r"dual[\s._-]*audio[^\n|]{0,20}\bvie\b|"
    r"🇻🇳\s*(?:thuyết|lồng|audio|dub)"
    r")",
    re.IGNORECASE,
)

# Phrases that mention "vietsub only" without dubbing
_VIETSUB_ONLY_PATTERNS = re.compile(
    r"\bvietsub\b(?!\s*\+\s*(?:tm|thuy[eế]t|l[oồ]ng))",
    re.IGNORECASE,
)


@dataclass
class DubDetectionResult:
    has_vietnamese_dub: bool
    confidence: str  # "high" | "medium" | "low"
    reason: str
    detected_languages: list[str]


def detect_dub_from_metadata(title: str = "", name: str = "", filename: str = "") -> DubDetectionResult:
    """Inspect Stremio stream metadata to verify if Vietnamese thuyết minh/lồng tiếng already exists."""
    combined = " | ".join(part for part in (name, title, filename) if part)
    match = _VI_DUB_PATTERNS.search(combined)
    if match:
        return DubDetectionResult(
            has_vietnamese_dub=True,
            confidence="high",
            reason=f"Phát hiện nhãn thuyết minh/lồng tiếng gốc: '{match.group(0)}'",
            detected_languages=["vie"],
        )

    if _VIETSUB_ONLY_PATTERNS.search(combined):
        return DubDetectionResult(
            has_vietnamese_dub=False,
            confidence="high",
            reason="Chỉ có phụ đề Vietsub, chưa có âm thanh thuyết minh tiếng Việt",
            detected_languages=["vi-sub"],
        )

    return DubDetectionResult(
        has_vietnamese_dub=False,
        confidence="medium",
        reason="Không phát hiện kênh thuyết minh tiếng Việt trong thông tin nguồn phim",
        detected_languages=[],
    )


async def probe_audio_tracks(stream_url: str, timeout_sec: float = 12.0) -> DubDetectionResult | None:
    """Use ffprobe (when installed) to check actual audio track languages inside a direct HTTP video URL."""
    ffprobe = find_ffprobe()
    if not ffprobe or not stream_url.startswith(("http://", "https://")):
        return None

    cmd = [
        ffprobe,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_streams",
        "-select_streams",
        "a",
        stream_url,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        if proc.returncode != 0 or not stdout:
            return None
        data = json.loads(stdout.decode("utf-8", errors="ignore"))
        streams = data.get("streams", [])
        langs: list[str] = []
        has_vie = False
        for s in streams:
            tags = s.get("tags") or {}
            lang = str(tags.get("language", "")).lower()
            title = str(tags.get("title", "")).lower()
            if lang:
                langs.append(lang)
            if lang in {"vie", "vi", "vn", "viet"} or "vietnamese" in title or "thuyet minh" in title or "thuyết minh" in title:
                has_vie = True

        if has_vie:
            return DubDetectionResult(
                has_vietnamese_dub=True,
                confidence="high",
                reason="Đã kiểm chứng trực tiếp tệp video có sẵn audio tiếng Việt",
                detected_languages=langs or ["vie"],
            )
        if streams:
            return DubDetectionResult(
                has_vietnamese_dub=False,
                confidence="high",
                reason=f"Đã kiểm chứng trực tiếp tệp video không có audio tiếng Việt (chỉ có: {', '.join(langs) or 'không rõ'})",
                detected_languages=langs,
            )
    except Exception:
        return None
    return None
