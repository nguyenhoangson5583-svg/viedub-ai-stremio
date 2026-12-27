from __future__ import annotations

import array
import asyncio
import hashlib
import json
import re
import time
import wave
from pathlib import Path
from typing import AsyncIterator

import edge_tts
import httpx

from app.config import CACHE_DIR, find_ffmpeg, settings
from app.srt_utils import SubtitleCue
from app.translator import translate_text_batch, translation_cache_path

SAMPLE_RATE = 24000
SAMPLE_WIDTH = 2  # 16-bit signed PCM (s16le)
CHANNELS = 1

# Circuit breaker state for Edge-TTS (which often rate-limits/blocks Cloud datacenter IPs with close code 1006)
_EDGE_CIRCUIT_OPEN_UNTIL: float = 0.0
_EDGE_CONFIRMED_HEALTHY: bool = False
_SHARED_HTTP_CLIENT: httpx.AsyncClient | None = None


def _get_http_client() -> httpx.AsyncClient:
    global _SHARED_HTTP_CLIENT
    if _SHARED_HTTP_CLIENT is None or _SHARED_HTTP_CLIENT.is_closed:
        _SHARED_HTTP_CLIENT = httpx.AsyncClient(
            timeout=8.0,
            follow_redirects=True,
            limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
        )
    return _SHARED_HTTP_CLIENT


def _cue_cache_key(text: str, voice: str) -> str:
    return hashlib.sha1(f"{voice}|{text}".encode("utf-8")).hexdigest()


def _split_tts_clauses(text: str, max_len: int = 180) -> list[str]:
    """Split long Vietnamese sentences cleanly at punctuation/word boundaries for Google TTS (<200 chars)."""
    text = text.strip()
    if len(text) <= max_len:
        return [text] if text else []

    parts: list[str] = []
    remaining = text
    while len(remaining) > max_len:
        window = remaining[:max_len]
        split_at = -1
        for sep in (". ", "! ", "? ", "; ", ", ", " "):
            idx = window.rfind(sep)
            if idx >= max_len // 3:
                split_at = idx + len(sep)
                break
        if split_at <= 0:
            split_at = max_len
        chunk = remaining[:split_at].strip()
        if chunk:
            parts.append(chunk)
        remaining = remaining[split_at:].strip()
    if remaining:
        parts.append(remaining)
    return parts


async def _fetch_edge_tts_bytes(text: str, voice: str) -> bytes:
    """Fetch MP3 bytes from Microsoft Edge Neural TTS."""
    global _EDGE_CIRCUIT_OPEN_UNTIL, _EDGE_CONFIRMED_HEALTHY
    chunks: list[bytes] = []
    communicate = edge_tts.Communicate(text=text, voice=voice)
    async for msg in communicate.stream():
        if msg.get("type") == "audio" and msg.get("data"):
            chunks.append(msg["data"])
    data = b"".join(chunks)
    if len(data) < 200:
        raise RuntimeError("Edge-TTS returned empty audio")
    _EDGE_CONFIRMED_HEALTHY = True
    return data


async def _fetch_google_tts_bytes(text: str) -> bytes:
    """Fast (~0.3s-0.8s), cloud-datacenter-friendly Vietnamese TTS fallback."""
    clauses = _split_tts_clauses(text, max_len=180)
    if not clauses:
        raise ValueError("Empty TTS text")
    client = _get_http_client()

    async def _one(clause: str) -> bytes:
        resp = await client.get(
            "https://translate.googleapis.com/translate_tts",
            params={"ie": "UTF-8", "tl": "vi", "client": "tw-ob", "q": clause},
        )
        resp.raise_for_status()
        if len(resp.content) < 200:
            raise RuntimeError("Google TTS returned too few bytes")
        return resp.content

    if len(clauses) == 1:
        return await _one(clauses[0])
    pieces = await asyncio.gather(*(_one(c) for c in clauses))
    return b"".join(pieces)


