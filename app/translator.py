from __future__ import annotations

import asyncio
import hashlib
import json
import re
from pathlib import Path

import httpx

from app.config import CACHE_DIR, settings
from app.srt_utils import SubtitleCue

_TR_HTTP: httpx.AsyncClient | None = None
_MARKER_RE = re.compile(r"^\s*\[?\s*\d+\s*\]?[\s.:)-]*")

# Spoken Vietnamese polish rules so TTS reads naturally, decisively, and idiomatically
_SPOKEN_SUBS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\bMr\.?\s+", re.IGNORECASE), "Ông "),
    (re.compile(r"\bMrs\.?\s+", re.IGNORECASE), "Bà "),
    (re.compile(r"\bMs\.?\s+", re.IGNORECASE), "Cô "),
    (re.compile(r"\bDr\.?\s+", re.IGNORECASE), "Tiến sĩ "),
    (re.compile(r"\bProf\.?\s+", re.IGNORECASE), "Giáo sư "),
    (re.compile(r"\b(?:O\.?K\.?|Okay)\b", re.IGNORECASE), "Được rồi"),
    (re.compile(r"\s*(?:\.{2,}|…+)\s*"), ", "),
]


def _client() -> httpx.AsyncClient:
    global _TR_HTTP
    if _TR_HTTP is None or _TR_HTTP.is_closed:
        _TR_HTTP = httpx.AsyncClient(
            timeout=14.0,
            follow_redirects=True,
            limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
            headers={"User-Agent": "Mozilla/5.0"},
        )
    return _TR_HTTP


def translation_cache_path(key: str) -> Path:
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()
    return CACHE_DIR / "subs" / f"tr3_{digest}.json"


def polish_spoken_vietnamese(text: str) -> str:
    """Clean machine-translation quirks so spoken Vietnamese voiceover is crisp and natural."""
    out = text.replace("\n", " ").strip()
    for pat, repl in _SPOKEN_SUBS:
        out = pat.sub(repl, out)
    out = re.sub(r"\s+([,.;!?])", r"\1", out)
    out = re.sub(r",\s*$", ".", out)
    out = re.sub(r"\s+", " ", out).strip(" ,;-")
    return out


async def _translate_batch_gemini(
    texts: list[str],
    api_key: str,
    context_before: list[str] | None = None,
) -> list[str] | None:
    """Context-aware cinema voiceover translation via Gemini."""
    ctx_block = ""
    if context_before:
        ctx_block = (
            "Ngữ cảnh vài câu thoại ngay trước đó (chỉ để tham khảo xưng hô, KHÔNG dịch lại):\n"
            f"{json.dumps(context_before[-4:], ensure_ascii=False)}\n\n"
        )
    prompt = (
        "Bạn là biên dịch viên thuyết minh phim chiếu rạp Việt Nam chuyên nghiệp.\n"
        "Yêu cầu bắt buộc:\n"
        "1. Dịch sát nghĩa gốc 100% theo đúng ngữ cảnh cảnh phim và cảm xúc nhân vật.\n"
        "2. Câu văn tiếng Việt tự nhiên, dứt khoát, ngắn gọn vừa khít thời lượng khẩu hình nhân vật nói (không dịch rườm rà kéo dài, không dùng dấu ba chấm '...').\n"
        "3. Xưng hô (anh/em, tôi/cậu, ông/bà, ngài, mày/tao...) nhất quán theo tình huống hội thoại.\n"
        "4. Trả về DUY NHẤT mảng JSON các chuỗi tiếng Việt có CÙNG SỐ PHẦN TỬ với mảng đầu vào.\n\n"
        f"{ctx_block}"
        f"Mảng lời thoại cần dịch:\n{json.dumps(texts, ensure_ascii=False)}"
    )
    endpoint = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{settings.gemini_model}:generateContent?key={api_key}"
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
    }
    try:
        resp = await _client().post(endpoint, json=payload, timeout=20.0)
        if resp.status_code != 200:
            return None
        data = resp.json()
        raw = data["candidates"][0]["content"]["parts"][0]["text"]
        translated = json.loads(raw)
        if isinstance(translated, list) and len(translated) == len(texts):
            return [polish_spoken_vietnamese(str(x)) or orig for x, orig in zip(translated, texts)]
    except Exception:
        return None
    return None


