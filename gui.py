import logging
import threading
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk

from core.config import DEFAULT_ENV_PATH, Config, load_config
from core.notifier import notify
from core.okx_client import OKXClient
from skills.sl_to_trailing import SLToTrailingSkill

MAX_LOG_LINES = 500


def save_env_values(updates: dict[str, str]) -> None:
    lines: list[str] = []
    seen: set[str] = set()
    if DEFAULT_ENV_PATH.exists():
        for raw in DEFAULT_ENV_PATH.read_text(encoding="utf-8").splitlines():
            stripped = raw.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                key = stripped.split("=", 1)[0].strip()
                if key in updates:
                    lines.append(f"{key}={updates[key]}")
                    seen.add(key)
                    continue
            lines.append(raw)
    for key, val in updates.items():
        if key not in seen:
            lines.append(f"{key}={val}")
    DEFAULT_ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


class TextLogHandler(logging.Handler):
    def __init__(self, widget: scrolledtext.ScrolledText, is_closing) -> None:
        super().__init__()
        self.widget = widget
        self.is_closing = is_closing

    def emit(self, record: logging.LogRecord) -> None:
        if self.is_closing():
            return
        msg = self.format(record) + "\n"
        try:
            self.widget.after(0, self._append, msg)
        except (tk.TclError, RuntimeError):
            pass

    def _append(self, msg: str) -> None:
        if self.is_closing():
            return
        try:
            self.widget.configure(state="normal")
            self.widget.insert(tk.END, msg)
            line_count = int(self.widget.index("end-1c").split(".")[0])
            if line_count > MAX_LOG_LINES:
                self.widget.delete("1.0", f"{line_count - MAX_LOG_LINES}.0")
            self.widget.see(tk.END)
            self.widget.configure(state="disabled")
        except tk.TclError:
            pass


