import logging
import math
import threading
from collections.abc import Sequence
from dataclasses import dataclass

from core.config import (
    DEFAULT_TREND_EMA_FAST,
    DEFAULT_TREND_EMA_SLOW,
    DEFAULT_TREND_RSI_MAX,
    DEFAULT_TREND_RSI_MIN,
    DEFAULT_TREND_RSI_PERIOD,
    Config,
)
from core.notifier import notify
from core.okx_client import OKXClient
from skills.common import _fmt_price, _wait

log = logging.getLogger(__name__)

SUPPORTED_TIMEFRAMES: tuple[str, ...] = ("5m", "15m", "30m", "1H", "4H")
MIN_TREND_POLL_SEC = 15.0
MAX_CANDLE_LIMIT = 300


@dataclass(frozen=True, slots=True)
class TrendSnapshot:
    close: float
    ema_fast: float
    ema_slow: float
    rsi: float
    passed: bool
    reason: str


@dataclass(frozen=True, slots=True)
class TrendResult:
    status: str
    ticks: int
    snapshot: TrendSnapshot | None = None


def calc_ema(closes: Sequence[float], period: int) -> float:
    """Compute EMA using SMA initialization in pure Python O(N)."""
    if isinstance(period, bool) or not isinstance(period, int) or period < 1:
        raise ValueError("EMA period phải là số nguyên >= 1")
    if len(closes) < period:
        raise ValueError(f"Cần ít nhất {period} nến để tính EMA{period} (hiện có {len(closes)})")

    ema = math.fsum(closes[:period]) / period
    k = 2.0 / (period + 1)
    for price in closes[period:]:
        ema = (price - ema) * k + ema
    return ema


def calc_rsi(closes: Sequence[float], period: int = DEFAULT_TREND_RSI_PERIOD) -> float:
    """Compute Wilder's RSI in pure Python O(N)."""
    if isinstance(period, bool) or not isinstance(period, int) or period < 1:
        raise ValueError("RSI period phải là số nguyên >= 1")
    if len(closes) < period + 1:
        raise ValueError(f"Cần ít nhất {period + 1} nến để tính RSI{period} (hiện có {len(closes)})")

    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        delta = closes[i] - closes[i - 1]
        if delta > 0:
            gains += delta
        elif delta < 0:
            losses -= delta

    avg_gain = gains / period
    avg_loss = losses / period

    for i in range(period + 1, len(closes)):
        delta = closes[i] - closes[i - 1]
        gain = delta if delta > 0 else 0.0
        loss = -delta if delta < 0 else 0.0
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period

    if avg_gain == 0.0 and avg_loss == 0.0:
        return 50.0
    if avg_loss == 0.0:
        return 100.0
    if avg_gain == 0.0:
        return 0.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def evaluate_trend(
    closes: Sequence[float],
    ema_fast_period: int = DEFAULT_TREND_EMA_FAST,
    ema_slow_period: int = DEFAULT_TREND_EMA_SLOW,
    rsi_period: int = DEFAULT_TREND_RSI_PERIOD,
    rsi_min: float = DEFAULT_TREND_RSI_MIN,
    rsi_max: float = DEFAULT_TREND_RSI_MAX,
) -> TrendSnapshot:
    """Evaluate EMA trend alignment and RSI band on closed candles (oldest -> newest)."""
    ema_fast = calc_ema(closes, ema_fast_period)
    ema_slow = calc_ema(closes, ema_slow_period)
    rsi = calc_rsi(closes, rsi_period)
    close = float(closes[-1])

    reasons: list[str] = []
    if ema_fast <= ema_slow:
        reasons.append(f"EMA{ema_fast_period} <= EMA{ema_slow_period}")
    if close <= ema_slow:
        reasons.append(f"Close <= EMA{ema_slow_period}")
    if rsi < rsi_min:
        reasons.append(f"RSI < {rsi_min:g}")
    elif rsi > rsi_max:
        reasons.append(f"RSI > {rsi_max:g}")

    passed = len(reasons) == 0
    reason = "OK" if passed else "; ".join(reasons)
    return TrendSnapshot(
        close=close,
        ema_fast=ema_fast,
        ema_slow=ema_slow,
        rsi=rsi,
        passed=passed,
        reason=reason,
    )


