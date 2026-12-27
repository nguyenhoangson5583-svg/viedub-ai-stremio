from __future__ import annotations

import uvicorn

from app.config import find_ffmpeg, get_lan_ip, settings


def main() -> None:
    lan_ip = get_lan_ip()
    ffmpeg = find_ffmpeg()
    print("=" * 64)
    print("  VieDub AI - Stremio Thuyết Minh Tiếng Việt (webOS Edition)")
    print("=" * 64)
    print(f"  Trang cấu hình & cài đặt : http://127.0.0.1:{settings.port}/configure")
    print(f"  Địa chỉ trong mạng LAN   : http://{lan_ip}:{settings.port}/manifest.json")
    print(f"  FFmpeg sẵn sàng          : {'CÓ' if ffmpeg else 'KHÔNG (hãy cài imageio-ffmpeg)'}")
    print("=" * 64)
    uvicorn.run(
        "app.stremio_addon:app",
        host=settings.host,
        port=settings.port,
        reload=False,
    )


if __name__ == "__main__":
    main()
