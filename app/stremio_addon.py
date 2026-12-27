from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse

from app.audio_mixer import create_demo_dubbed_video, stream_dubbed_video
from app.config import (
    CACHE_DIR,
    VOICE_OPTIONS,
    find_ffmpeg,
    find_ffprobe,
    get_base_url,
    get_lan_ip,
    settings,
)
from app.detector import detect_dub_from_metadata, probe_audio_tracks
from app.srt_utils import SubtitleCue, format_srt
from app.subtitles import resolve_best_subtitle
from app.translator import translate_cues_to_vietnamese
from app.tts_engine import build_narration_track, synthesize_cue_mp3

app = FastAPI(title="VieDub AI - Stremio Thuyết Minh Tiếng Việt")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@dataclass
class DubJob:
    job_id: str
    media_type: str
    video_id: str
    source_url: str
    voice: str
    duck_volume: float
    voice_volume: float
    gemini_api_key: str = ""
    status: str = "pending"  # pending | subtitle | translating | tts | ready | error
    progress: int = 0
    total_cues: int = 0
    message: str = "Đang khởi tạo..."
    narration_wav: Path | None = None
    vi_srt_path: Path | None = None
    error: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


JOBS: dict[str, DubJob] = {}
DEMO_LOCK = asyncio.Lock()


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
    """Parse one or multiple Stremio addon URLs separated by newline, comma, or semicolon."""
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
        "upstream": "\n".join(upstreams),
        "upstreams": upstreams,
        "geminiKey": str(raw_cfg.get("geminiKey") or settings.gemini_api_key).strip(),
    }


