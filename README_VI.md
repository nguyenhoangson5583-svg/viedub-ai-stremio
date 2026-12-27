# VieDub AI — Tự Động Thuyết Minh Tiếng Việt cho Stremio webOS

Addon Stremio tự động:
1. **Rà soát & kiểm chứng phim**: phát hiện nguồn phim đã có thuyết minh/lồng tiếng gốc (`✅ TM Gốc`) hay chỉ có tiếng nước ngoài / Vietsub.
2. **Dịch phụ đề sát nghĩa**: ưu tiên phụ đề tiếng Việt từ OpenSubtitles v3; nếu chưa có thì tự động dịch từ phụ đề tiếng Anh (hỗ trợ dịch chuẩn điện ảnh bằng Gemini API key, hoặc dịch tự động miễn phí không cần key).
3. **Thuyết minh bằng giọng AI tiếng Việt tự nhiên**: sử dụng Microsoft Neural Voices (`Hoài My` nữ, `Nam Minh` nam) miễn phí qua `edge-tts`, tự căn tốc độ (`atempo` tối đa 1.35×) để khớp lời thoại nhân vật.
4. **Tự giảm tiếng gốc (Audio Ducking)**: dùng FFmpeg `sidechaincompress` tự hạ âm lượng gốc xuống khi AI nói và trả lại đầy đủ hiệu ứng/nhạc phim khi im lặng, giữ nguyên chất lượng hình ảnh (`-c:v copy`).

## Cách chạy (1 cú click)
1. Nhấp đúp file `run.bat`.
2. Trình duyệt tự mở `http://127.0.0.1:7000/configure`.
3. Chọn giọng đọc, mức giảm tiếng gốc, addon nguồn phim (Torrentio/Debrid hoặc addon có HTTP stream), sau đó bấm **Tạo link cài vào Stremio**.
4. Cài link `manifest.json` trên **Stremio máy tính/điện thoại** (cùng tài khoản LG webOS). Addon sẽ tự động đồng bộ sang TV LG webOS.

## Dùng trên mạng LAN / từ xa với LG webOS (HTTPS)
Stremio trên LG webOS thường yêu cầu HTTPS cho addon từ xa. Bạn có thể tạo tunnel HTTPS miễn phí bằng Cloudflare Tunnel:
```powershell
cloudflared tunnel --url http://127.0.0.1:7000
```
Sau đó tạo file `.env` cạnh `main.py` với dòng:
```env
PUBLIC_URL=https://xxxx.trycloudflare.com
```
Rồi chạy lại `run.bat` và cài URL `https://xxxx.trycloudflare.com/manifest.json`.
