"""
Universal HLS (.m3u8 + 3s MPEG-TS segments) Session Manager for LG webOS, Mobile, Web & Desktop.

Replaces infinite `empty_moov` progressive MP4 streams (which LG webOS `<video>` and mobile players
frequently reject or stall on) with standard Apple HLS Event playlists backed by the 6-connection
loopback HTTP Range Accelerator.
"""
from __future__ import annotations

import asyncio
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator

from app.audio_mixer import MediaProbeInfo, build_ducking_filter
from app.config import CACHE_DIR, find_ffmpeg, settings
from app.tts_engine import SAMPLE_RATE

HLS_ROOT = CACHE_DIR / "hls"
HLS_ROOT.mkdir(parents=True, exist_ok=True)

MAX_CONCURRENT_SESSIONS = 2
IDLE_TIMEOUT_SEC = 45.0
KEEP_SEGMENTS_BEHIND = 20

_SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9_.-]+$")


@dataclass
class HlsSession:
    sid: str
    session_dir: Path
    proc: asyncio.subprocess.Process | None = None
    feeder_task: asyncio.Task | None = None
    last_access: float = field(default_factory=time.monotonic)
    created_at: float = field(default_factory=time.monotonic)
    ready_event: asyncio.Event = field(default_factory=asyncio.Event)
    error: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def playlist_path(self) -> Path:
        return self.session_dir / "index.m3u8"

    def is_alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None


HLS_SESSIONS: dict[str, HlsSession] = {}
_REAPER_TASK: asyncio.Task | None = None


def _sanitize_sid(sid: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "", sid)[:48] or "default"


async def stop_hls_session(sid: str) -> None:
    session = HLS_SESSIONS.pop(sid, None)
    if session is None:
        return
    if session.feeder_task and not session.feeder_task.done():
        session.feeder_task.cancel()
        try:
            await session.feeder_task
        except (asyncio.CancelledError, Exception):
            pass
    if session.proc and session.proc.returncode is None:
        try:
            session.proc.kill()
        except Exception:
            pass
        try:
            await asyncio.wait_for(session.proc.wait(), timeout=3.0)
        except Exception:
            pass
    try:
        shutil.rmtree(session.session_dir, ignore_errors=True)
    except Exception:
        pass


def _trim_old_segments(session: HlsSession) -> None:
    """Keep only the newest KEEP_SEGMENTS_BEHIND `.ts` files to stay well under disk limits."""
    try:
        segs = sorted(session.session_dir.glob("seg_*.ts"))
        if len(segs) > KEEP_SEGMENTS_BEHIND:
            for old_seg in segs[: len(segs) - KEEP_SEGMENTS_BEHIND]:
                old_seg.unlink(missing_ok=True)
    except Exception:
        pass


async def _reaper_loop() -> None:
    while True:
        await asyncio.sleep(15.0)
        now = time.monotonic()
        stale_sids: list[str] = []
        for sid, sess in list(HLS_SESSIONS.items()):
            _trim_old_segments(sess)
            if (now - sess.last_access) > IDLE_TIMEOUT_SEC:
                stale_sids.append(sid)
        for sid in stale_sids:
            await stop_hls_session(sid)


def start_hls_reaper() -> asyncio.Task:
    global _REAPER_TASK
    if _REAPER_TASK is None or _REAPER_TASK.done():
        _REAPER_TASK = asyncio.create_task(_reaper_loop())
    return _REAPER_TASK


async def stop_all_hls_sessions() -> None:
    global _REAPER_TASK
    if _REAPER_TASK and not _REAPER_TASK.done():
        _REAPER_TASK.cancel()
        try:
            await _REAPER_TASK
        except (asyncio.CancelledError, Exception):
            pass
    for sid in list(HLS_SESSIONS.keys()):
        await stop_hls_session(sid)


