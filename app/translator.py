from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import httpx

from app.config import CACHE_DIR, settings
from app.srt_utils import SubtitleCue


def translation_cache_path(key: str) -> Path:
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()
    return CACHE_DIR / "subs" / f"tr_{digest}.json"


async def _translate_batch_gemini(texts: list[str], api_key: str) -> list[str] | None:
    """Translate a batch of movie dialogue lines using Gemini with cinema-subtitle accuracy."""
    prompt = (
        "Bạn là biên dịch viên phim chuyên nghiệp cho kênh thuyết minh tiếng Việt.\n"
        "Hãy dịch mảng JSON lời thoại sau sang tiếng Việt tự nhiên, sát nghĩa, đúng ngữ cảnh phim, "
        "xưng hô nhất quán, ngắn gọn để người đọc thuyết minh khớp thời gian nhân vật nói.\n"
        "Chỉ trả về DUY NHẤT một mảng JSON các chuỗi đã dịch cùng số lượng phần tử, không thêm giải thích.\n\n"
        f"{json.dumps(texts, ensure_ascii=False)}"
    )
    endpoint = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{settings.gemini_model}:generateContent?key={api_key}"
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.25, "responseMimeType": "application/json"},
    }
    try:
        async with httpx.AsyncClient(timeout=25.0) as client:
            resp = await client.post(endpoint, json=payload)
            if resp.status_code != 200:
                return None
            data = resp.json()
            raw = data["candidates"][0]["content"]["parts"][0]["text"]
            translated = json.loads(raw)
            if isinstance(translated, list) and len(translated) == len(texts):
                return [str(x).strip() for x in translated]
    except Exception:
        return None
    return None


async def _translate_single_gtx(client: httpx.AsyncClient, text: str) -> str:
    """Zero-config free Google Translate GTX fallback."""
    try:
        resp = await client.get(
            "https://translate.googleapis.com/translate_a/single",
            params={"client": "gtx", "sl": "auto", "tl": "vi", "dt": "t", "q": text},
        )
        if resp.status_code == 200:
            data = resp.json()
            translated = "".join(part[0] for part in data[0] if part and part[0])
            return translated.strip() or text
    except Exception:
        pass
    return text


async def _translate_batch_gtx(texts: list[str]) -> list[str]:
    """Batch lines using delimiter to stay fast and respect rate limits."""
    if not texts:
        return []
    delimiter = "\n[[|]]\n"
    joined = delimiter.join(texts)
    async with httpx.AsyncClient(timeout=15.0) as client:
        if len(joined) <= 3500:
            try:
                resp = await client.get(
                    "https://translate.googleapis.com/translate_a/single",
                    params={"client": "gtx", "sl": "auto", "tl": "vi", "dt": "t", "q": joined},
                )
                if resp.status_code == 200:
                    data = resp.json()
                    full = "".join(part[0] for part in data[0] if part and part[0])
                    parts = [p.strip() for p in full.split("[[|]]")]
                    if len(parts) == len(texts):
                        return parts
            except Exception:
                pass

        sem = asyncio.Semaphore(5)

        async def _one(line: str) -> str:
            async with sem:
                return await _translate_single_gtx(client, line)

        return await asyncio.gather(*(_one(t) for t in texts))


async def translate_text_batch(
    texts: list[str],
    gemini_api_key: str | None = None,
) -> list[str]:
    """Translate a small batch of dialogue lines rapidly (used for real-time streaming startup)."""
    if not texts:
        return []
    key = (gemini_api_key or settings.gemini_api_key or "").strip()
    if key:
        res = await _translate_batch_gemini(texts, key)
        if res:
            return res
    return await _translate_batch_gtx(texts)


async def translate_cues_to_vietnamese(
    cues: list[SubtitleCue],
    cache_key: str,
    gemini_api_key: str | None = None,
) -> list[SubtitleCue]:
    """Translate SubtitleCues into natural Vietnamese, caching result on disk."""
    cache_file = translation_cache_path(f"{cache_key}:{len(cues)}")
    if cache_file.exists():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            if len(cached) == len(cues):
                return [
                    SubtitleCue(index=c.index, start_ms=c.start_ms, end_ms=c.end_ms, text=t)
                    for c, t in zip(cues, cached)
                ]
        except Exception:
            pass

    key = (gemini_api_key or settings.gemini_api_key or "").strip()
    texts = [c.text for c in cues]
    translated_all: list[str] = []

    batch_size = 40 if key else 22
    for i in range(0, len(texts), batch_size):
        chunk = texts[i : i + batch_size]
        translated_all.extend(await translate_text_batch(chunk, gemini_api_key=key))

    try:
        cache_file.write_text(json.dumps(translated_all, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass

    return [
        SubtitleCue(index=c.index, start_ms=c.start_ms, end_ms=c.end_ms, text=t)
        for c, t in zip(cues, translated_all)
    ]
