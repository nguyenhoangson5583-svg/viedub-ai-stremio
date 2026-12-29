"""
VieDub AI v6.0 — Smooth Studio-Grade 4-Tier Vietnamese TTS Engine.

Root cause fixed in v6.0:
- Completely REMOVED the hand-rolled unnormalized `_wsola_speedup()` loop that caused
  choppy buzzing / "đang đánh vần" artifacts on Vietnamese vowels whenever `edge-tts`
  dropped with WebSocket 1006!
- Upgraded to a 4-Tier natural Vietnamese TTS waterfall:
  1. Official Microsoft Azure Speech REST API (`AZURE_SPEECH_KEY`, Free F0 = 500k chars/mo)
  2. Official FPT.AI Studio TTS API (`FPT_API_KEY`, Free = 100k chars/mo)
  3. Free `edge-tts` pinned to `rate="+0%"` (much lower 1006 rate, 2.4s timeout, 120s cooldown)
  4. Smooth Google Vietnamese TTS:
     - `/api/tts` returns CLEAN RAW `audio/mpeg` MP3 (0% CPU, native `<audio>.playbackRate`!)
     - Stremio FFmpeg muxer decodes via `miniaudio` + smooth FFmpeg `atempo` (ZERO buzz/stutter!)
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import socket
import time
import wave
from pathlib import Path
from typing import AsyncIterator
from xml.sax.saxutils import escape as xml_escape

import aiohttp
import edge_tts
import httpx
import miniaudio
import numpy as np

from app.config import CACHE_DIR, NEURAL_VOICE_MAP, find_ffmpeg, settings
from app.srt_utils import SubtitleCue
from app.translator import translate_text_batch, translation_cache_path

SAMPLE_RATE = 24000
SAMPLE_WIDTH = 2
CHANNELS = 1

_EDGE_SEM = asyncio.Semaphore(2)
_EDGE_CONSEC_FAILS = 0
_EDGE_COOLDOWN_UNTIL = 0.0

_IPV4_CONNECTOR: aiohttp.TCPConnector | None = None
_HTTP_CLIENT: httpx.AsyncClient | None = None


def _get_ipv4_connector() -> aiohttp.TCPConnector:
    global _IPV4_CONNECTOR
    if _IPV4_CONNECTOR is None or _IPV4_CONNECTOR.closed:
        _IPV4_CONNECTOR = aiohttp.TCPConnector(
            family=socket.AF_INET,
            limit=6,
            ttl_dns_cache=300,
            keepalive_timeout=45,
        )
    return _IPV4_CONNECTOR


def _http() -> httpx.AsyncClient:
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
        _HTTP_CLIENT = httpx.AsyncClient(
            timeout=7.5,
            follow_redirects=True,
            limits=httpx.Limits(max_keepalive_connections=16, max_connections=32),
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
        )
    return _HTTP_CLIENT


async def warmup_tts_engine() -> bool:
    try:
        _get_ipv4_connector()
        return True
    except Exception:
        return False


def _clean_for_speech(text: str) -> str:
    text = re.sub(r"[♪♫#*_~`<>]", " ", text)
    text = re.sub(r"\s*(?:\.{2,}|…+)\s*$", ".", text)
    text = re.sub(r"\s*(?:\.{2,}|…+)\s*", ", ", text)
    text = re.sub(r"\s+", " ", text).strip(" ,;-–—")
    return text


def _trim_silence_np(pcm: bytes, threshold: int = 380, pad_ms: int = 24) -> bytes:
    """Clean silence trim + gentle 6ms anti-click fade without clipping Vietnamese endings."""
    if len(pcm) < 4:
        return pcm
    arr = np.frombuffer(pcm[: len(pcm) - (len(pcm) % 2)], dtype=np.int16)
    loud = np.flatnonzero(np.abs(arr) > threshold)
    if loud.size == 0:
        return b""
    pad = (pad_ms * SAMPLE_RATE) // 1000
    s = max(0, int(loud[0]) - pad)
    e = min(arr.size, int(loud[-1]) + pad)
    clipped = arr[s:e].copy()
    fade = min(144, clipped.size // 4)
    if fade > 4:
        ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
        clipped[:fade] = (clipped[:fade].astype(np.float32) * ramp).astype(np.int16)
        clipped[-fade:] = (clipped[-fade:].astype(np.float32) * ramp[::-1]).astype(np.int16)
    return clipped.tobytes()


def _decode_mp3_in_ram(mp3_bytes: bytes) -> bytes:
    """C-level in-RAM MP3 -> 24kHz mono s16le decode via miniaudio (~1 ms)."""
    decoded = miniaudio.decode(
        mp3_bytes,
        output_format=miniaudio.SampleFormat.SIGNED16,
        nchannels=1,
        sample_rate=SAMPLE_RATE,
    )
    return _trim_silence_np(bytes(decoded.samples))


async def _ffmpeg_atempo_pcm(raw_pcm: bytes, speed: float) -> bytes:
    """Broadcast-grade smooth pitch-preserving tempo adjustment via FFmpeg `atempo` (~30-60 ms)."""
    clamped = max(1.0, min(1.35, float(speed)))
    if clamped <= 1.04 or len(raw_pcm) < 4800:
        return raw_pcm
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return raw_pcm
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "s16le",
        "-ar",
        str(SAMPLE_RATE),
        "-ac",
        "1",
        "-i",
        "pipe:0",
        "-af",
        f"atempo={clamped:.2f}",
        "-f",
        "s16le",
        "-ar",
        str(SAMPLE_RATE),
        "-ac",
        "1",
        "pipe:1",
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(input=raw_pcm), timeout=4.0)
        if proc.returncode == 0 and len(out) >= 1000:
            return out
    except Exception:
        pass
    return raw_pcm


def _split_clauses(text: str, max_len: int = 180) -> list[str]:
    text = text.strip()
    if len(text) <= max_len:
        return [text] if text else []
    parts: list[str] = []
    rest = text
    while len(rest) > max_len:
        win = rest[:max_len]
        cut = -1
        for sep in (". ", "! ", "? ", "; ", ", ", " "):
            i = win.rfind(sep)
            if i >= max_len // 3:
                cut = i + len(sep)
                break
        cut = cut if cut > 0 else max_len
        parts.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    if rest:
        parts.append(rest)
    return parts


async def _fetch_azure_rest_mp3(
    text: str,
    azure_voice: str,
    api_key: str,
    region: str,
    rate_pct: int = 14,
) -> bytes | None:
    """Tier 1: Official Microsoft Azure Speech REST API (Free F0: 500,000 chars/month)."""
    if not api_key:
        return None
    reg = (region or "southeastasia").strip().lower()
    url = f"https://{reg}.tts.speech.microsoft.com/cognitiveservices/v1"
    r_pct = max(-10, min(35, int(rate_pct)))
    rate_attr = f"+{r_pct}%" if r_pct >= 0 else f"{r_pct}%"
    ssml = (
        f'<speak version="1.0" xml:lang="vi-VN">'
        f'<voice xml:lang="vi-VN" name="{azure_voice}">'
        f'<prosody rate="{rate_attr}">{xml_escape(text)}</prosody>'
        f"</voice></speak>"
    )
    headers = {
        "Ocp-Apim-Subscription-Key": api_key.strip(),
        "Content-Type": "application/ssml+xml",
        "X-Microsoft-OutputFormat": "audio-24khz-48kbitrate-mono-mp3",
        "User-Agent": "VieDubAI/6.0",
    }
    try:
        resp = await _http().post(url, content=ssml.encode("utf-8"), headers=headers, timeout=6.0)
        if resp.status_code == 200 and len(resp.content) > 400:
            return resp.content
    except Exception:
        pass
    return None


async def _fetch_fpt_ai_mp3(text: str, voice_id: str, api_key: str) -> bytes | None:
    """Tier 2: Official FPT.AI Studio Vietnamese TTS API (Free: 100,000 chars/month)."""
    if not api_key:
        return None
    fpt_voice = "leminh" if "NamMinh" in voice_id else "banmai"
    headers = {
        "api-key": api_key.strip(),
        "voice": fpt_voice,
        "speed": "1",
    }
    try:
        resp = await _http().post(
            "https://api.fpt.ai/hmi/tts/v5",
            content=text.encode("utf-8"),
            headers=headers,
            timeout=6.0,
        )
        if resp.status_code != 200:
            return None
        async_url = resp.json().get("async")
        if not async_url:
            return None
        for _ in range(8):
            await asyncio.sleep(0.35)
            ar = await _http().get(async_url, timeout=5.0)
            if ar.status_code == 200 and len(ar.content) > 600:
                return ar.content
    except Exception:
        pass
    return None


async def _collect_stream(comm: edge_tts.Communicate) -> list[bytes]:
    out: list[bytes] = []
    async for msg in comm.stream():
        if msg.get("type") == "audio" and msg.get("data"):
            out.append(msg["data"])
    return out


async def _fetch_edge_neural_mp3(text: str, azure_voice: str) -> bytes:
    """Tier 3: Free `edge-tts` pinned to `rate='+0%'` (avoids 1006 burst drops)."""
    global _EDGE_CONSEC_FAILS, _EDGE_COOLDOWN_UNTIL
    async with _EDGE_SEM:
        try:
            comm = edge_tts.Communicate(
                text=text,
                voice=azure_voice,
                rate="+0%",
                connector=_get_ipv4_connector(),
                max_retries=0,
                retry_delay=0.0,
            )
            chunks = await asyncio.wait_for(_collect_stream(comm), timeout=2.4)
            data = b"".join(chunks)
            if len(data) < 250:
                raise RuntimeError("Empty Edge audio")
            _EDGE_CONSEC_FAILS = 0
            return data
        except Exception:
            _EDGE_CONSEC_FAILS += 1
            if _EDGE_CONSEC_FAILS >= 2:
                _EDGE_COOLDOWN_UNTIL = time.monotonic() + 120.0
            raise


async def _fetch_google_clean_mp3(text: str) -> bytes | None:
    """Tier 4: Smooth, crystal-clear raw Google Vietnamese TTS MP3 (zero buzz, zero stutter!)."""
    clauses = _split_clauses(text)
    if not clauses:
        return None

    async def _one(c: str) -> bytes:
        r = await _http().get(
            "https://translate.googleapis.com/translate_tts",
            params={"ie": "UTF-8", "tl": "vi", "client": "tw-ob", "q": c},
        )
        r.raise_for_status()
        return r.content

    try:
        parts = await asyncio.gather(*(_one(c) for c in clauses))
        data = b"".join(parts)
        return data if len(data) > 250 else None
    except Exception:
        return None


def _pick_target_speed(text: str, window_ms: int, base_speed: float) -> float:
    words = len(text.split())
    pauses = sum(text.count(p) for p in (",", ";", ":", ".", "!", "?"))
    est_ms = max(400.0, words * 240.0 + pauses * 150.0)
    speed = max(1.05, min(1.32, float(base_speed)))
    if window_ms > 320 and (est_ms / speed) > window_ms:
        speed = min(1.35, max(speed, (est_ms / window_ms) * 1.02))
    return round(speed, 2)


def _cache_key(prefix: str, voice: str, speed_tag: str, text: str) -> str:
    return hashlib.sha1(f"v60|{prefix}|{voice}|{speed_tag}|{text}".encode("utf-8")).hexdigest()


async def _fetch_best_mp3(
    cleaned: str,
    voice: str,
    rate_pct: int = 14,
    azure_key: str | None = None,
    azure_region: str | None = None,
    fpt_key: str | None = None,
) -> tuple[bytes | None, str]:
    """Returns `(mp3_bytes, tier_name)`."""
    azure_voice, _ = NEURAL_VOICE_MAP.get(voice, ("vi-VN-HoaiMyNeural", 0.0))
    az_key = (azure_key or settings.azure_speech_key or "").strip()
    az_reg = (azure_region or settings.azure_speech_region or "southeastasia").strip()
    fk = (fpt_key or settings.fpt_api_key or "").strip()

    if az_key:
        data = await _fetch_azure_rest_mp3(cleaned, azure_voice, az_key, az_reg, rate_pct=rate_pct)
        if data:
            return data, "azure"

    if fk:
        data = await _fetch_fpt_ai_mp3(cleaned, voice, fk)
        if data:
            return data, "fpt"

    if time.monotonic() >= _EDGE_COOLDOWN_UNTIL:
        try:
            data = await _fetch_edge_neural_mp3(cleaned, azure_voice)
            if data:
                return data, "edge"
        except Exception:
            pass

    data = await _fetch_google_clean_mp3(cleaned)
    if data:
        return data, "google"
    return None, "none"


async def synthesize_cue_pcm_bytes(
    text: str,
    voice: str,
    window_ms: int,
    speech_speed: float | None = None,
    azure_key: str | None = None,
    azure_region: str | None = None,
    fpt_key: str | None = None,
) -> bytes | None:
    cleaned = _clean_for_speech(text)
    if not cleaned:
        return None

    _, bonus = NEURAL_VOICE_MAP.get(voice, ("vi-VN-HoaiMyNeural", 0.0))
    base_spd = (speech_speed if speech_speed is not None else settings.default_speech_speed) + bonus
    target_speed = _pick_target_speed(cleaned, window_ms, base_spd)
    spd_tag = f"{int(round(target_speed * 100))}"

    cache_file = CACHE_DIR / "tts" / f"{_cache_key('pcm', voice, spd_tag, cleaned)}.pcm"
    if cache_file.exists() and cache_file.stat().st_size > 0:
        return cache_file.read_bytes()

    rate_pct = int(round((target_speed - 1.0) * 100))
    mp3_bytes, tier = await _fetch_best_mp3(
        cleaned,
        voice,
        rate_pct=rate_pct,
        azure_key=azure_key,
        azure_region=azure_region,
        fpt_key=fpt_key,
    )
    if not mp3_bytes:
        return None

    raw_pcm = _decode_mp3_in_ram(mp3_bytes)
    if not raw_pcm:
        return None

    # Azure REST already applied SSML rate; Edge (`+0%`), FPT, and Google get smooth FFmpeg `atempo`!
    if tier in ("edge", "fpt", "google") and target_speed > 1.04:
        pcm = await _ffmpeg_atempo_pcm(raw_pcm, target_speed)
    else:
        pcm = raw_pcm

    if pcm and tier in ("azure", "fpt", "edge", "google"):
        try:
            tmp = cache_file.with_name(cache_file.name + ".tmp")
            tmp.write_bytes(pcm)
            tmp.replace(cache_file)
        except Exception:
            pass
    return pcm or None


async def synthesize_cue_mp3(
    text: str,
    voice: str,
    azure_key: str | None = None,
    azure_region: str | None = None,
    fpt_key: str | None = None,
) -> tuple[Path, bool]:
    """
    Returns clean, smooth `audio/mpeg` MP3 file directly for `/api/tts` (Web Cinema `/tv` & webOS app).
    Browser/TV `<audio>.playbackRate` adjusts speed natively in C++ with zero buzz and zero server CPU!
    """
    cleaned = _clean_for_speech(text) or "Xin chào"
    has_studio_key = bool((azure_key or settings.azure_speech_key or "").strip() or (fpt_key or settings.fpt_api_key or "").strip())
    key = _cache_key("mp3", voice, "studio" if has_studio_key else "auto", cleaned)
    mp3_path = CACHE_DIR / "tts" / f"{key}.mp3"
    if mp3_path.exists() and mp3_path.stat().st_size > 250:
        return mp3_path, False

    mp3_data, tier = await _fetch_best_mp3(
        cleaned,
        voice,
        rate_pct=14,
        azure_key=azure_key,
        azure_region=azure_region,
        fpt_key=fpt_key,
    )
    if mp3_data:
        try:
            tmp = mp3_path.with_name(mp3_path.name + ".tmp")
            tmp.write_bytes(mp3_data)
            tmp.replace(mp3_path)
            return mp3_path, tier == "google"
        except Exception:
            mp3_path.write_bytes(mp3_data)
            return mp3_path, tier == "google"

    wav_path = CACHE_DIR / "tts" / f"{key}.wav"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(b"\x00" * 4800)
    return wav_path, True


async def stream_narration_pcm(
    cues_future: "asyncio.Future | asyncio.Task | None" = None,
    cues: list[SubtitleCue] | None = None,
    is_vietnamese: bool = True,
    cache_key: str = "",
    voice: str | None = None,
    gemini_api_key: str | None = None,
    speech_speed: float | None = None,
    start_offset_ms: int = 0,
    azure_key: str | None = None,
    azure_region: str | None = None,
    fpt_key: str | None = None,
) -> AsyncIterator[bytes]:
    """
    Ultra-light real-time 24kHz mono s16le PCM stream in 1.5s chunks.
    Immediately flushes opening silence if `cues_future` takes >80ms so HLS `seg_00000.ts`
    starts smoothly without blocking on external subtitle servers.
    """
    voice = voice or settings.default_voice
    spd = speech_speed if speech_speed is not None else settings.default_speech_speed
    CHUNK_MS = 1500
    SAMPLES_PER_CHUNK = (CHUNK_MS * SAMPLE_RATE) // 1000
    SILENCE_CHUNK = b"\x00" * (SAMPLES_PER_CHUNK * SAMPLE_WIDTH)

    cursor_ms = start_offset_ms

    if cues is None and cues_future is not None:
        if not cues_future.done():
            try:
                await asyncio.wait_for(asyncio.shield(cues_future), timeout=0.08)
            except asyncio.TimeoutError:
                pass
        while not cues_future.done():
            cursor_ms += CHUNK_MS
            yield SILENCE_CHUNK
            try:
                await asyncio.wait_for(asyncio.shield(cues_future), timeout=0.25)
            except asyncio.TimeoutError:
                pass
        try:
            sub_res = cues_future.result()
        except Exception:
            sub_res = None
        if sub_res is not None:
            cues = sub_res.cues
            is_vietnamese = sub_res.is_vietnamese
            cache_key = f"{cache_key}:{sub_res.source_url}"

    if not cues:
        while True:
            yield SILENCE_CHUNK

    total = len(cues)
    vi_texts: dict[int, str] = {}
    ready = [asyncio.Event() for _ in range(total)]
    cache_file = translation_cache_path(f"{cache_key}:{total}")

    loaded = False
    if is_vietnamese:
        for i, c in enumerate(cues):
            vi_texts[i] = c.text
            ready[i].set()
        loaded = True
    elif cache_file.exists():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            if isinstance(cached, list) and len(cached) == total:
                for i, txt in enumerate(cached):
                    vi_texts[i] = str(txt)
                    ready[i].set()
                loaded = True
        except Exception:
            pass

    first_idx = next((i for i, c in enumerate(cues) if c.end_ms > cursor_ms), total)
    bg_tr_task: asyncio.Task | None = None

    if not loaded:
        head_end = min(total, first_idx + 18)

        async def _tr_slice(a: int, b: int) -> None:
            if a >= b:
                return
            lines = [cues[k].text for k in range(a, b)]
            ctx = [cues[k].text for k in range(max(0, a - 4), a)]
            try:
                out = await translate_text_batch(lines, gemini_api_key=gemini_api_key, context_before=ctx)
            except Exception:
                out = lines
            for off, t in enumerate(out):
                vi_texts[a + off] = t
                ready[a + off].set()

        head_tr_task = asyncio.create_task(_tr_slice(first_idx, head_end))

        async def _tr_rest() -> None:
            await head_tr_task
            step = 24
            ranges = list(range(head_end, total, step)) + list(range(0, first_idx, step))
            sem = asyncio.Semaphore(4)

            async def _tr_bounded(a: int) -> None:
                b = min(a + step, total if a >= head_end else first_idx)
                async with sem:
                    await _tr_slice(a, b)

            if ranges:
                await asyncio.gather(*(_tr_bounded(a) for a in ranges), return_exceptions=True)
            if len(vi_texts) == total:
                try:
                    cache_file.write_text(
                        json.dumps([vi_texts[k] for k in range(total)], ensure_ascii=False),
                        encoding="utf-8",
                    )
                except Exception:
                    pass

        bg_tr_task = asyncio.create_task(_tr_rest())

    synth_tasks: dict[int, asyncio.Task[bytes | None]] = {}
    next_sched = first_idx

    def _window_ms(i: int) -> int:
        c = cues[i]
        if i + 1 < total:
            return max(c.duration_ms, min(7000, cues[i + 1].start_ms - c.start_ms - 50))
        return min(7000, c.duration_ms + 900)

    async def _synth_one(i: int) -> bytes | None:
        try:
            await asyncio.wait_for(ready[i].wait(), timeout=6.0)
        except asyncio.TimeoutError:
            pass
        txt = vi_texts.get(i)
        if not txt:
            return None
        return await synthesize_cue_pcm_bytes(
            txt,
            voice,
            _window_ms(i),
            speech_speed=spd,
            azure_key=azure_key,
            azure_region=azure_region,
            fpt_key=fpt_key,
        )

    def _schedule_until(horizon_ms: int) -> None:
        nonlocal next_sched
        while (
            next_sched < total
            and cues[next_sched].start_ms <= horizon_ms
            and len(synth_tasks) < 4
        ):
            synth_tasks[next_sched] = asyncio.create_task(_synth_one(next_sched))
            next_sched += 1

    cue_idx = first_idx
    pending = np.zeros(0, dtype=np.int32)
    busy_until_ms = cursor_ms

    if cue_idx >= total or cues[cue_idx].start_ms >= cursor_ms + CHUNK_MS:
        cursor_ms += CHUNK_MS
        yield SILENCE_CHUNK

    _schedule_until(cursor_ms + 24_000)

    try:
        while True:
            _schedule_until(cursor_ms + 30_000)
            window_end_ms = cursor_ms + CHUNK_MS

            if pending.size < SAMPLES_PER_CHUNK:
                pending = np.concatenate(
                    [pending, np.zeros(SAMPLES_PER_CHUNK - pending.size, dtype=np.int32)]
                )

            while cue_idx < total and cues[cue_idx].start_ms < window_end_ms:
                i = cue_idx
                cue_idx += 1
                cue = cues[i]
                task = synth_tasks.pop(i, None)
                if cue.end_ms <= cursor_ms:
                    if task and not task.done():
                        task.cancel()
                    continue
                if task is None:
                    task = asyncio.create_task(_synth_one(i))

                try:
                    pcm = await asyncio.wait_for(asyncio.shield(task), timeout=4.2)
                except asyncio.TimeoutError:
                    continue
                if not pcm:
                    continue

                samples = np.frombuffer(pcm[: len(pcm) - (len(pcm) % 2)], dtype=np.int16).astype(np.int32)
                place_ms = max(cue.start_ms, busy_until_ms + 45, cursor_ms)
                if place_ms - cue.start_ms > 1600:
                    continue

                offset_samples = ((place_ms - cursor_ms) * SAMPLE_RATE) // 1000
                needed_len = offset_samples + samples.size
                if pending.size < needed_len:
                    pending = np.concatenate([pending, np.zeros(needed_len - pending.size, dtype=np.int32)])
                pending[offset_samples:needed_len] += samples
                busy_until_ms = place_ms + (samples.size * 1000) // SAMPLE_RATE

            out_chunk = np.clip(pending[:SAMPLES_PER_CHUNK], -32768, 32767).astype(np.int16)
            pending = pending[SAMPLES_PER_CHUNK:]
            cursor_ms = window_end_ms
            yield out_chunk.tobytes()
    finally:
        if bg_tr_task and not bg_tr_task.done():
            bg_tr_task.cancel()
        for t in synth_tasks.values():
            if not t.done():
                t.cancel()


async def build_narration_track(
    cues: list[SubtitleCue],
    output_wav: Path,
    voice: str | None = None,
    progress_cb=None,
    azure_key: str | None = None,
    azure_region: str | None = None,
    fpt_key: str | None = None,
) -> Path:
    voice = voice or settings.default_voice
    output_wav.parent.mkdir(parents=True, exist_ok=True)
    parts: list[tuple[int, np.ndarray]] = []
    total = len(cues)

    for idx, cue in enumerate(cues):
        win = max(cue.duration_ms, cues[idx + 1].start_ms - cue.start_ms - 50) if idx + 1 < total else cue.duration_ms + 900
        pcm = await synthesize_cue_pcm_bytes(
            cue.text,
            voice,
            win,
            azure_key=azure_key,
            azure_region=azure_region,
            fpt_key=fpt_key,
        )
        if pcm:
            arr = np.frombuffer(pcm[: len(pcm) - (len(pcm) % 2)], dtype=np.int16).astype(np.int32)
            parts.append((cue.start_ms, arr))
        if progress_cb:
            progress_cb(idx + 1, total)

    if not parts:
        raise RuntimeError("Không thể tổng hợp giọng nói AI.")

    max_len = max(((s_ms * SAMPLE_RATE) // 1000) + a.size for s_ms, a in parts) + SAMPLE_RATE
    buf = np.zeros(max_len, dtype=np.int32)
    busy_sample = 0
    for s_ms, a in parts:
        pos = max((s_ms * SAMPLE_RATE) // 1000, busy_sample + (45 * SAMPLE_RATE) // 1000)
        if pos + a.size > buf.size:
            buf = np.concatenate([buf, np.zeros(pos + a.size - buf.size, dtype=np.int32)])
        buf[pos : pos + a.size] += a
        busy_sample = pos + a.size

    with wave.open(str(output_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(np.clip(buf, -32768, 32767).astype(np.int16).tobytes())
    return output_wav