async def ensure_hls_session(
    sid: str,
    local_accel_url: str,
    probe: MediaProbeInfo,
    pcm_stream: AsyncIterator[bytes] | None,
    duck_volume: float | None = None,
    voice_volume: float | None = None,
    passthrough_audio_spec: str | None = None,
) -> HlsSession:
    """Start or reuse an active HLS muxing session and wait until `seg_00000.ts` is finalized on disk."""
    safe_sid = _sanitize_sid(sid)
    existing = HLS_SESSIONS.get(safe_sid)
    if existing and existing.playlist_path.exists() and (existing.session_dir / "seg_00000.ts").exists():
        existing.last_access = time.monotonic()
        return existing

    # Evict oldest session(s) to enforce MAX_CONCURRENT_SESSIONS (protects Render 512MB RAM)
    if safe_sid not in HLS_SESSIONS and len(HLS_SESSIONS) >= MAX_CONCURRENT_SESSIONS:
        oldest_sid = min(HLS_SESSIONS.items(), key=lambda kv: kv[1].last_access)[0]
        await stop_hls_session(oldest_sid)

    session = HLS_SESSIONS.get(safe_sid)
    if session is None:
        session_dir = HLS_ROOT / safe_sid
        shutil.rmtree(session_dir, ignore_errors=True)
        session_dir.mkdir(parents=True, exist_ok=True)
        session = HlsSession(sid=safe_sid, session_dir=session_dir)
        HLS_SESSIONS[safe_sid] = session

    async with session.lock:
        session.last_access = time.monotonic()
        if session.playlist_path.exists() and (session.session_dir / "seg_00000.ts").exists():
            return session

        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            session.error = "Không tìm thấy FFmpeg."
            raise RuntimeError(session.error)

        # Bitstream filter for Annex-B MPEG-TS compatibility on LG webOS / iOS / hls.js
        bsf_args: list[str] = []
        if probe.video_codec == "h264":
            bsf_args = ["-bsf:v", "h264_mp4toannexb"]
        elif probe.video_codec in {"hevc", "h265"}:
            bsf_args = ["-bsf:v", "hevc_mp4toannexb"]

        seg_pattern = str(session.session_dir / "seg_%05d.ts")
        playlist_file = str(session.playlist_path)

        if pcm_stream is not None and passthrough_audio_spec is None:
            voice_vol = max(0.6, min(2.4, voice_volume if voice_volume is not None else settings.default_voice_volume))
            if probe.has_audio:
                filter_complex = build_ducking_filter(duck_volume, voice_volume, audio_spec=probe.audio_stream_spec)
            else:
                filter_complex = (
                    f"[1:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                    f"volume={voice_vol:.2f}[aout]"
                )
            cmd = [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-threads",
                "2",
                "-i",
                local_accel_url,
                "-probesize",
                "4096",
                "-analyzeduration",
                "0",
                "-thread_queue_size",
                "1024",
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
                *bsf_args,
                "-c:a",
                "aac",
                "-b:a",
                "160k",
                "-ac",
                "2",
                "-f",
                "hls",
                "-hls_time",
                "3",
                "-hls_list_size",
                "0",
                "-hls_playlist_type",
                "event",
                "-hls_segment_type",
                "mpegts",
                "-hls_flags",
                "independent_segments+temp_file",
                "-hls_segment_filename",
                seg_pattern,
                playlist_file,
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            session.proc = proc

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

            session.feeder_task = asyncio.create_task(_feed_pcm())
        else:
            chosen_audio = passthrough_audio_spec or probe.vi_audio_spec or probe.audio_stream_spec
            audio_args = (
                ["-map", chosen_audio, "-c:a", "aac", "-b:a", "160k", "-ac", "2"]
                if probe.has_audio
                else []
            )
            cmd = [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-threads",
                "2",
                "-i",
                local_accel_url,
                "-map",
                probe.video_stream_spec,
                *audio_args,
                "-c:v",
                "copy",
                *bsf_args,
                "-f",
                "hls",
                "-hls_time",
                "3",
                "-hls_list_size",
                "0",
                "-hls_playlist_type",
                "event",
                "-hls_segment_type",
                "mpegts",
                "-hls_flags",
                "independent_segments+temp_file",
                "-hls_segment_filename",
                seg_pattern,
                playlist_file,
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            session.proc = proc

        # Poll every 150ms up to 18s until index.m3u8 exists and references finalized seg_00000.ts
        deadline = time.monotonic() + 18.0
        while time.monotonic() < deadline:
            session.last_access = time.monotonic()
            if session.playlist_path.exists():
                try:
                    txt = session.playlist_path.read_text(encoding="utf-8", errors="ignore")
                    if "seg_00000.ts" in txt and (session.session_dir / "seg_00000.ts").exists():
                        session.ready_event.set()
                        return session
                except Exception:
                    pass
            if proc.returncode is not None:
                session.error = f"FFmpeg HLS exited early with code {proc.returncode}"
                await stop_hls_session(safe_sid)
                raise RuntimeError(session.error)
            await asyncio.sleep(0.15)

        session.error = "Hết thời gian chờ tạo đoạn video HLS đầu tiên (seg_00000.ts)."
        await stop_hls_session(safe_sid)
        raise RuntimeError(session.error)


def read_playlist_text(session: HlsSession) -> str | None:
    session.last_access = time.monotonic()
    if not session.playlist_path.exists():
        return None
    try:
        return session.playlist_path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return None


def get_segment_path(session: HlsSession, filename: str) -> Path | None:
    session.last_access = time.monotonic()
    if not _SAFE_NAME_RE.match(filename) or not filename.endswith(".ts"):
        return None
    path = session.session_dir / filename
    if not path.exists():
        return None
    return path
