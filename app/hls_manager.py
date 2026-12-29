"""
VieDub AI v5.0 — Seekable VOD HLS Session Manager (Plex/Jellyfin pattern).

Immediately serves a complete RFC 8216 `#EXT-X-PLAYLIST-TYPE:VOD` playlist ending with
`#EXT-X-ENDLIST` so LG webOS, mobile, web, and desktop Stremio players display the full movie
timeline and allow seeking directly to 50% or any minute. Segment requests (`seg_XXXXX.ts`)
NEVER return premature HTTP 404 while FFmpeg is writing them; they await completion or trigger
an on-demand FFmpeg seek (`-ss` + `-output_ts_offset` + `-avoid_negative_ts make_non_negative`
+ `-start_number`) seamlessly reusing the same subtitle future!
"""
from __future__ import annotations

import asyncio
import math
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

from app.audio_mixer import MediaProbeInfo, build_ducking_filter
from app.config import CACHE_DIR, find_ffmpeg, settings
from app.tts_engine import SAMPLE_RATE, stream_narration_pcm

HLS_ROOT = CACHE_DIR / "hls"
HLS_ROOT.mkdir(parents=True, exist_ok=True)

SEG_DURATION = max(4, min(12, settings.hls_segment_seconds))
IDLE_TIMEOUT_SEC = 90.0
KEEP_SEGMENTS_BEHIND = 24
DEFAULT_FALLBACK_DURATION_SEC = 7200.0
_SMART_TV_UA = "Mozilla/5.0 (SmartTV; Linux; webOS) VieDubAI/5.0"

_SEG_INDEX_RE = re.compile(r"^seg_(\d{5})\.ts$")


@dataclass
class HlsSession:
    sid: str
    session_dir: Path
    video_input_url: str
    is_direct_http: bool
    probe: MediaProbeInfo
    duration_sec: float
    total_segments: int
    seg_duration: int
    media_type: str
    video_id: str
    voice: str
    duck_volume: float
    voice_volume: float
    speech_speed: float
    gemini_key: str
    azure_key: str = ""
    azure_region: str = "southeastasia"
    fpt_key: str = ""
    video_mode: str = "copy"
    passthrough_audio_spec: str | None = None
    sub_task: asyncio.Task | None = None
    proc: asyncio.subprocess.Process | None = None
    feeder_task: asyncio.Task | None = None
    worker_start_seg: int = -1
    generation: int = 0
    seek_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_access: float = field(default_factory=time.monotonic)
    created_at: float = field(default_factory=time.monotonic)
    error: str | None = None

    def is_alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None


HLS_SESSIONS: dict[str, HlsSession] = {}
_REAPER_TASK: asyncio.Task | None = None
LAST_HLS_ERROR: str = ""


def get_last_hls_error() -> str:
    return LAST_HLS_ERROR


def _record_session_error(session: HlsSession) -> None:
    global LAST_HLS_ERROR
    err_path = session.session_dir / "ffmpeg.log"
    msg = f"ffmpeg rc={session.proc.returncode if session.proc else '?'}"
    if err_path.exists():
        try:
            tail = err_path.read_text(encoding="utf-8", errors="ignore").strip()[-500:]
            if tail:
                msg = f"{msg}: {tail}"
        except OSError:
            pass
    session.error = msg
    LAST_HLS_ERROR = msg


def _sanitize_sid(sid: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "", sid)[:48] or "default"


def parse_segment_index(filename: str) -> int | None:
    m = _SEG_INDEX_RE.match(filename)
    if not m:
        return None
    return int(m.group(1))


def build_vod_playlist(duration_sec: float, seg_duration: int = SEG_DURATION) -> str:
    """Build a complete RFC 8216 VOD HLS playlist covering the entire movie duration."""
    eff_dur = duration_sec if duration_sec >= 60.0 else DEFAULT_FALLBACK_DURATION_SEC
    seg_d = max(4, min(12, int(seg_duration)))
    total_segs = max(1, math.ceil(eff_dur / seg_d))
    target_dur = max(15, seg_d + 6)
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        f"#EXT-X-TARGETDURATION:{target_dur}",
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        "#EXT-X-INDEPENDENT-SEGMENTS",
    ]
    for i in range(total_segs):
        if i == total_segs - 1:
            rem = eff_dur - (i * seg_d)
            d = rem if rem > 0.2 else float(seg_d)
        else:
            d = float(seg_d)
        lines.append(f"#EXTINF:{d:.3f},")
        lines.append(f"seg_{i:05d}.ts")
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def _clear_segment_files(session_dir: Path) -> None:
    try:
        for p in session_dir.iterdir():
            name = p.name
            if name.startswith("seg_") or name.startswith("worker.m3u8"):
                try:
                    p.unlink(missing_ok=True)
                except Exception:
                    pass
    except Exception:
        pass