class BotDashboard(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("OKX Bot — Bảng điều khiển")
        self.geometry("580x555")
        self.minsize(520, 490)
        self.resizable(True, True)

        self._closing = False
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self.cfg = load_config(DEFAULT_ENV_PATH)
        self._stop_event = threading.Event()
        self._worker: threading.Thread | None = None

        notebook = ttk.Notebook(self)
        notebook.pack(fill="both", expand=True, padx=10, pady=10)

        self.tab_skills = ttk.Frame(notebook, padding=12)
        self.tab_webhook = ttk.Frame(notebook, padding=12)
        self.tab_api = ttk.Frame(notebook, padding=12)
        notebook.add(self.tab_skills, text="Skills")
        notebook.add(self.tab_webhook, text="Webhook")
        notebook.add(self.tab_api, text="API")

        self._build_skills_tab()
        self._build_webhook_tab()
        self._build_api_tab()

        logging.getLogger("httpx").setLevel(logging.WARNING)
        handler = TextLogHandler(self.log_box, lambda: self._closing)
        handler.setFormatter(logging.Formatter("%(asctime)s | %(message)s", "%H:%M:%S"))
        logging.getLogger().addHandler(handler)
        logging.getLogger().setLevel(logging.INFO)

    def _on_close(self) -> None:
        self._closing = True
        if self._worker and self._worker.is_alive():
            self._stop_event.set()
            self._worker.join(timeout=3.0)
        self.destroy()

    def _build_skills_tab(self) -> None:
        f = self.tab_skills
        ttk.Label(f, text="Skill: Cắt lỗ → Trailing Stop", font=("Segoe UI", 10, "bold")).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=4
        )
        self.demo_var = tk.BooleanVar(value=self.cfg.demo)
        ttk.Checkbutton(f, text="Chế độ Demo (khuyên dùng)", variable=self.demo_var).grid(
            row=0, column=2, sticky="w", padx=8
        )

        fields = [
            ("SYMBOL", "Cặp giao dịch", str(self.cfg.symbol)),
            ("ENTRY_PRICE", "Giá đã mua (USDT)", "" if self.cfg.entry_price == 0 else str(self.cfg.entry_price)),
            ("SIZE_BASE", "Số lượng coin", str(self.cfg.size_base)),
            ("SL_PCT", "Cắt lỗ SL (%)", str(self.cfg.sl_pct)),
            ("SL_STEPS", "Dời SL bậc thang (tăng:SL)", self.cfg.sl_steps),
            ("TRIGGER_PCT", "Ngưỡng tăng bật Trailing (%)", str(self.cfg.trigger_pct)),
            ("CALLBACK_PCT", "Độ hồi bán Trailing (%)", str(self.cfg.callback_pct)),
            ("POLL_INTERVAL_SEC", "Chu kỳ kiểm tra giá (giây)", str(self.cfg.poll_interval_sec)),
        ]
        self.vars: dict[str, tk.StringVar] = {}
        for i, (key, label, val) in enumerate(fields, start=1):
            ttk.Label(f, text=label).grid(row=i, column=0, sticky="w", pady=3, padx=(0, 8))
            var = tk.StringVar(value=val)
            self.vars[key] = var
            ttk.Entry(f, textvariable=var, width=26).grid(row=i, column=1, sticky="w", pady=3)

        next_row = len(fields) + 1
        btn_frame = ttk.Frame(f)
        btn_frame.grid(row=next_row, column=0, columnspan=3, sticky="w", pady=10)
        self.btn_start = ttk.Button(btn_frame, text="▶ Chạy Skill", command=self._start_skill)
        self.btn_start.pack(side="left", padx=(0, 8))
        self.btn_stop = ttk.Button(btn_frame, text="■ Dừng", command=self._stop_skill, state="disabled")
        self.btn_stop.pack(side="left", padx=(0, 8))
        ttk.Button(btn_frame, text="💾 Lưu thông số", command=self._save_skill_cfg).pack(side="left")

        ttk.Label(f, text="Nhật ký hoạt động:").grid(row=next_row + 1, column=0, columnspan=3, sticky="w", pady=(6, 2))
        self.log_box = scrolledtext.ScrolledText(f, height=9, width=60, state="disabled", font=("Consolas", 9))
        self.log_box.grid(row=next_row + 2, column=0, columnspan=3, sticky="nsew")
        f.columnconfigure(1, weight=1)
        f.rowconfigure(next_row + 2, weight=1)

    def _build_webhook_tab(self) -> None:
        f = self.tab_webhook
        ttk.Label(f, text="Discord Webhook URL:").pack(anchor="w", pady=(4, 4))
        self.webhook_var = tk.StringVar(value=self.cfg.discord_webhook_url)
        ttk.Entry(f, textvariable=self.webhook_var, width=62).pack(anchor="w", pady=(0, 8))

        self.bell_var = tk.BooleanVar(value=self.cfg.bell_enabled)
        ttk.Checkbutton(f, text="Bật âm thanh chuông (Windows Beep)", variable=self.bell_var).pack(anchor="w", pady=(0, 10))

        btn_frame = ttk.Frame(f)
        btn_frame.pack(anchor="w", pady=4)
        ttk.Button(btn_frame, text="💾 Lưu cấu hình", command=self._save_webhook).pack(side="left", padx=(0, 8))
        ttk.Button(btn_frame, text="🔔 Test thông báo (Chuông + Discord)", command=self._test_webhook).pack(side="left")

        ttk.Label(
            f,
            text=(
                "Cách lấy Discord Webhook URL:\n"
                "1. Mở kênh Discord → Edit Channel → Integrations → Webhooks\n"
                "2. Bấm New Webhook → Copy Webhook URL\n"
                "3. Dán vào ô trên → Lưu Webhook → bấm Test để kiểm tra."
            ),
            justify="left",
        ).pack(anchor="w", pady=(20, 0))

    def _build_api_tab(self) -> None:
        f = self.tab_api
        self.api_key_var = tk.StringVar(value=self.cfg.api_key)
        self.secret_key_var = tk.StringVar(value=self.cfg.secret_key)
        self.passphrase_var = tk.StringVar(value=self.cfg.passphrase)

        ttk.Label(f, text="OKX API Key:").pack(anchor="w", pady=(4, 2))
        ttk.Entry(f, textvariable=self.api_key_var, width=58).pack(anchor="w", pady=(0, 8))

        ttk.Label(f, text="OKX Secret Key:").pack(anchor="w", pady=(2, 2))
        ttk.Entry(f, textvariable=self.secret_key_var, width=58, show="*").pack(anchor="w", pady=(0, 8))

        ttk.Label(f, text="OKX Passphrase:").pack(anchor="w", pady=(2, 2))
        ttk.Entry(f, textvariable=self.passphrase_var, width=58, show="*").pack(anchor="w", pady=(0, 10))

        btn_frame = ttk.Frame(f)
        btn_frame.pack(anchor="w", pady=4)
        ttk.Button(btn_frame, text="💾 Lưu API", command=self._save_api).pack(side="left", padx=(0, 8))

        ttk.Label(
            f,
            text=(
                "Lưu ý bảo mật:\n"
                "• Chỉ bật quyền Read + Trade (KHÔNG bật Withdraw).\n"
                "• Luôn dùng API Demo khi test với Chế độ Demo đang bật.\n"
                "• Không chia sẻ ảnh chụp chứa API Key / Secret Key / Passphrase."
            ),
            justify="left",
        ).pack(anchor="w", pady=(16, 0))

    def _save_api(self) -> None:
        save_env_values(
            {
                "OKX_API_KEY": self.api_key_var.get().strip(),
                "OKX_SECRET_KEY": self.secret_key_var.get().strip(),
                "OKX_PASSPHRASE": self.passphrase_var.get().strip(),
            }
        )
        messagebox.showinfo("OKX Bot", "Đã lưu API Key vào .env!")

    def _parse_cfg(self) -> Config | None:
        fresh = load_config(DEFAULT_ENV_PATH, override=True)
        try:
            return Config(
                api_key=fresh.api_key,
                secret_key=fresh.secret_key,
                passphrase=fresh.passphrase,
                demo=self.demo_var.get(),
                symbol=self.vars["SYMBOL"].get().strip(),
                entry_price=float(self.vars["ENTRY_PRICE"].get().strip()),
                size_base=float(self.vars["SIZE_BASE"].get().strip()),
                sl_pct=float(self.vars["SL_PCT"].get().strip()),
                trigger_pct=float(self.vars["TRIGGER_PCT"].get().strip()),
                callback_pct=float(self.vars["CALLBACK_PCT"].get().strip()),
                poll_interval_sec=float(self.vars["POLL_INTERVAL_SEC"].get().strip()),
                discord_webhook_url=self.webhook_var.get().strip(),
                bell_enabled=self.bell_var.get(),
                sl_steps=self.vars["SL_STEPS"].get().strip(),
            )
        except ValueError:
            messagebox.showerror("Sai định dạng", "Vui lòng chỉ nhập số (dùng dấu chấm '.' cho thập phân).")
            return None

    def _save_skill_cfg(self) -> None:
        cfg = self._parse_cfg()
        if not cfg:
            return
        save_env_values(
            {
                "OKX_DEMO": "1" if cfg.demo else "0",
                "SYMBOL": cfg.symbol,
                "ENTRY_PRICE": str(cfg.entry_price),
                "SIZE_BASE": str(cfg.size_base),
                "SL_PCT": str(cfg.sl_pct),
                "SL_STEPS": cfg.sl_steps,
                "TRIGGER_PCT": str(cfg.trigger_pct),
                "CALLBACK_PCT": str(cfg.callback_pct),
                "POLL_INTERVAL_SEC": str(cfg.poll_interval_sec),
                "DISCORD_WEBHOOK_URL": cfg.discord_webhook_url,
                "BELL_ENABLED": "1" if cfg.bell_enabled else "0",
            }
        )
        logging.info("Đã lưu thông số skill vào .env")

    def _save_webhook(self) -> None:
        save_env_values(
            {
                "DISCORD_WEBHOOK_URL": self.webhook_var.get().strip(),
                "BELL_ENABLED": "1" if self.bell_var.get() else "0",
            }
        )
        messagebox.showinfo("OKX Bot", "Đã lưu cấu hình Webhook & âm thanh vào .env!")

    def _test_webhook(self) -> None:
        url = self.webhook_var.get().strip()
        bell = self.bell_var.get()
        if not url and not bell:
            messagebox.showwarning("Chưa bật thông báo", "Bạn đang tắt chuông và chưa nhập Discord Webhook URL.")
            return
        if not url:
            messagebox.showwarning("Chưa có URL", "Bạn chưa nhập Discord Webhook URL (chỉ test tiếng chuông).")

        def _do_test() -> None:
            ok = notify(url, "🔔 Test thông báo từ OKX Bot thành công!", bell_enabled=bell)
            if url and not ok and not self._closing:
                try:
                    self.after(0, lambda: messagebox.showerror("Lỗi Webhook", "Không gửi được Discord Webhook. Kiểm tra lại URL."))
                except (tk.TclError, RuntimeError):
                    pass

        threading.Thread(target=_do_test, daemon=True).start()

    def _stop_skill(self) -> None:
        self._stop_event.set()
        self.btn_stop.configure(state="disabled")

    def _start_skill(self) -> None:
        if self._worker and self._worker.is_alive():
            messagebox.showinfo("OKX Bot", "Skill đang chạy rồi.")
            return
        cfg = self._parse_cfg()
        if not cfg:
            return
        if not (cfg.api_key and cfg.secret_key and cfg.passphrase):
            messagebox.showwarning("Thiếu API Key", "Hãy điền OKX_API_KEY, OKX_SECRET_KEY, OKX_PASSPHRASE trong .env.")
            return
        if not cfg.demo:
            confirm = messagebox.askyesno(
                "Cảnh báo tiền thật",
                "Bạn đang TẮT chế độ Demo! Bot sẽ đặt lệnh bằng TIỀN THẬT.\nBạn có chắc chắn muốn tiếp tục?",
            )
            if not confirm:
                return

        self._save_skill_cfg()
        self._stop_event.clear()
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self._worker = threading.Thread(target=self._run_worker, args=(cfg,), daemon=True)
        self._worker.start()

    def _run_worker(self, cfg: Config) -> None:
        client = OKXClient(cfg.api_key, cfg.secret_key, cfg.passphrase, demo=cfg.demo)
        try:
            skill = SLToTrailingSkill(client, cfg)
            result = skill.run(stop_event=self._stop_event)
            logging.info("Hoàn tất skill | trạng thái=%s", result)
        except Exception as exc:
            logging.error("Lỗi khi chạy skill: %s", exc)
        finally:
            client.close()
            if not self._closing:
                try:
                    self.after(0, self._reset_buttons)
                except (tk.TclError, RuntimeError):
                    pass

    def _reset_buttons(self) -> None:
        self.btn_start.configure(state="normal")
        self.btn_stop.configure(state="disabled")


if __name__ == "__main__":
    app = BotDashboard()
    app.mainloop()
