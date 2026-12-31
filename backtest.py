import argparse
from collections import Counter
from dataclasses import dataclass
import math
import sys
from typing import Sequence

import httpx

from core.config import (
    DEFAULT_ACTIVE_SKILL,
    DEFAULT_CALLBACK_PCT,
    DEFAULT_SL_STEPS,
    DEFAULT_TRIGGER_PCT,
)
from skills.step_trailing import SLStep, parse_sl_steps

OKX_PUBLIC_BASE_URL = "https://www.okx.com"
OKX_CANDLES_PATH = "/api/v5/market/candles"
MAX_CANDLES_PER_REQUEST = 300
DEFAULT_FEE_PCT = 0.10


@dataclass(frozen=True, slots=True)
class Candle:
    ts: int
    open: float
    high: float
    low: float
    close: float


@dataclass(frozen=True, slots=True)
class BacktestParams:
    skill: str = DEFAULT_ACTIVE_SKILL
    sl_pct: float = 1.0
    sl_steps: str = DEFAULT_SL_STEPS
    partial_pct: float = 50.0
    trigger_pct: float = DEFAULT_TRIGGER_PCT
    callback_pct: float = DEFAULT_CALLBACK_PCT
    fee_pct: float = DEFAULT_FEE_PCT


@dataclass(frozen=True, slots=True)
class TradeResult:
    entry_idx: int
    exit_idx: int
    entry_price: float
    exit_price: float
    reason: str
    net_return_ratio: float
    net_pnl_pct: float


@dataclass(frozen=True, slots=True)
class BacktestReport:
    symbol: str
    bar: str
    skill: str
    candles_count: int
    fee_pct: float
    trades: list[TradeResult]
    total_trades: int
    wins: int
    losses: int
    win_rate: float
    net_pnl_pct: float
    max_drawdown_pct: float


def parse_okx_candles(rows: Sequence[Sequence[str | int | float]]) -> list[Candle]:
    """Parse OKX candle rows [ts, o, h, l, c, ...] into ascending chronological Candles."""
    by_ts: dict[int, Candle] = {}
    for row in rows:
        if len(row) < 5:
            continue
        ts = int(row[0])
        o = float(row[1])
        h = float(row[2])
        l = float(row[3])
        c = float(row[4])
        if not all(math.isfinite(v) and v > 0 for v in (o, h, l, c)):
            continue
        by_ts[ts] = Candle(ts=ts, open=o, high=h, low=l, close=c)
    return [by_ts[k] for k in sorted(by_ts)]


def fetch_candles(
    symbol: str,
    bar: str = "15m",
    limit: int = 300,
    client: httpx.Client | None = None,
) -> list[Candle]:
    """Fetch historical OHLC candles from OKX public API (no API key required)."""
    if limit <= 0:
        raise ValueError("limit phải > 0")
    inst_id = symbol.strip().upper()
    if not inst_id:
        raise ValueError("symbol không được để trống")

    owns_client = client is None
    http = client or httpx.Client(base_url=OKX_PUBLIC_BASE_URL, timeout=10.0)
    collected: dict[int, Candle] = {}
    after_ts: str | None = None

    try:
        while len(collected) < limit:
            batch_size = min(MAX_CANDLES_PER_REQUEST, limit - len(collected))
            params: dict[str, str] = {
                "instId": inst_id,
                "bar": bar,
                "limit": str(batch_size),
            }
            if after_ts is not None:
                params["after"] = after_ts

            resp = http.get(OKX_CANDLES_PATH, params=params)
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict) or str(payload.get("code", "")) != "0":
                msg = payload.get("msg", "") if isinstance(payload, dict) else str(payload)
                code = payload.get("code", "") if isinstance(payload, dict) else ""
                raise RuntimeError(f"OKX candles API lỗi (code={code}): {msg}")

            rows = payload.get("data") or []
            if not rows:
                break

            batch = parse_okx_candles(rows)
            if not batch:
                break

            before_count = len(collected)
            for candle in batch:
                collected[candle.ts] = candle
            if len(collected) == before_count:
                break

            oldest_ts = batch[0].ts
            after_ts = str(oldest_ts)
            if len(rows) < batch_size:
                break
    finally:
        if owns_client:
            http.close()

    ordered = [collected[k] for k in sorted(collected)]
    return ordered[-limit:]


