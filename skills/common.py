import logging
import threading
import time
from collections.abc import Callable
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from typing import Any

from core.config import Config
from core.notifier import notify
from core.okx_client import OKXClient

log = logging.getLogger(__name__)

ALGO_STATE_CHECK_INTERVAL = 10


def _fmt_num(value: float | Decimal, max_decimals: int = 8) -> str:
    d = Decimal(f"{value:.{max_decimals}f}").normalize()
    s = format(d, "f")
    return s if s != "-0" else "0"


def _calc_price(base_price: float, pct: float) -> float:
    return float(Decimal(str(base_price)) * (Decimal(1) + Decimal(str(pct)) / Decimal(100)))


def _wait(stop_event: threading.Event | None, seconds: float) -> None:
    if stop_event:
        stop_event.wait(seconds)
    else:
        time.sleep(seconds)


def parse_decimal(raw: Any) -> Decimal | None:
    if raw is None or raw == "" or isinstance(raw, bool):
        return None
    if not isinstance(raw, (int, float, str, Decimal)):
        return None
    try:
        d = raw if isinstance(raw, Decimal) else Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def round_to_step(val: float | Decimal, step: float | Decimal | str | None) -> Decimal:
    """Round value down (ROUND_DOWN) to the nearest multiple of step using Decimal."""
    d_val = val if isinstance(val, Decimal) else Decimal(str(val))
    if step is None or step == "":
        return d_val
    d_step = parse_decimal(step)
    if d_step is None or d_step <= 0:
        return d_val
    return (d_val / d_step).to_integral_value(rounding=ROUND_DOWN) * d_step


def step_decimals(step: Decimal | None, min_decimals: int = 8) -> int:
    if step is None:
        return min_decimals
    exp = step.normalize().as_tuple().exponent
    return max(min_decimals, -exp if isinstance(exp, int) and exp < 0 else 0)


def fetch_instrument_filters(
    client: OKXClient,
    symbol: str,
    logger: logging.Logger | None = None,
) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
    """Fetch (tickSz, lotSz, minSz) from OKX client with safe fallback to (None, None, None)."""
    active_log = logger or log
    try:
        raw = client.get_instrument_filters(symbol)
    except Exception as exc:
        active_log.warning("Không lấy được tickSz/lotSz/minSz cho %s (dùng mặc định): %s", symbol, exc)
        return None, None, None

    if isinstance(raw, dict):
        raw_tick = raw.get("tickSz")
        raw_lot = raw.get("lotSz")
        raw_min = raw.get("minSz")
    elif isinstance(raw, (tuple, list)):
        raw_tick = raw[0] if len(raw) >= 1 else None
        raw_lot = raw[1] if len(raw) >= 2 else None
        raw_min = raw[2] if len(raw) >= 3 else None
    else:
        return None, None, None

    tick_sz = parse_decimal(raw_tick)
    lot_sz = parse_decimal(raw_lot)
    min_sz = parse_decimal(raw_min)
    if tick_sz is not None and tick_sz <= 0:
        tick_sz = None
    if lot_sz is not None and lot_sz <= 0:
        lot_sz = None
    if min_sz is not None and min_sz <= 0:
        min_sz = None
    return tick_sz, lot_sz, min_sz


def cancel_and_notify_on_stop(
    client: OKXClient,
    cfg: Config,
    algo_id: str,
    notify_fn: Callable[..., bool] = notify,
    logger: logging.Logger | None = None,
) -> None:
    active_log = logger or log
    try:
        client.cancel_algo_order(cfg.symbol, algo_id)
        msg = f"🛑 [{cfg.symbol}] Đã dừng bot & tự động hủy lệnh SL (algoId={algo_id})."
        active_log.info(msg)
    except Exception as exc:
        msg = f"⚠️ [{cfg.symbol}] Đã dừng bot nhưng hủy SL (algoId={algo_id}) lỗi: {exc}"
        active_log.warning(msg)
    notify_fn(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)