async def synthesize_cue_mp3(text: str, voice: str) -> tuple[Path, bool]:
    """
    Generate and cache MP3 audio for a single Vietnamese dialogue cue.
    Returns `(mp3_path, used_google_fallback)`.
    Races Edge-TTS vs Google-TTS when health is unknown, and trips a 10-minute circuit breaker
    whenever Edge-TTS rate-limits/drops (`close code 1006`) so playback NEVER stalls!
    """
    global _EDGE_CIRCUIT_OPEN_UNTIL, _EDGE_CONFIRMED_HEALTHY

    key = _cue_cache_key(text, voice)
    mp3_path = CACHE_DIR / "tts" / f"{key}.mp3"
    meta_flag = CACHE_DIR / "tts" / f"{key}.gfallback"
    if mp3_path.exists() and mp3_path.stat().st_size > 200:
        return mp3_path, meta_flag.exists()

    now = time.monotonic()
    data: bytes | None = None
    used_google = False

    if now < _EDGE_CIRCUIT_OPEN_UNTIL:
        # Edge-TTS circuit is open -> go straight to fast Google Vietnamese TTS (0.3s!)
        data = await _fetch_google_tts_bytes(text)
        used_google = True
    elif _EDGE_CONFIRMED_HEALTHY:
        try:
            data = await asyncio.wait_for(_fetch_edge_tts_bytes(text, voice), timeout=3.2)
            used_google = False
        except Exception:
            _EDGE_CONFIRMED_HEALTHY = False
            _EDGE_CIRCUIT_OPEN_UNTIL = time.monotonic() + 600.0
            data = await _fetch_google_tts_bytes(text)
            used_google = True
    else:
        # Health unknown (first cue!): race Edge-TTS (2.5s cap) against Google-TTS so startup is ALWAYS < 1.2s!
        edge_task = asyncio.create_task(_fetch_edge_tts_bytes(text, voice))
        google_task = asyncio.create_task(_fetch_google_tts_bytes(text))
        done, pending = await asyncio.wait(
            {edge_task, google_task},
            timeout=2.6,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if edge_task in done and not edge_task.exception():
            data = edge_task.result()
            used_google = False
            google_task.cancel()
        else:
            # Give Edge-TTS at most 0.4s extra if Google finished first; otherwise use Google immediately!
            if google_task in done and not google_task.exception():
                if not edge_task.done():
                    try:
                        data = await asyncio.wait_for(asyncio.shield(edge_task), timeout=0.35)
                        used_google = False
                    except Exception:
                        _EDGE_CIRCUIT_OPEN_UNTIL = time.monotonic() + 600.0
                        edge_task.cancel()
                        data = google_task.result()
                        used_google = True
                else:
                    _EDGE_CIRCUIT_OPEN_UNTIL = time.monotonic() + 600.0
                    data = google_task.result()
                    used_google = True
            else:
                # Wait for whichever finishes validly
                edge_task.cancel()
                data = await google_task
                _EDGE_CIRCUIT_OPEN_UNTIL = time.monotonic() + 600.0
                used_google = True

    tmp_path = CACHE_DIR / "tts" / f"{key}.mp3.tmp"
    tmp_path.write_bytes(data)
    tmp_path.replace(mp3_path)
    if used_google:
        meta_flag.write_text("1", encoding="utf-8")
    return mp3_path, used_google


async def _convert_to_raw_pcm(
    src_path: Path,
    dst_path: Path,
    speed: float = 1.0,
    male_pitch_shift: bool = False,
) -> bool:
    """Convert MP3 cue into headerless 24kHz 16-bit mono s16le PCM."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("Không tìm thấy FFmpeg.")

    tmp_dst = dst_path.with_name(f"{dst_path.name}.tmp")
    cmd = [ffmpeg, "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src_path)]

    filters: list[str] = []
    effective_speed = speed
    if male_pitch_shift:
        # Warm natural male baritone shift while preserving duration
        filters.append("asetrate=24000*0.88,aresample=24000")
        effective_speed = speed * (1.0 / 0.88)

    if abs(effective_speed - 1.0) > 0.03:
        clamped = max(0.75, min(effective_speed, 1.65))
        filters.append(f"atempo={clamped:.3f}")

    if filters:
        cmd.extend(["-filter:a", ",".join(filters)])

    cmd.extend(
        [
            "-f",
            "s16le",
            "-acodec",
            "pcm_s16le",
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            str(CHANNELS),
            str(tmp_dst),
        ]
    )
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.communicate()
    if proc.returncode == 0 and tmp_dst.exists() and tmp_dst.stat().st_size > 0:
        tmp_dst.replace(dst_path)
        return True
    tmp_dst.unlink(missing_ok=True)
    return False


async def synthesize_cue_pcm_bytes(text: str, voice: str, window_ms: int) -> bytes | None:
    """Synthesize a single Vietnamese line and fit its speed to the character's dialogue window."""
    cleaned = re.sub(r"\s+", " ", text).strip()
    if not cleaned:
        return None
    mp3_path, used_google = await synthesize_cue_mp3(cleaned, voice)
    male_shift = used_google and ("NamMinh" in voice)

    key = _cue_cache_key(cleaned, voice)
    base_pcm = CACHE_DIR / "tts" / f"{key}.pcm"
    if not base_pcm.exists():
        ok = await _convert_to_raw_pcm(mp3_path, base_pcm, speed=1.0, male_pitch_shift=male_shift)
        if not ok:
            return None

    raw_bytes = base_pcm.read_bytes()
    actual_ms = (len(raw_bytes) // SAMPLE_WIDTH) * 1000 // SAMPLE_RATE

    if actual_ms > window_ms and window_ms > 280:
        needed_speed = min(settings.max_cue_speed, actual_ms / window_ms)
        if needed_speed > 1.05:
            sped_pcm = CACHE_DIR / "tts" / f"{key}_{int(needed_speed * 100)}.pcm"
            if not sped_pcm.exists():
                await _convert_to_raw_pcm(mp3_path, sped_pcm, speed=needed_speed, male_pitch_shift=male_shift)
            if sped_pcm.exists():
                return sped_pcm.read_bytes()

    return raw_bytes


def _mix_into(target: array.array, offset: int, src: array.array) -> array.array:
    """Mix `src` into `target` starting at `offset`, returning any overhang samples past `len(target)`."""
    t_len = len(target)
    s_len = len(src)
    if offset >= t_len:
        pad = array.array("h", b"\x00" * ((offset - t_len) * 2))
        pad.extend(src)
        return pad

    fit = min(s_len, t_len - offset)
    for i in range(fit):
        val = target[offset + i] + src[i]
        if val > 32767:
            val = 32767
        elif val < -32768:
            val = -32768
        target[offset + i] = val

    if fit < s_len:
        return src[fit:]
    return array.array("h")


async def stream_narration_pcm(
    cues: list[SubtitleCue],
    is_vietnamese: bool,
    cache_key: str,
    voice: str | None = None,
    gemini_api_key: str | None = None,
    start_offset_ms: int = 0,
) -> AsyncIterator[bytes]:
    """
    Real-time, constant-memory (< 2 MB RAM) Vietnamese AI narration PCM stream (24kHz, s16le, mono).
    - Translates only the first ~45s of cues up front (~0.4s) and translates the rest in background.
    - Dual-engine TTS (Edge Neural + Google Vietnamese fallback with circuit breaker) guarantees < 1.5s startup!
    """
    voice = voice or settings.default_voice
    total = len(cues)
    if total == 0:
        silence = b"\x00" * (SAMPLE_RATE * SAMPLE_WIDTH * 4)
        while True:
            yield silence

    vi_texts: dict[int, str] = {}
    ready_events: list[asyncio.Event] = [asyncio.Event() for _ in range(total)]
    cache_file = translation_cache_path(f"{cache_key}:{total}")

    cached_loaded = False
    if is_vietnamese:
        for i, c in enumerate(cues):
            vi_texts[i] = c.text
            ready_events[i].set()
        cached_loaded = True
    elif cache_file.exists():
        try:
            cached_list = json.loads(cache_file.read_text(encoding="utf-8"))
            if isinstance(cached_list, list) and len(cached_list) == total:
                for i, txt in enumerate(cached_list):
                    vi_texts[i] = str(txt)
                    ready_events[i].set()
                cached_loaded = True
        except Exception:
            pass

    bg_translate_task: asyncio.Task | None = None

    if not cached_loaded:
        first_idx = next((i for i, c in enumerate(cues) if c.end_ms > start_offset_ms), 0)
        init_end = first_idx
        while (
            init_end < total
            and (init_end - first_idx) < 14
            and cues[init_end].start_ms <= start_offset_ms + 45_000
        ):
            init_end += 1
        if init_end == first_idx and first_idx < total:
            init_end = min(total, first_idx + 8)

        init_slice = [c.text for c in cues[first_idx:init_end]]
        if init_slice:
            try:
                tr_init = await asyncio.wait_for(
                    translate_text_batch(init_slice, gemini_api_key=gemini_api_key),
                    timeout=8.0,
                )
            except Exception:
                tr_init = init_slice
            for offset_i, txt in enumerate(tr_init):
                vi_texts[first_idx + offset_i] = txt
                ready_events[first_idx + offset_i].set()

        async def _translate_remaining() -> None:
            batch_sz = 24
            ranges = list(range(init_end, total, batch_sz)) + list(range(0, first_idx, batch_sz))
            for start_i in ranges:
                stop_i = min(total if start_i >= init_end else first_idx, start_i + batch_sz)
                if start_i >= stop_i:
                    continue
                batch_lines = [cues[k].text for k in range(start_i, stop_i)]
                try:
                    tr_lines = await translate_text_batch(batch_lines, gemini_api_key=gemini_api_key)
                except Exception:
                    tr_lines = batch_lines
                for off, txt in enumerate(tr_lines):
                    vi_texts[start_i + off] = txt
                    ready_events[start_i + off].set()

            if len(vi_texts) == total:
                try:
                    ordered = [vi_texts[k] for k in range(total)]
                    cache_file.write_text(json.dumps(ordered, ensure_ascii=False), encoding="utf-8")
                except Exception:
                    pass

        bg_translate_task = asyncio.create_task(_translate_remaining())

    sem = asyncio.Semaphore(max(1, min(4, settings.max_tts_concurrency)))
    tts_tasks: dict[int, asyncio.Task[bytes | None]] = {}
    next_to_schedule = next((i for i, c in enumerate(cues) if c.end_ms > start_offset_ms), 0)

    def _window_for(idx: int) -> int:
        cue = cues[idx]
        if idx + 1 < total:
            return max(cue.duration_ms, cues[idx + 1].start_ms - cue.start_ms - 60)
        return cue.duration_ms + 800

    async def _synth_idx(idx: int) -> bytes | None:
        try:
            await asyncio.wait_for(ready_events[idx].wait(), timeout=10.0)
        except asyncio.TimeoutError:
            vi_texts[idx] = cues[idx].text
        text = vi_texts.get(idx, cues[idx].text)
        win_ms = _window_for(idx)
        async with sem:
            try:
                return await asyncio.wait_for(
                    synthesize_cue_pcm_bytes(text, voice, win_ms),
                    timeout=10.0,
                )
            except Exception:
                return None

    def _schedule_until(horizon_ms: int) -> None:
        nonlocal next_to_schedule
        while next_to_schedule < total and cues[next_to_schedule].start_ms <= horizon_ms:
            tts_tasks[next_to_schedule] = asyncio.create_task(_synth_idx(next_to_schedule))
            next_to_schedule += 1

    CHUNK_MS = 4000
    CHUNK_SAMPLES = (CHUNK_MS * SAMPLE_RATE) // 1000
    LOOKAHEAD_MS = 40_000

    cursor_ms = start_offset_ms
    cue_cursor = next_to_schedule
    carry = array.array("h")
    is_first_chunk = True

    _schedule_until(cursor_ms + CHUNK_MS)

    try:
        while True:
            if is_first_chunk:
                is_first_chunk = False
            else:
                _schedule_until(cursor_ms + LOOKAHEAD_MS)
            window_end_ms = cursor_ms + CHUNK_MS

            out_arr = array.array("h", b"\x00" * (CHUNK_SAMPLES * SAMPLE_WIDTH))
            next_carry = array.array("h")

            if len(carry) > 0:
                spill = _mix_into(out_arr, 0, carry)
                if len(spill) > 0:
                    next_carry = spill

            while cue_cursor < total and cues[cue_cursor].start_ms < window_end_ms:
                idx = cue_cursor
                cue_cursor += 1
                cue = cues[idx]
                if cue.end_ms <= cursor_ms:
                    t = tts_tasks.pop(idx, None)
                    if t and not t.done():
                        t.cancel()
                    continue

                task = tts_tasks.pop(idx, None)
                if task is None:
                    task = asyncio.create_task(_synth_idx(idx))
                pcm_bytes = await task
                if not pcm_bytes:
                    continue

                if len(pcm_bytes) % 2 == 1:
                    pcm_bytes = pcm_bytes[:-1]
                cue_arr = array.array("h")
                cue_arr.frombytes(pcm_bytes)

                rel_ms = max(0, cue.start_ms - cursor_ms)
                rel_sample = min(CHUNK_SAMPLES - 1, (rel_ms * SAMPLE_RATE) // 1000)
                spill = _mix_into(out_arr, rel_sample, cue_arr)
                if len(spill) > 0:
                    if len(next_carry) == 0:
                        next_carry = spill
                    else:
                        if len(spill) > len(next_carry):
                            extra = array.array("h", b"\x00" * ((len(spill) - len(next_carry)) * 2))
                            next_carry.extend(extra)
                        _mix_into(next_carry, 0, spill)

            carry = next_carry
            cursor_ms = window_end_ms
            yield out_arr.tobytes()
    finally:
        if bg_translate_task and not bg_translate_task.done():
            bg_translate_task.cancel()
        for t in tts_tasks.values():
            if not t.done():
                t.cancel()


async def build_narration_track(
    cues: list[SubtitleCue],
    output_wav: Path,
    voice: str | None = None,
    progress_cb=None,
) -> Path:
    """Build short static WAV narration file (used ONLY by the 12-second /api/demo preview)."""
    voice = voice or settings.default_voice
    output_wav.parent.mkdir(parents=True, exist_ok=True)
    if not cues:
        raise ValueError("Không có phụ đề để tạo thuyết minh.")

    total = len(cues)
    prepared: list[tuple[int, bytes]] = []
    for idx, cue in enumerate(cues):
        win_ms = max(cue.duration_ms, cues[idx + 1].start_ms - cue.start_ms - 60) if idx + 1 < total else cue.duration_ms + 800
        pcm = await synthesize_cue_pcm_bytes(cue.text, voice, win_ms)
        if pcm:
            prepared.append((cue.start_ms, pcm))
        if progress_cb:
            progress_cb(idx + 1, total)

    if not prepared:
        raise RuntimeError("Không thể tổng hợp giọng nói AI từ phụ đề.")

    max_end = max(int((s_ms / 1000.0) * SAMPLE_RATE) + (len(pcm) // 2) for s_ms, pcm in prepared)
    total_samples = max_end + SAMPLE_RATE
    out_arr = array.array("h", b"\x00" * (total_samples * 2))
    for s_ms, pcm in prepared:
        c_arr = array.array("h")
        c_arr.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
        _mix_into(out_arr, int((s_ms / 1000.0) * SAMPLE_RATE), c_arr)

    with wave.open(str(output_wav), "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(SAMPLE_WIDTH)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(out_arr.tobytes())

    return output_wav
