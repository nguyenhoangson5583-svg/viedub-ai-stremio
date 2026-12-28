from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from pathlib import Path

import httpx

from app.config import CACHE_DIR, settings
from app.srt_utils import SubtitleCue, parse_srt

_VI_DIACRITICS = set("ăâđêôơưĂÂĐÊÔƠƯáàảãạấầẩẫậắằẳẵặéèẻẽẹếềểễệíìỉĩịóòỏõọốồổỗộớờởỡợúùủũụứừửữựýỳỷỹỵ")
_SUB_HTTP: httpx.AsyncClient | None = None
_MEM_SUB_CACHE: dict[str, "SubtitleResult"] = {}


@dataclass
class SubtitleResult:
    lang: str
    source_url: str
    cues: list[SubtitleCue]
    is_vietnamese: bool


def _client() -> httpx.AsyncClient:
    global _SUB_HTTP
    if _SUB_HTTP is None or _SUB_HTTP.is_closed:
        _SUB_HTTP = httpx.AsyncClient(
            timeout=6.0,
            follow_redirects=True,
            limits=httpx.Limits(max_keepalive_connections=12, max_connections=24),
            headers={"User-Agent": "VieDubAI-Stremio/3.0"},
        )
    return _SUB_HTTP


def _cache_path(key: str) -> Path:
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()
    return CACHE_DIR / "subs" / f"{digest}.srt"


def _is_vi_lang(lang: str) -> bool:
    lang = lang.lower().strip()
    return lang in {"vie", "vi", "vn", "vietnamese", "pob-vi"} or lang.startswith("vi-")


def _is_en_lang(lang: str) -> bool:
    lang = lang.lower().strip()
    return lang in {"eng", "en", "english"} or lang.startswith("en-")


def _has_real_vietnamese(cues: list[SubtitleCue]) -> bool:
    sample = " ".join(c.text for c in cues[:30])
    return sum(1 for ch in sample if ch in _VI_DIACRITICS) >= 8


async def fetch_subtitle_text(url: str) -> str:
    path = _cache_path(url)
    if path.exists() and path.stat().st_size > 40:
        return path.read_text(encoding="utf-8", errors="ignore")

    resp = await _client().get(url)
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
    Parallel fetch + quality scoring across OpenSubtitles v3 candidates.
    - Instant 0ms return from memory cache if already prewarmed during /stream/...
    - Avoids 15-line 'Forced' partial subs when a complete 1,000-line dialogue SRT exists!
    - Strongly prefers complete human-translated Vietnamese subtitles over machine translation.
    """
    mem_key = f"{media_type}:{video_id}"
    if mem_key in _MEM_SUB_CACHE:
        return _MEM_SUB_CACHE[mem_key]

    url = f"{settings.opensubtitles_addon}/subtitles/{media_type}/{video_id}.json"
    try:
        resp = await _client().get(url)
        if resp.status_code != 200:
            return None
        data = resp.json()
    except Exception:
        return None

    subs = data.get("subtitles") or []
    if not subs:
        return None

    vi_subs = [s for s in subs if _is_vi_lang(str(s.get("lang", "")))]
    en_subs = [s for s in subs if _is_en_lang(str(s.get("lang", "")))]
    other_subs = [s for s in subs if s not in vi_subs and s not in en_subs]

    shortlist = vi_subs[:4] + en_subs[:3] + other_subs[:1]

    async def _load_candidate(sub: dict) -> SubtitleResult | None:
        sub_url = sub.get("url")
        lang = str(sub.get("lang", "unknown"))
        if not sub_url:
            return None
        try:
            text = await asyncio.wait_for(fetch_subtitle_text(sub_url), timeout=4.5)
            cues = parse_srt(text)
            if len(cues) < 5:
                return None
            is_vi = _is_vi_lang(lang) and _has_real_vietnamese(cues)
            return SubtitleResult(
                lang=lang,
                source_url=sub_url,
                cues=cues,
                is_vietnamese=is_vi,
            )
        except Exception:
            return None

    loaded = [r for r in await asyncio.gather(*(_load_candidate(s) for s in shortlist)) if r is not None]
    if not loaded:
        return None

    max_cues = max(len(r.cues) for r in loaded)

    def _score(r: SubtitleResult) -> float:
        n = len(r.cues)
        # Reject partial/forced-only track (<25% of full dialogue count) if full track exists
        completeness = n / max(1, max_cues)
        if max_cues >= 120 and completeness < 0.25:
            return -1000.0 + n
        span_min = (r.cues[-1].end_ms - r.cues[0].start_ms) / 60_000.0
        score = completeness * 300.0 + min(180.0, span_min * 1.5)
        if r.is_vietnamese:
            score += 450.0  # Human Vietnamese translation beats machine translation
        elif _is_en_lang(r.lang):
            score += 120.0
        return score

    best = max(loaded, key=_score)
    if len(_MEM_SUB_CACHE) > 60:
        _MEM_SUB_CACHE.clear()
    _MEM_SUB_CACHE[mem_key] = best
    return best
