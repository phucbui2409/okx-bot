import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
DEFAULT_ACTIVE_SKILL = "step_trailing"
DEFAULT_SL_STEPS = "1.0:0.25,2.0:1.0,3.5:2.2"
DEFAULT_DCA_RATIOS = "50,50"
DEFAULT_DCA_DROP_PCT = 0.8
DEFAULT_TRIGGER_PCT = 4.0
DEFAULT_CALLBACK_PCT = 0.8
DEFAULT_TREND_TIMEFRAME = "15m"
DEFAULT_TREND_EMA_FAST = 9
DEFAULT_TREND_EMA_SLOW = 21
DEFAULT_TREND_RSI_PERIOD = 14
DEFAULT_TREND_RSI_MIN = 35.0
DEFAULT_TREND_RSI_MAX = 68.0
DEFAULT_TREND_HTF_BAR = "1H"
DEFAULT_TREND_VOL_RATIO = 0.8
DEFAULT_WATCHLIST = "BTC-USDT,ETH-USDT,SOL-USDT"
DEFAULT_AUTO_LOOP = True


def _load_dotenv(env_path: Path, override: bool = False) -> None:
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if override:
            os.environ[key.strip()] = value.strip()
        else:
            os.environ.setdefault(key.strip(), value.strip())


@dataclass(frozen=True, slots=True)
class Config:
    api_key: str
    secret_key: str
    passphrase: str
    demo: bool
    symbol: str
    entry_price: float
    size_base: float
    sl_pct: float
    trigger_pct: float
    callback_pct: float
    poll_interval_sec: float
    discord_webhook_url: str = ""
    bell_enabled: bool = False
    sl_steps: str = DEFAULT_SL_STEPS
    partial_pct: float = 50.0
    active_skill: str = DEFAULT_ACTIVE_SKILL
    dca_enabled: bool = False
    dca_total_usdt: float = 0.0
    dca_ratios: str = DEFAULT_DCA_RATIOS
    dca_drop_pct: float = DEFAULT_DCA_DROP_PCT
    trend_filter_enabled: bool = False
    trend_timeframe: str = DEFAULT_TREND_TIMEFRAME
    trend_ema_fast: int = DEFAULT_TREND_EMA_FAST
    trend_ema_slow: int = DEFAULT_TREND_EMA_SLOW
    trend_rsi_period: int = DEFAULT_TREND_RSI_PERIOD
    trend_rsi_min: float = DEFAULT_TREND_RSI_MIN
    trend_rsi_max: float = DEFAULT_TREND_RSI_MAX
    trend_htf_bar: str = DEFAULT_TREND_HTF_BAR
    trend_vol_ratio: float = DEFAULT_TREND_VOL_RATIO
    scanner_enabled: bool = False
    watchlist: str = DEFAULT_WATCHLIST
    scanner_stop_on_buy: bool = True
    auto_loop: bool = DEFAULT_AUTO_LOOP


def load_config(env_file: str | Path | None = None, override: bool = False) -> Config:
    path = Path(env_file) if env_file else DEFAULT_ENV_PATH
    _load_dotenv(path, override=override)
    return Config(
        api_key=os.environ.get("OKX_API_KEY", ""),
        secret_key=os.environ.get("OKX_SECRET_KEY", ""),
        passphrase=os.environ.get("OKX_PASSPHRASE", ""),
        demo=os.environ.get("OKX_DEMO", "1") == "1",
        symbol=os.environ.get("SYMBOL", "BTC-USDT").strip().upper() or "BTC-USDT",
        entry_price=float(os.environ.get("ENTRY_PRICE", "") or "0"),
        size_base=float(os.environ.get("SIZE_BASE", "0")),
        sl_pct=float(os.environ.get("SL_PCT", "1.0")),
        trigger_pct=float(os.environ.get("TRIGGER_PCT", str(DEFAULT_TRIGGER_PCT)) or str(DEFAULT_TRIGGER_PCT)),
        callback_pct=float(os.environ.get("CALLBACK_PCT", str(DEFAULT_CALLBACK_PCT)) or str(DEFAULT_CALLBACK_PCT)),
        poll_interval_sec=float(os.environ.get("POLL_INTERVAL_SEC", "1.0")),
        discord_webhook_url=os.environ.get("DISCORD_WEBHOOK_URL", ""),
        bell_enabled=os.environ.get("BELL_ENABLED", "0") == "1",
        sl_steps=os.environ.get("SL_STEPS", DEFAULT_SL_STEPS).strip(),
        partial_pct=float(os.environ.get("PARTIAL_PCT", "50.0") or "50.0"),
        active_skill=os.environ.get("ACTIVE_SKILL", DEFAULT_ACTIVE_SKILL).strip() or DEFAULT_ACTIVE_SKILL,
        dca_enabled=os.environ.get("DCA_ENABLED", "0") == "1",
        dca_total_usdt=float(os.environ.get("DCA_TOTAL_USDT", "") or "0"),
        dca_ratios=os.environ.get("DCA_RATIOS", DEFAULT_DCA_RATIOS).strip() or DEFAULT_DCA_RATIOS,
        dca_drop_pct=float(os.environ.get("DCA_DROP_PCT", str(DEFAULT_DCA_DROP_PCT)) or str(DEFAULT_DCA_DROP_PCT)),
        trend_filter_enabled=os.environ.get("TREND_FILTER_ENABLED", "0") == "1",
        trend_timeframe=os.environ.get("TREND_TIMEFRAME", DEFAULT_TREND_TIMEFRAME).strip() or DEFAULT_TREND_TIMEFRAME,
        trend_ema_fast=int(os.environ.get("TREND_EMA_FAST", str(DEFAULT_TREND_EMA_FAST)) or str(DEFAULT_TREND_EMA_FAST)),
        trend_ema_slow=int(os.environ.get("TREND_EMA_SLOW", str(DEFAULT_TREND_EMA_SLOW)) or str(DEFAULT_TREND_EMA_SLOW)),
        trend_rsi_period=int(
            os.environ.get("TREND_RSI_PERIOD", str(DEFAULT_TREND_RSI_PERIOD)) or str(DEFAULT_TREND_RSI_PERIOD)
        ),
        trend_rsi_min=float(os.environ.get("TREND_RSI_MIN", str(DEFAULT_TREND_RSI_MIN)) or str(DEFAULT_TREND_RSI_MIN)),
        trend_rsi_max=float(os.environ.get("TREND_RSI_MAX", str(DEFAULT_TREND_RSI_MAX)) or str(DEFAULT_TREND_RSI_MAX)),
        trend_htf_bar=os.environ.get("TREND_HTF_BAR", DEFAULT_TREND_HTF_BAR).strip(),
        trend_vol_ratio=float(
            os.environ.get("TREND_VOL_RATIO", str(DEFAULT_TREND_VOL_RATIO)) or str(DEFAULT_TREND_VOL_RATIO)
        ),
        scanner_enabled=os.environ.get("SCANNER_ENABLED", "0") == "1",
        watchlist=os.environ.get("WATCHLIST", DEFAULT_WATCHLIST).strip() or DEFAULT_WATCHLIST,
        scanner_stop_on_buy=os.environ.get("SCANNER_STOP_ON_BUY", "1") == "1",
        auto_loop=os.environ.get("AUTO_LOOP", "1").strip() == "1",
    )
