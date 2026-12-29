from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import time
import zlib
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse

from app.audio_mixer import (
    MediaProbeInfo,
    create_demo_dubbed_video,
    inspect_source_media,
    stream_dubbed_video_realtime,
    stream_passthrough_video,
)
from app.config import (
    CACHE_DIR,
    VOICE_OPTIONS,
    find_ffmpeg,
    find_ffprobe,
    get_base_url,
    get_lan_ip,
    settings,
)
from app.detector import detect_dub_from_metadata
from app.hls_manager import (
    HLS_SESSIONS,
    HlsSession,
    build_vod_playlist,
    ensure_vod_session,
    get_last_hls_error,
    get_or_seek_segment,
    parse_segment_index,
    start_hls_reaper,
    stop_all_hls_sessions,
)
from app.kkphim_source import fetch_kkphim_streams
from app.range_accelerator import (
    get_accel_target,
    probe_accel_target,
    register_accel_url,
    stream_accelerated_range,
)
from app.srt_utils import SubtitleCue, format_srt
from app.subtitles import resolve_best_subtitle
from app.translator import translate_cues_to_vietnamese, translate_text_batch
from app.tts_engine import (
    build_narration_track,
    stream_narration_pcm,
    synthesize_cue_mp3,
    warmup_tts_engine,
)


@asynccontextmanager
async def _lifespan(app_instance: FastAPI):
    warm_task = asyncio.create_task(warmup_tts_engine())
    reaper_task = start_hls_reaper()
    try:
        yield
    finally:
        if not warm_task.done():
            warm_task.cancel()
        if not reaper_task.done():
            reaper_task.cancel()
        await stop_all_hls_sessions()


app = FastAPI(title="VieDub AI v8.2 — Smart Cloud/VN Routing + Safe MP4 Fallback", lifespan=_lifespan)

WEB_TV_DIR = Path(__file__).resolve().parent / "web_tv"
_DEFAULT_TV_UPSTREAMS = [
    "https://hdhub.thevolecitor.qzz.io/eyJ0b3Jib3giOiJ1bnNldCIsInF1YWxpdGllcyI6IjIxNjBwLDEwODBwIiwic29ydCI6ImRlc2MiLCJjYXRhbG9ncyI6IiJ9",
    "https://kr-thuyetminh-nuvio-addon.onrender.com",
    "https://aiostreams.stremio.ru/stremio/e2015721-78af-475b-b579-333e6a2934f8/eyJpIjoiTytPa1o2cktLbVljN0FnZllFVy83dz09IiwiZSI6IjgzM2gxNkdlVFdILy9VNXBLaEtvMFo0NzR4b0dRSEUxRDBwR3dGTmwxTGc9IiwidCI6ImEifQ",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Type", "Accept-Ranges", "Content-Length", "Content-Range", "Cache-Control"],
)

DEMO_LOCK = asyncio.Lock()
_PREWARMED_MOVIES: set[str] = set()
_UPSTREAM_HTTP: httpx.AsyncClient | None = None
_UPSTREAM_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}

_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)", re.IGNORECASE)

_BLOCKED_STREAM_PATTERNS = (
    "hubcloud.",
    "hubdrive.",
    "gdflix.",
    "filepress.",
    "gdtot.",
    "drive.google.com/file/",
    "pixeldrain.com/u/",
    "video-downloads.googleusercontent.com",
)

_FAST_CDN_PATTERNS = (
    "r2.cloudflarestorage.com",
    "real-debrid.",
    "rdb.so",
    "torbox.",
    "alldebrid.",
    "premiumize.",
    "debrid-link.",
    "easynews",
    "pixeldrain.com/api/file/",
    "workers.dev",
)

_VOICE_SHORT_NAMES = {
    "vi-VN-HoaiMyNeural": "Hoài My",
    "vi-VN-NamMinhNeural": "Nam Minh",
    "vi-VN-HoaiMyFast": "Hoài My Nhanh",
    "vi-VN-NamMinhFast": "Nam Minh Nhanh",
}


def _bound_port(request: Request | None = None) -> int:
    env_port = os.getenv("PORT")
    if env_port and env_port.isdigit():
        return int(env_port)
    if request is not None and request.url.port:
        return int(request.url.port)
    return int(settings.port)


def _local_accel_url(direct_url: str, request: Request | None = None) -> tuple[str, str]:
    aid = register_accel_url(direct_url)
    port = _bound_port(request)
    return aid, f"http://127.0.0.1:{port}/internal/accel/{aid}"


def _media_input_for(direct_url: str, request: Request | None = None) -> tuple[str, bool]:
    """
    Returns `(input_url, is_direct_http)`.
    - Always pass `.m3u8` HLS playlists directly to FFmpeg so relative segment URLs resolve properly!
    - For single-file HTTP videos (e.g., Cloudflare R2 MKVs), use the 6-conn Range Accelerator when enabled.
    """
    if ".m3u8" in direct_url.lower():
        return direct_url, True
    if settings.use_range_accel:
        _, local_url = _local_accel_url(direct_url, request)
        return local_url, False
    return direct_url, True


def _upstream_client() -> httpx.AsyncClient:
    global _UPSTREAM_HTTP
    if _UPSTREAM_HTTP is None or _UPSTREAM_HTTP.is_closed:
        _UPSTREAM_HTTP = httpx.AsyncClient(
            timeout=5.5,
            follow_redirects=True,
            limits=httpx.Limits(max_keepalive_connections=20, max_connections=40),
            headers={"User-Agent": "VieDubAI-Stremio/5.0"},
        )
    return _UPSTREAM_HTTP


