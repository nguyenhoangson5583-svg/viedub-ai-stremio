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
for _sub in ("subs", "tts", "audio", "demo", "jobs"):
    (CACHE_DIR / _sub).mkdir(parents=True, exist_ok=True)

MODELS_DIR = ROOT_DIR / "models"
MODELS_DIR.mkdir(parents=True, exist_ok=True)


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
    # Crisp, decisive speaking speed multiplier (1.18 = 18% brisker than audiobook pace, zero drag)
    default_speech_speed: float = float(os.getenv("DEFAULT_SPEECH_SPEED", "1.18"))
    gemini_api_key: str = os.getenv("GEMINI_API_KEY", "")
    gemini_model: str = os.getenv("GEMINI_MODEL", "gemini-2.0-flash")
    max_tts_concurrency: int = int(os.getenv("MAX_TTS_CONCURRENCY", "2"))
    max_cue_speed: float = float(os.getenv("MAX_CUE_SPEED", "1.52"))
    enable_stream_ffprobe: bool = os.getenv("ENABLE_STREAM_FFPROBE", "0") == "1"


settings = Settings()

# Backward-compatible IDs + all 5 studio Vietnamese neural voices (Piper v3 VITS+BigVGAN)
VOICE_OPTIONS = {
    "vi-VN-HoaiMyNeural": "Nữ Miền Bắc — Minh Anh (Dứt khoát, chuẩn thuyết minh phim)",
    "vi-VN-NamMinhNeural": "Nam Miền Bắc — Quang Huy (Trầm ấm, rõ ràng, dứt khoát)",
    "vi-VN-YenNhi": "Nữ Miền Nam — Yến Nhi (Tự nhiên, truyền cảm, sống động)",
    "vi-VN-NgocLan": "Nữ Miền Bắc — Ngọc Lan (Truyền cảm, êm ái)",
    "vi-VN-ThuHa": "Nữ Miền Bắc — Thu Hà (Nhẹ nhàng, trong trẻo)",
}

PIPER_SPEAKER_MAP = {
    "vi-VN-HoaiMyNeural": 1,   # Minh Anh (firm, crisp register)
    "vi-VN-NamMinhNeural": 2,  # Quang Huy (male)
    "vi-VN-YenNhi": 4,         # Yến Nhi (female South)
    "vi-VN-NgocLan": 0,        # Ngọc Lan (female North general)
    "vi-VN-ThuHa": 3,          # Thu Hà (female North soft)
}


def find_ffmpeg() -> str | None:
    """Find system ffmpeg or bundled imageio-ffmpeg binary."""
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
    """Find system ffprobe if available."""
    return shutil.which("ffprobe")


def get_lan_ip() -> str:
    """Return best-effort local LAN IPv4 address for LG webOS TV connection."""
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