def validate_params(params: BacktestParams) -> list[SLStep]:
    if params.skill not in ("step_trailing", "partial_tp_trailing"):
        raise ValueError(f"Skill không hợp lệ: {params.skill} (chọn step_trailing hoặc partial_tp_trailing)")

    numeric_fields = (
        params.sl_pct,
        params.partial_pct,
        params.trigger_pct,
        params.callback_pct,
        params.fee_pct,
    )
    if not all(math.isfinite(v) for v in numeric_fields):
        raise ValueError("Các tham số số phải là giá trị hữu hạn hợp lệ")
    if not (0 < params.sl_pct < 100):
        raise ValueError("sl_pct phải nằm trong khoảng (0, 100)")
    if not (0 <= params.fee_pct < 10):
        raise ValueError("fee_pct phải nằm trong khoảng [0, 10)")

    if params.skill == "step_trailing":
        steps = parse_sl_steps(params.sl_steps, params.sl_pct)
        if not steps:
            raise ValueError(f"sl_steps không được để trống cho step_trailing (vd: {DEFAULT_SL_STEPS})")
        if params.trigger_pct < 0:
            raise ValueError("trigger_pct phải >= 0")
        if params.trigger_pct > 0 and not (0 < params.callback_pct < 100):
            raise ValueError("callback_pct phải nằm trong khoảng (0, 100)")
        return steps

    if params.trigger_pct <= 0:
        raise ValueError("trigger_pct phải > 0 cho partial_tp_trailing")
    if not (0 < params.partial_pct < 100):
        raise ValueError("partial_pct phải nằm trong khoảng (0, 100)")
    if not (0 < params.callback_pct < 100):
        raise ValueError("callback_pct phải nằm trong khoảng (0, 100)")
    return []


def _net_return_ratio(entry_price: float, effective_exit_price: float, fee_pct: float) -> float:
    fee_factor = 1.0 - (fee_pct / 100.0)
    return (effective_exit_price / entry_price) * (fee_factor * fee_factor)


def _make_trade(
    entry_idx: int,
    exit_idx: int,
    entry_price: float,
    exit_price: float,
    reason: str,
    fee_pct: float,
) -> TradeResult:
    ratio = _net_return_ratio(entry_price, exit_price, fee_pct)
    return TradeResult(
        entry_idx=entry_idx,
        exit_idx=exit_idx,
        entry_price=entry_price,
        exit_price=exit_price,
        reason=reason,
        net_return_ratio=ratio,
        net_pnl_pct=(ratio - 1.0) * 100.0,
    )


def _simulate_step_trailing_trade(
    candles: Sequence[Candle],
    entry_idx: int,
    params: BacktestParams,
    steps: Sequence[SLStep],
) -> TradeResult:
    entry_price = candles[entry_idx].open
    current_sl = entry_price * (1.0 - params.sl_pct / 100.0)
    step_targets = [
        (entry_price * (1.0 + s.gain_pct / 100.0), entry_price * (1.0 + s.sl_pct / 100.0))
        for s in steps
    ]
    trigger_price = entry_price * (1.0 + params.trigger_pct / 100.0) if params.trigger_pct > 0 else None
    callback_mult = 1.0 - params.callback_pct / 100.0

    step_idx = -1
    trailing_active = False
    peak_price = entry_price

    for idx in range(entry_idx, len(candles)):
        c = candles[idx]
        if not trailing_active:
            if c.low <= current_sl:
                exit_px = min(c.open, current_sl)
                reason = "step_sl" if step_idx >= 0 else "sl"
                return _make_trade(entry_idx, idx, entry_price, exit_px, reason, params.fee_pct)

            if trigger_price is not None and c.high >= trigger_price:
                trailing_active = True
                peak_price = c.high
                trail_stop = peak_price * callback_mult
                if c.close <= trail_stop:
                    return _make_trade(entry_idx, idx, entry_price, trail_stop, "trailing", params.fee_pct)
                continue

            target_idx = step_idx
            for s_idx in range(step_idx + 1, len(step_targets)):
                if c.high >= step_targets[s_idx][0]:
                    target_idx = s_idx
                else:
                    break
            if target_idx > step_idx:
                step_idx = target_idx
                current_sl = max(current_sl, step_targets[step_idx][1])
                if c.close <= current_sl:
                    return _make_trade(entry_idx, idx, entry_price, current_sl, "step_sl", params.fee_pct)
        else:
            prev_trail_stop = peak_price * callback_mult
            if c.low <= prev_trail_stop:
                exit_px = min(c.open, prev_trail_stop)
                return _make_trade(entry_idx, idx, entry_price, exit_px, "trailing", params.fee_pct)
            if c.high > peak_price:
                peak_price = c.high
            trail_stop = peak_price * callback_mult
            if c.close <= trail_stop:
                return _make_trade(entry_idx, idx, entry_price, trail_stop, "trailing", params.fee_pct)

    last_idx = len(candles) - 1
    return _make_trade(entry_idx, last_idx, entry_price, candles[last_idx].close, "eod", params.fee_pct)