def _fmt_indicator(value: float) -> str:
    return _fmt_price(value, max_decimals=4 if abs(value) >= 1 else 8)


class TrendFilterSkill:
    """Wait for EMA/RSI bullish trend confirmation before starting DCA."""

    name = "trend_filter"

    def __init__(self, client: OKXClient, cfg: Config) -> None:
        self.client = client
        self.cfg = cfg

    def validate(self) -> None:
        cfg = self.cfg
        if cfg.trend_timeframe not in SUPPORTED_TIMEFRAMES:
            allowed = ", ".join(SUPPORTED_TIMEFRAMES)
            raise ValueError(f"TREND_TIMEFRAME không hợp lệ: '{cfg.trend_timeframe}' (chọn: {allowed})")
        for field_name, val in (
            ("TREND_EMA_FAST", cfg.trend_ema_fast),
            ("TREND_EMA_SLOW", cfg.trend_ema_slow),
            ("TREND_RSI_PERIOD", cfg.trend_rsi_period),
        ):
            if isinstance(val, bool) or not isinstance(val, int) or val < 1:
                raise ValueError(f"{field_name} phải là số nguyên >= 1")
        if cfg.trend_ema_fast >= cfg.trend_ema_slow:
            raise ValueError("TREND_EMA_FAST phải nhỏ hơn TREND_EMA_SLOW")
        if cfg.trend_rsi_period < 2:
            raise ValueError("TREND_RSI_PERIOD phải >= 2")
        if max(cfg.trend_ema_slow, cfg.trend_rsi_period + 1) >= MAX_CANDLE_LIMIT:
            raise ValueError(f"Chu kỳ EMA/RSI phải nhỏ hơn {MAX_CANDLE_LIMIT}")

        numeric_fields = (cfg.trend_rsi_min, cfg.trend_rsi_max, cfg.poll_interval_sec)
        if not all(math.isfinite(v) for v in numeric_fields):
            raise ValueError("Các tham số số lọc xu hướng phải là giá trị hữu hạn hợp lệ")
        if not (0.0 <= cfg.trend_rsi_min < cfg.trend_rsi_max <= 100.0):
            raise ValueError("TREND_RSI_MIN / TREND_RSI_MAX phải thỏa 0 <= Min < Max <= 100")
        if cfg.poll_interval_sec < 0:
            raise ValueError("POLL_INTERVAL_SEC phải >= 0")

    def _candle_limit(self) -> int:
        cfg = self.cfg
        needed = max(100, cfg.trend_ema_slow * 3 + 10, cfg.trend_rsi_period * 3 + 10)
        return min(MAX_CANDLE_LIMIT, needed)

    def _poll_sleep_sec(self) -> float:
        if self.cfg.poll_interval_sec == 0:
            return 0.0
        return max(self.cfg.poll_interval_sec, MIN_TREND_POLL_SEC)

    def _finish_stopped(self, ticks: int, last_snapshot: TrendSnapshot | None) -> TrendResult:
        cfg = self.cfg
        msg = f"🛑 **[{cfg.symbol}]** Đã dừng lọc xu hướng (**{cfg.trend_timeframe}**) sau {ticks} lượt kiểm tra."
        log.info(msg)
        notify(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)
        return TrendResult(status="stopped", ticks=ticks, snapshot=last_snapshot)

    def run(
        self,
        max_ticks: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> TrendResult:
        self.validate()
        cfg = self.cfg
        candle_limit = self._candle_limit()
        min_candles = max(cfg.trend_ema_slow, cfg.trend_rsi_period + 1)
        poll_sec = self._poll_sleep_sec()

        log.info(
            "Start %s | %s bar=%s EMA(%d/%d) RSI(%d: %g..%g) poll=%ss",
            self.name,
            cfg.symbol,
            cfg.trend_timeframe,
            cfg.trend_ema_fast,
            cfg.trend_ema_slow,
            cfg.trend_rsi_period,
            cfg.trend_rsi_min,
            cfg.trend_rsi_max,
            poll_sec,
        )

        ticks = 0
        last_snapshot: TrendSnapshot | None = None
        try:
            while max_ticks is None or ticks < max_ticks:
                if stop_event and stop_event.is_set():
                    return self._finish_stopped(ticks, last_snapshot)

                ticks += 1
                try:
                    closes = self.client.get_candles(
                        cfg.symbol,
                        bar=cfg.trend_timeframe,
                        limit=candle_limit,
                        closed_only=True,
                    )
                except Exception as exc:
                    log.warning("Lấy nến lọc xu hướng lỗi tạm thời (sẽ thử lại): %s", exc)
                    if poll_sec > 0 and (max_ticks is None or ticks < max_ticks):
                        _wait(stop_event, poll_sec)
                    continue

                if len(closes) < min_candles:
                    log.warning(
                        "Chưa đủ nến đóng cho %s %s (%d/%d), sẽ thử lại",
                        cfg.symbol,
                        cfg.trend_timeframe,
                        len(closes),
                        min_candles,
                    )
                    if poll_sec > 0 and (max_ticks is None or ticks < max_ticks):
                        _wait(stop_event, poll_sec)
                    continue

                snap = evaluate_trend(
                    closes,
                    ema_fast_period=cfg.trend_ema_fast,
                    ema_slow_period=cfg.trend_ema_slow,
                    rsi_period=cfg.trend_rsi_period,
                    rsi_min=cfg.trend_rsi_min,
                    rsi_max=cfg.trend_rsi_max,
                )
                last_snapshot = snap

                if snap.passed:
                    msg = (
                        f"✅ **[{cfg.symbol}]** 🟢 Đạt tín hiệu lọc xu hướng (**{cfg.trend_timeframe}**)! Bắt đầu DCA!\n"
                        f"Giá đóng: **{_fmt_indicator(snap.close)}** | "
                        f"EMA{cfg.trend_ema_fast}: **{_fmt_indicator(snap.ema_fast)}** > "
                        f"EMA{cfg.trend_ema_slow}: **{_fmt_indicator(snap.ema_slow)}** | "
                        f"RSI{cfg.trend_rsi_period}: **{snap.rsi:.1f}**"
                    )
                    log.info(
                        "Trend passed | %s %s close=%s EMA%d=%s EMA%d=%s RSI%d=%.1f",
                        cfg.symbol,
                        cfg.trend_timeframe,
                        _fmt_indicator(snap.close),
                        cfg.trend_ema_fast,
                        _fmt_indicator(snap.ema_fast),
                        cfg.trend_ema_slow,
                        _fmt_indicator(snap.ema_slow),
                        cfg.trend_rsi_period,
                        snap.rsi,
                    )
                    notify(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)
                    return TrendResult(status="passed", ticks=ticks, snapshot=snap)

                log.info(
                    "Chờ tín hiệu [%s %s] (lượt %d) | close=%s | EMA%d=%s EMA%d=%s | RSI%d=%.1f | %s",
                    cfg.symbol,
                    cfg.trend_timeframe,
                    ticks,
                    _fmt_indicator(snap.close),
                    cfg.trend_ema_fast,
                    _fmt_indicator(snap.ema_fast),
                    cfg.trend_ema_slow,
                    _fmt_indicator(snap.ema_slow),
                    cfg.trend_rsi_period,
                    snap.rsi,
                    snap.reason,
                )
                if poll_sec > 0 and (max_ticks is None or ticks < max_ticks):
                    _wait(stop_event, poll_sec)
        except KeyboardInterrupt:
            return self._finish_stopped(ticks, last_snapshot)

        if stop_event and stop_event.is_set():
            return self._finish_stopped(ticks, last_snapshot)
        return TrendResult(status="max_ticks_reached", ticks=ticks, snapshot=last_snapshot)
