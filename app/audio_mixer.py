from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator

from app.config import find_ffmpeg, settings

_VIDEO_STREAM_RE = re.compile(r"Stream #(0:\d+)(?:\([^)]*\))?: Video: ([a-zA-Z0-9_]+)")
_AUDIO_STREAM_RE = re.compile(r"Stream #(0:\d+)(?:\(([^)]*)\))?: Audio: ([a-zA-Z0-9_]+)")

_ORIGINAL_LANG_PRIORITY = {
    "eng": 100,
    "en": 100,
    "jpn": 95,
    "ja": 95,
    "kor": 95,
    "ko": 95,
    "zho": 92,
    "chi": 92,
    "zh": 92,
    "fra": 88,
    "fre": 88,
    "spa": 88,
    "deu": 85,
    "ger": 85,
    "ita": 85,
    "tha": 85,
    "und": 60,
    "": 55,
    # Secondary dub languages commonly bundled in multi-audio releases (deprioritized)
    "rus": 15,
    "ukr": 15,
    "hin": 10,
    "tam": 10,
    "tel": 10,
    "mal": 10,
    "kan": 10,
}


@dataclass
class MediaProbeInfo:
    reachable: bool = True
    video_stream_spec: str = "0:v:0"
    video_codec: str = "h264"
    audio_stream_spec: str = "0:a:0"
    has_audio: bool = True
    has_native_vi_audio: bool = False
    vi_audio_spec: str | None = None
    audio_langs: list[str] = field(default_factory=list)
    error: str = ""