def _simulate_partial_tp_trade(
    candles: Sequence[Candle],
    entry_idx: int,
    params: BacktestParams,
) -> TradeResult:
    entry_price = candles[entry_idx].open
    sl_price = entry_price * (1.0 - params.sl_pct / 100.0)
    trigger_price = entry_price * (1.0 + params.trigger_pct / 100.0)
    callback_mult = 1.0 - params.callback_pct / 100.0
    w_partial = params.partial_pct / 100.0
    w_remain = 1.0 - w_partial

    partial_taken = False
    partial_exit_price = 0.0
    peak_price = entry_price

    for idx in range(entry_idx, len(candles)):
        c = candles[idx]
        if not partial_taken:
            if c.low <= sl_price:
                exit_px = min(c.open, sl_price)
                return _make_trade(entry_idx, idx, entry_price, exit_px, "sl", params.fee_pct)

            if c.high >= trigger_price:
                partial_taken = True
                partial_exit_price = max(c.open, trigger_price)
                peak_price = c.high
                trail_stop = peak_price * callback_mult
                if c.close <= trail_stop:
                    blended = w_partial * partial_exit_price + w_remain * trail_stop
                    return _make_trade(entry_idx, idx, entry_price, blended, "partial_tp_trailing", params.fee_pct)
        else:
            prev_trail_stop = peak_price * callback_mult
            if c.low <= prev_trail_stop:
                remain_exit = min(c.open, prev_trail_stop)
                blended = w_partial * partial_exit_price + w_remain * remain_exit
                return _make_trade(entry_idx, idx, entry_price, blended, "partial_tp_trailing", params.fee_pct)
            if c.high > peak_price:
                peak_price = c.high
            trail_stop = peak_price * callback_mult
            if c.close <= trail_stop:
                blended = w_partial * partial_exit_price + w_remain * trail_stop
                return _make_trade(entry_idx, idx, entry_price, blended, "partial_tp_trailing", params.fee_pct)

    last_idx = len(candles) - 1
    last_close = candles[last_idx].close
    if partial_taken:
        blended = w_partial * partial_exit_price + w_remain * last_close
        return _make_trade(entry_idx, last_idx, entry_price, blended, "partial_tp_eod", params.fee_pct)
    return _make_trade(entry_idx, last_idx, entry_price, last_close, "eod", params.fee_pct)


def run_backtest(
    candles: Sequence[Candle],
    params: BacktestParams,
    symbol: str = "",
    bar: str = "",
) -> BacktestReport:
    steps = validate_params(params)
    trades: list[TradeResult] = []

    idx = 0
    total_candles = len(candles)
    while idx < total_candles:
        if params.skill == "step_trailing":
            trade = _simulate_step_trailing_trade(candles, idx, params, steps)
        else:
            trade = _simulate_partial_tp_trade(candles, idx, params)
        trades.append(trade)
        idx = trade.exit_idx + 1

    equity = 1.0
    peak_equity = 1.0
    max_drawdown_pct = 0.0
    wins = 0
    for trade in trades:
        if trade.net_pnl_pct > 0:
            wins += 1
        equity *= trade.net_return_ratio
        if equity > peak_equity:
            peak_equity = equity
        if peak_equity > 0:
            dd_pct = (peak_equity - equity) / peak_equity * 100.0
            if dd_pct > max_drawdown_pct:
                max_drawdown_pct = dd_pct

    total_trades = len(trades)
    losses = total_trades - wins
    win_rate = (wins / total_trades * 100.0) if total_trades > 0 else 0.0
    net_pnl_pct = (equity - 1.0) * 100.0

    return BacktestReport(
        symbol=symbol,
        bar=bar,
        skill=params.skill,
        candles_count=total_candles,
        fee_pct=params.fee_pct,
        trades=trades,
        total_trades=total_trades,
        wins=wins,
        losses=losses,
        win_rate=win_rate,
        net_pnl_pct=net_pnl_pct,
        max_drawdown_pct=max_drawdown_pct,
    )