def _encode_config(cfg: dict[str, Any]) -> str:
    raw = json.dumps(cfg, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_config(config_b64: str | None) -> dict[str, Any]:
    if not config_b64:
        return {}
    try:
        padded = config_b64 + "=" * (-len(config_b64) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _parse_upstream_urls(raw: str) -> list[str]:
    if not raw:
        return [settings.upstream_stream_addon.rstrip("/")]
    parts: list[str] = []
    for chunk in raw.replace("\r", "\n").replace(";", "\n").replace(",", "\n").split("\n"):
        cleaned = chunk.strip().rstrip("/")
        if cleaned.lower().endswith("/manifest.json"):
            cleaned = cleaned[: -len("/manifest.json")].rstrip("/")
        if cleaned.startswith(("http://", "https://")) and cleaned not in parts:
            parts.append(cleaned)
    return parts or [settings.upstream_stream_addon.rstrip("/")]


def _effective_cfg(raw_cfg: dict[str, Any]) -> dict[str, Any]:
    raw_upstream = str(raw_cfg.get("upstream") or settings.upstream_stream_addon)
    upstreams = _parse_upstream_urls(raw_upstream)
    return {
        "voice": raw_cfg.get("voice") if raw_cfg.get("voice") in VOICE_OPTIONS else settings.default_voice,
        "duck": float(raw_cfg.get("duck", settings.default_duck_volume)),
        "voiceVol": float(raw_cfg.get("voiceVol", settings.default_voice_volume)),
        "speed": max(0.95, min(1.50, float(raw_cfg.get("speed", settings.default_speech_speed)))),
        "upstream": "\n".join(upstreams),
        "upstreams": upstreams,
        "geminiKey": str(raw_cfg.get("geminiKey") or settings.gemini_api_key).strip(),
        "azureKey": str(raw_cfg.get("azureKey") or settings.azure_speech_key).strip(),
        "azureRegion": str(raw_cfg.get("azureRegion") or settings.azure_speech_region).strip() or "southeastasia",
        "fptKey": str(raw_cfg.get("fptKey") or settings.fpt_api_key).strip(),
    }


def _make_manifest(base_url: str, cfg_segment: str = "") -> dict[str, Any]:
    return {
        "id": "org.viedub.ai.thuyetminh",
        "version": "8.2.0",
        "name": "VieDub AI — Thuyết Minh Tiếng Việt (v8.2)",
        "description": (
            "100% miễn phí vĩnh viễn, không cần thẻ ngân hàng, không cần bật PC: tích hợp nguồn "
            "1080p H.264+AAC siêu nhẹ (1–2 Mbps HLS, nhẹ gấp 12× MKV, 100% TV LG mở mượt), "
            "tự ưu tiên thuyết minh gốc nếu có và tự thuyết minh tiếng Việt AI mượt nếu chưa có."
        ),
        "logo": "https://raw.githubusercontent.com/Stremio/stremio-web/development/images/stremio_symbol.png",
        "resources": ["stream", "subtitles"],
        "types": ["movie", "series"],
        "idPrefixes": ["tt"],
        "catalogs": [],
        "behaviorHints": {
            "configurable": True,
            "configurationRequired": False,
        },
        "contactEmail": "viedub@local",
    }


def _job_file(job_id: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9_-]", "", job_id)[:40]
    return CACHE_DIR / "jobs" / f"{safe}.json"


def _movie_candidates_file(media_type: str, video_id: str) -> Path:
    digest = hashlib.sha1(f"{media_type}:{video_id}".encode("utf-8")).hexdigest()[:16]
    return CACHE_DIR / "jobs" / f"cand_{digest}.json"


def _encode_play_token(payload: dict[str, Any]) -> str:
    raw_bytes = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    compressed = zlib.compress(raw_bytes, level=9)
    b64 = base64.urlsafe_b64encode(compressed).decode("ascii").rstrip("=")
    token = f"z_{b64}"

    jid = hashlib.sha1(raw_bytes).hexdigest()[:16]
    try:
        _job_file(jid).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass

    if len(token) > 1400:
        return f"id_{jid}"
    return token


def _decode_play_token(token: str) -> dict[str, Any] | None:
    if token.startswith("z_"):
        b64 = token[2:]
        try:
            padded = b64 + "=" * (-len(b64) % 4)
            raw = zlib.decompress(base64.urlsafe_b64decode(padded.encode("ascii")))
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None
    jid = token[3:] if token.startswith("id_") else token
    jf = _job_file(jid)
    if jf.exists():
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None
    return None


def _session_id_for(token: str, payload: dict[str, Any]) -> str:
    raw = f"{payload.get('t')}|{payload.get('i')}|{payload.get('u')}|{payload.get('v')}|{payload.get('d')}|{payload.get('s')}|{payload.get('m', 'copy')}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:24]


def _effective_request_base(request: Request) -> str:
    if settings.public_url:
        return settings.public_url
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    host = request.headers.get("x-forwarded-host", "").split(",")[0].strip() or request.headers.get("host", "")
    if proto in {"http", "https"} and host:
        return f"{proto}://{host}".rstrip("/")
    return get_base_url(str(request.base_url))


def _presigned_expiry_ts(url: str) -> float | None:
    """Parse AWS/R2 presigned URL `X-Amz-Date` + `X-Amz-Expires` in 0.01ms."""
    if "x-amz-date=" not in url.lower():
        return None
    m_date = re.search(r"X-Amz-Date=(\d{8}T\d{6}Z)", url, re.IGNORECASE)
    m_exp = re.search(r"X-Amz-Expires=(\d+)", url, re.IGNORECASE)
    if not m_date:
        return None
    try:
        dt = datetime.strptime(m_date.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        exp_sec = int(m_exp.group(1)) if m_exp else 18000
        return dt.timestamp() + exp_sec
    except Exception:
        return None


def _is_expired_presigned_url(url: str, margin_sec: float = 120.0) -> bool:
    exp_ts = _presigned_expiry_ts(url)
    if exp_ts is None:
        return False
    return exp_ts <= (time.time() + margin_sec)


def _is_blocked_stream_url(url: str) -> bool:
    low = url.lower()
    if any(pat.lower() in low for pat in _BLOCKED_STREAM_PATTERNS):
        return True
    if _is_expired_presigned_url(url):
        return True
    return False


def _format_size_gb(behavior: dict[str, Any]) -> str:
    try:
        vsize = float(behavior.get("videoSize") or 0)
    except (TypeError, ValueError):
        return ""
    if vsize <= 0:
        return ""
    gb = vsize / 1_073_741_824
    return f"{gb:.1f}GB"


def _score_stream_for_tv(url: str, name: str, title: str, behavior: dict[str, Any]) -> int:
    low_url = url.lower()
    meta = f"{name} {title} {behavior.get('filename', '')} {behavior.get('fileName', '')}".lower()
    score = 0

    if "sooti.info/resolve/" in low_url:
        score += 5
    elif ".m3u8" in low_url or "phim1280" in low_url:
        # Lightweight 1-2 Mbps 1080p H.264+AAC HLS — 12x lighter & 100% native LG webOS compatible!
        score += 260
    elif any(pat in low_url for pat in _FAST_CDN_PATTERNS):
        score += 120
    elif ".mp4" in low_url:
        score += 105
    elif ".mkv" in low_url:
        score += 80
    else:
        score += 40

    if "1080p" in meta or "fhd" in meta:
        score += 40
    elif "720p" in meta:
        score += 32
    elif "2160p" in meta or "4k" in meta:
        score -= 5

    if any(k in meta for k in ("x264", "h264", "h.264", "avc")):
        score += 40
    elif any(k in meta for k in ("x265", "h265", "h.265", "hevc")):
        score += 12

    try:
        vsize = float(behavior.get("videoSize") or 0)
    except (TypeError, ValueError):
        vsize = 0.0

    if 600_000_000 <= vsize <= 2_600_000_000:
        score += 75
    elif 2_600_000_000 < vsize <= 4_500_000_000:
        score += 45
    elif 4_500_000_000 < vsize <= 8_500_000_000:
        score += 15
    elif 8_500_000_000 < vsize <= 12_000_000_000:
        score -= 10
    elif vsize > 12_000_000_000 or "remux" in meta:
        score -= 40

    return score


async def _fetch_upstream_streams(upstream_base: str, media_type: str, video_id: str) -> list[dict[str, Any]]:
    url = f"{upstream_base}/stream/{media_type}/{video_id}.json"
    try:
        resp = await _upstream_client().get(url)
        if resp.status_code != 200:
            return []
        data = resp.json()
        streams = data.get("streams")
        return streams if isinstance(streams, list) else []
    except Exception:
        return []


def _merge_stream_lists(lists: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """
    Merge streams across addons, deduplicating presigned R2 URLs by base path (`url.split('?')[0]`)
    and ALWAYS keeping the entry with the newest/longest-lived `X-Amz-Date` signature!
    """
    merged: list[dict[str, Any]] = []
    index_by_key: dict[str, int] = {}
    for lst in lists:
        for s in lst:
            if not isinstance(s, dict):
                continue
            raw_u = s.get("url")
            if isinstance(raw_u, str) and raw_u.startswith(("http://", "https://")):
                # Dedupe presigned URLs by path without query string so fresh HDHub beats stale AIOStreams!
                if "x-amz-date=" in raw_u.lower():
                    dedupe_key = f"presigned:{raw_u.split('?', 1)[0]}"
                else:
                    dedupe_key = raw_u
            else:
                dedupe_key = str(s.get("infoHash") or "")

            if dedupe_key and dedupe_key in index_by_key:
                prev_idx = index_by_key[dedupe_key]
                prev_u = str(merged[prev_idx].get("url") or "")
                prev_exp = _presigned_expiry_ts(prev_u) or 0.0
                new_exp = _presigned_expiry_ts(str(raw_u or "")) or 0.0
                if new_exp > prev_exp:
                    merged[prev_idx] = s
                continue

            if dedupe_key:
                index_by_key[dedupe_key] = len(merged)
            merged.append(s)
    return merged


async def _fetch_all_upstream_streams(
    upstream_bases: list[str],
    media_type: str,
    video_id: str,
) -> list[dict[str, Any]]:
    cache_key = f"{media_type}:{video_id}:{'|'.join(upstream_bases)}"
    now = time.monotonic()
    cached = _UPSTREAM_CACHE.get(cache_key)
    if cached and (now - cached[0]) < 300:
        return cached[1]

    tasks = [asyncio.create_task(_fetch_upstream_streams(base, media_type, video_id)) for base in upstream_bases]
    collected: list[list[dict[str, Any]]] = []
    pending = set(tasks)
    deadline = time.monotonic() + 5.2

    while pending:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        done, pending = await asyncio.wait(pending, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
        if not done:
            break
        for t in done:
            try:
                res = t.result()
                if isinstance(res, list) and res:
                    collected.append(res)
            except Exception:
                pass

        fast_count = sum(
            1
            for lst in collected
            for s in lst
            if isinstance(s.get("url"), str)
            and s["url"].startswith(("http://", "https://"))
            and not _is_blocked_stream_url(s["url"])
            and "sooti.info/resolve/" not in s["url"].lower()
        )
        if fast_count >= 2 and pending:
            deadline = min(deadline, time.monotonic() + 0.75)

    if pending:
        async def _finish_stragglers(rem_tasks: set[asyncio.Task], initial: list[list[dict[str, Any]]]) -> None:
            done_late, _ = await asyncio.wait(rem_tasks, timeout=8.0)
            all_lists = list(initial)
            for t in done_late:
                if not t.cancelled() and not t.exception():
                    r = t.result()
                    if isinstance(r, list) and r:
                        all_lists.append(r)
            for t in rem_tasks:
                if not t.done():
                    t.cancel()
            merged_full = _merge_stream_lists(all_lists)
            if merged_full:
                _UPSTREAM_CACHE[cache_key] = (time.monotonic(), merged_full)

        asyncio.create_task(_finish_stragglers(set(pending), list(collected)))

    merged = _merge_stream_lists(collected)
    if merged:
        if len(_UPSTREAM_CACHE) > 120:
            _UPSTREAM_CACHE.clear()
        _UPSTREAM_CACHE[cache_key] = (time.monotonic(), merged)
    return merged


async def _prewarm_movie_everything(
    media_type: str,
    video_id: str,
    top_urls: list[str],
    voice: str,
    gemini_key: str,
    port: int,
) -> None:
    """Zero-CPU async I/O prewarm: range-probe + FFmpeg header probe via 6-conn accelerator + subtitle fetch."""
    key = f"{media_type}:{video_id}:{voice}"
    if key in _PREWARMED_MOVIES:
        return
    if len(_PREWARMED_MOVIES) > 80:
        _PREWARMED_MOVIES.clear()
    _PREWARMED_MOVIES.add(key)

    async def _warm_top_videos() -> None:
        if not top_urls:
            return
        async def _probe_one(url: str) -> None:
            if ".m3u8" not in url.lower() and settings.use_range_accel:
                aid = register_accel_url(url)
                target = get_accel_target(aid)
                if target:
                    await probe_accel_target(target)
                probe_url = f"http://127.0.0.1:{port}/internal/accel/{aid}"
            else:
                probe_url = url
            await inspect_source_media(probe_url, timeout_sec=7.0, cache_key=url)

        await asyncio.gather(*(_probe_one(u) for u in top_urls[:2]), return_exceptions=True)

    async def _warm_subs() -> None:
        sub = await resolve_best_subtitle(media_type, video_id)
        if not sub or not sub.cues or sub.is_vietnamese:
            return
        opening = sub.cues[:14]
        await translate_text_batch([c.text for c in opening], gemini_api_key=gemini_key or None)

    await asyncio.gather(_warm_top_videos(), _warm_subs(), return_exceptions=True)


async def _handle_stream_request(
    request: Request,
    media_type: str,
    video_id: str,
    raw_cfg: dict[str, Any],
) -> JSONResponse:
    cfg = _effective_cfg(raw_cfg)
    base_url = _effective_request_base(request)
    upstream_res, kk_res = await asyncio.gather(
        _fetch_all_upstream_streams(cfg["upstreams"], media_type, video_id),
        fetch_kkphim_streams(media_type, video_id),
        return_exceptions=True,
    )
    upstream_streams: list[dict[str, Any]] = []
    if isinstance(kk_res, list):
        upstream_streams.extend(kk_res)
    if isinstance(upstream_res, list):
        upstream_streams.extend(upstream_res)

    native_dubs: list[dict[str, Any]] = []
    scored_ai_candidates: list[tuple[int, str, dict[str, Any]]] = []
    torrent_notes: list[dict[str, Any]] = []

    for s in upstream_streams:
        name = str(s.get("name", "")).strip()
        title = str(s.get("title") or s.get("description") or "").strip()
        behavior = s.get("behaviorHints") or {}
        filename = str(behavior.get("filename") or behavior.get("fileName") or "")
        direct_url = s.get("url")
        info_hash = s.get("infoHash")

        if not (isinstance(direct_url, str) and direct_url.startswith(("http://", "https://"))) and not info_hash:
            continue

        detection = detect_dub_from_metadata(title=title, name=name, filename=filename)

        if detection.has_vietnamese_dub:
            tagged = dict(s)
            tagged["name"] = f"✅ TM Gốc | {name or 'Stream'}"
            tagged["title"] = f"{title}\n{detection.reason}"
            native_dubs.append(tagged)
            continue

        if isinstance(direct_url, str) and direct_url.startswith(("http://", "https://")):
            if _is_blocked_stream_url(direct_url):
                continue
            # Render Singapore (AWS IP) is blocked by phim1280.tv, while Vietnam home IPs get 200 OK!
            # So on Render, keep native VI dub phim1280 URLs (direct to TV!), skip Vietsub-only phim1280
            # from server-side AI muxing so Stremio never hits a dead 502 at #0!
            if settings.is_render and "phim1280" in direct_url.lower():
                continue
            tv_score = _score_stream_for_tv(direct_url, name, title, behavior)
            scored_ai_candidates.append((tv_score, direct_url, s))
        elif info_hash and len(torrent_notes) < 2:
            tagged = dict(s)
            tagged["name"] = f"ℹ️ Cần Debrid/HTTP | {name or 'Torrent'}"
            tagged["title"] = (
                f"{title}\n"
                "Nguồn Torrent thuần không có link HTTP trực tiếp để trộn giọng AI thời gian thực.\n"
                "Hãy chọn dòng 🎙️ VieDub AI (HLS 6 luồng từ nguồn HTTP/CDN/Debrid)."
            )
            torrent_notes.append(tagged)

    scored_ai_candidates.sort(key=lambda item: item[0], reverse=True)

    backup_urls = [item[1] for item in scored_ai_candidates[:8]]
    try:
        _movie_candidates_file(media_type, video_id).write_text(
            json.dumps({"urls": backup_urls, "upstreams": cfg["upstreams"]}, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception:
        pass

    voice_label = _VOICE_SHORT_NAMES.get(cfg["voice"], "Hoài My")
    ai_entries: list[dict[str, Any]] = []
    top_prewarm_urls: list[str] = []

    for rank_idx, (tv_score, direct_url, orig_s) in enumerate(scored_ai_candidates[:10]):
        top_prewarm_urls.append(direct_url)
        orig_name = str(orig_s.get("name", "")).strip() or "HD"
        orig_title = str(orig_s.get("title") or orig_s.get("description") or "").strip()
        size_tag = _format_size_gb(orig_s.get("behaviorHints") or {})
        base_payload = {
            "t": media_type,
            "i": video_id,
            "u": direct_url,
            "v": cfg["voice"],
            "d": round(cfg["duck"], 2),
            "w": round(cfg["voiceVol"], 2),
            "s": round(cfg["speed"], 2),
            "g": cfg["geminiKey"],
            "ak": cfg["azureKey"],
            "ar": cfg["azureRegion"],
            "fk": cfg["fptKey"],
        }
        size_info = f" • {size_tag}" if size_tag else ""

        # On Oracle Cloud 4-Core / Multi-Core PC: emit universal 720p H.264+AAC TV stream at top!
        if settings.allow_tv720 and rank_idx < 3:
            tv_token = _encode_play_token(dict(base_payload, m="tv720"))
            ai_entries.append(
                {
                    "name": f"📺 TV Siêu Nhẹ 720p\n{orig_name}",
                    "title": (
                        f"🚀 Chuẩn H.264+AAC (100% mở được trên mọi TV LG) • Giọng {voice_label} ({int(cfg['speed']*100)}%) • Tiếng gốc {int(cfg['duck'] * 100)}%{size_info}\n"
                        f"{orig_title}"
                    ),
                    "url": f"{base_url}/hls/{tv_token}/index.m3u8",
                    "behaviorHints": {
                        "bingeGroup": f"viedub-v7-tv720-{cfg['voice']}-{rank_idx}",
                    },
                }
            )

        token = _encode_play_token(dict(base_payload, m="copy"))
        badge = " ⚡ VOD Turbo" if rank_idx < 2 and tv_score >= 150 else (" ⭐ Mượt" if tv_score >= 120 else "")
        # Seekable VOD HLS playlist URL — full movie timeline & 50% seeking on LG webOS / all devices!
        hls_url = f"{base_url}/hls/{token}/index.m3u8"
        ai_entries.append(
            {
                "name": f"🎙️ VieDub AI{badge}\n{orig_name}",
                "title": (
                    f"🚀 VOD HLS (tua mượt) • Giọng {voice_label} ({int(cfg['speed']*100)}%) • Tiếng gốc {int(cfg['duck'] * 100)}%{size_info}\n"
                    f"{orig_title}"
                ),
                "url": hls_url,
                "behaviorHints": {
                    "bingeGroup": f"viedub-v81-{cfg['voice']}-{rank_idx}",
                },
            }
        )
        # Progressive MP4 fallback right below #1 for strict LG webOS HLS parsers!
        if rank_idx == 0:
            mp4_url = f"{base_url}/play/{token}/viedub.mp4"
            ai_entries.append(
                {
                    "name": f"📺 VieDub AI ⚡ Siêu Nhẹ MP4\n{orig_name}",
                    "title": (
                        f"🛡️ Chống lỗi kết nối luồng TV LG (MP4 H.264+AAC liên tục) • Giọng {voice_label} • Tiếng gốc {int(cfg['duck'] * 100)}%{size_info}\n"
                        f"{orig_title}"
                    ),
                    "url": mp4_url,
                    "behaviorHints": {
                        "notWebReady": False,
                        "bingeGroup": f"viedub-v81-mp4-{cfg['voice']}",
                    },
                }
            )

    if top_prewarm_urls:
        asyncio.create_task(
            _prewarm_movie_everything(
                media_type,
                video_id,
                top_prewarm_urls,
                cfg["voice"],
                cfg["geminiKey"],
                _bound_port(request),
            )
        )

    result_streams = native_dubs[:6] + ai_entries
    if not result_streams:
        result_streams = torrent_notes

    return JSONResponse({"streams": result_streams})


async def _handle_subtitles_request(
    request: Request,
    media_type: str,
    video_id: str,
    raw_cfg: dict[str, Any],
) -> JSONResponse:
    base_url = _effective_request_base(request)
    return JSONResponse(
        {
            "subtitles": [
                {
                    "id": f"viedub-vi-{video_id}",
                    "lang": "vie",
                    "url": f"{base_url}/subs/{media_type}/{video_id}.srt",
                }
            ]
        }
    )


async def _resolve_playable_source(
    request: Request,
    media_type: str,
    video_id: str,
    primary_url: str,
) -> tuple[str, str, bool, MediaProbeInfo]:
    """
    Returns `(upstream_url, input_url, is_direct_http, probe)`.
    - On Render (`USE_RANGE_ACCEL=0`), probes and streams directly over HTTPS/R2.
    - On local PC (`USE_RANGE_ACCEL=1`), routes through the 6-connection loopback accelerator.
    Caps failover to at most 2 backup candidates so we NEVER cascade into a 25s 502 timeout.
    """
    async def _try_one(url: str) -> tuple[str, str, bool, MediaProbeInfo] | None:
        input_url, is_direct = _media_input_for(url, request)
        if not is_direct:
            aid = register_accel_url(url)
            target = get_accel_target(aid)
            if target:
                await probe_accel_target(target)
        probe = await inspect_source_media(input_url, timeout_sec=6.5, cache_key=url)
        if probe.reachable:
            final_input = probe.resolved_url or input_url
            return url, final_input, is_direct, probe
        return None

    res = await _try_one(primary_url)
    if res is not None:
        return res

    cand_file = _movie_candidates_file(media_type, video_id)
    tried = {primary_url}
    backup_urls: list[str] = []

    if cand_file.exists():
        try:
            saved = json.loads(cand_file.read_text(encoding="utf-8"))
            backup_urls = list(saved.get("urls") or [])
        except Exception:
            pass

    fast_backups = [u for u in backup_urls if u not in tried and "sooti.info/resolve/" not in u.lower() and not _is_blocked_stream_url(u)]
    for alt_url in fast_backups[:1]:
        tried.add(alt_url)
        alt_res = await _try_one(alt_url)
        if alt_res is not None:
            return alt_res

    raise HTTPException(status_code=502, detail="Nguồn video không phản hồi hoặc đã hết hạn.")


# ---------------------------------------------------------------------------
# Internal Loopback 6-Connection HTTP Range Accelerator (TorBox-style)
# ---------------------------------------------------------------------------

@app.api_route("/internal/accel/{aid}", methods=["GET", "HEAD"])
async def internal_accel_proxy(request: Request, aid: str) -> Response:
    target = get_accel_target(aid)
    if not target:
        raise HTTPException(status_code=404, detail="Unknown accel target")

    await probe_accel_target(target)
    total = target.total_size
    range_header = request.headers.get("range", "").strip()

    if request.method == "HEAD":
        hdrs = {
            "Accept-Ranges": "bytes" if target.supports_range else "none",
        }
        if total is not None:
            hdrs["Content-Length"] = str(total)
        return Response(status_code=200, media_type=target.content_type, headers=hdrs)

    start = 0
    end: int | None = None
    is_partial = False

    if range_header and target.supports_range and total is not None:
        m = _RANGE_RE.match(range_header)
        if m:
            s_str, e_str = m.groups()
            if s_str:
                start = int(s_str)
            if e_str:
                end = min(total - 1, int(e_str))
            else:
                end = total - 1
            if not s_str and e_str:
                # Suffix range: bytes=-N
                suffix_len = int(e_str)
                start = max(0, total - suffix_len)
                end = total - 1
            if start >= total or start > (end if end is not None else total - 1):
                return Response(
                    status_code=416,
                    headers={"Content-Range": f"bytes */{total}"},
                )
            is_partial = True

    if is_partial and total is not None and end is not None:
        headers = {
            "Accept-Ranges": "bytes",
            "Content-Range": f"bytes {start}-{end}/{total}",
            "Content-Length": str(end - start + 1),
        }
        return StreamingResponse(
            stream_accelerated_range(target, start=start, end=end, connections=6),
            status_code=206,
            media_type=target.content_type,
            headers=headers,
        )

    headers = {
        "Accept-Ranges": "bytes" if target.supports_range else "none",
    }
    if total is not None:
        headers["Content-Length"] = str(total)
    return StreamingResponse(
        stream_accelerated_range(target, start=0, end=None, connections=6),
        status_code=200,
        media_type=target.content_type,
        headers=headers,
    )


# ---------------------------------------------------------------------------
# Seekable VOD HLS Routes (.m3u8 + on-demand seekable .ts segments)
# ---------------------------------------------------------------------------

async def _ensure_session_from_token(
    request: Request,
    token: str,
    payload: dict[str, Any],
    start_seg: int = 0,
) -> HlsSession:
    sid = _session_id_for(token, payload)
    existing = HLS_SESSIONS.get(sid)
    if existing is not None:
        existing.last_access = time.monotonic()
        return existing

    media_type = str(payload.get("t") or "movie")
    video_id = str(payload.get("i") or "")
    primary_url = str(payload.get("u") or "")
    voice = str(payload.get("v") or settings.default_voice)
    if voice not in VOICE_OPTIONS:
        voice = settings.default_voice
    duck_vol = float(payload.get("d", settings.default_duck_volume))
    voice_vol = float(payload.get("w", settings.default_voice_volume))
    speech_speed = float(payload.get("s", settings.default_speech_speed))
    gemini_key = str(payload.get("g") or settings.gemini_api_key).strip()
    azure_key = str(payload.get("ak") or settings.azure_speech_key).strip()
    azure_region = str(payload.get("ar") or settings.azure_speech_region).strip() or "southeastasia"
    fpt_key = str(payload.get("fk") or settings.fpt_api_key).strip()
    video_mode = "tv720" if str(payload.get("m") or "copy") == "tv720" else "copy"

    sub_task = asyncio.create_task(resolve_best_subtitle(media_type, video_id))
    _, input_url, is_direct, probe = await _resolve_playable_source(request, media_type, video_id, primary_url)

    passthrough_spec: str | None = None
    if probe.has_native_vi_audio and probe.vi_audio_spec:
        if not sub_task.done():
            sub_task.cancel()
        sub_task = None
        passthrough_spec = probe.vi_audio_spec

    return await ensure_vod_session(
        sid=sid,
        video_input_url=input_url,
        is_direct_http=is_direct,
        probe=probe,
        media_type=media_type,
        video_id=video_id,
        voice=voice,
        duck_volume=duck_vol,
        voice_volume=voice_vol,
        speech_speed=speech_speed,
        gemini_key=gemini_key,
        sub_task=sub_task,
        passthrough_audio_spec=passthrough_spec,
        start_seg=start_seg,
        azure_key=azure_key,
        azure_region=azure_region,
        fpt_key=fpt_key,
        video_mode=video_mode,
    )


@app.api_route("/hls/{token}/index.m3u8", methods=["GET", "HEAD"])
async def hls_playlist(request: Request, token: str) -> Response:
    headers = {
        "Cache-Control": "no-store",
        "Access-Control-Allow-Origin": "*",
    }
    payload = _decode_play_token(token)
    if not payload:
        raise HTTPException(status_code=404, detail="Phiên thuyết minh không hợp lệ. Hãy tải lại danh sách nguồn phim.")

    if request.method == "HEAD":
        return Response(status_code=200, media_type="application/vnd.apple.mpegurl", headers=headers)

    session = await _ensure_session_from_token(request, token, payload, start_seg=0)
    playlist_text = build_vod_playlist(session.duration_sec, session.seg_duration)
    return Response(content=playlist_text, media_type="application/vnd.apple.mpegurl", headers=headers)


@app.api_route("/hls/{token}/{segment_name}", methods=["GET", "HEAD"])
async def hls_segment(request: Request, token: str, segment_name: str) -> Response:
    seg_idx = parse_segment_index(segment_name)
    if seg_idx is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy đoạn video.")
    payload = _decode_play_token(token)
    if not payload:
        raise HTTPException(status_code=404, detail="Phiên HLS không hợp lệ.")

    sid = _session_id_for(token, payload)
    session = HLS_SESSIONS.get(sid)
    if session is None:
        if request.method == "HEAD":
            return Response(status_code=200, media_type="video/mp2t", headers={"Access-Control-Allow-Origin": "*"})
        session = await _ensure_session_from_token(request, token, payload, start_seg=seg_idx)

    seg_path = await get_or_seek_segment(session, seg_idx, timeout_sec=24.0)
    if seg_path is None:
        raise HTTPException(status_code=404, detail="Đoạn video đã kết thúc hoặc chuyển vị trí tua.")

    if request.method == "HEAD":
        return Response(
            status_code=200,
            media_type="video/mp2t",
            headers={
                "Content-Length": str(seg_path.stat().st_size),
                "Cache-Control": "public, max-age=3600",
                "Access-Control-Allow-Origin": "*",
            },
        )
    return FileResponse(
        seg_path,
        media_type="video/mp2t",
        headers={"Cache-Control": "public, max-age=3600", "Access-Control-Allow-Origin": "*"},
    )


# ---------------------------------------------------------------------------
# Hosted Zero-Proxy Web Cinema Routes (/tv + /api/tv/*) — No .ipk required!
# ---------------------------------------------------------------------------

@app.api_route("/tv", methods=["GET", "HEAD"])
@app.api_route("/tv/", methods=["GET", "HEAD"])
async def web_tv_index(request: Request) -> Response:
    index_path = WEB_TV_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Web TV UI chưa sẵn sàng.")
    if request.method == "HEAD":
        return Response(status_code=200, media_type="text/html; charset=utf-8")
    return FileResponse(index_path, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})


@app.api_route("/tv/css/{filename}", methods=["GET", "HEAD"])
async def web_tv_css(request: Request, filename: str) -> Response:
    safe = Path(filename).name
    p = WEB_TV_DIR / "css" / safe
    if not p.exists() or not safe.endswith(".css"):
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(p, media_type="text/css; charset=utf-8", headers={"Cache-Control": "public, max-age=300"})


@app.api_route("/tv/js/{filename}", methods=["GET", "HEAD"])
async def web_tv_js(request: Request, filename: str) -> Response:
    safe = Path(filename).name
    p = WEB_TV_DIR / "js" / safe
    if not p.exists() or not safe.endswith(".js"):
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(p, media_type="application/javascript; charset=utf-8", headers={"Cache-Control": "public, max-age=300"})


@app.api_route("/api/tv/streams/{media_type}/{video_id}", methods=["GET", "HEAD"])
async def api_tv_streams(request: Request, media_type: str, video_id: str, upstreams: str = "") -> Response:
    """Zero-Proxy + HLS Fallback stream metadata API for /tv."""
    if request.method == "HEAD":
        return Response(status_code=200, media_type="application/json")
    base_url = _effective_request_base(request)
    bases = _parse_upstream_urls(upstreams) if upstreams.strip() else list(_DEFAULT_TV_UPSTREAMS)
    raw_res, kk_res = await asyncio.gather(
        _fetch_all_upstream_streams(bases, media_type, video_id),
        fetch_kkphim_streams(media_type, video_id),
        return_exceptions=True,
    )
    raw_streams: list[dict[str, Any]] = []
    if isinstance(kk_res, list):
        raw_streams.extend(kk_res)
    if isinstance(raw_res, list):
        raw_streams.extend(raw_res)

    native_dubs: list[dict[str, Any]] = []
    http_candidates: list[dict[str, Any]] = []
    for s in raw_streams:
        name = str(s.get("name", "")).strip()
        title = str(s.get("title") or s.get("description") or "").strip()
        behavior = s.get("behaviorHints") or {}
        filename = str(behavior.get("filename") or behavior.get("fileName") or "")
        direct_url = s.get("url")
        if not (isinstance(direct_url, str) and direct_url.startswith(("http://", "https://"))):
            continue
        if _is_blocked_stream_url(direct_url):
            continue
        det = detect_dub_from_metadata(title=title, name=name, filename=filename)
        enriched = dict(s)
        enriched["_hasViDub"] = det.has_vietnamese_dub
        enriched["_dubReason"] = det.reason
        enriched["_isDirectHttp"] = True
        enriched["_sizeTag"] = _format_size_gb(behavior)
        enriched["_score"] = _score_stream_for_tv(direct_url, name, title, behavior)

        if not det.has_vietnamese_dub:
            base_tok_payload = {
                "t": media_type,
                "i": video_id,
                "u": direct_url,
                "v": settings.default_voice,
                "d": round(settings.default_duck_volume, 2),
                "w": round(settings.default_voice_volume, 2),
                "s": round(settings.default_speech_speed, 2),
                "g": settings.gemini_api_key,
                "ak": settings.azure_speech_key,
                "ar": settings.azure_speech_region,
                "fk": settings.fpt_api_key,
            }
            copy_tok = _encode_play_token(dict(base_tok_payload, m="copy"))
            enriched["hlsUrl"] = f"{base_url}/hls/{copy_tok}/index.m3u8"
            if settings.allow_tv720:
                tv_tok = _encode_play_token(dict(base_tok_payload, m="tv720"))
                enriched["tv720Url"] = f"{base_url}/hls/{tv_tok}/index.m3u8"

        if det.has_vietnamese_dub:
            native_dubs.append(enriched)
        else:
            http_candidates.append(enriched)

    http_candidates.sort(key=lambda item: item["_score"], reverse=True)
    return JSONResponse({"streams": native_dubs[:6] + http_candidates[:12]})


@app.api_route("/api/tv/subs/{media_type}/{video_id}", methods=["GET", "HEAD"])
async def api_tv_subs(request: Request, media_type: str, video_id: str) -> Response:
    """Server-parsed & Vietnamese-translated subtitle cues JSON for /tv (0 CORS issues!)."""
    if request.method == "HEAD":
        return Response(status_code=200, media_type="application/json")
    sub = await resolve_best_subtitle(media_type, video_id)
    if not sub or not sub.cues:
        raise HTTPException(status_code=404, detail="Không tìm thấy phụ đề.")
    cues = sub.cues
    if not sub.is_vietnamese:
        cues = await translate_cues_to_vietnamese(cues, cache_key=f"{media_type}:{video_id}:{sub.source_url}")
    payload_cues = [
        {"id": idx + 1, "startMs": c.start_ms, "endMs": c.end_ms, "text": c.text}
        for idx, c in enumerate(cues)
    ]
    return JSONResponse(
        {
            "isVietnamese": True,
            "count": len(payload_cues),
            "cues": payload_cues,
        },
        headers={"Cache-Control": "public, max-age=1800"},
    )


# ---------------------------------------------------------------------------
# Public Stremio Addon Routes
# ---------------------------------------------------------------------------

@app.api_route("/healthz", methods=["GET", "HEAD"])
async def healthz() -> PlainTextResponse:
    return PlainTextResponse("ok")


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
@app.api_route("/configure", methods=["GET", "HEAD"], response_class=HTMLResponse)
@app.api_route("/{config_b64}/configure", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def configure_page(request: Request, config_b64: str | None = None) -> Response:
    if request.method == "HEAD":
        return Response(status_code=200, media_type="text/html; charset=utf-8")

    base_url = _effective_request_base(request)
    ffmpeg_ok = bool(find_ffmpeg())
    cfg = _effective_cfg(_decode_config(config_b64))
    voice_options_html = "".join(
        f'<option value="{vid}" {"selected" if vid == cfg["voice"] else ""}>{label}</option>'
        for vid, label in VOICE_OPTIONS.items()
    )
    html = f"""<!doctype html>
<html lang="vi">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>VieDub AI v8.0 — Miễn Phí Vĩnh Viễn, Siêu Nhẹ 1080p HLS &amp; Rạp /tv</title>
<style>
  :root {{ --bg:#090d16; --card:#121a2b; --line:#22304d; --text:#eef2ff; --muted:#9fb0d0; --accent:#38bdf8; --ok:#22c55e; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:Inter,system-ui,-apple-system,Segoe UI,Roboto,sans-serif; background:radial-gradient(circle at top,#14223d 0%,var(--bg) 55%); color:var(--text); min-height:100vh; padding:24px; }}
  .wrap {{ max-width:960px; margin:0 auto; }}
  h1 {{ margin:0; font-size:28px; letter-spacing:-0.02em; }}
  .sub {{ color:var(--muted); margin:6px 0 0; line-height:1.5; }}
  .badges {{ display:flex; gap:8px; flex-wrap:wrap; margin:10px 0 20px; }}
  .badge {{ font-size:12px; padding:5px 10px; border-radius:999px; border:1px solid var(--line); background:#0f172a; }}
  .badge.ok {{ border-color:rgba(34,197,94,.45); color:#86efac; }}
  .grid {{ display:grid; grid-template-columns:1.1fr 0.9fr; gap:18px; }}
  @media (max-width:780px) {{ .grid {{ grid-template-columns:1fr; }} }}
  .card {{ background:rgba(18,26,43,.92); border:1px solid var(--line); border-radius:16px; padding:20px; box-shadow:0 12px 30px rgba(0,0,0,.35); }}
  .card h2 {{ margin:0 0 14px; font-size:17px; }}
  label {{ display:block; font-size:13px; color:var(--muted); margin:12px 0 6px; }}
  input, select, textarea {{ width:100%; padding:10px 12px; border-radius:10px; border:1px solid var(--line); background:#0b1220; color:var(--text); font-size:14px; font-family:inherit; }}
  textarea {{ resize:vertical; min-height:84px; line-height:1.45; }}
  .row3 {{ display:grid; grid-template-columns:1fr 1fr 1fr; gap:10px; }}
  .btn {{ display:inline-flex; align-items:center; justify-content:center; gap:8px; border:0; border-radius:10px; padding:11px 16px; font-weight:600; font-size:14px; cursor:pointer; transition:.15s; text-decoration:none; }}
  .btn-primary {{ background:linear-gradient(135deg,#0ea5e9,#6366f1); color:#fff; width:100%; margin-top:16px; }}
  .btn-secondary {{ background:#1d2942; color:var(--text); border:1px solid var(--line); }}
  .urlbox {{ margin-top:12px; padding:10px 12px; border-radius:10px; background:#0b1220; border:1px dashed #334155; font-family:ui-monospace,Consolas,monospace; font-size:12px; word-break:break-all; color:#bae6fd; }}
  .steps {{ margin:0; padding-left:18px; color:var(--muted); line-height:1.75; font-size:14px; }}
  .steps b {{ color:var(--text); }}
  video {{ width:100%; border-radius:10px; margin-top:10px; background:#000; border:1px solid var(--line); }}
</style>
</head>
<body>
<div class="wrap">
  <h1>🚀 VieDub AI v8.0 — Siêu Nhẹ 1080p HLS (Miễn Phí, Không Cần Thẻ)</h1>
  <p class="sub">Tích hợp sẵn nguồn <b>1080p H.264+AAC siêu nhẹ (1–2 Mbps HLS, nhẹ gấp 12× file MKV nặng)</b> — 100% TV LG webOS mở phát mượt, tự ưu tiên phim đã có <b>Thuyết Minh gốc</b>, và tự thuyết minh tiếng Việt AI mượt cho phim chưa có! <b>Không cần thẻ ngân hàng, không cần Oracle Cloud, không cần bật PC!</b></p>
  <div style="margin:12px 0 14px">
    <a class="btn btn-primary" style="width:auto;margin-top:0;padding:12px 22px" href="/tv">📺 Mở Rạp Phim Siêu Nhẹ trên Trình duyệt TV (/tv)</a>
  </div>
  <div class="badges">
    <span class="badge ok">Nguồn Siêu Nhẹ 1–2 Mbps HLS: BẬT</span>
    <span class="badge ok">0đ • Không cần thẻ • Không cần PC</span>
    <span class="badge ok">Tự dò TM Gốc + Giọng Việt AI mượt</span>
    <span class="badge">Keep-Alive: {base_url}/healthz</span>
  </div>

  <div class="grid">
    <div class="card">
      <h2>⚙️ Cấu hình giọng đọc &amp; nguồn phim</h2>
      <label for="voice">Giọng đọc tiếng Việt</label>
      <select id="voice">{voice_options_html}</select>

      <div class="row3">
        <div>
          <label for="speed">Tốc độ đọc (%)</label>
          <input id="speed" type="number" min="95" max="148" value="{int(cfg['speed'] * 100)}" />
        </div>
        <div>
          <label for="duck">Tiếng gốc (%)</label>
          <input id="duck" type="number" min="5" max="70" value="{int(cfg['duck'] * 100)}" />
        </div>
        <div>
          <label for="voiceVol">Giọng AI (%)</label>
          <input id="voiceVol" type="number" min="70" max="230" value="{int(cfg['voiceVol'] * 100)}" />
        </div>
      </div>

      <label for="upstream">Addon nguồn phim — hỗ trợ nhiều nguồn (mỗi dòng 1 URL)</label>
      <textarea id="upstream">{cfg['upstream']}</textarea>

      <label for="geminiKey">Gemini API Key (tuỳ chọn — để dịch chuẩn điện ảnh)</label>
      <input id="geminiKey" type="password" value="{cfg['geminiKey']}" placeholder="Để trống vẫn dịch ngữ cảnh miễn phí" />

      <label for="azureKey">Azure Speech Key (tuỳ chọn — miễn phí 500k ký tự/tháng, giọng Hoài My/Nam Minh phòng thu!)</label>
      <div style="display:grid;grid-template-columns:1.6fr 1fr;gap:8px">
        <input id="azureKey" type="password" value="{cfg['azureKey']}" placeholder="Dán Key Azure Speech F0" />
        <input id="azureRegion" type="text" value="{cfg['azureRegion']}" placeholder="southeastasia" />
      </div>

      <label for="fptKey">FPT.AI TTS Key (tuỳ chọn — miễn phí 100k ký tự/tháng, giọng Ban Mai/Lê Minh)</label>
      <input id="fptKey" type="password" value="{cfg['fptKey']}" placeholder="Dán API Key FPT.AI" />

      <button class="btn btn-primary" onclick="buildInstallLink()">Tạo link cài vào Stremio &amp; đồng bộ webOS</button>
      <div id="installArea" style="display:none">
        <div class="urlbox" id="manifestUrl"></div>
        <div style="display:flex;gap:8px;margin-top:10px;flex-wrap:wrap">
          <a id="stremioDeepLink" class="btn btn-secondary" href="#">🚀 Cài trực tiếp vào Stremio</a>
          <button class="btn btn-secondary" onclick="copyUrl()">📋 Sao chép URL</button>
        </div>
      </div>
    </div>

    <div class="card">
      <h2>📺 Cách xem mượt trên LG webOS &amp; mọi thiết bị</h2>
      <ol class="steps">
        <li>Link addon cũ bạn đã cài <b>tự động chạy v5.1 VOD HLS</b> — chỉ cần thoát phim ra vào lại để nhận thanh tua đầy đủ và tăng tốc 6 luồng!</li>
        <li>Ưu tiên bấm dòng đầu tiên có nhãn <b>🎙️ VieDub AI ⚡ VOD Turbo</b> (~1.5–4.5GB 1080p để chạy mượt và tua nhanh nhất).</li>
        <li>Dán <code>{base_url}/healthz</code> vào UptimeRobot / cron-job.org (5 phút/lần) để server không ngủ sau 15 phút nghỉ.</li>
      </ol>

      <hr style="border:0;border-top:1px solid var(--line);margin:16px 0" />
      <h2 style="margin-bottom:8px">🎧 Nghe thử giọng thuyết minh dứt khoát</h2>
      <button class="btn btn-secondary" onclick="runDemo()">▶️ Tạo &amp; nghe thử giọng đã chọn</button>
      <div id="demoStatus" style="margin-top:10px;font-size:13px;color:#cbd5e1"></div>
      <video id="demoVideo" controls style="display:none"></video>
    </div>
  </div>
</div>
<script>
const BASE_URL = {json.dumps(base_url)};
function buildInstallLink() {{
  const cfg = {{
    voice: document.getElementById('voice').value,
    speed: Math.max(0.95, Math.min(1.48, Number(document.getElementById('speed').value || 122) / 100)),
    duck: Math.max(0.05, Math.min(0.7, Number(document.getElementById('duck').value || 20) / 100)),
    voiceVol: Math.max(0.7, Math.min(2.3, Number(document.getElementById('voiceVol').value || 145) / 100)),
    upstream: document.getElementById('upstream').value.trim(),
    geminiKey: document.getElementById('geminiKey').value.trim(),
    azureKey: document.getElementById('azureKey').value.trim(),
    azureRegion: document.getElementById('azureRegion').value.trim() || 'southeastasia',
    fptKey: document.getElementById('fptKey').value.trim(),
  }};
  const b64 = btoa(unescape(encodeURIComponent(JSON.stringify(cfg)))).replace(/\\+/g,'-').replace(/\\//g,'_').replace(/=+$/,'');
  const url = `${{BASE_URL}}/${{b64}}/manifest.json`;
  document.getElementById('manifestUrl').textContent = url;
  document.getElementById('stremioDeepLink').href = url.replace(/^https?:\\/\\//, 'stremio://');
  document.getElementById('installArea').style.display = 'block';
}}
function copyUrl() {{
  const text = document.getElementById('manifestUrl').textContent;
  navigator.clipboard.writeText(text);
  alert('Đã sao chép URL addon: ' + text);
}}
async function runDemo() {{
  const st = document.getElementById('demoStatus');
  const vid = document.getElementById('demoVideo');
  st.textContent = '⏳ Đang tạo mẫu giọng v4.0 dứt khoát & giảm tiếng gốc...';
  vid.style.display = 'none';
  try {{
    const voice = document.getElementById('voice').value;
    const res = await fetch('/api/demo?voice=' + encodeURIComponent(voice), {{ method: 'POST' }});
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || 'Lỗi không xác định');
    st.textContent = '✅ ' + data.message;
    vid.src = data.video_url + '?t=' + Date.now();
    vid.style.display = 'block';
  }} catch (e) {{
    st.textContent = '❌ ' + e.message;
  }}
}}
buildInstallLink();
</script>
</body>
</html>"""
    return HTMLResponse(html)


@app.api_route("/manifest.json", methods=["GET", "HEAD"])
async def manifest_default(request: Request) -> Response:
    if request.method == "HEAD":
        return Response(status_code=200, media_type="application/json")
    return JSONResponse(_make_manifest(_effective_request_base(request)))


@app.api_route("/{config_b64}/manifest.json", methods=["GET", "HEAD"])
async def manifest_configured(request: Request, config_b64: str) -> Response:
    if request.method == "HEAD":
        return Response(status_code=200, media_type="application/json")
    return JSONResponse(_make_manifest(_effective_request_base(request), config_b64))


@app.api_route("/stream/{media_type}/{video_id}.json", methods=["GET", "HEAD"])
async def stream_default(request: Request, media_type: str, video_id: str) -> Response:
    if request.method == "HEAD":
        return Response(status_code=200, media_type="application/json")
    return await _handle_stream_request(request, media_type, video_id, {})


@app.api_route("/{config_b64}/stream/{media_type}/{video_id}.json", methods=["GET", "HEAD"])
async def stream_configured(
    request: Request, config_b64: str, media_type: str, video_id: str
) -> Response:
    if request.method == "HEAD":
        return Response(status_code=200, media_type="application/json")
    return await _handle_stream_request(request, media_type, video_id, _decode_config(config_b64))


@app.api_route("/subtitles/{media_type}/{video_id}.json", methods=["GET", "HEAD"])
async def subtitles_default(request: Request, media_type: str, video_id: str) -> Response:
    if request.method == "HEAD":
        return Response(status_code=200, media_type="application/json")
    return await _handle_subtitles_request(request, media_type, video_id, {})


@app.api_route("/{config_b64}/subtitles/{media_type}/{video_id}.json", methods=["GET", "HEAD"])
async def subtitles_configured(
    request: Request, config_b64: str, media_type: str, video_id: str
) -> Response:
    if request.method == "HEAD":
        return Response(status_code=200, media_type="application/json")
    return await _handle_subtitles_request(request, media_type, video_id, _decode_config(config_b64))


@app.api_route("/subs/{media_type}/{video_id}.srt", methods=["GET", "HEAD"])
async def serve_vi_srt(request: Request, media_type: str, video_id: str) -> Response:
    if request.method == "HEAD":
        return Response(status_code=200, media_type="application/x-subrip; charset=utf-8")
    sub = await resolve_best_subtitle(media_type, video_id)
    if not sub:
        raise HTTPException(status_code=404, detail="Không tìm thấy phụ đề.")
    cues = sub.cues
    if not sub.is_vietnamese:
        cues = await translate_cues_to_vietnamese(cues, cache_key=f"{media_type}:{video_id}:{sub.source_url}")
    return PlainTextResponse(format_srt(cues), media_type="application/x-subrip; charset=utf-8")


@app.api_route("/play/{token}/viedub.mp4", methods=["GET", "HEAD"])
@app.api_route("/play/{token}", methods=["GET", "HEAD"])
async def play_dubbed_stream(request: Request, token: str) -> Response:
    """Backward-compatible progressive fMP4 route (upgraded with 6-conn accelerator & fixed FFmpeg flags)."""
    headers = {
        "Accept-Ranges": "none",
        "Cache-Control": "no-store",
        "Content-Disposition": 'inline; filename="viedub.mp4"',
    }
    payload = _decode_play_token(token)
    if not payload:
        raise HTTPException(status_code=404, detail="Phiên thuyết minh không hợp lệ.")

    if request.method == "HEAD":
        return Response(status_code=200, media_type="video/mp4", headers=headers)

    media_type = str(payload.get("t") or "movie")
    video_id = str(payload.get("i") or "")
    primary_url = str(payload.get("u") or "")
    voice = str(payload.get("v") or settings.default_voice)
    if voice not in VOICE_OPTIONS:
        voice = settings.default_voice
    duck_vol = float(payload.get("d", settings.default_duck_volume))
    voice_vol = float(payload.get("w", settings.default_voice_volume))
    speech_speed = float(payload.get("s", settings.default_speech_speed))
    gemini_key = str(payload.get("g") or settings.gemini_api_key).strip()
    azure_key = str(payload.get("ak") or settings.azure_speech_key).strip()
    azure_region = str(payload.get("ar") or settings.azure_speech_region).strip() or "southeastasia"
    fpt_key = str(payload.get("fk") or settings.fpt_api_key).strip()

    sub_task = asyncio.create_task(resolve_best_subtitle(media_type, video_id))
    _, input_url, _, probe = await _resolve_playable_source(request, media_type, video_id, primary_url)

    if probe.has_native_vi_audio and probe.vi_audio_spec:
        if not sub_task.done():
            sub_task.cancel()
        return StreamingResponse(
            stream_passthrough_video(input_url, probe, audio_spec=probe.vi_audio_spec),
            media_type="video/mp4",
            headers=headers,
        )

    pcm_generator = stream_narration_pcm(
        cues_future=sub_task,
        cache_key=f"{media_type}:{video_id}",
        voice=voice,
        gemini_api_key=gemini_key or None,
        speech_speed=speech_speed,
        azure_key=azure_key or None,
        azure_region=azure_region or None,
        fpt_key=fpt_key or None,
    )
    return StreamingResponse(
        stream_dubbed_video_realtime(
            video_url=input_url,
            pcm_stream=pcm_generator,
            probe=probe,
            duck_volume=duck_vol,
            voice_volume=voice_vol,
        ),
        media_type="video/mp4",
        headers=headers,
    )


@app.api_route("/api/status", methods=["GET", "HEAD"])
async def api_status(request: Request) -> Response:
    if request.method == "HEAD":
        return Response(status_code=200, media_type="application/json")
    return JSONResponse(
        {
            "ok": True,
            "version": "8.2.0",
            "engine": "vod-hls-v8.2-smart-route",
            "last_hls_error": get_last_hls_error(),
            "cpu_cores": settings.cpu_cores,
            "allow_tv720": settings.allow_tv720,
            "lightweight_hls_source": "kkphim-h264-1080p",
            "use_range_accel": settings.use_range_accel,
            "max_hls_sessions": settings.max_hls_sessions,
            "hls_segment_seconds": settings.hls_segment_seconds,
            "active_hls_sessions": len(HLS_SESSIONS),
            "web_tv_enabled": (WEB_TV_DIR / "index.html").exists(),
            "studio_tts": {
                "azure_configured": bool(settings.azure_speech_key),
                "fpt_configured": bool(settings.fpt_api_key),
            },
            "service": "VieDub AI v8.0 - Free Forever Lightweight 1080p H.264+AAC HLS + Zero-Proxy /tv",
            "ffmpeg": bool(find_ffmpeg()),
            "ffprobe": bool(find_ffprobe()),
            "lan_ip": get_lan_ip(),
            "port": _bound_port(request),
            "voices": VOICE_OPTIONS,
        }
    )


@app.post("/api/demo")
async def api_create_demo(voice: str = settings.default_voice) -> JSONResponse:
    if voice not in VOICE_OPTIONS:
        voice = settings.default_voice
    demo_mp4 = CACHE_DIR / "demo" / f"demo_v4_{voice}.mp4"
    narration_wav = CACHE_DIR / "demo" / f"demo_v4_{voice}.wav"

    async with DEMO_LOCK:
        demo_cues = [
            SubtitleCue(index=1, start_ms=400, end_ms=3400, text="Chào bạn, đây là hệ thống VieDub phiên bản bốn chuẩn HLS siêu tốc."),
            SubtitleCue(index=2, start_ms=3900, end_ms=7600, text="Nguồn phim được tăng tốc sáu luồng song song, tự hạ tiếng gốc khi thuyết minh."),
            SubtitleCue(index=3, start_ms=8100, end_ms=11400, text="Sẵn sàng phát mượt mà trên tivi LG webOS và mọi thiết bị của bạn."),
        ]
        await build_narration_track(demo_cues, narration_wav, voice=voice)
        await create_demo_dubbed_video(demo_mp4, narration_wav, duration_sec=12)

    return JSONResponse(
        {
            "ok": True,
            "voice": voice,
            "video_url": f"/api/demo/file/{demo_mp4.name}",
            "message": f"Đã tạo mẫu giọng {_VOICE_SHORT_NAMES.get(voice, voice)} (v4.0)!",
        }
    )


@app.api_route("/api/demo/file/{filename}", methods=["GET", "HEAD"])
async def api_serve_demo(request: Request, filename: str) -> Response:
    safe_name = Path(filename).name
    path = CACHE_DIR / "demo" / safe_name
    if not path.exists():
        raise HTTPException(status_code=404, detail="Chưa có file demo.")
    if request.method == "HEAD":
        return Response(status_code=200, media_type="video/mp4")
    return FileResponse(path, media_type="video/mp4")


@app.api_route("/api/tts", methods=["GET", "HEAD"])
async def api_tts(
    request: Request,
    text: str = "Xin chào",
    voice: str = settings.default_voice,
    azure_key: str = "",
    azure_region: str = "",
    fpt_key: str = "",
) -> Response:
    if request.method == "HEAD":
        return Response(status_code=200, media_type="audio/mpeg")
    cleaned = text.strip()
    if not cleaned:
        raise HTTPException(status_code=400, detail="Thiếu nội dung text.")
    if len(cleaned) > 400:
        cleaned = cleaned[:400]
    if voice not in VOICE_OPTIONS:
        voice = settings.default_voice
    audio_path, _ = await synthesize_cue_mp3(
        cleaned,
        voice,
        azure_key=azure_key or None,
        azure_region=azure_region or None,
        fpt_key=fpt_key or None,
    )
    media = "audio/wav" if audio_path.suffix == ".wav" else "audio/mpeg"
    return FileResponse(
        audio_path,
        media_type=media,
        headers={"Cache-Control": "public, max-age=86400"},
    )