async def inspect_source_media(video_url: str, timeout_sec: float = 5.5) -> MediaProbeInfo:
    """
    Fast (< 1s) header inspection using FFmpeg itself (works with or without ffprobe).
    Verifies URL reachability, detects video codec (h264 vs hevc for hvc1 tag),
    and selects original audio (e.g. English) instead of Hindi/Russian dub tracks.
    """
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return MediaProbeInfo(reachable=False, error="Missing FFmpeg")

    cmd = [
        ffmpeg,
        "-nostdin",
        "-hide_banner",
        "-user_agent",
        "Mozilla/5.0 (SmartTV; Linux; Tizen/webOS) VieDubAI/2.0",
        "-analyzeduration",
        "1500000",
        "-probesize",
        "1500000",
        "-i",
        video_url,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    except asyncio.TimeoutError:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        return MediaProbeInfo(reachable=False, error="Upstream stream timed out")

    stderr_text = stderr_bytes.decode("utf-8", errors="ignore")
    if any(
        err in stderr_text
        for err in (
            "Server returned 4",
            "Server returned 5",
            "Error opening input",
            "Invalid data found when processing input",
            "Connection refused",
            "No such file or directory",
        )
    ):
        return MediaProbeInfo(reachable=False, error=stderr_text.strip().splitlines()[-1][:160])

    info = MediaProbeInfo(reachable=True)
    found_video = False
    audio_candidates: list[tuple[int, str, str]] = []

    for line in stderr_text.splitlines():
        if "Video:" in line and "(attached pic)" not in line.lower() and not found_video:
            vm = _VIDEO_STREAM_RE.search(line)
            if vm:
                info.video_stream_spec = vm.group(1)
                info.video_codec = vm.group(2).lower()
                found_video = True
        elif "Audio:" in line:
            am = _AUDIO_STREAM_RE.search(line)
            if am:
                spec = am.group(1)
                lang = (am.group(2) or "").strip().lower()
                info.audio_langs.append(lang or "und")
                low_line = line.lower()
                if lang in {"vie", "vi", "vn"} or "vietnamese" in low_line or "thuyet minh" in low_line or "thuyết minh" in low_line:
                    info.has_native_vi_audio = True
                    info.vi_audio_spec = spec
                score = _ORIGINAL_LANG_PRIORITY.get(lang, 50)
                audio_candidates.append((score, spec, lang))

    if not found_video:
        return MediaProbeInfo(reachable=False, error="No playable video stream found (likely webpage URL)")

    if not audio_candidates:
        info.has_audio = False
    else:
        # Pick highest-priority original language track (stable order for ties)
        best = max(enumerate(audio_candidates), key=lambda item: (item[1][0], -item[0]))[1]
        info.audio_stream_spec = best[1]

    return info


def build_ducking_filter(
    duck_volume: float | None = None,
    voice_volume: float | None = None,
    audio_spec: str = "0:a:0",
) -> str:
    """
    Build an FFmpeg filter_complex that normalizes both tracks to 48kHz stereo,
    dynamically ducks the original movie audio whenever Vietnamese AI narration speaks,
    and restores full movie audio/SFX in silent pauses.
    """
    duck = max(0.05, min(0.7, duck_volume if duck_volume is not None else settings.default_duck_volume))
    voice_vol = max(0.6, min(2.2, voice_volume if voice_volume is not None else settings.default_voice_volume))
    ratio = round(max(4.0, min(20.0, 1.0 / duck * 2.2)), 1)
    return (
        f"[1:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
        f"volume={voice_vol:.2f},asplit=2[vo_sc][vo_mix];"
        f"[{audio_spec}]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[orig_st];"
        f"[orig_st][vo_sc]sidechaincompress="
        f"threshold=0.015:ratio={ratio}:attack=25:release=320:makeup=1[orig_ducked];"
        f"[orig_ducked][vo_mix]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[aout]"
    )


async def stream_dubbed_video_realtime(
    video_url: str,
    pcm_stream: AsyncIterator[bytes],
    probe: MediaProbeInfo,
    duck_volume: float | None = None,
    voice_volume: float | None = None,
) -> AsyncIterator[bytes]:
    """
    Real-time low-latency (< 3s TTFB) & ultra-low-RAM (< 25 MB) video + AI dubbing muxer.
    Copies original 1080p/4K video bit-for-bit, tags HEVC as hvc1 for LG webOS compatibility,
    and mixes live-streamed 24kHz PCM AI narration into stereo AAC fMP4.
    """
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("Không tìm thấy FFmpeg.")

    voice_vol = max(0.6, min(2.2, voice_volume if voice_volume is not None else settings.default_voice_volume))
    if probe.has_audio:
        filter_complex = build_ducking_filter(duck_volume, voice_volume, audio_spec=probe.audio_stream_spec)
    else:
        filter_complex = f"[1:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,volume={voice_vol:.2f}[aout]"

    video_tag_args = ["-tag:v", "hvc1"] if probe.video_codec in {"hevc", "h265"} else []

    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-user_agent",
        "Mozilla/5.0 (SmartTV; Linux; Tizen/webOS) VieDubAI/2.0",
        "-reconnect",
        "1",
        "-reconnect_streamed",
        "1",
        "-reconnect_delay_max",
        "5",
        "-analyzeduration",
        "2000000",
        "-probesize",
        "2000000",
        "-thread_queue_size",
        "512",
        "-i",
        video_url,
        "-thread_queue_size",
        "512",
        "-probesize",
        "32768",
        "-analyzeduration",
        "200000",
        "-f",
        "s16le",
        "-ar",
        "24000",
        "-ac",
        "1",
        "-i",
        "pipe:0",
        "-filter_complex",
        filter_complex,
        "-map",
        probe.video_stream_spec,
        "-map",
        "[aout]",
        "-c:v",
        "copy",
        *video_tag_args,
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-ac",
        "2",
        "-movflags",
        "frag_keyframe+empty_moov+default_base_moof",
        "-flush_packets",
        "1",
        "-f",
        "mp4",
        "pipe:1",
    ]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    async def _feed_pcm() -> None:
        assert proc.stdin is not None
        try:
            async for pcm_chunk in pcm_stream:
                if proc.returncode is not None or proc.stdin.is_closing():
                    break
                proc.stdin.write(pcm_chunk)
                await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, asyncio.CancelledError):
            pass
        except Exception:
            pass
        finally:
            try:
                if not proc.stdin.is_closing():
                    proc.stdin.close()
            except Exception:
                pass

    feeder_task = asyncio.create_task(_feed_pcm())
    try:
        assert proc.stdout is not None
        while True:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                break
            yield chunk
    finally:
        if not feeder_task.done():
            feeder_task.cancel()
            try:
                await feeder_task
            except (asyncio.CancelledError, Exception):
                pass
        if proc.returncode is None:
            try:
                proc.kill()
            except Exception:
                pass
            await proc.wait()


