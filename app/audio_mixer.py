from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator
from urllib.parse import urljoin

import httpx

from app.config import find_ffmpeg, settings
from app.tts_engine import SAMPLE_RATE

_VIDEO_STREAM_RE = re.compile(r"Stream #(0:\d+)(?:\[[^\]]*\])?(?:\([^)]*\))?: Video: ([a-zA-Z0-9_]+)")
_AUDIO_STREAM_RE = re.compile(r"Stream #(0:\d+)(?:\[[^\]]*\])?(?:\(([^)]*)\))?: Audio: ([a-zA-Z0-9_]+)")
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_EXTINF_RE = re.compile(r"#EXTINF:\s*([0-9.]+)")
_SMART_UA = "Mozilla/5.0 (SmartTV; Linux; webOS) VieDubAI/8.1"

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
    duration_sec: float = 0.0
    resolved_url: str = ""
    error: str = ""
    probed_at: float = 0.0


_PROBE_CACHE: dict[str, MediaProbeInfo] = {}
_INFLIGHT_PROBES: dict[str, asyncio.Task[MediaProbeInfo]] = {}


async def _probe_m3u8_fast(m3u8_url: str, timeout_sec: float = 5.0) -> MediaProbeInfo:
    """Pure-Python (~0.75s, 0% CPU) HLS master->variant resolver & exact duration probe."""
    try:
        async with httpx.AsyncClient(
            timeout=timeout_sec,
            follow_redirects=True,
            headers={"User-Agent": _SMART_UA},
        ) as client:
            r1 = await client.get(m3u8_url)
            if r1.status_code != 200 or "#EXTM3U" not in r1.text:
                return MediaProbeInfo(reachable=False, error=f"m3u8 HTTP {r1.status_code}")
            txt = r1.text
            variant_url = str(r1.url)
            if "#EXT-X-STREAM-INF" in txt:
                lines = [ln.strip() for ln in txt.splitlines() if ln.strip() and not ln.strip().startswith("#")]
                if lines:
                    variant_url = urljoin(str(r1.url), lines[0])
                    r2 = await client.get(variant_url)
                    if r2.status_code == 200 and "#EXTM3U" in r2.text:
                        txt = r2.text
            extinfs = [float(x) for x in _EXTINF_RE.findall(txt)]
            dur = sum(extinfs)
            if dur <= 10.0 and not extinfs:
                return MediaProbeInfo(reachable=False, error="Empty HLS playlist")
            return MediaProbeInfo(
                reachable=True,
                video_stream_spec="0:v:0",
                video_codec="h264",
                audio_stream_spec="0:a:0",
                has_audio=True,
                duration_sec=dur,
                resolved_url=variant_url,
                probed_at=time.monotonic(),
            )
    except Exception as exc:
        return MediaProbeInfo(reachable=False, error=f"m3u8 probe failed: {type(exc).__name__}")


