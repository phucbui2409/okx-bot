# OKX Bot — Minimal & Fast

Bot giao dịch OKX **tối giản, ưu tiên tốc độ & hiệu suất**, kiến trúc module để gắn thêm skill về sau.

- **Chế độ mặc định:** `DEMO` (`x-simulated-trading: 1`) — an toàn tuyệt đối.
- **Skill duy nhất hiện tại:** `sl_to_trailing` (Mới mua → đặt `SL` cố định → khi giá tăng đạt ngưỡng `+%` → tự hủy `SL` và chuyển sang `Trailing stop`).

---

## 1. Cấu trúc thư mục

```text
okx-bot/
├── core/
│   ├── __init__.py
│   ├── config.py           # Đọc biến môi trường từ .env (thuần stdlib)
│   └── okx_client.py       # REST client ký HMAC-SHA256 trực tiếp (httpx)
├── skills/
│   ├── __init__.py
│   ├── base.py             # Interface chuẩn cho mọi skill sau này
│   └── sl_to_trailing.py   # Skill 1: SL -> +trigger% -> Trailing Stop
├── .env.example            # Mẫu cấu hình API Key & tham số
├── .gitignore
├── main.py                 # Entrypoint chạy bot
├── requirements.txt        # Chỉ 1 thư viện duy nhất
└── README.md               # Tài liệu + Plan + Hướng dẫn
```

---

## 2. Thư viện sử dụng (tối thiểu nhất có thể)

- **`httpx`** (duy nhất 1 package ngoài stdlib): hỗ trợ HTTP connection pooling (keep-alive), nhanh và nhẹ hơn rất nhiều so với `ccxt`/`requests`.
- Mọi thứ còn lại (`hmac`, `hashlib`, `base64`, `json`, `os`, `time`, `datetime`, `logging`) dùng **Python stdlib**.

Cài đặt:
```bash
pip install -r requirements.txt
```

---

## 3. Plan triển khai

- [x] **Phase 0 — Dựng khung:** cấu trúc module, `config.py`, `okx_client.py`, `base.py`, `sl_to_trailing.py`, `.gitignore`, `.env.example`.
- [ ] **Phase 1 — Cấu hình Demo API:** tạo API Key Demo trên OKX (chỉ bật `Read` + `Trade`, **không bật `Withdraw`**), điền vào `.env`.
- [ ] **Phase 2 — Hoàn thiện & kiểm thử Skill 1 (`sl_to_trailing`):**
  1. Lấy giá thị trường mới nhất (`GET /api/v5/market/ticker`).
  2. Đặt lệnh `SL` cố định (`POST /api/v5/trade/order-algo`).
  3. Theo dõi giá theo chu kỳ `POLL_INTERVAL_SEC`.
  4. Khi `price >= entry_price * (1 + TRIGGER_PCT / 100)`:
     - Hủy `SL` (`POST /api/v5/trade/cancel-algos`).
     - Đặt `Trailing stop` (`POST /api/v5/trade/order-algo`, `ordType=move_order_stop`).
- [ ] **Phase 3 — Test tự động & chạy thử Demo:** viết test mock cho `sl_to_trailing` + chạy thật trên OKX Demo.
- [ ] **Phase 4 (tương lai):** chỉ thêm file mới vào `skills/` mà không đụng vào `core/`.

---

## 4. Chạy thử

```bash
copy .env.example .env
# Điền OKX_API_KEY, OKX_SECRET_KEY, OKX_PASSPHRASE
python main.py
```

---

## 5. Bảo mật
- **KHÔNG** commit file `.env`.
- **KHÔNG** bật quyền `Withdraw` cho API Key.
- Chỉ chuyển `OKX_DEMO=0` sau khi đã test ổn định hoàn toàn trên `OKX_DEMO=1`.
