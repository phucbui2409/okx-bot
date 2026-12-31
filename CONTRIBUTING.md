# Contributing

Cảm ơn bạn đã quan tâm đóng góp cho `okx-bot`!

## Nguyên tắc chung
- Giữ code **tối giản, nhanh và ít thư viện nhất có thể** (ưu tiên Python stdlib + `httpx`).
- Mỗi skill mới đặt trong thư mục `skills/` và kế thừa `BaseSkill` từ `skills/base.py`.
- Luôn kèm file unit test tương ứng trong `tests/<ten_skill>_test.py`.
- **Không bao giờ commit file `.env` hoặc API Key.**

## Quy trình
1. Fork repo và tạo nhánh mới (`feat/<ten-tinh-nang>` hoặc `fix/<ten-loi>`).
2. Chạy test trước khi tạo PR:
   ```powershell
   python -m unittest discover -s tests -p "*_test.py" -v
   ```
3. Mở Pull Request mô tả ngắn gọn thay đổi của bạn.
