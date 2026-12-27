from __future__ import annotations

import asyncio
from pathlib import Path
from typing import AsyncIterator

from app.config import find_ffmpeg, settings


def build_ducking_filter(
    duck_volume: float | None = None,
    voice_volume: float | None = None,
) -> str:
    """
    Build an FFmpeg filter_complex that dynamically ducks (lowers) the original movie audio
    whenever the Vietnamese AI narration track speaks, then restores full movie audio/SFX in pauses.
    """
    duck = max(0.05, min(0.7, duck_volume if duck_volume is not None else settings.default_duck_volume))
    voice_vol = max(0.6, min(2.2, voice_volume if voice_volume is not None else settings.default_voice_volume))
    # Higher ratio = stronger ducking during AI speech
    ratio = round(max(4.0, min(20.0, 1.0 / duck * 2.2)), 1)
    return (
        f"[1:a]volume={voice_vol:.2f},asplit=2[vo_sc][vo_mix];"
        f"[0:a][vo_sc]sidechaincompress="
        f"threshold=0.015:ratio={ratio}:attack=25:release=320:makeup=1[orig_ducked];"
        f"[orig_ducked][vo_mix]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[aout]"
    )


async def stream_dubbed_video(
    video_url: str,
    narration_wav: Path,
    duck_volume: float | None = None,
    voice_volume: float | None = None,
) -> AsyncIterator[bytes]:
    """
    Stream original video (copied without re-encoding for 4K/1080p speed on LG webOS)
    with dynamically ducked original audio + Vietnamese AI narration as fragmented MP4.
    """
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("Không tìm thấy FFmpeg.")

    filter_complex = build_ducking_filter(duck_volume, voice_volume)
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-reconnect",
        "1",
        "-reconnect_streamed",
        "1",
        "-reconnect_delay_max",
        "5",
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
        stderr=asyncio.subprocess.PIPE,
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
    """
    Create a self-contained demo MP4 showing original background sound dynamically ducked
    under real Vietnamese AI narration (used for automatic end-to-end verification & preview).
    """
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("Không tìm thấy FFmpeg.")

    filter_complex = build_ducking_filter(duck_volume, voice_volume)
    cmd = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        # Input 0: synthetic video + ambient original audio (soft chord tone)
        "-f",
        "lavfi",
        "-i",
        f"color=c=#0f172a:s=1280x720:r=24:d={duration_sec}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=220:sample_rate=24000:duration={duration_sec}",
        # Input 2: Vietnamese AI narration WAV
        "-i",
        str(narration_wav),
        "-filter_complex",
        (
            f"[1:a]volume=0.35[bg];"
            f"[2:a]volume={voice_volume:.2f},asplit=2[vo_sc][vo_mix];"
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
