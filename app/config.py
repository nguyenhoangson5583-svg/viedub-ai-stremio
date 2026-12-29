from __future__ import annotations

import os
import shutil
import socket
from pathlib import Path
from dotenv import load_dotenv
from pydantic import BaseModel

ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")

CACHE_DIR = ROOT_DIR / "cache"
for _sub in ("subs", "tts", "audio", "demo", "jobs", "hls"):
    (CACHE_DIR / _sub).mkdir(parents=True, exist_ok=True)


class Settings(BaseModel):
    host: str = os.getenv("HOST", "0.0.0.0")
    port: int = int(os.getenv("PORT", "7000"))
    public_url: str = os.getenv("PUBLIC_URL", "").rstrip("/")
    upstream_stream_addon: str = os.getenv(
        "UPSTREAM_STREAM_ADDON",
        "https://torrentio.strem.fun",
    ).rstrip("/")
    opensubtitles_addon: str = os.getenv(
        "OPENSUBTITLES_ADDON",
        "https://opensubtitles-v3.strem.io",
    ).rstrip("/")
    default_voice: str = os.getenv("DEFAULT_VOICE", "vi-VN-HoaiMyNeural")
    default_duck_volume: float = float(os.getenv("DEFAULT_DUCK_VOLUME", "0.20"))
    default_voice_volume: float = float(os.getenv("DEFAULT_VOICE_VOLUME", "1.45"))
    default_speech_speed: float = float(os.getenv("DEFAULT_SPEECH_SPEED", "1.22"))
    gemini_api_key: str = os.getenv("GEMINI_API_KEY", "")
    gemini_model: str = os.getenv("GEMINI_MODEL", "gemini-2.0-flash")
    azure_speech_key: str = os.getenv("AZURE_SPEECH_KEY", "")
    azure_speech_region: str = os.getenv("AZURE_SPEECH_REGION", "southeastasia")
    fpt_api_key: str = os.getenv("FPT_API_KEY", "")
    max_tts_concurrency: int = int(os.getenv("MAX_TTS_CONCURRENCY", "2"))
    max_cue_speed: float = float(os.getenv("MAX_CUE_SPEED", "1.55"))
    enable_stream_ffprobe: bool = os.getenv("ENABLE_STREAM_FFPROBE", "0") == "1"
    is_render: bool = bool(os.getenv("RENDER"))
    use_range_accel: bool = os.getenv("USE_RANGE_ACCEL", "1") == "1"
    max_hls_sessions: int = int(os.getenv("MAX_HLS_SESSIONS", "1" if os.getenv("RENDER") else "3"))
    hls_segment_seconds: int = int(os.getenv("HLS_SEGMENT_SECONDS", "6"))
    cpu_cores: int = max(1, os.cpu_count() or 1)
    allow_tv720: bool = (
        os.getenv(
            "ALLOW_TV720",
            "0" if os.getenv("RENDER") else ("1" if (os.cpu_count() or 1) >= 2 else "0"),
        )
        == "1"
    )


settings = Settings()

VOICE_OPTIONS = {
    "vi-VN-HoaiMyNeural": "Nữ — Hoài My (Dứt khoát, truyền cảm, chuẩn phim)",
    "vi-VN-NamMinhNeural": "Nam — Nam Minh (Trầm ấm, rõ ràng, dứt khoát)",
    "vi-VN-HoaiMyFast": "Nữ — Hoài My Nhịp Nhanh (Chuyên phim hành động)",
    "vi-VN-NamMinhFast": "Nam — Nam Minh Nhịp Nhanh (Chuyên phim hành động)",
}

NEURAL_VOICE_MAP: dict[str, tuple[str, float]] = {
    "vi-VN-HoaiMyNeural": ("vi-VN-HoaiMyNeural", 0.0),
    "vi-VN-NamMinhNeural": ("vi-VN-NamMinhNeural", 0.0),
    "vi-VN-HoaiMyFast": ("vi-VN-HoaiMyNeural", 0.07),
    "vi-VN-NamMinhFast": ("vi-VN-NamMinhNeural", 0.07),
}


def find_ffmpeg() -> str | None:
    path = shutil.which("ffmpeg")
    if path:
        return path
    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).exists():
            return exe
    except Exception:
        pass
    return None


def find_ffprobe() -> str | None:
    return shutil.which("ffprobe")


def get_lan_ip() -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        sock.close()


def get_base_url(request_base: str | None = None) -> str:
    if settings.public_url:
        return settings.public_url
    if request_base:
        return request_base.rstrip("/")
    return f"http://{get_lan_ip()}:{settings.port}"
