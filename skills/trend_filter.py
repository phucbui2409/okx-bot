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
SUPPORTED_HTF_BARS: tuple[str, ...] = ("15m", "30m", "1H", "2H", "4H", "1D")
_BAR_MINUTES: dict[str, int] = {
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "1H": 60,
    "2H": 120,
    "4H": 240,
    "1D": 1440,
}
MIN_TREND_POLL_SEC = 15.0
MAX_CANDLE_LIMIT = 300
VOL_AVG_WINDOW = 20


@dataclass(frozen=True, slots=True)
class TrendSnapshot:
    close: float
    ema_fast: float
    ema_slow: float
    rsi: float
    passed: bool
    reason: str
    htf_close: float | None = None
    htf_ema_slow: float | None = None
    vol_ratio: float | None = None


@dataclass(frozen=True, slots=True)
class TrendResult:
    status: str
    ticks: int
    snapshot: TrendSnapshot | None = None
    bar_ts: int | None = None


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
    *,
    htf_closes: Sequence[float] | None = None,
    htf_bar: str = "",
    volumes: Sequence[float] | None = None,
    vol_ratio_min: float = 0.0,
    vol_window: int = VOL_AVG_WINDOW,
) -> TrendSnapshot:
    """Evaluate EMA trend alignment, RSI band, optional HTF confirmation and volume filter."""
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

    htf_close: float | None = None
    htf_ema_slow: float | None = None
    if htf_closes is not None:
        htf_ema_slow = calc_ema(htf_closes, ema_slow_period)
        htf_close = float(htf_closes[-1])
        if htf_close <= htf_ema_slow:
            htf_label = f"HTF({htf_bar})" if htf_bar else "HTF"
            reasons.append(f"{htf_label} Close <= EMA{ema_slow_period}")

    vol_ratio: float | None = None
    if volumes is not None and len(volumes) > 0:
        last_vol = float(volumes[-1])
        prev_vols = volumes[-vol_window - 1 : -1] if len(volumes) > 1 else volumes
        avg_vol = math.fsum(prev_vols) / len(prev_vols)
        if avg_vol > 0:
            vol_ratio = last_vol / avg_vol
            if vol_ratio_min > 0 and last_vol < vol_ratio_min * avg_vol:
                reasons.append(f"Vol {vol_ratio:.2f}x < {vol_ratio_min:g}x")
        elif last_vol == 0:
            vol_ratio = 0.0

    passed = len(reasons) == 0
    reason = "OK" if passed else "; ".join(reasons)
    return TrendSnapshot(
        close=close,
        ema_fast=ema_fast,
        ema_slow=ema_slow,
        rsi=rsi,
        passed=passed,
        reason=reason,
        htf_close=htf_close,
        htf_ema_slow=htf_ema_slow,
        vol_ratio=vol_ratio,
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
        allowed = ", ".join(SUPPORTED_TIMEFRAMES)
        allowed_htf = ", ".join(SUPPORTED_HTF_BARS)
        if cfg.trend_timeframe not in SUPPORTED_TIMEFRAMES:
            raise ValueError(f"TREND_TIMEFRAME không hợp lệ: '{cfg.trend_timeframe}' (chọn: {allowed})")
        if cfg.trend_htf_bar:
            if cfg.trend_htf_bar not in _BAR_MINUTES:
                raise ValueError(
                    f"TREND_HTF_BAR không hợp lệ: '{cfg.trend_htf_bar}' (chọn: {allowed_htf} hoặc để trống)"
                )
            if _BAR_MINUTES[cfg.trend_htf_bar] <= _BAR_MINUTES[cfg.trend_timeframe]:
                raise ValueError(
                    f"TREND_HTF_BAR ({cfg.trend_htf_bar}) phải lớn hơn khung chính TREND_TIMEFRAME ({cfg.trend_timeframe})"
                )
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

        if isinstance(cfg.trend_vol_ratio, bool):
            raise ValueError("TREND_VOL_RATIO phải là số >= 0")
        numeric_fields = (cfg.trend_rsi_min, cfg.trend_rsi_max, cfg.trend_vol_ratio, cfg.poll_interval_sec)
        if not all(math.isfinite(v) for v in numeric_fields):
            raise ValueError("Các tham số số lọc xu hướng phải là giá trị hữu hạn hợp lệ")
        if not (0.0 <= cfg.trend_rsi_min < cfg.trend_rsi_max <= 100.0):
            raise ValueError("TREND_RSI_MIN / TREND_RSI_MAX phải thỏa 0 <= Min < Max <= 100")
        if cfg.trend_vol_ratio < 0:
            raise ValueError("TREND_VOL_RATIO phải >= 0")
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

    def _fetch_candles(self, bar: str, limit: int) -> tuple[list[float], list[float] | None, int | None]:
        """Fetch closed candles with volume/timestamp when supported, else fall back to get_candles()."""
        fetch_vol = getattr(self.client, "get_candles_with_volume", None)
        if callable(fetch_vol):
            raw = fetch_vol(self.cfg.symbol, bar=bar, limit=limit, closed_only=True)
            if isinstance(raw, (list, tuple)):
                if not raw:
                    return [], [], None
                if isinstance(raw[0], (list, tuple)) and len(raw[0]) >= 3:
                    ts_list = [int(item[0]) for item in raw]
                    closes = [float(item[1]) for item in raw]
                    vols = [float(item[2]) for item in raw]
                    return closes, vols, ts_list[-1]
        closes = self.client.get_candles(self.cfg.symbol, bar=bar, limit=limit, closed_only=True)
        return [float(c) for c in closes], None, None

    def _fetch_htf_closes(self, bar: str, limit: int) -> list[float]:
        """Fetch closed candle closes for higher timeframe confirmation."""
        fetch_closes = getattr(self.client, "get_candles", None)
        if callable(fetch_closes):
            raw = fetch_closes(self.cfg.symbol, bar=bar, limit=limit, closed_only=True)
            if isinstance(raw, (list, tuple)):
                return [float(c) for c in raw]
        closes, _, _ = self._fetch_candles(bar, limit)
        return closes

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
        skip_candle_ts: int | None = None,
    ) -> TrendResult:
        self.validate()
        cfg = self.cfg
        candle_limit = self._candle_limit()
        min_candles = max(cfg.trend_ema_slow, cfg.trend_rsi_period + 1)
        poll_sec = self._poll_sleep_sec()
        htf_enabled = bool(cfg.trend_htf_bar)

        log.info(
            "Start %s | %s bar=%s HTF=%s EMA(%d/%d) RSI(%d: %g..%g) Vol=%s poll=%ss",
            self.name,
            cfg.symbol,
            cfg.trend_timeframe,
            cfg.trend_htf_bar if htf_enabled else "OFF",
            cfg.trend_ema_fast,
            cfg.trend_ema_slow,
            cfg.trend_rsi_period,
            cfg.trend_rsi_min,
            cfg.trend_rsi_max,
            f">={cfg.trend_vol_ratio:g}x" if cfg.trend_vol_ratio > 0 else "OFF",
            poll_sec,
        )

        ticks = 0
        last_snapshot: TrendSnapshot | None = None
        last_wait_log_key: tuple[int, str] | None = None
        try:
            while max_ticks is None or ticks < max_ticks:
                if stop_event and stop_event.is_set():
                    return self._finish_stopped(ticks, last_snapshot)

                ticks += 1
                try:
                    closes, volumes, last_ts = self._fetch_candles(cfg.trend_timeframe, candle_limit)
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

                if skip_candle_ts is not None and last_ts is not None and last_ts <= skip_candle_ts:
                    wait_key = (last_ts, "same_candle")
                    if wait_key != last_wait_log_key:
                        last_wait_log_key = wait_key
                        log.info(
                            "Chờ nến đóng mới [%s %s] (lượt %d) | bỏ qua tín hiệu trùng cây nến vừa giao dịch (ts=%d)",
                            cfg.symbol,
                            cfg.trend_timeframe,
                            ticks,
                            last_ts,
                        )
                    if poll_sec > 0 and (max_ticks is None or ticks < max_ticks):
                        _wait(stop_event, poll_sec)
                    continue

                htf_closes: list[float] | None = None
                if htf_enabled:
                    try:
                        htf_closes = self._fetch_htf_closes(cfg.trend_htf_bar, candle_limit)
                    except Exception as exc:
                        log.warning("Lấy nến khung lớn %s lỗi tạm thời (sẽ thử lại): %s", cfg.trend_htf_bar, exc)
                        if poll_sec > 0 and (max_ticks is None or ticks < max_ticks):
                            _wait(stop_event, poll_sec)
                        continue

                    if len(htf_closes) < cfg.trend_ema_slow:
                        log.warning(
                            "Chưa đủ nến đóng cho khung lớn %s %s (%d/%d), sẽ thử lại",
                            cfg.symbol,
                            cfg.trend_htf_bar,
                            len(htf_closes),
                            cfg.trend_ema_slow,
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
                    htf_closes=htf_closes,
                    htf_bar=cfg.trend_htf_bar if htf_enabled else "",
                    volumes=volumes,
                    vol_ratio_min=cfg.trend_vol_ratio,
                )
                last_snapshot = snap

                if snap.passed:
                    extra_msg = ""
                    if snap.htf_close is not None and snap.htf_ema_slow is not None:
                        extra_msg += f" | HTF({cfg.trend_htf_bar}): **OK**"
                    if snap.vol_ratio is not None:
                        extra_msg += f" | Vol: **{snap.vol_ratio:.2f}x**"
                    msg = (
                        f"✅ **[{cfg.symbol}]** 🟢 Đạt tín hiệu lọc xu hướng (**{cfg.trend_timeframe}**)! Bắt đầu DCA!\n"
                        f"Giá đóng: **{_fmt_indicator(snap.close)}** | "
                        f"EMA{cfg.trend_ema_fast}: **{_fmt_indicator(snap.ema_fast)}** > "
                        f"EMA{cfg.trend_ema_slow}: **{_fmt_indicator(snap.ema_slow)}** | "
                        f"RSI{cfg.trend_rsi_period}: **{snap.rsi:.1f}**{extra_msg}"
                    )
                    log.info(
                        "Trend passed | %s %s close=%s EMA%d=%s EMA%d=%s RSI%d=%.1f%s",
                        cfg.symbol,
                        cfg.trend_timeframe,
                        _fmt_indicator(snap.close),
                        cfg.trend_ema_fast,
                        _fmt_indicator(snap.ema_fast),
                        cfg.trend_ema_slow,
                        _fmt_indicator(snap.ema_slow),
                        cfg.trend_rsi_period,
                        snap.rsi,
                        f" Vol={snap.vol_ratio:.2f}x" if snap.vol_ratio is not None else "",
                    )
                    notify(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)
                    return TrendResult(status="passed", ticks=ticks, snapshot=snap, bar_ts=last_ts)

                wait_key = (last_ts, snap.reason) if last_ts is not None else None
                if wait_key is None or wait_key != last_wait_log_key:
                    last_wait_log_key = wait_key
                    extra_parts: list[str] = []
                    if snap.htf_close is not None and snap.htf_ema_slow is not None:
                        extra_parts.append(
                            f"HTF({cfg.trend_htf_bar})={_fmt_indicator(snap.htf_close)}/"
                            f"EMA{cfg.trend_ema_slow}={_fmt_indicator(snap.htf_ema_slow)}"
                        )
                    if snap.vol_ratio is not None:
                        extra_parts.append(f"Vol={snap.vol_ratio:.2f}x")
                    extra_str = (" | " + " | ".join(extra_parts)) if extra_parts else ""
                    log.info(
                        "Chờ tín hiệu [%s %s] (lượt %d) | close=%s | EMA%d=%s EMA%d=%s | RSI%d=%.1f%s | %s",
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
                        extra_str,
                        snap.reason,
                    )
                if poll_sec > 0 and (max_ticks is None or ticks < max_ticks):
                    _wait(stop_event, poll_sec)
        except KeyboardInterrupt:
            return self._finish_stopped(ticks, last_snapshot)

        if stop_event and stop_event.is_set():
            return self._finish_stopped(ticks, last_snapshot)
        return TrendResult(status="max_ticks_reached", ticks=ticks, snapshot=last_snapshot)