async def stream_passthrough_video(
    video_url: str,
    probe: MediaProbeInfo,
    audio_spec: str | None = None,
) -> AsyncIterator[bytes]:
    """Remux video + existing audio (e.g. native Vietnamese track or no-subtitle fallback) into webOS-ready fMP4."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("Không tìm thấy FFmpeg.")

    video_tag_args = ["-tag:v", "hvc1"] if probe.video_codec in {"hevc", "h265"} else []
    chosen_audio = audio_spec or probe.vi_audio_spec or probe.audio_stream_spec
    map_args = ["-map", probe.video_stream_spec]
    if probe.has_audio:
        map_args.extend(["-map", chosen_audio, "-c:a", "aac", "-b:a", "192k", "-ac", "2"])

    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-user_agent",
        "Mozilla/5.0 (SmartTV; Linux; Tizen/webOS) VieDubAI/2.0",
        "-reconnect",
        "1",
        "-reconnect_streamed",
        "1",
        "-reconnect_delay_max",
        "5",
        "-analyzeduration",
        "2000000",
        "-probesize",
        "2000000",
        "-i",
        video_url,
        *map_args,
        "-c:v",
        "copy",
        *video_tag_args,
        "-movflags",
        "frag_keyframe+empty_moov+default_base_moof",
        "-flush_packets",
        "1",
        "-f",
        "mp4",
        "pipe:1",
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        assert proc.stdout is not None
        while True:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                break
            yield chunk
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except Exception:
                pass
            await proc.wait()


async def stream_dubbed_video(
    video_url: str,
    narration_wav: Path,
    duck_volume: float | None = None,
    voice_volume: float | None = None,
) -> AsyncIterator[bytes]:
    """Legacy static-WAV helper kept for compatibility."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("Không tìm thấy FFmpeg.")

    filter_complex = build_ducking_filter(duck_volume, voice_volume)
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        video_url,
        "-i",
        str(narration_wav),
        "-filter_complex",
        filter_complex,
        "-map",
        "0:v:0",
        "-map",
        "[aout]",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-ac",
        "2",
        "-movflags",
        "frag_keyframe+empty_moov+default_base_moof",
        "-f",
        "mp4",
        "pipe:1",
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        assert proc.stdout is not None
        while True:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                break
            yield chunk
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def create_demo_dubbed_video(
    output_mp4: Path,
    narration_wav: Path,
    duck_volume: float = 0.20,
    voice_volume: float = 1.40,
    duration_sec: int = 12,
) -> Path:
    """Create a self-contained demo MP4 showing original background sound dynamically ducked under Vietnamese AI narration."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("Không tìm thấy FFmpeg.")

    cmd = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"color=c=#0f172a:s=1280x720:r=24:d={duration_sec}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=220:sample_rate=24000:duration={duration_sec}",
        "-i",
        str(narration_wav),
        "-filter_complex",
        (
            f"[1:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,volume=0.35[bg];"
            f"[2:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,volume={voice_volume:.2f},asplit=2[vo_sc][vo_mix];"
            f"[bg][vo_sc]sidechaincompress=threshold=0.015:ratio=10:attack=25:release=320:makeup=1[orig_ducked];"
            f"[orig_ducked][vo_mix]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[aout]"
        ),
        "-map",
        "0:v:0",
        "-map",
        "[aout]",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-ac",
        "2",
        "-shortest",
        str(output_mp4),
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg demo failed: {stderr.decode('utf-8', errors='ignore')}")
    return output_mp4
