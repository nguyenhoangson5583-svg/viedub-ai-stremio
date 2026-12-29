# Hướng dẫn triển khai VieDub AI v7.0 lên **Oracle Cloud Always Free** (4 nhân ARM / 24 GB RAM)

**Oracle Cloud Always Free (`VM.Standard.A1.Flex`)** miễn phí **vĩnh viễn** và mạnh gấp **40× CPU / 48× RAM** so với Render Free (`0.1 vCPU / 512 MB`):
- **4 nhân ARM64 (Ampere A1)** + **24 GB RAM** + **10 TB băng thông/tháng**
- Bật sẵn chế độ **`📺 TV Siêu Nhẹ 720p H.264+AAC`** — chuyển mã thời gian thực cả phim 20–60 GB HEVC 10-bit sang chuẩn mà **100% TV LG webOS đều mở mượt & tua tức thì** kèm giọng thuyết minh **tiếng Việt** trộn sẵn!
- Tự động cấp **HTTPS miễn phí** (`https://<IP>.sslip.io`) bằng **Caddy + Let's Encrypt**, không cần mua tên miền.

---

## Bước 1: Tạo tài khoản Oracle Cloud Always Free
1. Vào https://www.oracle.com/cloud/free/ → bấm **Start for free**.
2. Chọn **Home Region: Singapore (`ap-singapore-1`)** để có tốc độ về Việt Nam thấp nhất.
   *(Lưu ý: Oracle yêu cầu thẻ thanh toán để xác minh danh tính — gói **Always Free** không trừ tiền.)*

## Bước 2: Tạo máy ảo ARM64 (miễn phí vĩnh viễn)
1. Vào **Compute → Instances → Create instance**.
2. Đặt tên: `viedub-ai`.
3. **Image and shape:**
   - **Image:** `Ubuntu 22.04` hoặc `Ubuntu 24.04`
   - **Shape:** **Ampere → `VM.Standard.A1.Flex`** → kéo **4 OCPU** và **24 GB Memory** (có nhãn **Always Free-eligible**).
4. **Add SSH keys:** Chọn **Save private key** (tải file `.key` về máy tính).
5. Bấm **Create** và chờ trạng thái **Running**, ghi lại **Public IP address**.

*(Mẹo: nếu báo `Out of capacity` ở Singapore, thử hạ tạm còn **2 OCPU / 12 GB RAM** — vẫn nhanh gấp 20× Render Free và dư sức chạy `TV Siêu Nhẹ 720p`!)*

## Bước 3: Mở cổng mạng 80 & 443 trong Oracle Cloud
1. Trong trang Instance vừa tạo, bấm vào **Subnet** → bấm vào **Default Security List**.
2. Bấm **Add Ingress Rules** → thêm 1 rule:
   - **Source CIDR:** `0.0.0.0/0`
   - **IP Protocol:** `TCP`
   - **Destination Port Range:** `80,443`
   → Bấm **Add Ingress Rules**.

## Bước 4: Cài đặt VieDub AI v7.0 bằng **1 dòng lệnh duy nhất**
1. SSH vào máy ảo (trên Windows PowerShell):
   ```powershell
   ssh -i "C:\duong\dan\toi\file.key" ubuntu@<PUBLIC_IP>
   ```
2. Dán đúng 1 dòng lệnh sau rồi nhấn **Enter**:
   ```bash
   curl -fsSL https://raw.githubusercontent.com/nguyenhoangson5583-svg/viedub-ai-stremio/main/deploy_oracle.sh | sudo bash
   ```
3. Chờ ~2–4 phút cho Docker dựng xong. Script sẽ tự in ra 2 đường link HTTPS của riêng bạn:
   - **Mở trên Trình duyệt TV LG / điện thoại:** `https://<PUBLIC_IP>.sslip.io/tv`
   - **Cấu hình & cài vào Stremio:** `https://<PUBLIC_IP>.sslip.io/configure`

## Bước 5 (Tuỳ chọn): Gắn giọng thuyết minh phòng thu miễn phí
Nếu muốn giọng **Hoài My / Nam Minh** chuẩn Azure phòng thu 100% (miễn phí **500,000 ký tự/tháng vĩnh viễn**):
```bash
sudo nano /opt/viedub-ai/.env
# Bỏ dấu # trước AZURE_SPEECH_KEY và dán key của bạn, sau đó:
sudo bash /opt/viedub-ai/update.sh
```