async def _run_probe(video_url: str, timeout_sec: float = 8.0, seekable_zero: bool = False) -> MediaProbeInfo:
    if ".m3u8" in video_url.lower():
        return await _probe_m3u8_fast(video_url, timeout_sec=min(6.0, timeout_sec))

    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return MediaProbeInfo(reachable=False, error="Missing FFmpeg")

    seek_args = ["-seekable", "0"] if seekable_zero else []
    ua_args = (
        ["-user_agent", _SMART_UA]
        if video_url.startswith(("http://", "https://")) and "127.0.0.1" not in video_url
        else []
    )
    cmd = [
        ffmpeg,
        "-nostdin",
        "-hide_banner",
        *seek_args,
        *ua_args,
        "-analyzeduration",
        "450000",
        "-probesize",
        "450000",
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
        if not seekable_zero:
            # Retry once with -seekable 0 to avoid slow end-of-file MKV Cues seeks
            return await _run_probe(video_url, timeout_sec=6.0, seekable_zero=True)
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

    info = MediaProbeInfo(reachable=True, probed_at=time.monotonic())
    dur_m = _DURATION_RE.search(stderr_text)
    if dur_m:
        info.duration_sec = int(dur_m.group(1)) * 3600 + int(dur_m.group(2)) * 60 + float(dur_m.group(3))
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
                if (
                    lang in {"vie", "vi", "vn"}
                    or "vietnamese" in low_line
                    or "thuyet minh" in low_line
                    or "thuyết minh" in low_line
                ):
                    info.has_native_vi_audio = True
                    info.vi_audio_spec = spec
                score = _ORIGINAL_LANG_PRIORITY.get(lang, 50)
                audio_candidates.append((score, spec, lang))

    if not found_video:
        return MediaProbeInfo(reachable=False, error="No playable video stream found")

    if not audio_candidates:
        info.has_audio = False
    else:
        best = max(enumerate(audio_candidates), key=lambda item: (item[1][0], -item[0]))[1]
        info.audio_stream_spec = best[1]

    return info


async def inspect_source_media(video_url: str, timeout_sec: float = 8.0, cache_key: str | None = None) -> MediaProbeInfo:
    """Cached, deduplicated media stream header inspector (prefers local 6-conn accelerated URL)."""
    ck = cache_key or video_url
    cached = _PROBE_CACHE.get(ck)
    if cached is not None and cached.reachable and (time.monotonic() - cached.probed_at) < 1800:
        return cached

    inflight = _INFLIGHT_PROBES.get(ck)
    if inflight is None or inflight.done():
        inflight = asyncio.create_task(_run_probe(video_url, timeout_sec=timeout_sec))
        _INFLIGHT_PROBES[ck] = inflight

    try:
        res = await asyncio.shield(inflight)
    finally:
        if _INFLIGHT_PROBES.get(ck) is inflight and inflight.done():
            _INFLIGHT_PROBES.pop(ck, None)

    if res.reachable:
        if len(_PROBE_CACHE) > 150:
            _PROBE_CACHE.clear()
        _PROBE_CACHE[ck] = res
    return res


def build_ducking_filter(
    duck_volume: float | None = None,
    voice_volume: float | None = None,
    audio_spec: str = "0:a:0",
) -> str:
    """
    Crisp cinema audio ducking:
    - Fast 15ms attack drops original dialogue cleanly the instant the Vietnamese narrator speaks.
    - Smooth 240ms release restores ambient movie soundtracks & SFX right after each sentence.
    """
    duck = max(0.05, min(0.7, duck_volume if duck_volume is not None else settings.default_duck_volume))
    voice_vol = max(0.6, min(2.4, voice_volume if voice_volume is not None else settings.default_voice_volume))
    ratio = round(max(4.5, min(20.0, 1.0 / duck * 2.3)), 1)
    return (
        f"[1:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
        f"volume={voice_vol:.2f},asplit=2[vo_sc][vo_mix];"
        f"[{audio_spec}]aformat=sample_fmts=fltp:channel_layouts=stereo,aresample=48000[orig_st];"
        f"[orig_st][vo_sc]sidechaincompress="
        f"threshold=0.012:ratio={ratio}:attack=15:release=240:makeup=1[orig_ducked];"
        f"[orig_ducked][vo_mix]amix=inputs=2:duration=first:dropout_transition=1:normalize=0[aout]"
    )


async def stream_dubbed_video_realtime(
    video_url: str,
    pcm_stream: AsyncIterator[bytes],
    probe: MediaProbeInfo,
    duck_volume: float | None = None,
    voice_volume: float | None = None,
) -> AsyncIterator[bytes]:
    """
    Legacy `/play/{token}/viedub.mp4` fallback muxer (fixed: NO `-max_interleave_delta 0`,
    NO `-frag_duration`, NO `-fflags +nobuffer`, and `stderr=DEVNULL` to prevent deadlocks).
    """
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("Không tìm thấy FFmpeg.")

    voice_vol = max(0.6, min(2.4, voice_volume if voice_volume is not None else settings.default_voice_volume))
    if probe.has_audio:
        filter_complex = build_ducking_filter(duck_volume, voice_volume, audio_spec=probe.audio_stream_spec)
    else:
        filter_complex = (
            f"[1:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"volume={voice_vol:.2f}[aout]"
        )

    video_tag_args = ["-tag:v", "hvc1"] if probe.video_codec in {"hevc", "h265"} else []

    is_hls_in = ".m3u8" in video_url.lower()
    in_opts = (
        ["-user_agent", _SMART_UA, "-analyzeduration", "2500000", "-probesize", "2500000"]
        if is_hls_in
        else []
    )
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-threads",
        "2",
        *in_opts,
        "-i",
        video_url,
        "-thread_queue_size",
        "1024",
        "-probesize",
        "4096",
        "-analyzeduration",
        "0",
        "-f",
        "s16le",
        "-ar",
        str(SAMPLE_RATE),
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
        "-aac_coder",
        "fast",
        "-b:a",
        "128k",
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
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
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
            chunk = await proc.stdout.read(131072)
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
    """Legacy `/play/` remux passthrough (fixed: clean fMP4 flags + stderr=DEVNULL)."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("Không tìm thấy FFmpeg.")

    video_tag_args = ["-tag:v", "hvc1"] if probe.video_codec in {"hevc", "h265"} else []
    chosen_audio = audio_spec or probe.vi_audio_spec or probe.audio_stream_spec
    map_args = ["-map", probe.video_stream_spec]
    if probe.has_audio:
        map_args.extend(["-map", chosen_audio, "-c:a", "aac", "-aac_coder", "fast", "-b:a", "128k", "-ac", "2"])

    is_hls_in = ".m3u8" in video_url.lower()
    in_opts = (
        ["-user_agent", _SMART_UA, "-analyzeduration", "2500000", "-probesize", "2500000"]
        if is_hls_in
        else []
    )
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-threads",
        "2",
        *in_opts,
        "-i",
        video_url,
        *map_args,
        "-c:v",
        "copy",
        *video_tag_args,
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
            chunk = await proc.stdout.read(131072)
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


async def create_demo_dubbed_video(
    output_mp4: Path,
    narration_wav: Path,
    duck_volume: float = 0.20,
    voice_volume: float = 1.45,
    duration_sec: int = 12,
) -> Path:
    """Create a self-contained demo MP4 showing original background sound dynamically ducked under crisp Vietnamese voice."""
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
            f"[bg][vo_sc]sidechaincompress=threshold=0.012:ratio=11:attack=15:release=240:makeup=1[orig_ducked];"
            f"[orig_ducked][vo_mix]amix=inputs=2:duration=first:dropout_transition=1:normalize=0[aout]"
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
        "160k",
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
