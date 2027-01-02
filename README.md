# OKX Bot

Bot giao dịch OKX **tối giản, ưu tiên tốc độ & hiệu suất** (chỉ 1 thư viện ngoài: `httpx`), đi kèm bảng điều khiển nhẹ (`tkinter`) và cảnh báo **Chuông + Discord Webhook**.

- **Chế độ mặc định:** `DEMO` (`x-simulated-trading: 1`) — an toàn tuyệt đối.
- **4 Skill tích hợp sẵn:**
  1. **`partial_tp_trailing` (Chốt lời 1 phần → Trailing Stop):** Đặt `SL` cố định ban đầu → khi giá tăng đạt `+TRIGGER_PCT%`, tự hủy `SL`, bán chốt lời Market `PARTIAL_PCT%` (mặc định `50%`), và đặt `Trailing Stop` (`CALLBACK_PCT%`) cho phần coin còn lại.
  2. **`step_trailing` (Dời SL bậc thang — mặc định):** Đặt `SL` cố định ban đầu → tự động dời `SL` lên từng bậc theo `SL_STEPS` (mặc định `1.0:0.25,2.0:1.0,3.5:2.2`) để tránh bị rung nhẹ quét sớm; tùy chọn chuyển sang `Trailing Stop` khi đạt `+TRIGGER_PCT%` (mặc định `4.0%`, hoặc đặt `TRIGGER_PCT=0` để chỉ dời `SL` bậc thang thuần túy).
  3. **`dca_entry` (Mua chia vốn DCA — tùy chọn, dùng chung cho cả 2 skill trên):** Tích **`Bật mua chia vốn (DCA)`** để tự chia vốn `DCA_TOTAL_USDT` theo `DCA_RATIOS` (mặc định `50,50`) và mua Market từng nhịp khi giá giảm `DCA_DROP_PCT%` (mặc định `0.8%`), sau đó tự lấy kết quả khớp thực tế (`avgPx`, `accFillSz`, phí) để tính **giá mua trung bình thật** và **tổng số coin thực nhận** bàn giao trực tiếp sang skill bán đang chọn.
  4. **`trend_filter` (Lọc xu hướng EMA/RSI trước DCA — tùy chọn):** Khi bật cả DCA và **`Bật lọc xu hướng trước DCA (EMA/RSI)`**, bot tự theo dõi nến đã đóng trên OKX và chỉ bắt đầu mua DCA khi **EMA nhanh > EMA chậm** và **RSI** nằm trong vùng `[TREND_RSI_MIN, TREND_RSI_MAX]` (mặc định khung `15m`, `EMA 9/21`, `RSI14` trong `35..68`).
  5. **`market_scanner` (Quét đa thị trường & chấm điểm đồng mạnh nhất — tùy chọn):** Khi bật **`Quét đa thị trường (Watchlist)`**, mỗi lượt quét bot kiểm tra toàn bộ `WATCHLIST`, chấm điểm các đồng đạt tín hiệu theo **`Volume ratio` + đà giá** (giá tăng gần đây & độ tách `EMA`) và tự động chọn đồng mạnh nhất để bàn giao sang DCA; kết hợp **`Auto-loop`** (`AUTO_LOOP=1`, mặc định bật) để tự động bắt đầu chu kỳ quét/mua mới sau khi bán xong (`sl_filled` / `trailing_filled`).

---

## Cấu trúc thư mục

```text
okx-bot/
├── core/
│   ├── config.py                   # Đọc .env thuần stdlib (không phụ thuộc CWD)
│   ├── notifier.py                 # Chuông Windows + Discord Webhook
│   └── okx_client.py               # REST client OKX v5 (httpx keep-alive, check sCode)
├── logs/
│   └── bot.log                     # Nhật ký tự động xoay vòng từ GUI (1 MB x 3 bản sao, bị .gitignore chặn)
├── skills/
│   ├── common.py                   # Helper dùng chung (format số, làm tròn tickSz/lotSz, dừng an toàn)
│   ├── dca_entry.py                # Skill 3: Mua chia vốn DCA (dùng chung cho Skill 1 & 2)
│   ├── partial_tp_trailing.py      # Skill 1: SL -> chốt lời 1 phần -> Trailing phần còn lại
│   ├── step_trailing.py            # Skill 2: Dời SL theo bậc thang (SL_STEPS)
│   └── trend_filter.py             # Skill 4: Lọc xu hướng EMA/RSI trước DCA (thuần Python O(N))
├── tests/
│   ├── backtest_test.py
│   ├── common_and_gui_test.py
│   ├── dca_entry_test.py
│   ├── okx_client_test.py
│   ├── partial_tp_trailing_test.py
│   ├── step_trailing_test.py
│   └── trend_filter_test.py
├── .env.example
├── .gitignore
├── backtest.py                     # Backtest độc lập bằng nến public OKX (tính phí Spot 2 chiều)
├── gui.py                          # Bảng điều khiển (Skills + Webhook + API + ghi logs/bot.log)
├── LICENSE
├── README.md
├── requirements.txt                # Chỉ 1 thư viện ngoài: httpx
└── run.bat                         # Bấm đúp để chạy ngay
```

