import logging
import math
import re
import threading
from collections.abc import Sequence
from dataclasses import dataclass, replace

from core.config import DEFAULT_WATCHLIST, Config
from core.notifier import notify
from core.okx_client import OKXClient
from skills.common import _wait
from skills.trend_filter import (
    TrendFilterSkill,
    TrendSnapshot,
    _fmt_indicator,
    evaluate_trend,
)

log = logging.getLogger(__name__)
_SYMBOL_RE = re.compile(r"^[A-Z0-9]+-[A-Z0-9]+$")
MOMENTUM_LOOKBACK: int = 5


@dataclass(frozen=True, slots=True)
class ScanResult:
    status: str
    symbol: str | None = None
    snapshot: TrendSnapshot | None = None
    ticks: int = 0
    score: float | None = None
    bar_ts: int | None = None


def score_candidate(snap: TrendSnapshot, closes: Sequence[float]) -> float:
    """Score a qualifying trend candidate by combining volume ratio and price momentum."""
    vol_score = (
        float(snap.vol_ratio)
        if snap.vol_ratio is not None and math.isfinite(snap.vol_ratio) and snap.vol_ratio >= 0
        else 0.0
    )

    roc_pct = 0.0
    if len(closes) >= 2 and MOMENTUM_LOOKBACK >= 1:
        lookback = min(MOMENTUM_LOOKBACK, len(closes) - 1)
        base_close = float(closes[-1 - lookback])
        if math.isfinite(snap.close) and math.isfinite(base_close) and base_close > 0:
            roc_pct = ((snap.close - base_close) / base_close) * 100.0

    ema_spread_pct = 0.0
    if math.isfinite(snap.ema_fast) and math.isfinite(snap.ema_slow) and snap.ema_slow > 0:
        ema_spread_pct = ((snap.ema_fast - snap.ema_slow) / snap.ema_slow) * 100.0

    momentum_score = roc_pct + ema_spread_pct
    return round(vol_score + momentum_score, 6)


def parse_watchlist(raw: str) -> list[str]:
    """Parse a comma-separated watchlist into unique uppercase BASE-QUOTE symbols."""
    if not isinstance(raw, str):
        raise ValueError(f"WATCHLIST không được để trống (vd: {DEFAULT_WATCHLIST})")

    symbols: list[str] = []
    seen: set[str] = set()
    for part in raw.split(","):
        sym = part.strip().upper()
        if not sym:
            continue
        if not _SYMBOL_RE.fullmatch(sym):
            raise ValueError(f"Mã coin không hợp lệ trong WATCHLIST: '{sym}' (cần dạng BASE-QUOTE, vd BTC-USDT)")
        if sym not in seen:
            seen.add(sym)
            symbols.append(sym)

    if not symbols:
        raise ValueError(f"WATCHLIST không được để trống (vd: {DEFAULT_WATCHLIST})")
    return symbols


