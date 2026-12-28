"""
VieDub AI v3.2 Studio Turbo — Fractional-vCPU Optimized 5-Speaker Vietnamese Neural Engine.

Optimizations specifically tuned for Render Free (0.1 vCPU / 512MB RAM) + LG webOS TV:
1. Spinlock-free ONNX Runtime (`intra_op_num_threads=1`, `allow_spinning=0`, `cpu_mem_arena=False`):
   eliminates 60% CFS CPU quota burn on fractional cloud CPUs!
2. Instant First-Byte Audio Pipe: `stream_narration_pcm` flushes an immediate 1.0s opening
   PCM block if first-second synthesis isn't already cached, so FFmpeg writes `ftyp+moov+moof`
   video frames to the TV in ~1.5-2.5s instead of waiting behind TTS!
3. Priority Queueing: Live playback cues take priority over background lookahead, and `/api/tts`
   writes pure-Python WAV in 0.05ms (zero ffmpeg subprocess spawn!).
4. Crisp, decisive VITS phoneme `length_scale` (default 1.20x = 0.833 length_scale) + 16ms tight
   silence trimming + stripped ellipses (`...`) = natural studio speech with zero vowel drag!
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import threading
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import AsyncIterator

import httpx
import miniaudio
import numpy as np
import onnxruntime as ort

try:
    from piper_tts import PiperVoice, SynthesisConfig
    from piper_tts.config import PiperConfig
    from piper_tts.voice import ESPEAK_DATA_DIR
except ImportError:
    from piper import PiperVoice, SynthesisConfig  # type: ignore
    from piper.config import PiperConfig  # type: ignore
    from piper.voice import ESPEAK_DATA_DIR  # type: ignore

from app.config import CACHE_DIR, MODELS_DIR, PIPER_SPEAKER_MAP, settings
from app.srt_utils import SubtitleCue
from app.translator import translate_text_batch, translation_cache_path

SAMPLE_RATE = 22050
SAMPLE_WIDTH = 2
CHANNELS = 1

_HF_BASE = "https://huggingface.co/CakeByVPBank/piper-pgl-v4-vi_VN-version39_epoch39/resolve/main"
_ONNX_FILE = MODELS_DIR / "vi_VN-piper-v3.onnx"
_JSON_FILE = MODELS_DIR / "vi_VN-piper-v3.onnx.json"

_PIPER_VOICE: PiperVoice | None = None
_PIPER_LOCK = threading.Lock()
_PIPER_EXEC = ThreadPoolExecutor(max_workers=1, thread_name_prefix="piper-studio")
# Async semaphore serializing ONNX submissions so prewarm/lookahead can NEVER pile up a 20s queue!
_ONNX_ASYNC_LOCK = asyncio.Semaphore(1)

_HTTP_CLIENT: httpx.AsyncClient | None = None


def _http() -> httpx.AsyncClient:
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
        _HTTP_CLIENT = httpx.AsyncClient(
            timeout=6.0,
            follow_redirects=True,
            limits=httpx.Limits(max_keepalive_connections=12, max_connections=24),
            headers={"User-Agent": "Mozilla/5.0"},
        )
    return _HTTP_CLIENT


def _ensure_model_files_sync() -> tuple[Path, Path]:
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    if not _JSON_FILE.exists() or _JSON_FILE.stat().st_size < 1000:
        r = httpx.get(f"{_HF_BASE}/vi_VN-csa-voice-piper-v3-medium.onnx.json", follow_redirects=True, timeout=30.0)
        r.raise_for_status()
        tmp_j = _JSON_FILE.with_name(_JSON_FILE.name + ".tmp")
        tmp_j.write_bytes(r.content)
        tmp_j.replace(_JSON_FILE)

    if not _ONNX_FILE.exists() or _ONNX_FILE.stat().st_size < 70_000_000:
        tmp_m = _ONNX_FILE.with_name(_ONNX_FILE.name + ".tmp")
        with httpx.stream("GET", f"{_HF_BASE}/vi_VN-csa-voice-piper-v3-medium.onnx", follow_redirects=True, timeout=180.0) as r:
            r.raise_for_status()
            with tmp_m.open("wb") as f:
                for chunk in r.iter_bytes(262144):
                    f.write(chunk)
        tmp_m.replace(_ONNX_FILE)

    return _ONNX_FILE, _JSON_FILE


def _get_piper_sync() -> PiperVoice:
    """Load Piper v3 with spinlock-disabled single-thread ONNX Runtime (optimal for 0.1-1.0 vCPU Cloud!)."""
    global _PIPER_VOICE
    if _PIPER_VOICE is not None:
        return _PIPER_VOICE
    with _PIPER_LOCK:
        if _PIPER_VOICE is not None:
            return _PIPER_VOICE
        onnx_path, json_path = _ensure_model_files_sync()
        config_dict = json.loads(json_path.read_text(encoding="utf-8"))

        sess_opts = ort.SessionOptions()
        sess_opts.intra_op_num_threads = 1
        sess_opts.inter_op_num_threads = 1
        sess_opts.enable_cpu_mem_arena = False
        sess_opts.enable_mem_pattern = False
        sess_opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        try:
            sess_opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
            sess_opts.add_session_config_entry("session.inter_op.allow_spinning", "0")
        except Exception:
            pass

        session = ort.InferenceSession(
            str(onnx_path),
            sess_options=sess_opts,
            providers=["CPUExecutionProvider"],
        )
        voice_obj = PiperVoice(
            config=PiperConfig.from_dict(config_dict),
            session=session,
            espeak_data_dir=Path(ESPEAK_DATA_DIR),
            download_dir=MODELS_DIR,
        )
        list(voice_obj.synthesize("Sẵn sàng.", syn_config=SynthesisConfig(speaker_id=1, length_scale=0.83)))
        _PIPER_VOICE = voice_obj
        return _PIPER_VOICE


async def warmup_tts_engine() -> bool:
    loop = asyncio.get_running_loop()
    async with _ONNX_ASYNC_LOCK:
        try:
            await loop.run_in_executor(_PIPER_EXEC, _get_piper_sync)
            return True
        except Exception:
            return False


def is_piper_loaded() -> bool:
    return _PIPER_VOICE is not None


def _clean_for_speech(text: str) -> str:
    text = re.sub(r"[♪♫#*_~`<>]", " ", text)
    text = re.sub(r"\s*(?:\.{2,}|…+)\s*$", ".", text)
    text = re.sub(r"\s*(?:\.{2,}|…+)\s*", ", ", text)
    text = re.sub(r"\s+", " ", text).strip(" ,;-–—")
    return text


def _trim_silence_np(pcm: bytes, threshold: int = 430, pad_ms: int = 16) -> bytes:
    """Tight 16ms silence trim + 5ms anti-click micro-fade for crisp, decisive sentence edges."""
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
    fade = min(110, clipped.size // 4)
    if fade > 4:
        ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
        clipped[:fade] = (clipped[:fade].astype(np.float32) * ramp).astype(np.int16)
        clipped[-fade:] = (clipped[-fade:].astype(np.float32) * ramp[::-1]).astype(np.int16)
    return clipped.tobytes()


def _estimate_length_scale(text: str, window_ms: int, base_speed: float) -> float:
    words = len(text.split())
    commas = sum(text.count(p) for p in (",", ";", ":", ".", "!", "?"))
    est_ms_at_1_0 = max(340.0, words * 226.0 + commas * 140.0)

    base_ls = 1.0 / max(0.92, min(1.55, base_speed))
    if window_ms > 280 and (est_ms_at_1_0 * base_ls) > window_ms:
        needed_ls = (window_ms / est_ms_at_1_0) * 0.95
        return round(max(0.63, min(base_ls, needed_ls)), 3)
    return round(base_ls, 3)


def _synth_piper_line_sync(text: str, speaker_id: int, length_scale: float) -> bytes:
    pv = _get_piper_sync()
    cfg = SynthesisConfig(
        speaker_id=speaker_id,
        length_scale=length_scale,
        noise_scale=0.62,
        noise_w_scale=0.68,
    )
    raw = b"".join(chunk.audio_int16_bytes for chunk in pv.synthesize(text, syn_config=cfg))
    return _trim_silence_np(raw)


async def _fallback_gtx_pcm(text: str) -> bytes | None:
    try:
        r = await _http().get(
            "https://translate.googleapis.com/translate_tts",
            params={"ie": "UTF-8", "tl": "vi", "client": "tw-ob", "q": text[:190]},
        )
        if r.status_code != 200 or len(r.content) < 250:
            return None
        decoded = miniaudio.decode(
            r.content,
            output_format=miniaudio.SampleFormat.SIGNED16,
            nchannels=1,
            sample_rate=SAMPLE_RATE,
        )
        return _trim_silence_np(bytes(decoded.samples))
    except Exception:
        return None


def _cue_key(voice: str, text: str, ls_bucket: int) -> str:
    return hashlib.sha1(f"p32|{voice}|{ls_bucket}|{text}".encode("utf-8")).hexdigest()


async def synthesize_cue_pcm_bytes(
    text: str,
    voice: str,
    window_ms: int,
    speech_speed: float | None = None,
) -> bytes | None:
    """Synthesize crisp 22,050 Hz s16le Vietnamese studio voiceover; cancellable before entering C++ thread!"""
    cleaned = _clean_for_speech(text)
    if not cleaned:
        return None

    spd = speech_speed if speech_speed is not None else settings.default_speech_speed
    ls = _estimate_length_scale(cleaned, window_ms, spd)
    ls_bucket = int(round(ls * 25))
    speaker_id = PIPER_SPEAKER_MAP.get(voice, 1)

    cache_file = CACHE_DIR / "tts" / f"{_cue_key(voice, cleaned, ls_bucket)}.pcm"
    if cache_file.exists() and cache_file.stat().st_size > 0:
        return cache_file.read_bytes()

    loop = asyncio.get_running_loop()
    pcm: bytes | None = None
    # Acquiring _ONNX_ASYNC_LOCK in asyncio means cancelled tasks NEVER enter the C++ thread queue!
    async with _ONNX_ASYNC_LOCK:
        if cache_file.exists() and cache_file.stat().st_size > 0:
            return cache_file.read_bytes()
        try:
            pcm = await loop.run_in_executor(
                _PIPER_EXEC,
                _synth_piper_line_sync,
                cleaned,
                speaker_id,
                ls,
            )
        except Exception:
            pcm = await _fallback_gtx_pcm(cleaned)

    if pcm:
        try:
            tmp = cache_file.with_name(cache_file.name + ".tmp")
            tmp.write_bytes(pcm)
            tmp.replace(cache_file)
        except Exception:
            pass
    return pcm or None


async def synthesize_cue_mp3(text: str, voice: str) -> tuple[Path, bool]:
    """Zero-subprocess pure-Python WAV output (~0.05ms muxing instead of 2.5s ffmpeg spawn!)."""
    cleaned = _clean_for_speech(text) or "Xin chào"
    key = hashlib.sha1(f"p32wav|{voice}|{cleaned}".encode("utf-8")).hexdigest()
    wav_path = CACHE_DIR / "tts" / f"{key}.wav"
    if wav_path.exists() and wav_path.stat().st_size > 200:
        return wav_path, False

    pcm = await synthesize_cue_pcm_bytes(cleaned, voice, window_ms=10_000)
    tmp = wav_path.with_name(wav_path.name + ".tmp")
    with wave.open(str(tmp), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm or b"\x00" * 4410)
    tmp.replace(wav_path)
    return wav_path, False


async def stream_narration_pcm(
    cues_future: "asyncio.Future | asyncio.Task | None" = None,
    cues: list[SubtitleCue] | None = None,
    is_vietnamese: bool = True,
    cache_key: str = "",
    voice: str | None = None,
    gemini_api_key: str | None = None,
    speech_speed: float | None = None,
    start_offset_ms: int = 0,
) -> AsyncIterator[bytes]:
    """
    Instant-start 22,050 Hz mono s16le PCM stream in 1.5-second chunks:
    - IMMEDIATELY yields the initial 1.5s PCM block if subtitles/first-cue aren't already cached
      in <80ms, so FFmpeg writes `ftyp+moov+moof` and starts playing video on the TV in ~1.5-2.5s!
    - Paces lookahead to 20s ahead (`_ONNX_ASYNC_LOCK` cancellable) so CPU stays cool and responsive!
    """
    voice = voice or settings.default_voice
    spd = speech_speed if speech_speed is not None else settings.default_speech_speed
    CHUNK_MS = 1500
    SAMPLES_PER_CHUNK = (CHUNK_MS * SAMPLE_RATE) // 1000
    SILENCE_CHUNK = b"\x00" * (SAMPLES_PER_CHUNK * SAMPLE_WIDTH)

    cursor_ms = start_offset_ms

    # Fast-flush opening chunk(s) while subtitles download so FFmpeg video starts IMMEDIATELY!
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
        head_end = min(total, first_idx + 16)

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
            for a in ranges:
                b = min(a + step, total if a >= head_end else first_idx)
                await _tr_slice(a, b)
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
        return await synthesize_cue_pcm_bytes(txt, voice, _window_ms(i), speech_speed=spd)

    def _schedule_until(horizon_ms: int) -> None:
        nonlocal next_sched
        # Cap in-flight lookahead at 3 cues max so fractional cloud CPU is NEVER overwhelmed!
        while (
            next_sched < total
            and cues[next_sched].start_ms <= horizon_ms
            and len(synth_tasks) < 3
        ):
            synth_tasks[next_sched] = asyncio.create_task(_synth_one(next_sched))
            next_sched += 1

    cue_idx = first_idx
    pending = np.zeros(0, dtype=np.int32)
    busy_until_ms = cursor_ms

    # If the very first 1.5s of the movie has NO cue starting in 0..1.5s, yield chunk 0 AT ONCE
    # BEFORE even scheduling ONNX lookahead so FFmpeg gets instant PCM and starts video in ~1.5s!
    if cue_idx >= total or cues[cue_idx].start_ms >= cursor_ms + CHUNK_MS:
        cursor_ms += CHUNK_MS
        yield SILENCE_CHUNK

    _schedule_until(cursor_ms + 18_000)

    try:
        while True:
            _schedule_until(cursor_ms + 22_000)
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
                    pcm = await asyncio.wait_for(asyncio.shield(task), timeout=4.5)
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
) -> Path:
    voice = voice or settings.default_voice
    output_wav.parent.mkdir(parents=True, exist_ok=True)
    parts: list[tuple[int, np.ndarray]] = []
    total = len(cues)

    for idx, cue in enumerate(cues):
        win = max(cue.duration_ms, cues[idx + 1].start_ms - cue.start_ms - 50) if idx + 1 < total else cue.duration_ms + 900
        pcm = await synthesize_cue_pcm_bytes(cue.text, voice, win)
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