async def _stop_worker(session: HlsSession) -> None:
    if session.feeder_task and not session.feeder_task.done():
        session.feeder_task.cancel()
        try:
            await session.feeder_task
        except (asyncio.CancelledError, Exception):
            pass
    session.feeder_task = None

    if session.proc and session.proc.returncode is None:
        try:
            session.proc.kill()
        except Exception:
            pass
        try:
            await asyncio.wait_for(session.proc.wait(), timeout=3.0)
        except Exception:
            pass
    session.proc = None


async def stop_hls_session(sid: str) -> None:
    session = HLS_SESSIONS.pop(sid, None)
    if session is None:
        return
    await _stop_worker(session)
    if session.sub_task and not session.sub_task.done():
        session.sub_task.cancel()
        try:
            await session.sub_task
        except (asyncio.CancelledError, Exception):
            pass
    try:
        shutil.rmtree(session.session_dir, ignore_errors=True)
    except Exception:
        pass


def _is_segment_finalized(session: HlsSession, seg_idx: int) -> Path | None:
    """
    Atomic segment readiness check (prevents serving 0-byte/truncated files on Debian FFmpeg 5.1).
    A segment is finalized ONLY when it is > 4 KB AND listed in `worker.m3u8` (or FFmpeg exited rc=0).
    """
    name = f"seg_{seg_idx:05d}.ts"
    path = session.session_dir / name
    try:
        if not path.exists() or path.stat().st_size <= 4096:
            return None
    except OSError:
        return None

    m3u8 = session.session_dir / "worker.m3u8"
    if m3u8.exists():
        try:
            if name in m3u8.read_text(encoding="utf-8", errors="ignore"):
                return path
        except OSError:
            pass

    if session.proc is not None and session.proc.returncode == 0:
        return path
    return None


def _highest_ready_seg(session: HlsSession) -> int:
    highest = session.worker_start_seg
    m3u8 = session.session_dir / "worker.m3u8"
    if m3u8.exists():
        try:
            txt = m3u8.read_text(encoding="utf-8", errors="ignore")
            for m in re.findall(r"seg_(\d{5})\.ts", txt):
                idx = int(m)
                if idx > highest:
                    highest = idx
        except OSError:
            pass
    return highest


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


