from dataclasses import replace
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import threading
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk

from core.config import (
    DEFAULT_ACTIVE_SKILL,
    DEFAULT_AUTO_LOOP,
    DEFAULT_DCA_DROP_PCT,
    DEFAULT_DCA_RATIOS,
    DEFAULT_ENV_PATH,
    DEFAULT_TREND_EMA_FAST,
    DEFAULT_TREND_EMA_SLOW,
    DEFAULT_TREND_HTF_BAR,
    DEFAULT_TREND_RSI_MAX,
    DEFAULT_TREND_RSI_MIN,
    DEFAULT_TREND_RSI_PERIOD,
    DEFAULT_TREND_TIMEFRAME,
    DEFAULT_TREND_VOL_RATIO,
    DEFAULT_WATCHLIST,
    Config,
    load_config,
)
from core.notifier import notify
from core.okx_client import OKXClient
from core.state import load_state
from core.trade_journal import format_summary_message, summarize_trades
from core.ws_feed import OKXPriceFeed
from skills.dca_entry import DCAEntrySkill
from skills.market_scanner import MarketScannerSkill
from skills.partial_tp_trailing import PartialTPTrailingSkill
from skills.step_trailing import StepTrailingSkill
from skills.trend_filter import SUPPORTED_HTF_BARS, SUPPORTED_TIMEFRAMES, TrendFilterSkill

HTF_OPTIONS: tuple[str, ...] = ("", *SUPPORTED_HTF_BARS)
AUTO_LOOP_TRIGGER_STATUSES: tuple[str, ...] = ("sl_filled", "trailing_filled")
AUTO_LOOP_COOLDOWN_SEC: float = 60.0

MAX_LOG_LINES = 500
DEFAULT_LOG_PATH = DEFAULT_ENV_PATH.parent / "logs" / "bot.log"
LOG_MAX_BYTES = 1_000_000
LOG_BACKUP_COUNT = 3


def setup_file_logging(log_path: Path = DEFAULT_LOG_PATH) -> RotatingFileHandler:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    root_logger = logging.getLogger()
    resolved = log_path.resolve()
    for existing in root_logger.handlers:
        if isinstance(existing, RotatingFileHandler) and Path(existing.baseFilename).resolve() == resolved:
            return existing
    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s", "%Y-%m-%d %H:%M:%S")
    )
    root_logger.addHandler(file_handler)
    return file_handler

SKILL_OPTIONS: list[tuple[str, str]] = [
    ("partial_tp_trailing", "Chốt lời 1 phần → Trailing Stop (partial_tp_trailing)"),
    ("step_trailing", "Dời SL bậc thang (step_trailing)"),
]
SKILL_LABEL_TO_ID: dict[str, str] = {label: skill_id for skill_id, label in SKILL_OPTIONS}
SKILL_ID_TO_LABEL: dict[str, str] = {skill_id: label for skill_id, label in SKILL_OPTIONS}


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