---

## Cách sử dụng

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

### Bước 4: Chọn Skill, cấu hình & chạy (Tab `Skills`)
Đảm bảo ví Spot trên OKX đang **giữ sẵn số coin >= `Số lượng coin`**, chọn 1 trong 2 skill ở mục **`Chọn Skill`**, rồi điền:

| Ô trên giao diện | Biến `.env` | Ý nghĩa & gợi ý |
| :--- | :--- | :--- |
| **Chọn Skill** | `ACTIVE_SKILL` | `step_trailing` (mặc định) hoặc `partial_tp_trailing` |
| **Bật mua chia vốn (DCA)** | `DCA_ENABLED` | Tắt mặc định (`0`); bật (`1`) để chạy `dca_entry` mua chia vốn trước rồi tự bàn giao sang skill bán |
| **Auto-loop sau khi bán** | `AUTO_LOOP` | Bật mặc định (`1`): tự động quét & chạy chu kỳ mới sau khi bán xong (`sl_filled` / `trailing_filled`); đặt `0` để dừng chờ chạy lại thủ công |
| **Quét đa thị trường (Watchlist)** | `SCANNER_ENABLED`, `WATCHLIST` | Tắt mặc định (`0`); bật (`1`) cùng DCA để quét toàn bộ `WATCHLIST`, chấm điểm theo `Volume ratio` + đà giá và chọn đồng đạt tín hiệu mạnh nhất mỗi lượt |
| **Bật lọc xu hướng trước DCA** | `TREND_FILTER_ENABLED` | Tắt mặc định (`0`); bật (`1`) cùng DCA để chờ **EMA nhanh > EMA chậm** & **RSI** vào vùng đẹp rồi mới mua |
| **Khung nến / EMA Nhanh / Chậm** | `TREND_TIMEFRAME`, `TREND_EMA_FAST`, `TREND_EMA_SLOW` | *(Khi bật lọc xu hướng)* Khung nến (`5m/15m/30m/1H/4H`, mặc định `15m`) và chu kỳ EMA (mặc định **`9`** / **`21`**) |
| **RSI (Chu kỳ / Min / Max)** | `TREND_RSI_PERIOD`, `TREND_RSI_MIN`, `TREND_RSI_MAX` | *(Khi bật lọc xu hướng)* Chu kỳ RSI Wilder & biên độ mục tiêu (mặc định **`14`**, **`35`**..**`68`**) |
| **Tổng vốn DCA (USDT)** | `DCA_TOTAL_USDT` | *(Khi bật DCA)* Tổng số USDT chia mua các nhịp |
| **Tỷ lệ chia (%)** | `DCA_RATIOS` | *(Khi bật DCA)* Tỷ lệ từng nhịp, tổng 100% (mặc định **`50,50`**) |
| **Giảm mỗi nhịp (%)** | `DCA_DROP_PCT` | *(Khi bật DCA)* Nhịp 1 mua ngay; các nhịp sau chờ giảm thêm `%` này so với nhịp trước (mặc định **`0.8`**) |
| **Cặp giao dịch** | `SYMBOL` | VD: `BTC-USDT`, `ETH-USDT`, `SOL-USDT` |
| **Giá đã mua (USDT)** | `ENTRY_PRICE` | Để trống mặc định — nhập đúng giá bạn đã mua |
| **Số lượng coin** | `SIZE_BASE` | Số coin muốn bot bảo vệ & bán (vd `0.02`) |
| **Cắt lỗ SL (%)** | `SL_PCT` | Giảm bao nhiêu `%` so với giá mua thì tự cắt lỗ (vd `1.0`) |
| **Chốt lời trước (%)** | `PARTIAL_PCT` | *(Skill 1)* Phần trăm coin bán chốt lời Market khi đạt ngưỡng (mặc định **`50.0`**) |
| **Dời SL bậc thang (tăng:SL)** | `SL_STEPS` | *(Skill 2)* Các bậc dời SL, mặc định **`1.0:0.25,2.0:1.0,3.5:2.2`** (tăng +1% dời SL lên +0.25%, +2% dời lên +1%, +3.5% dời lên +2.2%) |
| **Ngưỡng tăng kích hoạt (%)** | `TRIGGER_PCT` | *(Skill 2)* Ngưỡng chuyển sang Trailing Stop sau các bậc SL (mặc định **`4.0`**, đặt `0` để chỉ dời SL bậc thang); *(Skill 1)* ngưỡng chốt lời 1 phần & bật Trailing |
| **Độ hồi bán Trailing (%)** | `CALLBACK_PCT` | Tụt bao nhiêu `%` từ đỉnh thì tự bán chốt lời (mặc định **`0.8`**) |
| **Chu kỳ kiểm tra giá (giây)** | `POLL_INTERVAL_SEC` | Bao nhiêu giây bot hỏi giá OKX 1 lần (vd `1.0`) |