async def _start_worker_at(session: HlsSession, start_seg: int) -> None:
    """Restart FFmpeg worker starting at `start_seg` (caller MUST hold `session.seek_lock`)."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        session.error = "Không tìm thấy FFmpeg."
        raise RuntimeError(session.error)

    await _stop_worker(session)
    _clear_segment_files(session.session_dir)

    session.generation += 1
    session.worker_start_seg = start_seg
    session.error = None
    session.last_access = time.monotonic()

    seek_sec = float(start_seg * session.seg_duration)
    use_tv720 = session.video_mode == "tv720" and settings.allow_tv720
    threads = str(min(4, max(2, settings.cpu_cores))) if use_tv720 else ("1" if settings.is_render else "2")

    input_opts: list[str] = []
    is_hls_input = ".m3u8" in session.video_input_url.lower()
    if session.is_direct_http:
        if is_hls_input:
            input_opts.extend(
                [
                    "-user_agent",
                    _SMART_TV_UA,
                    "-analyzeduration",
                    "2500000",
                    "-probesize",
                    "2500000",
                ]
            )
        else:
            input_opts.extend(
                [
                    "-user_agent",
                    _SMART_TV_UA,
                    "-reconnect",
                    "1",
                    "-reconnect_streamed",
                    "1",
                    "-reconnect_delay_max",
                    "2",
                    "-rw_timeout",
                    "15000000",
                ]
            )
    if seek_sec > 0.0:
        input_opts.extend(["-ss", f"{seek_sec:.3f}"])

    if use_tv720:
        video_args = [
            "-vf",
            "scale='min(1280,iw)':-2",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-tune",
            "zerolatency",
            "-profile:v",
            "main",
            "-level",
            "3.1",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "25",
            "-maxrate",
            "1800k",
            "-bufsize",
            "3600k",
            "-g",
            "48",
            "-keyint_min",
            "48",
            "-sc_threshold",
            "0",
        ]
    else:
        video_args = ["-c:v", "copy"]
        if session.probe.video_codec == "h264":
            video_args.extend(["-bsf:v", "h264_mp4toannexb"])
        elif session.probe.video_codec in {"hevc", "h265"}:
            video_args.extend(["-bsf:v", "hevc_mp4toannexb", "-tag:v", "hvc1"])

    ts_args = ["-avoid_negative_ts", "make_non_negative"]
    if seek_sec > 0.0:
        ts_args.extend(["-output_ts_offset", f"{seek_sec:.3f}"])

    seg_pattern = str(session.session_dir / "seg_%05d.ts")
    worker_m3u8 = str(session.session_dir / "worker.m3u8")
    hls_args = [
        *ts_args,
        "-f",
        "hls",
        "-hls_time",
        str(session.seg_duration),
        "-hls_list_size",
        "0",
        "-hls_segment_type",
        "mpegts",
        "-hls_flags",
        "independent_segments+temp_file",
        "-start_number",
        str(start_seg),
        "-hls_segment_filename",
        seg_pattern,
        worker_m3u8,
    ]

    if session.passthrough_audio_spec is None:
        voice_vol = max(0.6, min(2.4, session.voice_volume))
        if session.probe.has_audio:
            filter_complex = build_ducking_filter(
                session.duck_volume,
                session.voice_volume,
                audio_spec=session.probe.audio_stream_spec,
            )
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
            threads,
            *input_opts,
            "-i",
            session.video_input_url,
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
            session.probe.video_stream_spec,
            "-map",
            "[aout]",
            *video_args,
            "-c:a",
            "aac",
            "-aac_coder",
            "fast",
            "-b:a",
            "128k",
            "-ac",
            "2",
            *hls_args,
        ]
        err_fh = open(session.session_dir / "ffmpeg.log", "wb")
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=err_fh,
            )
        finally:
            err_fh.close()
        session.proc = proc

        pcm_stream = stream_narration_pcm(
            cues_future=session.sub_task,
            cache_key=f"{session.media_type}:{session.video_id}",
            voice=session.voice,
            gemini_api_key=session.gemini_key or None,
            speech_speed=session.speech_speed,
            start_offset_ms=int(seek_sec * 1000),
            azure_key=session.azure_key or None,
            azure_region=session.azure_region or None,
            fpt_key=session.fpt_key or None,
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

        session.feeder_task = asyncio.create_task(_feed_pcm())
    else:
        chosen_audio = session.passthrough_audio_spec or session.probe.vi_audio_spec or session.probe.audio_stream_spec
        audio_args = (
            ["-map", chosen_audio, "-c:a", "aac", "-aac_coder", "fast", "-b:a", "128k", "-ac", "2"]
            if session.probe.has_audio
            else []
        )
        cmd = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-threads",
            threads,
            *input_opts,
            "-i",
            session.video_input_url,
            "-map",
            session.probe.video_stream_spec,
            *audio_args,
            *video_args,
            *hls_args,
        ]
        err_fh = open(session.session_dir / "ffmpeg.log", "wb")
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=err_fh,
            )
        finally:
            err_fh.close()
        session.proc = proc


async def _ensure_worker_started(session: HlsSession, start_seg: int) -> None:
    try:
        async with session.seek_lock:
            if session.worker_start_seg == -1 or not session.is_alive():
                await _start_worker_at(session, start_seg)
    except Exception as exc:
        session.error = str(exc)


async def ensure_vod_session(
    sid: str,
    video_input_url: str,
    is_direct_http: bool,
    probe: MediaProbeInfo,
    media_type: str,
    video_id: str,
    voice: str,
    duck_volume: float,
    voice_volume: float,
    speech_speed: float,
    gemini_key: str,
    sub_task: asyncio.Task | None = None,
    passthrough_audio_spec: str | None = None,
    start_seg: int = 0,
    azure_key: str = "",
    azure_region: str = "southeastasia",
    fpt_key: str = "",
    video_mode: str = "copy",
) -> HlsSession:
    """Create or reuse a seekable VOD HLS session without blocking playlist delivery."""
    safe_sid = _sanitize_sid(sid)
    existing = HLS_SESSIONS.get(safe_sid)
    if existing is not None:
        existing.last_access = time.monotonic()
        if video_input_url and existing.video_input_url != video_input_url:
            existing.video_input_url = video_input_url
            existing.is_direct_http = is_direct_http
        if sub_task is not None and existing.sub_task is None:
            existing.sub_task = sub_task
        elif sub_task is not None and sub_task is not existing.sub_task and not sub_task.done():
            sub_task.cancel()
        return existing

    max_sessions = max(1, settings.max_hls_sessions)
    while safe_sid not in HLS_SESSIONS and len(HLS_SESSIONS) >= max_sessions:
        oldest_sid = min(HLS_SESSIONS.items(), key=lambda kv: kv[1].last_access)[0]
        await stop_hls_session(oldest_sid)

    eff_dur = probe.duration_sec if probe.duration_sec >= 60.0 else DEFAULT_FALLBACK_DURATION_SEC
    total_segs = max(1, math.ceil(eff_dur / SEG_DURATION))
    session_dir = HLS_ROOT / safe_sid
    shutil.rmtree(session_dir, ignore_errors=True)
    session_dir.mkdir(parents=True, exist_ok=True)

    session = HlsSession(
        sid=safe_sid,
        session_dir=session_dir,
        video_input_url=video_input_url,
        is_direct_http=is_direct_http,
        probe=probe,
        duration_sec=eff_dur,
        total_segments=total_segs,
        seg_duration=SEG_DURATION,
        media_type=media_type,
        video_id=video_id,
        voice=voice,
        duck_volume=duck_volume,
        voice_volume=voice_volume,
        speech_speed=speech_speed,
        gemini_key=gemini_key,
        azure_key=azure_key,
        azure_region=azure_region,
        fpt_key=fpt_key,
        video_mode="tv720" if (video_mode == "tv720" and settings.allow_tv720) else "copy",
        passthrough_audio_spec=passthrough_audio_spec,
        sub_task=sub_task,
    )
    HLS_SESSIONS[safe_sid] = session
    clamped_start = max(0, min(total_segs - 1, start_seg))
    asyncio.create_task(_ensure_worker_started(session, clamped_start))
    return session


async def get_or_seek_segment(
    session: HlsSession,
    seg_idx: int,
    timeout_sec: float = 24.0,
) -> Path | None:
    """
    Return `seg_{seg_idx:05d}.ts` once finalized.
    - Already on disk -> immediate return.
    - Near the active FFmpeg cursor -> wait seamlessly (NO premature 404!).
    - Outside the active window (user seeked / jumped to 50%) -> restart FFmpeg at `seg_idx`!
    """
    session.last_access = time.monotonic()
    if seg_idx < 0 or seg_idx >= session.total_segments:
        return None

    ready = _is_segment_finalized(session, seg_idx)
    if ready is not None:
        return ready

    def _is_covered() -> bool:
        return (
            session.is_alive()
            and session.worker_start_seg >= 0
            and session.worker_start_seg <= seg_idx <= (_highest_ready_seg(session) + 4)
        )

    if not _is_covered():
        async with session.seek_lock:
            ready = _is_segment_finalized(session, seg_idx)
            if ready is not None:
                return ready
            if not _is_covered():
                await _start_worker_at(session, seg_idx)

    my_gen = session.generation
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        session.last_access = time.monotonic()
        ready = _is_segment_finalized(session, seg_idx)
        if ready is not None:
            return ready
        if session.generation != my_gen:
            return None
        if session.proc is not None and session.proc.returncode is not None:
            if session.proc.returncode != 0:
                _record_session_error(session)
            await asyncio.sleep(0.05)
            return _is_segment_finalized(session, seg_idx)
        await asyncio.sleep(0.10)

    return _is_segment_finalized(session, seg_idx)
