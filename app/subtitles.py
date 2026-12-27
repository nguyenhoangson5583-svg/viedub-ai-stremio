from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

import httpx

from app.config import CACHE_DIR, settings
from app.srt_utils import SubtitleCue, parse_srt


@dataclass
class SubtitleResult:
    lang: str
    source_url: str
    cues: list[SubtitleCue]
    is_vietnamese: bool


def _cache_path(key: str) -> Path:
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()
    return CACHE_DIR / "subs" / f"{digest}.srt"


def _is_vi_lang(lang: str) -> bool:
    lang = lang.lower().strip()
    return lang in {"vie", "vi", "vn", "vietnamese", "pob-vi"} or lang.startswith("vi-")


def _is_en_lang(lang: str) -> bool:
    lang = lang.lower().strip()
    return lang in {"eng", "en", "english"} or lang.startswith("en-")


async def fetch_subtitle_text(url: str) -> str:
    path = _cache_path(url)
    if path.exists() and path.stat().st_size > 20:
        return path.read_text(encoding="utf-8", errors="ignore")

    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        resp = await client.get(url, headers={"User-Agent": "VieDubAI-Stremio/1.0"})
        resp.raise_for_status()
        raw = resp.content
        for enc in ("utf-8-sig", "utf-8", "cp1258", "cp1252", "latin-1"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            text = raw.decode("utf-8", errors="ignore")

    path.write_text(text, encoding="utf-8")
    return text


async def resolve_best_subtitle(media_type: str, video_id: str) -> SubtitleResult | None:
    """
    Fetch best subtitle from Stremio OpenSubtitles v3 addon.
    Priority: Vietnamese subtitle (ready for direct AI narration) -> English subtitle (auto-translate).
    """
    url = f"{settings.opensubtitles_addon}/subtitles/{media_type}/{video_id}.json"
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        resp = await client.get(url, headers={"User-Agent": "VieDubAI-Stremio/1.0"})
        if resp.status_code != 200:
            return None
        data = resp.json()

    subs = data.get("subtitles") or []
    if not subs:
        return None

    vi_subs = [s for s in subs if _is_vi_lang(str(s.get("lang", "")))]
    en_subs = [s for s in subs if _is_en_lang(str(s.get("lang", "")))]

    candidates = vi_subs[:3] + en_subs[:3] + subs[:2]
    for sub in candidates:
        sub_url = sub.get("url")
        lang = str(sub.get("lang", "unknown"))
        if not sub_url:
            continue
        try:
            text = await fetch_subtitle_text(sub_url)
            cues = parse_srt(text)
            if len(cues) >= 5:
                return SubtitleResult(
                    lang=lang,
                    source_url=sub_url,
                    cues=cues,
                    is_vietnamese=_is_vi_lang(lang),
                )
        except Exception:
            continue

    return None
