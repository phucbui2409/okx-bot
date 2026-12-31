# OKX Bot — Minimal & Fast

Bot giao dịch OKX **tối giản, ưu tiên tốc độ & hiệu suất**, đi kèm bảng điều khiển nhẹ (`tkinter`) và cảnh báo **Chuông + Discord Webhook**.

- **Chế độ mặc định:** `DEMO` (`x-simulated-trading: 1`) — an toàn tuyệt đối.
- **Skill duy nhất hiện tại:** `sl_to_trailing` (Mới mua → đặt `SL` cố định → khi giá tăng đạt `+TRIGGER_PCT%` → tự hủy `SL` và chuyển sang `Trailing stop`).

---

## Cấu trúc thư mục

```text
okx-bot/
├── core/
│   ├── config.py           # Đọc .env thuần stdlib (không phụ thuộc CWD)
│   ├── notifier.py         # Chuông Windows + Discord Webhook
│   └── okx_client.py       # REST client OKX v5 (httpx keep-alive, check sCode)
├── skills/
│   └── sl_to_trailing.py   # Skill: SL -> +trigger% -> Trailing Stop
├── tests/
│   └── sl_to_trailing_test.py
├── .env.example
├── .gitignore
├── gui.py                  # Bảng điều khiển (Skills + Webhook)
├── LICENSE
├── README.md
├── requirements.txt        # Chỉ 1 thư viện ngoài: httpx
└── run.bat                 # Bấm đúp để chạy ngay
```

---

## Cách sử dụng chi tiết

### Bước 1: Mở bảng điều khiển
- Tải repo (hoặc giải nén file `.zip`) và bấm đúp **`run.bat`**.
- Lần đầu tiên, `run.bat` tự tạo file **`.env`** từ `.env.example`, kiểm tra/cài **`httpx`**, và mở **bảng điều khiển OKX Bot** (tự ẩn cửa sổ CMD).
- Có thể **kéo giãn / phóng toàn màn hình** cửa sổ bot tùy ý.

### Bước 2: Cài API Key (Tab `API`)
1. Trên **OKX**, vào **Hồ sơ → Giao dịch thử nghiệm qua API** (hoặc *API* nếu dùng tiền thật) → **Tạo khóa API V5**.
2. Cấu hình quyền:
   - **Quyền:** chỉ tích **`Đọc` (`Read`)** và **`Giao dịch` (`Trade`)** — **tuyệt đối tắt `Rút tiền` (`Withdraw`)**.
   - **Thị trường:** tích **`Spot & Ký quỹ`** và mục **`Crypto`** nhớ thêm đủ coin bạn giao dịch (ví dụ **`BTC`**, **`USDT`**).
3. Dán **`OKX API Key`**, **`OKX Secret Key`**, **`OKX Passphrase`** vào tab **`API`** trên bảng điều khiển → bấm **`💾 Lưu API`**.

### Bước 3: Cài thông báo (Tab `Webhook` — tùy chọn)
1. Trên **Discord**: mở kênh cá nhân → **Edit Channel** → **Integrations** → **Webhooks** → **New Webhook** → **Copy Webhook URL**.
2. Dán vào ô **`Discord Webhook URL`** → bấm **`💾 Lưu cấu hình`**.
3. Mặc định **âm thanh chuông đang TẮT** (`BELL_ENABLED=0`) — nếu muốn nghe tiếng bíp trên Windows thì tích **`Bật âm thanh chuông`**.
4. Bấm **`🔔 Test thông báo`** để kiểm tra.

### Bước 4: Cấu hình & chạy Skill (Tab `Skills`)
Đảm bảo ví Spot trên OKX đang **giữ sẵn số coin >= `Số lượng coin`**, sau đó điền:

| Ô trên giao diện | Biến `.env` | Ý nghĩa & gợi ý |
| :--- | :--- | :--- |
| **Cặp giao dịch** | `SYMBOL` | VD: `BTC-USDT`, `ETH-USDT`, `SOL-USDT` |
| **Giá đã mua (USDT)** | `ENTRY_PRICE` | Để trống mặc định — nhập đúng giá bạn đã mua |
| **Số lượng coin** | `SIZE_BASE` | Số coin muốn bot bảo vệ & bán (vd `0.02`) |
| **Cắt lỗ SL (%)** | `SL_PCT` | Giảm bao nhiêu `%` so với giá mua thì tự cắt lỗ (vd `1.0`) |
| **Ngưỡng tăng bật Trailing (%)** | `TRIGGER_PCT` | Tăng bao nhiêu `%` thì hủy `SL` & chuyển sang `Trailing Stop` (vd `1.0`) |
| **Độ hồi bán Trailing (%)** | `CALLBACK_PCT` | Tụt bao nhiêu `%` từ đỉnh thì tự bán chốt lời (mặc định **`0.8`**) |
| **Chu kỳ kiểm tra giá (giây)** | `POLL_INTERVAL_SEC` | Bao nhiêu giây bot hỏi giá OKX 1 lần (vd `1.0`) |

> **Mẹo an toàn:** Giữ **`CALLBACK_PCT ≤ TRIGGER_PCT`** (vd `0.8%` vs `1.0%`) để nếu giá vừa chạm ngưỡng rồi tụt ngay, bot vẫn bán quanh điểm hòa vốn / lãi nhẹ.

Bấm **`▶ Chạy Skill`** → bot sẽ:
1. Đặt ngay lệnh **`SL`** cố định trên OKX & gửi thông báo Discord.
2. **Nếu giá giảm chạm `SL`:** bot tự kiểm tra trạng thái lệnh trên OKX — khi `SL` đã khớp/hủy, bot báo Discord & tự dừng.
3. **Nếu giá tăng đạt `+TRIGGER_PCT%`:** bot tự hủy `SL`, đặt **`Trailing Stop`**, và gửi thông báo Discord.

### Bước 5: Dừng bot
- Bấm nút **`■ Dừng`** hoặc đóng cửa sổ (**`X`**) → bot tự động **hủy lệnh `SL` đang đặt** và **bắn thông báo về Discord Webhook**.

### Lỗi thường gặp
- **`code=50123` (`does not have trading permission for the Crypto`):** API Key chưa thêm đủ coin trong mục **`Crypto`** (vd thiếu `BTC` hoặc `USDT`). Vào OKX → sửa API Key → thêm coin rồi lưu lại.
- **`sCode=51006` (`Order price invalid` / `tickSz`):** Giá `SL` tính ra bị lẻ vượt quá bước giá của sàn (với `BTC-USDT`, `tickSz = 0.1` — tối đa 1 chữ số sau dấu phẩy).
- **`401 Unauthorized`:** Kiểm tra lại `API Key` / `Secret Key` / `Passphrase` không thừa dấu cách và đồng hồ Windows đã đồng bộ giờ chuẩn (**Sync now**).

---

## Kiểm thử

```powershell
python -m unittest discover -s tests -p "*_test.py" -v
```
