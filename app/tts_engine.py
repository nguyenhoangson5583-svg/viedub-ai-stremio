from __future__ import annotations

import asyncio
import hashlib
import wave
from pathlib import Path

import edge_tts

from app.config import CACHE_DIR, find_ffmpeg, settings
from app.srt_utils import SubtitleCue

SAMPLE_RATE = 24000
SAMPLE_WIDTH = 2  # 16-bit signed PCM
CHANNELS = 1


def _cue_cache_key(text: str, voice: str) -> str:
    return hashlib.sha1(f"{voice}|{text}".encode("utf-8")).hexdigest()


def _wav_duration_ms(path: Path) -> int:
    with wave.open(str(path), "rb") as wf:
        frames = wf.getnframes()
        rate = wf.getframerate()
        return int(round((frames / max(1, rate)) * 1000))


async def _convert_to_pcm_wav(
    src_path: Path,
    dst_path: Path,
    speed: float = 1.0,
) -> bool:
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("Không tìm thấy FFmpeg. Vui lòng chạy: pip install imageio-ffmpeg")

    cmd = [ffmpeg, "-y", "-i", str(src_path)]
    if speed > 1.02:
        clamped = min(speed, settings.max_cue_speed)
        cmd.extend(["-filter:a", f"atempo={clamped:.3f}"])
    cmd.extend(
        [
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            str(CHANNELS),
            "-sample_fmt",
            "s16",
            str(dst_path),
        ]
    )
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.communicate()
    return proc.returncode == 0 and dst_path.exists()


async def synthesize_cue_mp3(text: str, voice: str) -> Path:
    """Generate and cache MP3 audio for a single Vietnamese dialogue cue."""
    key = _cue_cache_key(text, voice)
    mp3_path = CACHE_DIR / "tts" / f"{key}.mp3"
    if mp3_path.exists() and mp3_path.stat().st_size > 200:
        return mp3_path

    communicate = edge_tts.Communicate(text=text, voice=voice)
    await communicate.save(str(mp3_path))
    return mp3_path


async def build_narration_track(
    cues: list[SubtitleCue],
    output_wav: Path,
    voice: str | None = None,
    progress_cb=None,
) -> Path:
    """
    Synthesize all cues into a single time-aligned Vietnamese narration WAV track.
    Automatically adjusts cue playback speed (up to 1.35x) to match character dialogue timing.
    """
    voice = voice or settings.default_voice
    output_wav.parent.mkdir(parents=True, exist_ok=True)
    if not cues:
        raise ValueError("Không có phụ đề để tạo thuyết minh.")

    sem = asyncio.Semaphore(settings.max_tts_concurrency)
    total = len(cues)
    completed = 0
    prepared: list[tuple[int, Path]] = []

    async def _process_one(idx: int, cue: SubtitleCue) -> tuple[int, Path] | None:
        nonlocal completed
        async with sem:
            try:
                mp3_path = await synthesize_cue_mp3(cue.text, voice)
                key = _cue_cache_key(cue.text, voice)
                base_wav = CACHE_DIR / "tts" / f"{key}.wav"
                if not base_wav.exists():
                    ok = await _convert_to_pcm_wav(mp3_path, base_wav, speed=1.0)
                    if not ok:
                        return None

                actual_ms = _wav_duration_ms(base_wav)
                # Compute available window until next cue starts (leave 60ms breathing room)
                if idx + 1 < total:
                    window_ms = max(cue.duration_ms, cues[idx + 1].start_ms - cue.start_ms - 60)
                else:
                    window_ms = cue.duration_ms + 800

                final_wav = base_wav
                if actual_ms > window_ms and window_ms > 250:
                    needed_speed = min(settings.max_cue_speed, actual_ms / window_ms)
                    if needed_speed > 1.04:
                        sped_wav = CACHE_DIR / "tts" / f"{key}_{int(needed_speed * 100)}.wav"
                        if not sped_wav.exists():
                            await _convert_to_pcm_wav(mp3_path, sped_wav, speed=needed_speed)
                        if sped_wav.exists():
                            final_wav = sped_wav

                return (cue.start_ms, final_wav)
            except Exception:
                return None
            finally:
                completed += 1
                if progress_cb:
                    progress_cb(completed, total)

    results = await asyncio.gather(*(_process_one(i, c) for i, c in enumerate(cues)))
    prepared = [r for r in results if r is not None]
    prepared.sort(key=lambda item: item[0])

    if not prepared:
        raise RuntimeError("Không thể tổng hợp giọng nói AI từ phụ đề.")

    # Calculate total track length in samples (end of last cue + 1.5s tail)
    max_end_samples = 0
    cue_pcm_meta: list[tuple[int, Path, int]] = []
    for start_ms, wav_path in prepared:
        start_sample = int((start_ms / 1000.0) * SAMPLE_RATE)
        with wave.open(str(wav_path), "rb") as wf:
            nframes = wf.getnframes()
        end_sample = start_sample + nframes
        if end_sample > max_end_samples:
            max_end_samples = end_sample
        cue_pcm_meta.append((start_sample, wav_path, nframes))

    total_samples = max_end_samples + int(SAMPLE_RATE * 1.5)
    bytes_per_sample = SAMPLE_WIDTH * CHANNELS
    mix_buffer = bytearray(total_samples * bytes_per_sample)

    # Place each cue at exact millisecond offset with light additive saturation safety
    import array

    out_arr = array.array("h")
    out_arr.frombytes(mix_buffer)

    for start_sample, wav_path, nframes in cue_pcm_meta:
        with wave.open(str(wav_path), "rb") as wf:
            raw = wf.readframes(nframes)
        cue_arr = array.array("h")
        cue_arr.frombytes(raw)
        end_idx = min(len(out_arr), start_sample + len(cue_arr))
        for offset in range(end_idx - start_sample):
            mixed = out_arr[start_sample + offset] + cue_arr[offset]
            if mixed > 32767:
                mixed = 32767
            elif mixed < -32768:
                mixed = -32768
            out_arr[start_sample + offset] = mixed

    with wave.open(str(output_wav), "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(SAMPLE_WIDTH)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(out_arr.tobytes())

    return output_wav
