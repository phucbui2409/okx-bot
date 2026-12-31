import logging
import os
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, scrolledtext, ttk

from core.config import Config, load_config
from core.notifier import notify
from core.okx_client import OKXClient
from skills.sl_to_trailing import SLToTrailingSkill

ENV_PATH = Path(".env")


def save_env_values(updates: dict[str, str]) -> None:
    lines: list[str] = []
    seen: set[str] = set()
    if ENV_PATH.exists():
        for raw in ENV_PATH.read_text(encoding="utf-8").splitlines():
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
    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


class TextLogHandler(logging.Handler):
    def __init__(self, widget: scrolledtext.ScrolledText) -> None:
        super().__init__()
        self.widget = widget

    def emit(self, record: logging.LogRecord) -> None:
        msg = self.format(record) + "\n"
        self.widget.after(0, self._append, msg)

    def _append(self, msg: str) -> None:
        self.widget.configure(state="normal")
        self.widget.insert(tk.END, msg)
        self.widget.see(tk.END)
        self.widget.configure(state="disabled")


class BotDashboard(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("OKX Bot — Bảng điều khiển")
        self.geometry("540x520")
        self.resizable(False, False)

        self.cfg = load_config(str(ENV_PATH))
        self._stop_event = threading.Event()
        self._worker: threading.Thread | None = None

        notebook = ttk.Notebook(self)
        notebook.pack(fill="both", expand=True, padx=10, pady=10)

        self.tab_skills = ttk.Frame(notebook, padding=12)
        self.tab_webhook = ttk.Frame(notebook, padding=12)
        notebook.add(self.tab_skills, text="Skills")
        notebook.add(self.tab_webhook, text="Webhook")

        self._build_skills_tab()
        self._build_webhook_tab()

        handler = TextLogHandler(self.log_box)
        handler.setFormatter(logging.Formatter("%(asctime)s | %(message)s", "%H:%M:%S"))
        logging.getLogger().addHandler(handler)
        logging.getLogger().setLevel(logging.INFO)

    def _build_skills_tab(self) -> None:
        f = self.tab_skills
        ttk.Label(f, text="Skill đang dùng:").grid(row=0, column=0, sticky="w", pady=4)
        self.skill_var = tk.StringVar(value="sl_to_trailing")
        ttk.Combobox(f, textvariable=self.skill_var, values=["sl_to_trailing"], state="readonly", width=22).grid(
            row=0, column=1, sticky="w", pady=4
        )

        self.demo_var = tk.BooleanVar(value=self.cfg.demo)
        ttk.Checkbutton(f, text="Chế độ Demo (khuyên dùng)", variable=self.demo_var).grid(
            row=0, column=2, sticky="w", padx=8
        )

        fields = [
            ("SYMBOL", str(self.cfg.symbol)),
            ("ENTRY_PRICE", str(self.cfg.entry_price)),
            ("SIZE_BASE", str(self.cfg.size_base)),
            ("SL_PCT (%)", str(self.cfg.sl_pct)),
            ("TRIGGER_PCT (%)", str(self.cfg.trigger_pct)),
            ("CALLBACK_PCT (%)", str(self.cfg.callback_pct)),
            ("POLL_INTERVAL_SEC", str(self.cfg.poll_interval_sec)),
        ]
        self.vars: dict[str, tk.StringVar] = {}
        for i, (label, val) in enumerate(fields, start=1):
            ttk.Label(f, text=label).grid(row=i, column=0, sticky="w", pady=3)
            var = tk.StringVar(value=val)
            self.vars[label] = var
            ttk.Entry(f, textvariable=var, width=24).grid(row=i, column=1, sticky="w", pady=3)

        btn_frame = ttk.Frame(f)
        btn_frame.grid(row=8, column=0, columnspan=3, sticky="w", pady=10)
        self.btn_start = ttk.Button(btn_frame, text="▶ Chạy Skill", command=self._start_skill)
        self.btn_start.pack(side="left", padx=(0, 8))
        ttk.Button(btn_frame, text="💾 Lưu thông số", command=self._save_skill_cfg).pack(side="left")

        ttk.Label(f, text="Nhật ký hoạt động:").grid(row=9, column=0, columnspan=3, sticky="w", pady=(6, 2))
        self.log_box = scrolledtext.ScrolledText(f, height=9, width=60, state="disabled", font=("Consolas", 9))
        self.log_box.grid(row=10, column=0, columnspan=3, sticky="ew")

    def _build_webhook_tab(self) -> None:
        f = self.tab_webhook
        ttk.Label(f, text="Discord Webhook URL:").pack(anchor="w", pady=(4, 4))
        self.webhook_var = tk.StringVar(value=self.cfg.discord_webhook_url)
        ttk.Entry(f, textvariable=self.webhook_var, width=62).pack(anchor="w", pady=(0, 10))

        btn_frame = ttk.Frame(f)
        btn_frame.pack(anchor="w", pady=4)
        ttk.Button(btn_frame, text="💾 Lưu Webhook", command=self._save_webhook).pack(side="left", padx=(0, 8))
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

    def _collect_env(self) -> dict[str, str]:
        return {
            "OKX_DEMO": "1" if self.demo_var.get() else "0",
            "SYMBOL": self.vars["SYMBOL"].get().strip(),
            "ENTRY_PRICE": self.vars["ENTRY_PRICE"].get().strip(),
            "SIZE_BASE": self.vars["SIZE_BASE"].get().strip(),
            "SL_PCT": self.vars["SL_PCT (%)"].get().strip(),
            "TRIGGER_PCT": self.vars["TRIGGER_PCT (%)"].get().strip(),
            "CALLBACK_PCT": self.vars["CALLBACK_PCT (%)"].get().strip(),
            "POLL_INTERVAL_SEC": self.vars["POLL_INTERVAL_SEC"].get().strip(),
            "DISCORD_WEBHOOK_URL": self.webhook_var.get().strip(),
        }

    def _save_skill_cfg(self) -> None:
        save_env_values(self._collect_env())
        logging.info("Đã lưu thông số skill vào .env")

    def _save_webhook(self) -> None:
        save_env_values({"DISCORD_WEBHOOK_URL": self.webhook_var.get().strip()})
        os.environ["DISCORD_WEBHOOK_URL"] = self.webhook_var.get().strip()
        messagebox.showinfo("OKX Bot", "Đã lưu Discord Webhook URL vào .env!")

    def _test_webhook(self) -> None:
        url = self.webhook_var.get().strip()
        threading.Thread(
            target=notify,
            args=(url, "🔔 Test thông báo từ OKX Bot thành công!"),
            daemon=True,
        ).start()

    def _start_skill(self) -> None:
        if self._worker and self._worker.is_alive():
            messagebox.showinfo("OKX Bot", "Skill đang chạy rồi.")
            return
        self._save_skill_cfg()
        cfg = Config(
            api_key=self.cfg.api_key or os.environ.get("OKX_API_KEY", ""),
            secret_key=self.cfg.secret_key or os.environ.get("OKX_SECRET_KEY", ""),
            passphrase=self.cfg.passphrase or os.environ.get("OKX_PASSPHRASE", ""),
            demo=self.demo_var.get(),
            symbol=self.vars["SYMBOL"].get().strip(),
            entry_price=float(self.vars["ENTRY_PRICE"].get()),
            size_base=float(self.vars["SIZE_BASE"].get()),
            sl_pct=float(self.vars["SL_PCT (%)"].get()),
            trigger_pct=float(self.vars["TRIGGER_PCT (%)"].get()),
            callback_pct=float(self.vars["CALLBACK_PCT (%)"].get()),
            poll_interval_sec=float(self.vars["POLL_INTERVAL_SEC"].get()),
            discord_webhook_url=self.webhook_var.get().strip(),
        )
        if not (cfg.api_key and cfg.secret_key and cfg.passphrase):
            messagebox.showwarning("Thiếu API Key", "Hãy điền OKX_API_KEY, OKX_SECRET_KEY, OKX_PASSPHRASE trong .env.")
            return

        self.btn_start.configure(state="disabled")
        self._worker = threading.Thread(target=self._run_worker, args=(cfg,), daemon=True)
        self._worker.start()

    def _run_worker(self, cfg: Config) -> None:
        client = OKXClient(cfg.api_key, cfg.secret_key, cfg.passphrase, demo=cfg.demo)
        try:
            skill = SLToTrailingSkill(client, cfg)
            result = skill.run()
            logging.info("Hoàn tất skill | trạng thái=%s", result)
        except Exception as exc:
            logging.error("Lỗi khi chạy skill: %s", exc)
        finally:
            client.close()
            self.after(0, lambda: self.btn_start.configure(state="normal"))


if __name__ == "__main__":
    app = BotDashboard()
    app.mainloop()