def format_report(report: BacktestReport) -> str:
    reason_counts = Counter(t.reason for t in report.trades)
    breakdown = ", ".join(f"{k}={v}" for k, v in sorted(reason_counts.items())) if reason_counts else "không có"
    pnl_sign = "+" if report.net_pnl_pct >= 0 else ""
    lines = [
        f"=== OKX Backtest | {report.symbol or 'CUSTOM'} ({report.bar or '-'}) | skill={report.skill} ===",
        f"Nến: {report.candles_count} | Phí Spot mỗi chiều: {report.fee_pct:.2f}% (2 chiều ~{report.fee_pct * 2:.2f}%)",
        f"Số lệnh mô phỏng : {report.total_trades} (Thắng: {report.wins} | Thua: {report.losses})",
        f"Tỷ lệ thắng      : {report.win_rate:.2f}%",
        f"Tổng lãi/lỗ ròng : {pnl_sign}{report.net_pnl_pct:.2f}%",
        f"Sụt giảm tối đa  : -{report.max_drawdown_pct:.2f}%",
        f"Lý do thoát lệnh : {breakdown}",
    ]
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Backtest độc lập cho OKX Bot (step_trailing & partial_tp_trailing, dùng OKX public API).",
    )
    parser.add_argument("--symbol", default="BTC-USDT", help="Cặp giao dịch Spot (mặc định: BTC-USDT)")
    parser.add_argument("--bar", default="15m", help="Khung nến OKX (vd: 1m, 5m, 15m, 1H, 4H, 1D)")
    parser.add_argument("--limit", type=int, default=300, help="Số nến lịch sử cần lấy (mặc định: 300)")
    parser.add_argument(
        "--skill",
        choices=("step_trailing", "partial_tp_trailing"),
        default=DEFAULT_ACTIVE_SKILL,
        help=f"Chiến lược mô phỏng (mặc định: {DEFAULT_ACTIVE_SKILL})",
    )
    parser.add_argument("--sl-pct", type=float, default=1.0, help="Cắt lỗ ban đầu SL %% (mặc định: 1.0)")
    parser.add_argument(
        "--sl-steps",
        default=DEFAULT_SL_STEPS,
        help=f"Bậc dời SL cho step_trailing (mặc định: {DEFAULT_SL_STEPS})",
    )
    parser.add_argument(
        "--partial-pct",
        type=float,
        default=50.0,
        help="Tỷ lệ chốt lời trước %% cho partial_tp_trailing (mặc định: 50.0)",
    )
    parser.add_argument(
        "--trigger-pct",
        type=float,
        default=DEFAULT_TRIGGER_PCT,
        help=f"Ngưỡng kích hoạt %% (mặc định: {DEFAULT_TRIGGER_PCT}; đặt 0 cho step_trailing thuần)",
    )
    parser.add_argument(
        "--callback-pct",
        type=float,
        default=DEFAULT_CALLBACK_PCT,
        help=f"Độ hồi bán Trailing %% (mặc định: {DEFAULT_CALLBACK_PCT})",
    )
    parser.add_argument(
        "--fee-pct",
        type=float,
        default=DEFAULT_FEE_PCT,
        help=f"Phí giao dịch Spot %% mỗi chiều (mặc định: {DEFAULT_FEE_PCT})",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    args = build_parser().parse_args(argv)
    params = BacktestParams(
        skill=args.skill,
        sl_pct=args.sl_pct,
        sl_steps=args.sl_steps,
        partial_pct=args.partial_pct,
        trigger_pct=args.trigger_pct,
        callback_pct=args.callback_pct,
        fee_pct=args.fee_pct,
    )
    validate_params(params)
    candles = fetch_candles(args.symbol, bar=args.bar, limit=args.limit)
    report = run_backtest(candles, params, symbol=args.symbol.strip().upper(), bar=args.bar)
    print(format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