def _make_manifest(base_url: str, cfg_segment: str = "") -> dict[str, Any]:
    return {
        "id": "org.viedub.ai.thuyetminh",
        "version": "1.0.0",
        "name": "VieDub AI — Thuyết Minh Tiếng Việt",
        "description": (
            "Tự động rà soát phim chưa có thuyết minh tiếng Việt, dịch phụ đề sát nghĩa, "
            "tạo giọng thuyết minh AI khớp lời thoại nhân vật và tự giảm tiếng gốc (ducking) "
            "cho Stremio trên LG webOS."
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


def _job_id(media_type: str, video_id: str, source_url: str, voice: str) -> str:
    return hashlib.sha1(f"{media_type}|{video_id}|{source_url}|{voice}".encode("utf-8")).hexdigest()[:16]


async def ensure_job_ready(job: DubJob) -> DubJob:
    async with job.lock:
        if job.status == "ready" and job.narration_wav and job.narration_wav.exists():
            return job

        job.status = "subtitle"
        job.error = None
        job.message = "Đang tìm phụ đề phù hợp nhất từ OpenSubtitles..."
        try:
            sub = await resolve_best_subtitle(job.media_type, job.video_id)
            if not sub or not sub.cues:
                raise RuntimeError("Không tìm thấy phụ đề (Việt/Anh) cho phim này để thuyết minh.")

            cues = sub.cues
            job.total_cues = len(cues)

            if not sub.is_vietnamese:
                job.status = "translating"
                job.message = f"Đang dịch {len(cues)} câu thoại sang tiếng Việt sát nghĩa..."
                cues = await translate_cues_to_vietnamese(
                    cues,
                    cache_key=f"{job.media_type}:{job.video_id}:{sub.source_url}",
                    gemini_api_key=job.gemini_api_key or None,
                )

            srt_path = CACHE_DIR / "subs" / f"{job.job_id}.vi.srt"
            srt_path.write_text(format_srt(cues), encoding="utf-8")
            job.vi_srt_path = srt_path

            job.status = "tts"
            job.message = f"Đang tạo giọng thuyết minh AI ({len(cues)} câu thoại)..."

            def _on_progress(done: int, total: int) -> None:
                job.progress = int((done / max(1, total)) * 100)
                job.message = f"Đang tạo giọng AI khớp thoại: {done}/{total} câu ({job.progress}%)"

            narration_wav = CACHE_DIR / "audio" / f"{job.job_id}.wav"
            await build_narration_track(cues, narration_wav, voice=job.voice, progress_cb=_on_progress)

            job.narration_wav = narration_wav
            job.progress = 100
            job.status = "ready"
            job.message = "Sẵn sàng phát thuyết minh AI!"
            return job
        except Exception as exc:
            job.status = "error"
            job.error = str(exc)
            job.message = f"Lỗi: {exc}"
            raise


async def _fetch_upstream_streams(upstream_base: str, media_type: str, video_id: str) -> list[dict[str, Any]]:
    url = f"{upstream_base}/stream/{media_type}/{video_id}.json"
    try:
        async with httpx.AsyncClient(timeout=8.5, follow_redirects=True) as client:
            resp = await client.get(url, headers={"User-Agent": "VieDubAI-Stremio/1.0"})
            if resp.status_code != 200:
                return []
            data = resp.json()
            streams = data.get("streams")
            return streams if isinstance(streams, list) else []
    except Exception:
        return []


def _effective_request_base(request: Request) -> str:
    """Respect Render/Cloudflare reverse-proxy HTTPS header even if PUBLIC_URL is unset."""
    if settings.public_url:
        return settings.public_url
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    host = request.headers.get("x-forwarded-host", "").split(",")[0].strip() or request.headers.get("host", "")
    if proto in {"http", "https"} and host:
        return f"{proto}://{host}".rstrip("/")
    return get_base_url(str(request.base_url))


def _is_likely_webpage_url(url: str) -> bool:
    low = url.lower()
    return any(
        token in low
        for token in (
            "hubcloud.mov/drive/",
            "hubcloud.dad/drive/",
            "drive.google.com/file/",
            "pixeldrain.com/u/",
        )
    )


async def _fetch_all_upstream_streams(
    upstream_bases: list[str],
    media_type: str,
    video_id: str,
) -> list[dict[str, Any]]:
    """Query multiple upstream Stremio addons in parallel and merge unique streams."""
    results = await asyncio.gather(
        *(_fetch_upstream_streams(base, media_type, video_id) for base in upstream_bases),
        return_exceptions=True,
    )
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for res in results:
        if not isinstance(res, list):
            continue
        for s in res:
            if not isinstance(s, dict):
                continue
            dedupe_key = str(s.get("url") or s.get("infoHash") or "")
            if dedupe_key:
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
            merged.append(s)
    return merged


async def _handle_stream_request(
    request: Request,
    media_type: str,
    video_id: str,
    raw_cfg: dict[str, Any],
) -> JSONResponse:
    cfg = _effective_cfg(raw_cfg)
    base_url = _effective_request_base(request)
    upstream_streams = await _fetch_all_upstream_streams(cfg["upstreams"], media_type, video_id)

    native_dubs: list[dict[str, Any]] = []
    ai_dubs_direct: list[dict[str, Any]] = []
    ai_dubs_other: list[dict[str, Any]] = []
    torrent_notes: list[dict[str, Any]] = []

    for s in upstream_streams:
        name = str(s.get("name", ""))
        title = str(s.get("title") or s.get("description") or "")
        behavior = s.get("behaviorHints") or {}
        filename = str(behavior.get("filename", ""))
        direct_url = s.get("url")
        info_hash = s.get("infoHash")

        # Skip non-stream notices (donation banners, Discord links, empty items)
        if not (isinstance(direct_url, str) and direct_url.startswith(("http://", "https://"))) and not info_hash:
            continue

        detection = detect_dub_from_metadata(title=title, name=name, filename=filename)
        # Only run ffprobe on stream listing when explicitly opted in (saves RAM & prevents 502/timeouts on Render Free)
        if (
            settings.enable_stream_ffprobe
            and not detection.has_vietnamese_dub
            and isinstance(direct_url, str)
            and direct_url.startswith(("http://", "https://"))
            and not _is_likely_webpage_url(direct_url)
        ):
            probed = await probe_audio_tracks(direct_url, timeout_sec=4.0)
            if probed:
                detection = probed

        if detection.has_vietnamese_dub:
            tagged = dict(s)
            tagged["name"] = f"✅ TM Gốc | {name or 'Stream'}"
            tagged["title"] = f"{title}\n{detection.reason}"
            native_dubs.append(tagged)
            continue

        if isinstance(direct_url, str) and direct_url.startswith(("http://", "https://")):
            if _is_likely_webpage_url(direct_url):
                continue
            jid = _job_id(media_type, video_id, direct_url, cfg["voice"])
            if jid not in JOBS:
                JOBS[jid] = DubJob(
                    job_id=jid,
                    media_type=media_type,
                    video_id=video_id,
                    source_url=direct_url,
                    voice=cfg["voice"],
                    duck_volume=cfg["duck"],
                    voice_volume=cfg["voiceVol"],
                    gemini_api_key=cfg["geminiKey"],
                )
            play_url = f"{base_url}/play/{jid}"
            voice_label = "Hoài My" if "HoaiMy" in cfg["voice"] else "Nam Minh"
            entry = {
                "name": f"🎙️ VieDub AI ({voice_label})\n{name or 'HD'}",
                "title": (
                    f"{title}\n"
                    f"🤖 Tự động thuyết minh tiếng Việt ({voice_label}) • Giảm tiếng gốc còn {int(cfg['duck'] * 100)}%\n"
                    f"🔎 {detection.reason}"
                ),
                "url": play_url,
                "behaviorHints": {
                    "notWebReady": False,
                    "bingeGroup": f"viedub-ai-{jid}",
                },
            }
            if any(ext in direct_url.lower() for ext in (".mp4", ".mkv", ".m3u8", "r2.cloudflarestorage.com")):
                ai_dubs_direct.append(entry)
            else:
                ai_dubs_other.append(entry)
        elif info_hash and len(torrent_notes) < 2:
            tagged = dict(s)
            tagged["name"] = f"ℹ️ Cần Debrid/HTTP | {name or 'Torrent'}"
            tagged["title"] = (
                f"{title}\n"
                "Nguồn Torrent thuần không có link HTTP trực tiếp để trộn giọng AI thời gian thực.\n"
                "Hãy dùng nguồn HTTP (Torrentio+Debrid / AIOStreams / HDHub direct) để thuyết minh AI."
            )
            torrent_notes.append(tagged)

    # Show native Vietnamese dubs first, then direct playable AI dubs, then other HTTP AI dubs
    result_streams = (native_dubs[:8] + ai_dubs_direct[:10] + ai_dubs_other[:6])
    if not result_streams:
        result_streams = torrent_notes

    return JSONResponse({"streams": result_streams})


async def _handle_subtitles_request(
    request: Request,
    media_type: str,
    video_id: str,
    raw_cfg: dict[str, Any],
) -> JSONResponse:
    base_url = get_base_url(str(request.base_url))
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


# ---------------------------------------------------------------------------
# Public Stremio Addon Routes (default + per-user encoded config)
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
@app.get("/configure", response_class=HTMLResponse)
@app.get("/{config_b64}/configure", response_class=HTMLResponse)
async def configure_page(request: Request, config_b64: str | None = None) -> HTMLResponse:
    base_url = get_base_url(str(request.base_url))
    lan_ip = get_lan_ip()
    ffmpeg_ok = bool(find_ffmpeg())
    ffprobe_ok = bool(find_ffprobe())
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
<title>VieDub AI — Thuyết Minh Tiếng Việt cho Stremio webOS</title>
<style>
  :root {{ --bg:#090d16; --card:#121a2b; --line:#22304d; --text:#eef2ff; --muted:#9fb0d0; --accent:#38bdf8; --ok:#22c55e; --warn:#f59e0b; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:Inter,system-ui,-apple-system,Segoe UI,Roboto,sans-serif; background:radial-gradient(circle at top,#14223d 0%,var(--bg) 55%); color:var(--text); min-height:100vh; padding:24px; }}
  .wrap {{ max-width:920px; margin:0 auto; }}
  .hero {{ display:flex; justify-content:space-between; align-items:flex-start; gap:16px; flex-wrap:wrap; margin-bottom:20px; }}
  h1 {{ margin:0; font-size:28px; letter-spacing:-0.02em; }}
  .sub {{ color:var(--muted); margin:6px 0 0; line-height:1.5; }}
  .badges {{ display:flex; gap:8px; flex-wrap:wrap; margin-top:10px; }}
  .badge {{ font-size:12px; padding:5px 10px; border-radius:999px; border:1px solid var(--line); background:#0f172a; }}
  .badge.ok {{ border-color:rgba(34,197,94,.45); color:#86efac; }}
  .badge.warn {{ border-color:rgba(245,158,11,.45); color:#fde68a; }}
  .grid {{ display:grid; grid-template-columns:1fr 1fr; gap:18px; }}
  @media (max-width:760px) {{ .grid {{ grid-template-columns:1fr; }} }}
  .card {{ background:rgba(18,26,43,.92); border:1px solid var(--line); border-radius:16px; padding:20px; box-shadow:0 12px 30px rgba(0,0,0,.35); }}
  .card h2 {{ margin:0 0 14px; font-size:17px; }}
  label {{ display:block; font-size:13px; color:var(--muted); margin:12px 0 6px; }}
  input, select, textarea {{ width:100%; padding:10px 12px; border-radius:10px; border:1px solid var(--line); background:#0b1220; color:var(--text); font-size:14px; font-family:inherit; }}
  textarea {{ resize:vertical; min-height:84px; line-height:1.45; }}
  .row {{ display:grid; grid-template-columns:1fr 1fr; gap:12px; }}
  .btn {{ display:inline-flex; align-items:center; justify-content:center; gap:8px; border:0; border-radius:10px; padding:11px 16px; font-weight:600; font-size:14px; cursor:pointer; transition:.15s; text-decoration:none; }}
  .btn-primary {{ background:linear-gradient(135deg,#0ea5e9,#6366f1); color:#fff; width:100%; margin-top:16px; }}
  .btn-primary:hover {{ filter:brightness(1.08); }}
  .btn-secondary {{ background:#1d2942; color:var(--text); border:1px solid var(--line); }}
  .urlbox {{ margin-top:12px; padding:10px 12px; border-radius:10px; background:#0b1220; border:1px dashed #334155; font-family:ui-monospace,Consolas,monospace; font-size:12px; word-break:break-all; color:#bae6fd; }}
  .steps {{ margin:0; padding-left:18px; color:var(--muted); line-height:1.75; font-size:14px; }}
  .steps b {{ color:var(--text); }}
  .demo-out {{ margin-top:12px; font-size:13px; color:#cbd5e1; }}
  video {{ width:100%; border-radius:10px; margin-top:10px; background:#000; border:1px solid var(--line); }}
</style>
</head>
<body>
<div class="wrap">
  <div class="hero">
    <div>
      <h1>🎙️ VieDub AI — Thuyết Minh Tiếng Việt</h1>
      <p class="sub">Addon Stremio tự động kiểm chứng phim chưa có thuyết minh, dịch sát nghĩa bằng AI, tạo giọng đọc tiếng Việt khớp thoại và tự động giảm tiếng gốc (audio ducking) cho LG webOS.</p>
      <div class="badges">
        <span class="badge {'ok' if ffmpeg_ok else 'warn'}">FFmpeg: {'Sẵn sàng' if ffmpeg_ok else 'Chưa cài'}</span>
        <span class="badge {'ok' if ffprobe_ok else 'warn'}">ffprobe: {'Sẵn sàng' if ffprobe_ok else 'Dùng kiểm chứng nhãn'}</span>
        <span class="badge ok">Edge Neural TTS: Miễn phí (không cần key)</span>
        <span class="badge">LAN TV: http://{lan_ip}:{settings.port}</span>
      </div>
    </div>
  </div>

  <div class="grid">
    <div class="card">
      <h2>⚙️ Cấu hình giọng thuyết minh & nguồn phim</h2>
      <label for="voice">Giọng đọc tiếng Việt AI</label>
      <select id="voice">{voice_options_html}</select>

      <div class="row">
        <div>
          <label for="duck">Âm lượng tiếng gốc khi thuyết minh (%)</label>
          <input id="duck" type="number" min="5" max="70" value="{int(cfg['duck'] * 100)}" />
        </div>
        <div>
          <label for="voiceVol">Âm lượng giọng AI (%)</label>
          <input id="voiceVol" type="number" min="60" max="220" value="{int(cfg['voiceVol'] * 100)}" />
        </div>
      </div>

      <label for="upstream">Addon nguồn phim — hỗ trợ nhiều nguồn (mỗi dòng 1 URL hoặc cách nhau dấu phẩy)</label>
      <textarea id="upstream" placeholder="https://torrentio.strem.fun&#10;https://comet.elfhosted.com/.../manifest.json">{cfg['upstream']}</textarea>
      <div style="font-size:12px;color:#94a3b8;margin-top:4px">Tự động bỏ đuôi <code>/manifest.json</code> nếu có. Hệ thống gọi song song tất cả các nguồn và gộp kết quả.</div>

      <label for="geminiKey">Gemini API Key (tuỳ chọn — để dịch chuẩn điện ảnh hơn)</label>
      <input id="geminiKey" type="password" value="{cfg['geminiKey']}" placeholder="Để trống nếu muốn dùng dịch tự động miễn phí" />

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
      <h2>📺 Cách dùng trên TV LG webOS</h2>
      <ol class="steps">
        <li>Bấm <b>Tạo link cài vào Stremio</b> bên trái.</li>
        <li>Mở <b>Stremio trên máy tính hoặc điện thoại</b> (cùng tài khoản với TV LG) và cài URL manifest đó.</li>
        <li>Stremio trên <b>LG webOS</b> sẽ <b>tự động đồng bộ</b> addon này mà không cần gõ tay trên TV.</li>
        <li>Khi chọn phim:
          <br/>• Phim đã có thuyết minh gốc → hiển thị <b>✅ TM Gốc</b>.
          <br/>• Phim chưa có thuyết minh → chọn <b>🎙️ VieDub AI</b> để tự động dịch, lồng tiếng AI và giảm tiếng gốc!
        </li>
      </ol>
      <p style="font-size:12px;color:#94a3b8;margin-top:12px">
        Lưu ý: Một số phiên bản Stremio webOS yêu cầu địa chỉ <b>HTTPS</b> công khai. Bạn có thể chạy <code>cloudflared tunnel --url http://127.0.0.1:{settings.port}</code> rồi đặt <code>PUBLIC_URL</code> trong file <code>.env</code>.
      </p>

      <hr style="border:0;border-top:1px solid var(--line);margin:16px 0" />
      <h2 style="margin-bottom:8px">🎧 Nghe thử thuyết minh AI + Ducking</h2>
      <button class="btn btn-secondary" onclick="runDemo()">▶️ Tạo &amp; nghe thử mẫu tiếng Việt</button>
      <div id="demoStatus" class="demo-out"></div>
      <video id="demoVideo" controls style="display:none"></video>
    </div>
  </div>
</div>
<script>
const BASE_URL = {json.dumps(base_url)};
function buildInstallLink() {{
  const cfg = {{
    voice: document.getElementById('voice').value,
    duck: Math.max(0.05, Math.min(0.7, Number(document.getElementById('duck').value || 22) / 100)),
    voiceVol: Math.max(0.6, Math.min(2.2, Number(document.getElementById('voiceVol').value || 135) / 100)),
    upstream: document.getElementById('upstream').value.trim(),
    geminiKey: document.getElementById('geminiKey').value.trim(),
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
  st.textContent = '⏳ Đang tạo giọng thuyết minh AI tiếng Việt & trộn ducking với âm nền...';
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


@app.get("/manifest.json")
async def manifest_default(request: Request) -> JSONResponse:
    return JSONResponse(_make_manifest(get_base_url(str(request.base_url))))


@app.get("/{config_b64}/manifest.json")
async def manifest_configured(request: Request, config_b64: str) -> JSONResponse:
    return JSONResponse(_make_manifest(get_base_url(str(request.base_url)), config_b64))


@app.get("/stream/{media_type}/{video_id}.json")
async def stream_default(request: Request, media_type: str, video_id: str) -> JSONResponse:
    return await _handle_stream_request(request, media_type, video_id, {})


@app.get("/{config_b64}/stream/{media_type}/{video_id}.json")
async def stream_configured(
    request: Request, config_b64: str, media_type: str, video_id: str
) -> JSONResponse:
    return await _handle_stream_request(request, media_type, video_id, _decode_config(config_b64))


@app.get("/subtitles/{media_type}/{video_id}.json")
async def subtitles_default(request: Request, media_type: str, video_id: str) -> JSONResponse:
    return await _handle_subtitles_request(request, media_type, video_id, {})


@app.get("/{config_b64}/subtitles/{media_type}/{video_id}.json")
async def subtitles_configured(
    request: Request, config_b64: str, media_type: str, video_id: str
) -> JSONResponse:
    return await _handle_subtitles_request(request, media_type, video_id, _decode_config(config_b64))


@app.get("/subs/{media_type}/{video_id}.srt")
async def serve_vi_srt(media_type: str, video_id: str) -> PlainTextResponse:
    sub = await resolve_best_subtitle(media_type, video_id)
    if not sub:
        raise HTTPException(status_code=404, detail="Không tìm thấy phụ đề.")
    cues = sub.cues
    if not sub.is_vietnamese:
        cues = await translate_cues_to_vietnamese(cues, cache_key=f"{media_type}:{video_id}:{sub.source_url}")
    return PlainTextResponse(format_srt(cues), media_type="application/x-subrip; charset=utf-8")


@app.get("/play/{job_id}")
async def play_dubbed_stream(job_id: str) -> StreamingResponse:
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy phiên thuyết minh.")
    await ensure_job_ready(job)
    assert job.narration_wav is not None
    return StreamingResponse(
        stream_dubbed_video(
            job.source_url,
            job.narration_wav,
            duck_volume=job.duck_volume,
            voice_volume=job.voice_volume,
        ),
        media_type="video/mp4",
        headers={
            "Accept-Ranges": "none",
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/status")
async def api_status() -> JSONResponse:
    return JSONResponse(
        {
            "ok": True,
            "service": "VieDub AI - Stremio Thuyết Minh Tiếng Việt",
            "ffmpeg": bool(find_ffmpeg()),
            "ffprobe": bool(find_ffprobe()),
            "lan_ip": get_lan_ip(),
            "port": settings.port,
            "voices": VOICE_OPTIONS,
            "active_jobs": len(JOBS),
        }
    )


@app.get("/api/jobs/{job_id}")
async def api_job_status(job_id: str) -> JSONResponse:
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy job.")
    return JSONResponse(
        {
            "job_id": job.job_id,
            "status": job.status,
            "progress": job.progress,
            "total_cues": job.total_cues,
            "message": job.message,
            "error": job.error,
        }
    )


@app.post("/api/demo")
async def api_create_demo(voice: str = settings.default_voice) -> JSONResponse:
    """End-to-end demo generating a real Vietnamese AI voiceover + ducked background audio MP4."""
    if voice not in VOICE_OPTIONS:
        voice = settings.default_voice
    demo_mp4 = CACHE_DIR / "demo" / f"demo_{voice}.mp4"
    narration_wav = CACHE_DIR / "demo" / f"demo_{voice}.wav"

    async with DEMO_LOCK:
        demo_cues = [
            SubtitleCue(index=1, start_ms=600, end_ms=3600, text="Xin chào, đây là hệ thống thuyết minh tự động bằng trí tuệ nhân tạo."),
            SubtitleCue(index=2, start_ms=4200, end_ms=7800, text="Tiếng gốc của bộ phim đã được tự động giảm nhỏ khi giọng đọc tiếng Việt vang lên."),
            SubtitleCue(index=3, start_ms=8400, end_ms=11500, text="Sẵn sàng phát trực tiếp trên Stremio của tivi LG webOS."),
        ]
        await build_narration_track(demo_cues, narration_wav, voice=voice)
        await create_demo_dubbed_video(demo_mp4, narration_wav, duration_sec=12)

    return JSONResponse(
        {
            "ok": True,
            "voice": voice,
            "video_url": f"/api/demo/file/{demo_mp4.name}",
            "message": "Đã tạo xong video mẫu thuyết minh AI có audio ducking!",
        }
    )


@app.get("/api/demo/file/{filename}")
async def api_serve_demo(filename: str) -> FileResponse:
    safe_name = Path(filename).name
    path = CACHE_DIR / "demo" / safe_name
    if not path.exists():
        raise HTTPException(status_code=404, detail="Chưa có file demo.")
    return FileResponse(path, media_type="video/mp4")


@app.get("/api/tts")
async def api_tts(text: str, voice: str = settings.default_voice) -> FileResponse:
    """Lightweight neural Vietnamese TTS endpoint (also usable by VieDub TV webOS app)."""
    cleaned = text.strip()
    if not cleaned:
        raise HTTPException(status_code=400, detail="Thiếu nội dung text.")
    if len(cleaned) > 400:
        cleaned = cleaned[:400]
    if voice not in VOICE_OPTIONS:
        voice = settings.default_voice
    mp3_path = await synthesize_cue_mp3(cleaned, voice)
    return FileResponse(
        mp3_path,
        media_type="audio/mpeg",
        headers={"Cache-Control": "public, max-age=86400"},
    )