> **Cơ chế an toàn (Fallback):**
> - Ở **`partial_tp_trailing`**: nếu bán chốt lời lỗi sau khi đã hủy `SL`, bot tự đặt lại `SL` cho toàn bộ vị thế; nếu đặt `Trailing Stop` lỗi sau khi đã bán chốt lời 1 phần, bot tự đặt lại `SL` cho **phần coin còn lại** và gửi cảnh báo Discord ngay.
> - Ở **`step_trailing`**: nếu dời `SL` sang bậc mới hoặc chuyển sang `Trailing Stop` lỗi, bot tự khôi phục `SL` ở bậc hiện tại và gửi cảnh báo Discord.

Bấm **`▶ Chạy Skill`** → bot sẽ đặt ngay lệnh **`SL`** ban đầu trên OKX, theo dõi giá tự động và gửi thông báo về Discord khi khớp `SL`, dời bậc, chốt lời hoặc bật `Trailing Stop`.

### Bước 5: Dừng bot
- Bấm nút **`■ Dừng`** hoặc đóng cửa sổ (**`X`**) → bot tự động **hủy lệnh `SL` mới nhất đang đặt** và **bắn thông báo về Discord Webhook**.

### Lỗi thường gặp
- **`code=50123` (`does not have trading permission for the Crypto`):** API Key chưa thêm đủ coin trong mục **`Crypto`** (vd thiếu `BTC` hoặc `USDT`). Vào OKX → sửa API Key → thêm coin rồi lưu lại.
- **`sCode=51006` (`Order price invalid` / `tickSz`):** Giá `SL` tính ra bị lẻ vượt quá bước giá của sàn (với `BTC-USDT`, `tickSz = 0.1` — tối đa 1 chữ số sau dấu phẩy).
- **`401 Unauthorized`:** Kiểm tra lại `API Key` / `Secret Key` / `Passphrase` không thừa dấu cách và đồng hồ Windows đã đồng bộ giờ chuẩn (**Sync now**).

---

## Backtest nhanh & Nhật ký (`logs/bot.log`)

- **Nhật ký GUI:** Khi mở `gui.py`, toàn bộ log hoạt động được tự động ghi vào `logs/bot.log` (xoay vòng tự động: tối đa `1 MB`, giữ `3` file backup, mã hóa UTF-8).
- **Backtest độc lập (không cần API Key):** Kéo nến lịch sử từ OKX public API (`/api/v5/market/candles`) và mô phỏng `step_trailing` hoặc `partial_tp_trailing` (đã tính phí Spot 2 chiều, mặc định `0.10%`/chiều):

```powershell
python backtest.py --symbol BTC-USDT --bar 15m --limit 300 --skill step_trailing
python backtest.py --symbol ETH-USDT --bar 15m --limit 300 --skill partial_tp_trailing --partial-pct 50 --trigger-pct 4.0 --callback-pct 0.8
```

---

## Kiểm thử

```powershell
python -m unittest discover -s tests -p "*_test.py" -v
```
