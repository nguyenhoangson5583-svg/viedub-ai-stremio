# VieDub AI — Hướng A: Đưa lên Cloud 24/7 (Dùng thẳng trong Stremio LG webOS, KHÔNG cần bật PC)

Với Hướng A, bạn đưa toàn bộ backend `VieDub AI` lên Cloud HTTPS 24/7 (có sẵn `ffmpeg` + `ffprobe` + Edge Neural TTS). Sau khi cài 1 lần vào Stremio, **bạn tắt máy tính hoàn toàn** — chỉ cần bật TV LG webOS mở app **Stremio gốc** là có thuyết minh AI tự động!

---

## Cách 1: Deploy lên Render (Dễ nhất, có gói miễn phí, vùng Singapore)
1. Đưa thư mục `stremio-ai-thuyetminh` này lên một repo **GitHub** của bạn (Public hoặc Private đều được).
2. Đăng nhập [render.com](https://render.com) → bấm **New** → **Blueprint** (hoặc **Web Service** → chọn Docker).
3. Chọn repo GitHub vừa tạo → Render tự đọc file **`render.yaml`** và **`Dockerfile`**.
4. Bấm **Apply / Deploy** (chờ ~2–3 phút).
5. Sau khi có URL HTTPS dạng `https://viedub-ai-stremio.onrender.com`:
   - Vào **Environment** trên Render → thêm biến `PUBLIC_URL` = URL đó (để link phát `/play/...` luôn dùng HTTPS chuẩn webOS).
   - *(Tuỳ chọn)* thêm `GEMINI_API_KEY` để dịch phụ đề chuẩn điện ảnh hơn.

## Cách 2: Deploy lên Fly.io (Nhanh, vùng Singapore `sin`, RAM 512MB)
Nếu bạn đã cài `flyctl`:
```powershell
cd C:\Users\PC\.gemini\antigravity\scratch\stremio-ai-thuyetminh
fly launch --no-deploy    # Chọn giữ nguyên fly.toml nếu được hỏi
fly deploy
```
Sau đó mở `https://<ten-app>.fly.dev/configure`.

## Cách 3: Railway / VPS / Oracle Cloud Always Free
Tương tự: trỏ thẳng tới `Dockerfile` có sẵn trong thư mục này, mở cổng `7000` (hoặc biến `$PORT`).

---

## Cách cài vào Stremio trên TV LG webOS (Chỉ làm 1 lần duy nhất)
1. Mở trình duyệt vào `https://<URL-CLOUD-CUA-BAN>/configure`.
2. Chọn:
   - Giọng đọc AI (`Hoài My` nữ hoặc `Nam Minh` nam).
   - Âm lượng tiếng gốc khi thuyết minh (mặc định `22%`).
   - Addon nguồn phim (nên dùng addon trả về link HTTP trực tiếp như Torrentio+Debrid hoặc WebStreamr).
   - Gemini API Key (tuỳ chọn).
3. Bấm **Tạo link cài vào Stremio** → bấm **🚀 Cài trực tiếp vào Stremio** (hoặc sao chép URL `.../manifest.json` dán vào ô tìm Addon trên Stremio máy tính/điện thoại **cùng tài khoản với TV LG**).
4. Mở **Stremio trên TV LG webOS** → addon **VieDub AI — Thuyết Minh Tiếng Việt** tự động đồng bộ!
   - Phim đã có thuyết minh gốc → hiển thị `✅ TM Gốc`.
   - Phim chưa có thuyết minh → chọn `🎙️ VieDub AI` để tự dịch, lồng tiếng AI và giảm tiếng gốc.

---

## Bonus: Dùng chung cho cả Hướng B (`VieDub TV` webOS `.ipk`)
Bản Cloud này có sẵn endpoint siêu nhẹ:
```text
https://<URL-CLOUD-CUA-BAN>/api/tts
```
Bạn có thể dán URL này vào mục **Cloud Neural TTS URL** trong **`⚙ Cài đặt`** của ứng dụng **VieDub TV** (Hướng B) để vừa **phát video 4K trực tiếp trên TV không cần proxy FFmpeg**, vừa được nghe giọng thuyết minh Neural **Hoài My / Nam Minh** cực tự nhiên 24/7!