class MarketScannerSkill:
    """Scan multiple watchlist symbols using TrendFilterSkill rules and select the strongest candidate."""

    name = "market_scanner"

    def __init__(self, client: OKXClient, cfg: Config) -> None:
        self.client = client
        self.cfg = cfg

    def validate(self) -> list[str]:
        TrendFilterSkill(self.client, self.cfg).validate()
        return parse_watchlist(self.cfg.watchlist)

    def _finish_stopped(
        self,
        ticks: int,
        last_symbol: str | None,
        last_snapshot: TrendSnapshot | None,
    ) -> ScanResult:
        cfg = self.cfg
        msg = f"🛑 **[Watchlist]** Đã dừng quét đa thị trường (**{cfg.trend_timeframe}**) sau {ticks} lượt quét."
        log.info(msg)
        notify(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)
        return ScanResult(status="stopped", symbol=last_symbol, snapshot=last_snapshot, ticks=ticks)

    def run(
        self,
        max_ticks: int | None = None,
        stop_event: threading.Event | None = None,
        skip_candle_ts: dict[str, int] | None = None,
    ) -> ScanResult:
        symbols = self.validate()
        cfg = self.cfg
        base_tf = TrendFilterSkill(self.client, cfg)
        candle_limit = base_tf._candle_limit()
        min_candles = max(cfg.trend_ema_slow, cfg.trend_rsi_period + 1)
        poll_sec = base_tf._poll_sleep_sec()
        htf_enabled = bool(cfg.trend_htf_bar)
        tf_helpers = {sym: TrendFilterSkill(self.client, replace(cfg, symbol=sym)) for sym in symbols}
        skip_map: dict[str, int] = (
            {k.strip().upper(): int(v) for k, v in skip_candle_ts.items() if v is not None}
            if skip_candle_ts
            else {}
        )

        log.info(
            "Start %s | watchlist=%s bar=%s HTF=%s EMA(%d/%d) RSI(%d: %g..%g) Vol=%s stop_on_buy=%s poll=%ss",
            self.name,
            ",".join(symbols),
            cfg.trend_timeframe,
            cfg.trend_htf_bar if htf_enabled else "OFF",
            cfg.trend_ema_fast,
            cfg.trend_ema_slow,
            cfg.trend_rsi_period,
            cfg.trend_rsi_min,
            cfg.trend_rsi_max,
            f">={cfg.trend_vol_ratio:g}x" if cfg.trend_vol_ratio > 0 else "OFF",
            cfg.scanner_stop_on_buy,
            poll_sec,
        )

        ticks = 0
        last_symbol: str | None = None
        last_snapshot: TrendSnapshot | None = None
        last_wait_log_by_sym: dict[str, tuple[str, int, str]] = {}

        try:
            while max_ticks is None or ticks < max_ticks:
                if stop_event and stop_event.is_set():
                    return self._finish_stopped(ticks, last_symbol, last_snapshot)

                ticks += 1
                candidates: list[tuple[float, int, str, TrendSnapshot, int | None]] = []
                for idx, sym in enumerate(symbols):
                    if stop_event and stop_event.is_set():
                        return self._finish_stopped(ticks, last_symbol, last_snapshot)

                    helper = tf_helpers[sym]
                    try:
                        closes, volumes, last_ts = helper._fetch_candles(cfg.trend_timeframe, candle_limit)
                    except Exception as exc:
                        log.warning(
                            "Quét [%s] lấy nến %s lỗi tạm thời (tiếp tục đồng khác): %s",
                            sym,
                            cfg.trend_timeframe,
                            exc,
                        )
                        continue

                    if len(closes) < min_candles:
                        log.warning(
                            "Chưa đủ nến đóng cho %s %s (%d/%d), bỏ qua lượt này",
                            sym,
                            cfg.trend_timeframe,
                            len(closes),
                            min_candles,
                        )
                        continue

                    skip_ts = skip_map.get(sym)
                    if skip_ts is not None and last_ts is not None and last_ts <= skip_ts:
                        wait_key = (sym, last_ts, "same_candle")
                        if last_wait_log_by_sym.get(sym) != wait_key:
                            last_wait_log_by_sym[sym] = wait_key
                            log.info(
                                "Quét [%s %s] (lượt %d) | bỏ qua trùng cây nến vừa giao dịch (ts=%d), chờ nến mới",
                                sym,
                                cfg.trend_timeframe,
                                ticks,
                                last_ts,
                            )
                        continue

                    htf_closes: list[float] | None = None
                    if htf_enabled:
                        try:
                            htf_closes = helper._fetch_htf_closes(cfg.trend_htf_bar, candle_limit)
                        except Exception as exc:
                            log.warning(
                                "Quét [%s] lấy nến khung lớn %s lỗi tạm thời (tiếp tục đồng khác): %s",
                                sym,
                                cfg.trend_htf_bar,
                                exc,
                            )
                            continue

                        if len(htf_closes) < cfg.trend_ema_slow:
                            log.warning(
                                "Chưa đủ nến đóng cho khung lớn %s %s (%d/%d), bỏ qua lượt này",
                                sym,
                                cfg.trend_htf_bar,
                                len(htf_closes),
                                cfg.trend_ema_slow,
                            )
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
                    last_symbol = sym
                    last_snapshot = snap

                    if snap.passed:
                        score = score_candidate(snap, closes)
                        candidates.append((score, idx, sym, snap, last_ts))
                        continue

                    wait_key = (sym, last_ts, snap.reason) if last_ts is not None else None
                    if wait_key is None or last_wait_log_by_sym.get(sym) != wait_key:
                        if wait_key is not None:
                            last_wait_log_by_sym[sym] = wait_key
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
                            "Quét [%s %s] (lượt %d) | close=%s | EMA%d=%s EMA%d=%s | RSI%d=%.1f%s | %s",
                            sym,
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

                if stop_event and stop_event.is_set():
                    return self._finish_stopped(ticks, last_symbol, last_snapshot)

                if candidates:
                    candidates.sort(key=lambda item: (-item[0], item[1]))
                    best_score, _, best_sym, best_snap, best_ts = candidates[0]
                    if len(candidates) > 1:
                        ranking_summary = ", ".join(
                            f"{cand_sym}={cand_score:.2f}" for cand_score, _, cand_sym, _, _ in candidates
                        )
                        log.info("Scanner candidates ranked | %s -> selected %s", ranking_summary, best_sym)

                    header = (
                        f"🔍 **[{best_sym}]** 🟢 Đạt tín hiệu từ Watchlist! Dừng quét các đồng khác & bắt đầu DCA!"
                        if cfg.scanner_stop_on_buy
                        else f"🔍 **[{best_sym}]** 🟢 Đạt tín hiệu từ Watchlist! Bắt đầu DCA!"
                    )
                    extra_msg = ""
                    if best_snap.htf_close is not None and best_snap.htf_ema_slow is not None:
                        extra_msg += f" | HTF({cfg.trend_htf_bar}): **OK**"
                    if best_snap.vol_ratio is not None:
                        extra_msg += f" | Vol: **{best_snap.vol_ratio:.2f}x**"
                    extra_msg += f" | Điểm: **{best_score:.2f}**"
                    msg = (
                        f"{header}\n"
                        f"Khung: **{cfg.trend_timeframe}** | Giá đóng: **{_fmt_indicator(best_snap.close)}** | "
                        f"EMA{cfg.trend_ema_fast}: **{_fmt_indicator(best_snap.ema_fast)}** > "
                        f"EMA{cfg.trend_ema_slow}: **{_fmt_indicator(best_snap.ema_slow)}** | "
                        f"RSI{cfg.trend_rsi_period}: **{best_snap.rsi:.1f}**{extra_msg}"
                    )
                    log.info(
                        "Scanner matched | %s %s close=%s EMA%d=%s EMA%d=%s RSI%d=%.1f%s score=%.2f",
                        best_sym,
                        cfg.trend_timeframe,
                        _fmt_indicator(best_snap.close),
                        cfg.trend_ema_fast,
                        _fmt_indicator(best_snap.ema_fast),
                        cfg.trend_ema_slow,
                        _fmt_indicator(best_snap.ema_slow),
                        cfg.trend_rsi_period,
                        best_snap.rsi,
                        f" Vol={best_snap.vol_ratio:.2f}x" if best_snap.vol_ratio is not None else "",
                        best_score,
                    )
                    notify(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)
                    return ScanResult(
                        status="matched",
                        symbol=best_sym,
                        snapshot=best_snap,
                        ticks=ticks,
                        score=best_score,
                        bar_ts=best_ts,
                    )

                if poll_sec > 0 and (max_ticks is None or ticks < max_ticks):
                    _wait(stop_event, poll_sec)
        except KeyboardInterrupt:
            return self._finish_stopped(ticks, last_symbol, last_snapshot)

        if stop_event and stop_event.is_set():
            return self._finish_stopped(ticks, last_symbol, last_snapshot)
        return ScanResult(status="max_ticks_reached", symbol=last_symbol, snapshot=last_snapshot, ticks=ticks)
