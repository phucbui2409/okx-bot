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

## Cách sử dụng (3 bước)

1. Bấm đúp **`run.bat`** (lần đầu sẽ tự tạo `.env` từ `.env.example` và mở bằng Notepad).
2. Điền **OKX Demo API Key** *(chỉ bật `Read` + `Trade`, **tắt `Withdraw`**)* và giữ **`OKX_DEMO=1`**.
3. Mở lại **`run.bat`**:
   - Tab **`Webhook`**: dán `DISCORD_WEBHOOK_URL` → **Lưu Webhook** → **Test thông báo**.
   - Tab **`Skills`**: điền `SYMBOL`, `ENTRY_PRICE`, `SIZE_BASE`, `SL_PCT`, `TRIGGER_PCT`, `CALLBACK_PCT` → bấm **`▶ Chạy Skill`**.
   - Muốn dừng: bấm **`■ Dừng`** (lệnh `SL` đang đặt vẫn giữ nguyên trên sàn để bảo vệ vốn).

---

## Kiểm thử

```powershell
python -m unittest discover -s tests -p "*_test.py" -v
```