class _FeedClientProxy:
    """Thin proxy routing get_last_price() through OKXPriceFeed (WS with REST fallback)."""

    __slots__ = ("_client", "_feed")

    def __init__(self, client: OKXClient, feed: OKXPriceFeed) -> None:
        self._client = client
        self._feed = feed

    def get_last_price(self, inst_id: str) -> float:
        return self._feed.get_last_price(inst_id)

    def __getattr__(self, name: str):
        return getattr(self._client, name)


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
        self.geometry("640x810")
        self.minsize(580, 740)
        self.resizable(True, True)
        try:
            self.state("zoomed")
        except tk.TclError:
            pass

        self._closing = False
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self.cfg = load_config(DEFAULT_ENV_PATH)
        self._stop_event = threading.Event()
        self._worker: threading.Thread | None = None
        self._auto_loop_live: bool | None = None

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
        self._text_handler = TextLogHandler(self.log_box, lambda: self._closing)
        self._text_handler.setFormatter(logging.Formatter("%(asctime)s | %(message)s", "%H:%M:%S"))
        self._file_handler = setup_file_logging()
        root_logger = logging.getLogger()
        root_logger.addHandler(self._text_handler)
        root_logger.setLevel(logging.INFO)

        self._check_saved_state()

    def _check_saved_state(self) -> dict[str, object] | None:
        state = load_state()
        if not state:
            return None
        symbol = state.get("symbol") or "?"
        skill = state.get("skill") or "?"
        algo_id = state.get("algo_id") or "?"
        status = state.get("status") or ""
        sl_price = state.get("sl_price")
        extra = f" | status={status}" if status else ""
        if sl_price is not None and str(sl_price) != "":
            extra += f" | SL={sl_price}"
        logging.warning(
            "⚠️ Phát hiện trạng thái chưa đóng từ phiên trước: symbol=%s | skill=%s | algo_id=%s%s "
            "— Hãy kiểm tra lệnh đang mở trên OKX trước khi chạy lại!",
            symbol,
            skill,
            algo_id,
            extra,
        )
        return state

    def _on_close(self) -> None:
        self._closing = True
        if self._worker and self._worker.is_alive():
            self._stop_event.set()
            self._worker.join(timeout=6.0)
        root_logger = logging.getLogger()
        for handler in (self._text_handler, self._file_handler):
            if handler in root_logger.handlers:
                root_logger.removeHandler(handler)
            handler.close()
        self.destroy()

    def _build_skills_tab(self) -> None:
        f = self.tab_skills
        ttk.Label(f, text="Chọn Skill:", font=("Segoe UI", 9, "bold")).grid(
            row=0, column=0, sticky="w", pady=4, padx=(0, 8)
        )
        initial_skill = (
            self.cfg.active_skill if self.cfg.active_skill in SKILL_ID_TO_LABEL else DEFAULT_ACTIVE_SKILL
        )
        self.skill_var = tk.StringVar(value=SKILL_ID_TO_LABEL[initial_skill])
        self.skill_combo = ttk.Combobox(
            f,
            textvariable=self.skill_var,
            values=[label for _, label in SKILL_OPTIONS],
            state="readonly",
            width=44,
        )
        self.skill_combo.grid(row=0, column=1, columnspan=2, sticky="ew", pady=4)
        self.skill_combo.bind("<<ComboboxSelected>>", lambda _e: self._sync_skill_fields())

        self.demo_var = tk.BooleanVar(value=self.cfg.demo)
        ttk.Checkbutton(f, text="Chế độ Demo (khuyên dùng)", variable=self.demo_var).grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(0, 4)
        )

        dca_row = ttk.Frame(f)
        dca_row.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(0, 4))
        self.dca_var = tk.BooleanVar(value=self.cfg.dca_enabled)
        self.dca_check = ttk.Checkbutton(
            dca_row,
            text="Bật mua chia vốn (DCA)",
            variable=self.dca_var,
            command=self._sync_skill_fields,
        )
        self.dca_check.pack(side="left", padx=(0, 12))
        self.auto_loop_var = tk.BooleanVar(value=self.cfg.auto_loop)
        self.auto_loop_check = ttk.Checkbutton(
            dca_row,
            text="Auto-loop: Tự động quét & chạy chu kỳ mới sau khi bán",
            variable=self.auto_loop_var,
            command=self._on_auto_loop_toggle,
        )
        self.auto_loop_check.pack(side="left")

        self.trend_var = tk.BooleanVar(value=self.cfg.trend_filter_enabled)
        self.trend_check = ttk.Checkbutton(
            f,
            text="Bật lọc xu hướng trước DCA (EMA/RSI)",
            variable=self.trend_var,
            command=self._sync_skill_fields,
        )
        self.trend_check.grid(row=3, column=0, columnspan=3, sticky="w", pady=(0, 6))

        self.vars: dict[str, tk.StringVar] = {}
        self.entries: dict[str, ttk.Entry] = {}

        # Hàng gọn 1: Khung nến + EMA Nhanh / Chậm
        ttk.Label(f, text="Khung nến / EMA:").grid(row=4, column=0, sticky="w", pady=3, padx=(0, 8))
        trend_row1 = ttk.Frame(f)
        trend_row1.grid(row=4, column=1, columnspan=2, sticky="w", pady=3)
        initial_tf = (
            self.cfg.trend_timeframe if self.cfg.trend_timeframe in SUPPORTED_TIMEFRAMES else DEFAULT_TREND_TIMEFRAME
        )
        self.vars["TREND_TIMEFRAME"] = tk.StringVar(value=initial_tf)
        self.trend_tf_combo = ttk.Combobox(
            trend_row1,
            textvariable=self.vars["TREND_TIMEFRAME"],
            values=SUPPORTED_TIMEFRAMES,
            state="readonly",
            width=6,
        )
        self.trend_tf_combo.pack(side="left", padx=(0, 10))
        ttk.Label(trend_row1, text="EMA Nhanh:").pack(side="left", padx=(0, 4))
        self.vars["TREND_EMA_FAST"] = tk.StringVar(value=str(self.cfg.trend_ema_fast))
        self.entries["TREND_EMA_FAST"] = ttk.Entry(trend_row1, textvariable=self.vars["TREND_EMA_FAST"], width=5)
        self.entries["TREND_EMA_FAST"].pack(side="left", padx=(0, 10))
        ttk.Label(trend_row1, text="Chậm:").pack(side="left", padx=(0, 4))
        self.vars["TREND_EMA_SLOW"] = tk.StringVar(value=str(self.cfg.trend_ema_slow))
        self.entries["TREND_EMA_SLOW"] = ttk.Entry(trend_row1, textvariable=self.vars["TREND_EMA_SLOW"], width=5)
        self.entries["TREND_EMA_SLOW"].pack(side="left")

        # Hàng gọn 2: RSI Chu kỳ / Min / Max
        ttk.Label(f, text="RSI (Chu kỳ / Min / Max):").grid(row=5, column=0, sticky="w", pady=3, padx=(0, 8))
        trend_row2 = ttk.Frame(f)
        trend_row2.grid(row=5, column=1, columnspan=2, sticky="w", pady=3)
        ttk.Label(trend_row2, text="Chu kỳ:").pack(side="left", padx=(0, 4))
        self.vars["TREND_RSI_PERIOD"] = tk.StringVar(value=str(self.cfg.trend_rsi_period))
        self.entries["TREND_RSI_PERIOD"] = ttk.Entry(trend_row2, textvariable=self.vars["TREND_RSI_PERIOD"], width=5)
        self.entries["TREND_RSI_PERIOD"].pack(side="left", padx=(0, 10))
        ttk.Label(trend_row2, text="Min:").pack(side="left", padx=(0, 4))
        self.vars["TREND_RSI_MIN"] = tk.StringVar(value=f"{self.cfg.trend_rsi_min:g}")
        self.entries["TREND_RSI_MIN"] = ttk.Entry(trend_row2, textvariable=self.vars["TREND_RSI_MIN"], width=5)
        self.entries["TREND_RSI_MIN"].pack(side="left", padx=(0, 10))
        ttk.Label(trend_row2, text="Max:").pack(side="left", padx=(0, 4))
        self.vars["TREND_RSI_MAX"] = tk.StringVar(value=f"{self.cfg.trend_rsi_max:g}")
        self.entries["TREND_RSI_MAX"] = ttk.Entry(trend_row2, textvariable=self.vars["TREND_RSI_MAX"], width=5)
        self.entries["TREND_RSI_MAX"].pack(side="left")

        # Hàng gọn 3: Khung HTF + Tỷ lệ Vol
        ttk.Label(f, text="Khung HTF / Vol:").grid(row=6, column=0, sticky="w", pady=3, padx=(0, 8))
        trend_row3 = ttk.Frame(f)
        trend_row3.grid(row=6, column=1, columnspan=2, sticky="w", pady=3)
        ttk.Label(trend_row3, text="Khung HTF:").pack(side="left", padx=(0, 4))
        initial_htf = self.cfg.trend_htf_bar if self.cfg.trend_htf_bar in HTF_OPTIONS else DEFAULT_TREND_HTF_BAR
        self.vars["TREND_HTF_BAR"] = tk.StringVar(value=initial_htf)
        self.trend_htf_combo = ttk.Combobox(
            trend_row3,
            textvariable=self.vars["TREND_HTF_BAR"],
            values=HTF_OPTIONS,
            state="readonly",
            width=6,
        )
        self.trend_htf_combo.pack(side="left", padx=(0, 10))
        ttk.Label(trend_row3, text="Tỷ lệ Vol:").pack(side="left", padx=(0, 4))
        self.vars["TREND_VOL_RATIO"] = tk.StringVar(value=f"{self.cfg.trend_vol_ratio:g}")
        self.entries["TREND_VOL_RATIO"] = ttk.Entry(
            trend_row3, textvariable=self.vars["TREND_VOL_RATIO"], width=6
        )
        self.entries["TREND_VOL_RATIO"].pack(side="left")

        # Hàng gọn 4: Quét đa thị trường (Watchlist)
        scanner_row = ttk.Frame(f)
        scanner_row.grid(row=7, column=0, columnspan=3, sticky="ew", pady=(4, 3))
        self.scanner_var = tk.BooleanVar(value=self.cfg.scanner_enabled)
        self.scanner_check = ttk.Checkbutton(
            scanner_row,
            text="Quét đa thị trường (Watchlist)",
            variable=self.scanner_var,
            command=self._sync_skill_fields,
        )
        self.scanner_check.pack(side="left", padx=(0, 12))
        self.scanner_stop_on_buy_var = tk.BooleanVar(value=self.cfg.scanner_stop_on_buy)
        self.scanner_stop_on_buy_check = ttk.Checkbutton(
            scanner_row,
            text="Dừng quét khi đã mua 1 đồng",
            variable=self.scanner_stop_on_buy_var,
        )
        self.scanner_stop_on_buy_check.pack(side="left")

        ttk.Label(f, text="Watchlist").grid(row=8, column=0, sticky="w", pady=3, padx=(0, 8))
        self.vars["WATCHLIST"] = tk.StringVar(value=self.cfg.watchlist)
        self.entries["WATCHLIST"] = ttk.Entry(f, textvariable=self.vars["WATCHLIST"], width=28)
        self.entries["WATCHLIST"].grid(row=8, column=1, columnspan=2, sticky="ew", pady=3)

        fields = [
            ("SYMBOL", "Cặp giao dịch", str(self.cfg.symbol)),
            (
                "DCA_TOTAL_USDT",
                "Tổng vốn DCA (USDT)",
                "" if self.cfg.dca_total_usdt == 0 else str(self.cfg.dca_total_usdt),
            ),
            ("DCA_RATIOS", "Tỷ lệ chia (%)", self.cfg.dca_ratios),
            ("DCA_DROP_PCT", "Giảm mỗi nhịp (%)", str(self.cfg.dca_drop_pct)),
            ("ENTRY_PRICE", "Giá đã mua (USDT)", "" if self.cfg.entry_price == 0 else str(self.cfg.entry_price)),
            ("SIZE_BASE", "Số lượng coin", str(self.cfg.size_base)),
            ("SL_PCT", "Cắt lỗ SL (%)", str(self.cfg.sl_pct)),
            ("PARTIAL_PCT", "Chốt lời trước (%)", str(self.cfg.partial_pct)),
            ("SL_STEPS", "Dời SL bậc thang (tăng:SL)", self.cfg.sl_steps),
            ("TRIGGER_PCT", "Ngưỡng tăng kích hoạt (%)", str(self.cfg.trigger_pct)),
            ("CALLBACK_PCT", "Độ hồi bán Trailing (%)", str(self.cfg.callback_pct)),
            ("POLL_INTERVAL_SEC", "Chu kỳ kiểm tra giá (giây)", str(self.cfg.poll_interval_sec)),
        ]
        for i, (key, label, val) in enumerate(fields, start=9):
            ttk.Label(f, text=label).grid(row=i, column=0, sticky="w", pady=3, padx=(0, 8))
            var = tk.StringVar(value=val)
            self.vars[key] = var
            entry = ttk.Entry(f, textvariable=var, width=28)
            entry.grid(row=i, column=1, columnspan=2, sticky="w", pady=3)
            self.entries[key] = entry

        self._sync_skill_fields()

        next_row = len(fields) + 9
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

    def _selected_skill_id(self) -> str:
        return SKILL_LABEL_TO_ID.get(self.skill_var.get(), DEFAULT_ACTIVE_SKILL)

    def _get_bool_var(self, attr_name: str, default: bool = False) -> bool:
        var = getattr(self, attr_name, None)
        if var is None:
            return default
        val = var.get()
        return val if isinstance(val, bool) else default

    def _sync_skill_fields(self) -> None:
        skill_id = self._selected_skill_id()
        is_partial = skill_id == "partial_tp_trailing"
        dca_on = self.dca_var.get()
        scanner_on = BotDashboard._get_bool_var(self, "scanner_var", False)
        scanner_active = dca_on and scanner_on
        trend_active = dca_on and (self.trend_var.get() or scanner_on)

        self.entries["PARTIAL_PCT"].configure(state="normal" if is_partial else "disabled")
        self.entries["SL_STEPS"].configure(state="disabled" if is_partial else "normal")

        dca_state = "normal" if dca_on else "disabled"
        manual_state = "disabled" if dca_on else "normal"
        for key in ("DCA_TOTAL_USDT", "DCA_RATIOS", "DCA_DROP_PCT"):
            self.entries[key].configure(state=dca_state)
        for key in ("ENTRY_PRICE", "SIZE_BASE"):
            self.entries[key].configure(state=manual_state)

        auto_loop_check = getattr(self, "auto_loop_check", None)
        if auto_loop_check is not None:
            auto_loop_check.configure(state="normal" if dca_on else "disabled")

        self.trend_check.configure(state="normal" if dca_on else "disabled")
        self.trend_tf_combo.configure(state="readonly" if trend_active else "disabled")
        self.trend_htf_combo.configure(state="readonly" if trend_active else "disabled")
        trend_state = "normal" if trend_active else "disabled"
        for key in (
            "TREND_EMA_FAST",
            "TREND_EMA_SLOW",
            "TREND_RSI_PERIOD",
            "TREND_RSI_MIN",
            "TREND_RSI_MAX",
            "TREND_VOL_RATIO",
        ):
            self.entries[key].configure(state=trend_state)

        scanner_check = getattr(self, "scanner_check", None)
        if scanner_check is not None:
            scanner_check.configure(state="normal" if dca_on else "disabled")
        scanner_stop_check = getattr(self, "scanner_stop_on_buy_check", None)
        if scanner_stop_check is not None:
            scanner_stop_check.configure(state="normal" if scanner_active else "disabled")
        if "WATCHLIST" in self.entries:
            self.entries["WATCHLIST"].configure(state="normal" if scanner_active else "disabled")
        if "SYMBOL" in self.entries:
            self.entries["SYMBOL"].configure(state="disabled" if scanner_active else "normal")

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

        report_frame = ttk.Frame(f)
        report_frame.pack(anchor="w", pady=(8, 4))
        ttk.Button(
            report_frame,
            text="📊 Báo cáo ngày",
            command=lambda: self._send_trade_summary(1, "Báo cáo ngày (24h)"),
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            report_frame,
            text="📊 Báo cáo tuần",
            command=lambda: self._send_trade_summary(7, "Báo cáo tuần (7 ngày)"),
        ).pack(side="left")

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
        skill_id = self._selected_skill_id()
        dca_on = self.dca_var.get()
        try:
            partial_raw = self.vars["PARTIAL_PCT"].get().strip()
            if not partial_raw and skill_id != "partial_tp_trailing":
                partial_raw = "50.0"
            callback_raw = self.vars["CALLBACK_PCT"].get().strip()
            trigger_val = float(self.vars["TRIGGER_PCT"].get().strip())
            if not callback_raw and skill_id == "step_trailing" and trigger_val == 0:
                callback_raw = "0.0"

            entry_raw = self.vars["ENTRY_PRICE"].get().strip()
            size_raw = self.vars["SIZE_BASE"].get().strip()
            dca_total_raw = self.vars["DCA_TOTAL_USDT"].get().strip()
            dca_drop_raw = self.vars["DCA_DROP_PCT"].get().strip()
            if dca_on:
                entry_val = float(entry_raw) if entry_raw else 0.0
                size_val = float(size_raw) if size_raw else 0.0
                dca_total_val = float(dca_total_raw)
                dca_drop_val = float(dca_drop_raw)
            else:
                entry_val = float(entry_raw)
                size_val = float(size_raw)
                dca_total_val = float(dca_total_raw) if dca_total_raw else 0.0
                dca_drop_val = float(dca_drop_raw) if dca_drop_raw else DEFAULT_DCA_DROP_PCT

            api_key = self.api_key_var.get().strip() or fresh.api_key
            secret_key = self.secret_key_var.get().strip() or fresh.secret_key
            passphrase = self.passphrase_var.get().strip() or fresh.passphrase
            dca_ratios_val = (
                self.vars["DCA_RATIOS"].get().strip()
                if dca_on
                else (self.vars["DCA_RATIOS"].get().strip() or DEFAULT_DCA_RATIOS)
            )

            trend_on = self.trend_var.get()
            scanner_on = BotDashboard._get_bool_var(self, "scanner_var", False)
            scanner_stop_on_buy = BotDashboard._get_bool_var(self, "scanner_stop_on_buy_var", True)
            auto_loop = BotDashboard._get_bool_var(self, "auto_loop_var", DEFAULT_AUTO_LOOP)
            watchlist_var = self.vars.get("WATCHLIST")
            watchlist_raw = watchlist_var.get().strip() if watchlist_var is not None else DEFAULT_WATCHLIST
            watchlist_val = watchlist_raw if (dca_on and scanner_on) else (watchlist_raw or DEFAULT_WATCHLIST)

            trend_active = dca_on and (trend_on or scanner_on)
            tf_raw = self.vars["TREND_TIMEFRAME"].get().strip()
            trend_tf = tf_raw if (trend_active or tf_raw) else DEFAULT_TREND_TIMEFRAME
            htf_raw = self.vars["TREND_HTF_BAR"].get().strip()
            ema_fast_raw = self.vars["TREND_EMA_FAST"].get().strip()
            ema_slow_raw = self.vars["TREND_EMA_SLOW"].get().strip()
            rsi_period_raw = self.vars["TREND_RSI_PERIOD"].get().strip()
            rsi_min_raw = self.vars["TREND_RSI_MIN"].get().strip()
            rsi_max_raw = self.vars["TREND_RSI_MAX"].get().strip()
            vol_ratio_raw = self.vars["TREND_VOL_RATIO"].get().strip()
            if trend_active:
                trend_ema_fast = int(ema_fast_raw)
                trend_ema_slow = int(ema_slow_raw)
                trend_rsi_period = int(rsi_period_raw)
                trend_rsi_min = float(rsi_min_raw)
                trend_rsi_max = float(rsi_max_raw)
                trend_vol_ratio = float(vol_ratio_raw)
            else:
                trend_ema_fast = int(ema_fast_raw) if ema_fast_raw else DEFAULT_TREND_EMA_FAST
                trend_ema_slow = int(ema_slow_raw) if ema_slow_raw else DEFAULT_TREND_EMA_SLOW
                trend_rsi_period = int(rsi_period_raw) if rsi_period_raw else DEFAULT_TREND_RSI_PERIOD
                trend_rsi_min = float(rsi_min_raw) if rsi_min_raw else DEFAULT_TREND_RSI_MIN
                trend_rsi_max = float(rsi_max_raw) if rsi_max_raw else DEFAULT_TREND_RSI_MAX
                trend_vol_ratio = float(vol_ratio_raw) if vol_ratio_raw else DEFAULT_TREND_VOL_RATIO

            return Config(
                api_key=api_key,
                secret_key=secret_key,
                passphrase=passphrase,
                demo=self.demo_var.get(),
                symbol=self.vars["SYMBOL"].get().strip().upper(),
                entry_price=entry_val,
                size_base=size_val,
                sl_pct=float(self.vars["SL_PCT"].get().strip()),
                trigger_pct=trigger_val,
                callback_pct=float(callback_raw),
                poll_interval_sec=float(self.vars["POLL_INTERVAL_SEC"].get().strip()),
                discord_webhook_url=self.webhook_var.get().strip(),
                bell_enabled=self.bell_var.get(),
                sl_steps=self.vars["SL_STEPS"].get().strip(),
                partial_pct=float(partial_raw),
                active_skill=skill_id,
                dca_enabled=dca_on,
                dca_total_usdt=dca_total_val,
                dca_ratios=dca_ratios_val,
                dca_drop_pct=dca_drop_val,
                trend_filter_enabled=trend_on,
                trend_timeframe=trend_tf,
                trend_ema_fast=trend_ema_fast,
                trend_ema_slow=trend_ema_slow,
                trend_rsi_period=trend_rsi_period,
                trend_rsi_min=trend_rsi_min,
                trend_rsi_max=trend_rsi_max,
                trend_htf_bar=htf_raw,
                trend_vol_ratio=trend_vol_ratio,
                scanner_enabled=scanner_on,
                watchlist=watchlist_val,
                scanner_stop_on_buy=scanner_stop_on_buy,
                auto_loop=auto_loop,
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
                "ACTIVE_SKILL": cfg.active_skill,
                "SYMBOL": cfg.symbol,
                "ENTRY_PRICE": "" if cfg.entry_price == 0 else str(cfg.entry_price),
                "SIZE_BASE": str(cfg.size_base),
                "SL_PCT": str(cfg.sl_pct),
                "PARTIAL_PCT": str(cfg.partial_pct),
                "SL_STEPS": cfg.sl_steps,
                "TRIGGER_PCT": str(cfg.trigger_pct),
                "CALLBACK_PCT": str(cfg.callback_pct),
                "POLL_INTERVAL_SEC": str(cfg.poll_interval_sec),
                "DISCORD_WEBHOOK_URL": cfg.discord_webhook_url,
                "BELL_ENABLED": "1" if cfg.bell_enabled else "0",
                "DCA_ENABLED": "1" if cfg.dca_enabled else "0",
                "DCA_TOTAL_USDT": "" if cfg.dca_total_usdt == 0 else str(cfg.dca_total_usdt),
                "DCA_RATIOS": cfg.dca_ratios,
                "DCA_DROP_PCT": str(cfg.dca_drop_pct),
                "TREND_FILTER_ENABLED": "1" if cfg.trend_filter_enabled else "0",
                "TREND_TIMEFRAME": cfg.trend_timeframe,
                "TREND_EMA_FAST": str(cfg.trend_ema_fast),
                "TREND_EMA_SLOW": str(cfg.trend_ema_slow),
                "TREND_RSI_PERIOD": str(cfg.trend_rsi_period),
                "TREND_RSI_MIN": f"{cfg.trend_rsi_min:g}",
                "TREND_RSI_MAX": f"{cfg.trend_rsi_max:g}",
                "TREND_HTF_BAR": cfg.trend_htf_bar,
                "TREND_VOL_RATIO": f"{cfg.trend_vol_ratio:g}",
                "SCANNER_ENABLED": "1" if cfg.scanner_enabled else "0",
                "WATCHLIST": cfg.watchlist,
                "SCANNER_STOP_ON_BUY": "1" if cfg.scanner_stop_on_buy else "0",
                "AUTO_LOOP": "1" if cfg.auto_loop else "0",
            }
        )
        logging.info(
            "Đã lưu thông số skill (%s, DCA=%s, Auto-loop=%s, Trend=%s, Scanner=%s) vào .env",
            cfg.active_skill,
            "BẬT" if cfg.dca_enabled else "TẮT",
            "BẬT" if cfg.auto_loop else "TẮT",
            "BẬT" if cfg.trend_filter_enabled else "TẮT",
            "BẬT" if cfg.scanner_enabled else "TẮT",
        )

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

    def _send_trade_summary(self, days: int, title: str) -> None:
        url = self.webhook_var.get().strip()
        bell = self.bell_var.get()
        is_demo = bool(self.demo_var.get())
        if not url:
            messagebox.showwarning("Chưa có URL", "Vui lòng nhập Discord Webhook URL để gửi báo cáo.")
            return

        mode_label = "Demo" if is_demo else "Live"
        report_title = f"{title} [{mode_label}]"

        def _do_send() -> None:
            summary = summarize_trades(days=days, demo=is_demo)
            msg = format_summary_message(summary, title=report_title)
            ok = notify(url, msg, bell_enabled=bell)
            if ok:
                logging.info("Đã gửi %s lên Discord (%d lệnh).", report_title, summary["total_trades"])
            if not self._closing:
                try:
                    if ok:
                        self.after(0, lambda: messagebox.showinfo("OKX Bot", f"Đã gửi {report_title} lên Discord!"))
                    else:
                        self.after(
                            0,
                            lambda: messagebox.showerror(
                                "Lỗi Webhook", "Không gửi được báo cáo lên Discord. Kiểm tra lại URL."
                            ),
                        )
                except (tk.TclError, RuntimeError):
                    pass

        threading.Thread(target=_do_send, daemon=True).start()

    def _on_auto_loop_toggle(self) -> None:
        enabled = bool(self.auto_loop_var.get())
        self._auto_loop_live = enabled
        if self._worker and self._worker.is_alive():
            logging.info(
                "🔄 Auto-loop đã được %s giữa chừng (sẽ %s sau chu kỳ hiện tại).",
                "BẬT" if enabled else "TẮT",
                "tiếp tục chu kỳ mới" if enabled else "dừng êm",
            )

    def _is_auto_loop_enabled(self, cfg: Config) -> bool:
        live = getattr(self, "_auto_loop_live", None)
        if isinstance(live, bool):
            return live
        var = getattr(self, "auto_loop_var", None)
        if var is not None:
            try:
                val = var.get()
                if isinstance(val, bool):
                    return val
            except Exception:
                pass
        return bool(cfg.auto_loop)

    def _wait_auto_loop_cooldown(self, cfg: Config, cycle: int, symbol: str, status: str) -> bool:
        cooldown = AUTO_LOOP_COOLDOWN_SEC if cfg.poll_interval_sec > 0 else 0.0
        if cooldown > 0:
            logging.info(
                "🔄 Auto-loop: hoàn tất chu kỳ #%d (%s, %s) — nghỉ cooldown %.0fs trước chu kỳ quét/mua mới...",
                cycle,
                symbol,
                status,
                cooldown,
            )
            if self._stop_event.wait(cooldown):
                return False
            if not BotDashboard._is_auto_loop_enabled(self, cfg):
                logging.info("⏹️ Auto-loop đã được tắt trong thời gian cooldown — dừng êm sau chu kỳ #%d.", cycle)
                return False
            return True
        logging.info(
            "🔄 Auto-loop: hoàn tất chu kỳ #%d (%s, %s) — bắt đầu chu kỳ quét/mua mới...",
            cycle,
            symbol,
            status,
        )
        return True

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
        self._auto_loop_live = bool(cfg.auto_loop)
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.skill_combo.configure(state="disabled")
        self.dca_check.configure(state="disabled")
        auto_loop_check = getattr(self, "auto_loop_check", None)
        if auto_loop_check is not None:
            auto_loop_check.configure(state="normal" if cfg.dca_enabled else "disabled")
        self.trend_check.configure(state="disabled")
        self.scanner_check.configure(state="disabled")
        self.scanner_stop_on_buy_check.configure(state="disabled")
        self.trend_tf_combo.configure(state="disabled")
        self.trend_htf_combo.configure(state="disabled")
        for key in (
            "SYMBOL",
            "WATCHLIST",
            "TREND_EMA_FAST",
            "TREND_EMA_SLOW",
            "TREND_RSI_PERIOD",
            "TREND_RSI_MIN",
            "TREND_RSI_MAX",
            "TREND_VOL_RATIO",
        ):
            self.entries[key].configure(state="disabled")
        self._worker = threading.Thread(target=self._run_worker, args=(cfg,), daemon=True)
        self._worker.start()

    def _build_skill(self, client: OKXClient, cfg: Config):
        if cfg.active_skill == "partial_tp_trailing":
            return PartialTPTrailingSkill(client, cfg)
        if cfg.active_skill == "step_trailing":
            return StepTrailingSkill(client, cfg)
        raise ValueError(f"Skill không hợp lệ: {cfg.active_skill}")

    def _run_worker(self, cfg: Config, max_cycles: int | None = None) -> None:
        client = OKXClient(cfg.api_key, cfg.secret_key, cfg.passphrase, demo=cfg.demo)
        active_cfg = cfg
        last_traded_symbol: str | None = None
        last_traded_bar_ts: int | None = None
        traded_bar_ts: dict[str, int] = {}
        try:
            cycle = 0
            while max_cycles is None or cycle < max_cycles:
                if self._stop_event.is_set():
                    break
                cycle += 1
                active_cfg = cfg
                cycle_bar_ts: int | None = None
                feed: OKXPriceFeed | None = None
                try:
                    if active_cfg.dca_enabled and active_cfg.scanner_enabled:
                        if cycle == 1:
                            preview_cfg = replace(active_cfg, entry_price=1.0, size_base=1.0)
                            self._build_skill(client, preview_cfg).validate()
                            DCAEntrySkill(client, active_cfg).validate()
                        scanner_skill = MarketScannerSkill(client, active_cfg)
                        if cycle == 1:
                            scanner_skill.validate()

                        if traded_bar_ts:
                            scan_res = scanner_skill.run(
                                stop_event=self._stop_event,
                                skip_candle_ts=dict(traded_bar_ts),
                            )
                        else:
                            scan_res = scanner_skill.run(stop_event=self._stop_event)
                        logging.info(
                            "Hoàn tất skill [%s] | trạng thái=%s | đồng=%s | lượt=%d",
                            scanner_skill.name,
                            scan_res.status,
                            scan_res.symbol or "-",
                            scan_res.ticks,
                        )
                        if self._stop_event.is_set() or scan_res.status != "matched" or not scan_res.symbol:
                            break
                        active_cfg = replace(active_cfg, symbol=scan_res.symbol)
                        raw_scan_ts = getattr(scan_res, "bar_ts", None)
                        cycle_bar_ts = (
                            raw_scan_ts
                            if isinstance(raw_scan_ts, int) and not isinstance(raw_scan_ts, bool)
                            else None
                        )

                    feed = OKXPriceFeed(client, active_cfg.symbol, demo=active_cfg.demo)
                    skill_client: OKXClient = _FeedClientProxy(client, feed)  # type: ignore[assignment]
                    if feed.start():
                        logging.info(
                            "⚡ Đã bật WebSocket ticker real-time cho %s (tự fallback REST khi mất kết nối).",
                            active_cfg.symbol,
                        )
                    run_cfg = active_cfg
                    if active_cfg.dca_enabled:
                        if not active_cfg.scanner_enabled:
                            if cycle == 1:
                                preview_cfg = replace(active_cfg, entry_price=1.0, size_base=1.0)
                                self._build_skill(skill_client, preview_cfg).validate()
                            dca_skill = DCAEntrySkill(skill_client, active_cfg)
                            if cycle == 1:
                                dca_skill.validate()
                            trend_skill: TrendFilterSkill | None = None
                            if active_cfg.trend_filter_enabled:
                                trend_skill = TrendFilterSkill(skill_client, active_cfg)
                                if cycle == 1:
                                    trend_skill.validate()

                            if trend_skill is not None:
                                skip_ts = traded_bar_ts.get(active_cfg.symbol)
                                if skip_ts is None and last_traded_symbol == active_cfg.symbol:
                                    skip_ts = last_traded_bar_ts
                                if skip_ts is not None:
                                    trend_res = trend_skill.run(
                                        stop_event=self._stop_event,
                                        skip_candle_ts=skip_ts,
                                    )
                                else:
                                    trend_res = trend_skill.run(stop_event=self._stop_event)
                                logging.info(
                                    "Hoàn tất skill [%s] | trạng thái=%s | lượt=%d",
                                    trend_skill.name,
                                    trend_res.status,
                                    trend_res.ticks,
                                )
                                if self._stop_event.is_set() or trend_res.status != "passed":
                                    break
                                raw_trend_ts = getattr(trend_res, "bar_ts", None)
                                cycle_bar_ts = (
                                    raw_trend_ts
                                    if isinstance(raw_trend_ts, int) and not isinstance(raw_trend_ts, bool)
                                    else None
                                )
                        else:
                            dca_skill = DCAEntrySkill(skill_client, active_cfg)

                        dca_res = dca_skill.run(stop_event=self._stop_event)
                        logging.info(
                            "Hoàn tất skill [%s] | trạng thái=%s | đã mua=%d/%d | giá TB=%s | tổng coin=%s",
                            dca_skill.name,
                            dca_res.status,
                            dca_res.filled_orders,
                            dca_res.total_orders,
                            dca_res.avg_entry_price,
                            dca_res.total_base_size,
                        )
                        if self._stop_event.is_set():
                            break
                        if dca_res.status == "sl_filled":
                            if BotDashboard._is_auto_loop_enabled(self, cfg):
                                last_traded_symbol = active_cfg.symbol
                                last_traded_bar_ts = cycle_bar_ts
                                if cycle_bar_ts is not None:
                                    traded_bar_ts[active_cfg.symbol] = cycle_bar_ts
                                if max_cycles is not None and cycle >= max_cycles:
                                    break
                                if not BotDashboard._wait_auto_loop_cooldown(
                                    self, cfg, cycle, active_cfg.symbol, dca_res.status
                                ):
                                    break
                                continue
                            logging.info(
                                "⏹️ Auto-loop đang TẮT — dừng sau khi bán (%s), chờ chạy lại thủ công.",
                                dca_res.status,
                            )
                            break
                        if dca_res.status == "buy_failed" and dca_res.filled_orders > 0 and dca_res.total_base_size > 0:
                            logging.warning(
                                "⚠️ [%s] DCA gặp lỗi giữa chừng (đã mua %d/%d nhịp). "
                                "Vẫn bàn giao phần đã mua (tổng coin=%s, giá TB=%s) sang [%s] để đặt SL bảo vệ vốn!",
                                active_cfg.symbol,
                                dca_res.filled_orders,
                                dca_res.total_orders,
                                dca_res.total_base_size,
                                dca_res.avg_entry_price,
                                active_cfg.active_skill,
                            )
                        elif dca_res.status != "completed":
                            break
                        run_cfg = replace(
                            active_cfg,
                            entry_price=dca_res.avg_entry_price,
                            size_base=dca_res.total_base_size,
                        )
                        logging.info(
                            "Bàn giao DCA → [%s] | symbol=%s | entry_price=%s | size_base=%s",
                            run_cfg.active_skill,
                            run_cfg.symbol,
                            run_cfg.entry_price,
                            run_cfg.size_base,
                        )
                    skill = self._build_skill(skill_client, run_cfg)
                    result = skill.run(stop_event=self._stop_event)
                    logging.info("Hoàn tất skill [%s] | trạng thái=%s", skill.name, result)

                    if self._stop_event.is_set():
                        break
                    auto_loop_now = BotDashboard._is_auto_loop_enabled(self, cfg)
                    if auto_loop_now and cfg.dca_enabled and result in AUTO_LOOP_TRIGGER_STATUSES:
                        last_traded_symbol = active_cfg.symbol
                        last_traded_bar_ts = cycle_bar_ts
                        if cycle_bar_ts is not None:
                            traded_bar_ts[active_cfg.symbol] = cycle_bar_ts
                        if max_cycles is not None and cycle >= max_cycles:
                            break
                        if not BotDashboard._wait_auto_loop_cooldown(self, cfg, cycle, active_cfg.symbol, result):
                            break
                        continue
                    if not auto_loop_now and cfg.dca_enabled and result in AUTO_LOOP_TRIGGER_STATUSES:
                        logging.info(
                            "⏹️ Auto-loop đang TẮT — dừng sau khi bán (%s), chờ chạy lại thủ công.",
                            result,
                        )
                    elif not cfg.dca_enabled and result in AUTO_LOOP_TRIGGER_STATUSES:
                        logging.info(
                            "⏹️ Đã bán xong (%s) ở chế độ không DCA — dừng và chờ chạy lại thủ công.",
                            result,
                        )
                    break
                finally:
                    if feed is not None:
                        feed.stop()
        except Exception as exc:
            err_msg = f"🚨 [{active_cfg.symbol}] Lỗi khi chạy skill ({active_cfg.active_skill}): {exc}"
            logging.error(err_msg)
            notify(active_cfg.discord_webhook_url, err_msg, bell_enabled=active_cfg.bell_enabled)
        finally:
            client.close()
            if not self._closing:
                try:
                    self.after(0, self._reset_buttons)
                except (tk.TclError, RuntimeError):
                    pass

    def _reset_buttons(self) -> None:
        self._auto_loop_live = None
        self.btn_start.configure(state="normal")
        self.btn_stop.configure(state="disabled")
        self.skill_combo.configure(state="readonly")
        self.dca_check.configure(state="normal")
        self._sync_skill_fields()


if __name__ == "__main__":
    app = BotDashboard()
    app.mainloop()
