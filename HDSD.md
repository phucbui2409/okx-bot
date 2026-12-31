# HDSD — OKX Bot (`sl_to_trailing`)

## 1. Bot hoạt động như thế nào?

Chỉ có **1 skill duy nhất**: **`sl_to_trailing`** (Bảo vệ vốn → Gồng lãi tự động).

1. Bạn mua coin xong trên OKX (Spot).
2. Khởi chạy bot → bot tự động đặt **Stop-Loss (`SL`) cố định** để chặn lỗ nếu giá giảm.
3. Bot liên tục kiểm tra giá mới nhất theo chu kỳ `POLL_INTERVAL_SEC`.
4. Khi giá tăng đạt ngưỡng **`+TRIGGER_PCT%`**:
   - Bot **tự hủy `SL` cũ**.
   - Bot **tự bật `Trailing stop`** (`CALLBACK_PCT%`) để trượt theo đỉnh và khóa lãi.
5. Nếu giá giảm làm `SL` đã khớp trước đó, bot tự dừng an toàn (không đặt lệnh rỗng).

---

## 2. Cách sử dụng nhanh (3 bước)

1. Bấm đúp **`run.bat`** (lần đầu sẽ tự tạo file `.env` và mở bằng Notepad).
2. Điền thông tin vào **`.env`**:
   - `OKX_DEMO=1` *(luôn để `1` khi test Demo; chỉ đổi `0` khi chạy tiền thật)*
   - `OKX_API_KEY`, `OKX_SECRET_KEY`, `OKX_PASSPHRASE` *(chỉ bật `Read` + `Trade`, **tắt `Withdraw`**)*
   - `SYMBOL=BTC-USDT` *(cặp tiền muốn theo dõi)*
   - `ENTRY_PRICE=49200` *(giá bạn đã mua)*
   - `SIZE_BASE=0.02` *(số lượng coin muốn bảo vệ)*
   - `SL_PCT=1.0` *(cắt lỗ `-1%` từ giá mua)*
   - `TRIGGER_PCT=1.0` *(tăng `+1%` thì đổi sang Trailing Stop)*
   - `CALLBACK_PCT=1.5` *(Trailing Stop tụt `1.5%` từ đỉnh thì tự bán)*
3. Lưu `.env` → bấm đúp lại **`run.bat`** là bot chạy.

---

## 3. Dừng bot
- Bấm **`Ctrl + C`** trong cửa sổ terminal → bot dừng gọn, lệnh `SL` đang đặt vẫn được giữ nguyên trên sàn để bảo vệ vốn.