async def _translate_single_gtx(text: str) -> str:
    try:
        resp = await _client().get(
            "https://translate.googleapis.com/translate_a/single",
            params={"client": "gtx", "sl": "auto", "tl": "vi", "dt": "t", "q": text},
        )
        if resp.status_code == 200:
            data = resp.json()
            translated = "".join(part[0] for part in data[0] if part and part[0])
            return polish_spoken_vietnamese(translated) or text
    except Exception:
        pass
    return text


async def _translate_batch_gtx(texts: list[str]) -> list[str]:
    """
    Context-preserving numbered-dialogue scene translation via Google Neural GTX.
    Sending 15-25 consecutive dialogue lines as a numbered scene lets the transformer
    infer pronouns, idioms, and movie context across lines while keeping exact 1:1 alignment!
    """
    if not texts:
        return []
    if len(texts) == 1:
        return [await _translate_single_gtx(texts[0])]

    numbered_lines = [f"[{idx + 1}] {t.replace(chr(10), ' ').strip()}" for idx, t in enumerate(texts)]
    joined = "\n".join(numbered_lines)

    if len(joined) <= 3800:
        try:
            resp = await _client().get(
                "https://translate.googleapis.com/translate_a/single",
                params={"client": "gtx", "sl": "auto", "tl": "vi", "dt": "t", "q": joined},
            )
            if resp.status_code == 200:
                data = resp.json()
                full = "".join(part[0] for part in data[0] if part and part[0])
                # Parse by [1] .. [N] markers
                by_idx: dict[int, str] = {}
                matches = list(re.finditer(r"\[\s*(\d+)\s*\]", full))
                if len(matches) == len(texts):
                    for pos, m in enumerate(matches):
                        num = int(m.group(1))
                        start = m.end()
                        end = matches[pos + 1].start() if pos + 1 < len(matches) else len(full)
                        by_idx[num] = polish_spoken_vietnamese(full[start:end])
                    if all(by_idx.get(k + 1) for k in range(len(texts))):
                        return [by_idx[k + 1] for k in range(len(texts))]

                # Secondary parse: strict newline count match
                raw_lines = [l.strip() for l in full.splitlines() if l.strip()]
                if len(raw_lines) == len(texts):
                    return [
                        polish_spoken_vietnamese(_MARKER_RE.sub("", l)) or orig
                        for l, orig in zip(raw_lines, texts)
                    ]
        except Exception:
            pass

    sem = asyncio.Semaphore(8)

    async def _one(line: str) -> str:
        async with sem:
            return await _translate_single_gtx(line)

    return await asyncio.gather(*(_one(t) for t in texts))


async def translate_text_batch(
    texts: list[str],
    gemini_api_key: str | None = None,
    context_before: list[str] | None = None,
) -> list[str]:
    """Translate a dialogue scene batch rapidly with surrounding context."""
    if not texts:
        return []
    key = (gemini_api_key or settings.gemini_api_key or "").strip()
    if key:
        res = await _translate_batch_gemini(texts, key, context_before=context_before)
        if res:
            return res
    return await _translate_batch_gtx(texts)


async def translate_cues_to_vietnamese(
    cues: list[SubtitleCue],
    cache_key: str,
    gemini_api_key: str | None = None,
) -> list[SubtitleCue]:
    """Translate SubtitleCues into accurate, crisp Vietnamese, caching result on disk."""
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

    batch_size = 35 if key else 20
    slices = list(range(0, len(texts), batch_size))
    sem = asyncio.Semaphore(4)

    async def _run_batch(start_idx: int) -> list[str]:
        chunk = texts[start_idx : start_idx + batch_size]
        ctx = texts[max(0, start_idx - 4) : start_idx]
        async with sem:
            return await translate_text_batch(chunk, gemini_api_key=key, context_before=ctx)

    batch_results = await asyncio.gather(*(_run_batch(i) for i in slices))
    translated_all: list[str] = []
    for part in batch_results:
        translated_all.extend(part)

    try:
        cache_file.write_text(json.dumps(translated_all, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass

    return [
        SubtitleCue(index=c.index, start_ms=c.start_ms, end_ms=c.end_ms, text=t)
        for c, t in zip(cues, translated_all)
    ]
