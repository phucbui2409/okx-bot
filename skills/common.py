import logging
import math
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
DEFAULT_USD_VND = 25800.0


def _fmt_num(value: float | Decimal, max_decimals: int = 8) -> str:
    d = Decimal(f"{value:.{max_decimals}f}").normalize()
    s = format(d, "f")
    return s if s != "-0" else "0"


def _fmt_price(value: float | Decimal, max_decimals: int = 8) -> str:
    raw = _fmt_num(value, max_decimals=max_decimals)
    sign = ""
    if raw.startswith("-"):
        sign = "-"
        raw = raw[1:]
    if "." in raw:
        int_part, frac_part = raw.split(".", 1)
        return f"{sign}{int(int_part):,}.{frac_part}"
    return f"{sign}{int(raw):,}"


def extract_algo_id(resp: Any) -> str:
    if isinstance(resp, dict):
        items = resp.get("data")
        if isinstance(items, list) and items and isinstance(items[0], dict):
            raw_id = items[0].get("algoId", "")
            return raw_id.strip() if isinstance(raw_id, str) else ""
    return ""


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


def _cancel_trailing_on_stop(
    client: OKXClient,
    cfg: Config,
    trailing_algo_id: str,
    notify_fn: Callable[..., bool],
    logger: logging.Logger,
) -> None:
    try:
        client.cancel_algo_order(cfg.symbol, trailing_algo_id)
        msg = f"🛑 **[{cfg.symbol}]** Đã dừng bot & hủy lệnh Trailing Stop (algoId={trailing_algo_id})."
        logger.info(msg)
    except Exception as exc:
        msg = f"⚠️ **[{cfg.symbol}]** Đã dừng bot nhưng hủy Trailing Stop (algoId={trailing_algo_id}) lỗi: {exc}"
        logger.warning(msg)
    notify_fn(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)


def watch_trailing_and_notify(
    client: OKXClient,
    cfg: Config,
    trailing_algo_id: str,
    sell_size_str: str,
    entry_price: float,
    stop_event: threading.Event | None = None,
    max_ticks: int | None = None,
    usd_vnd: float = DEFAULT_USD_VND,
    notify_fn: Callable[..., bool] | None = None,
    logger: logging.Logger | None = None,
) -> str:
    """Poll a Trailing Stop algo order until filled/ended/stopped and notify Discord with PnL."""
    if not isinstance(trailing_algo_id, str) or not trailing_algo_id.strip():
        return "untracked"

    send_notify = notify_fn or notify
    active_log = logger or log
    sell_size_dec = parse_decimal(sell_size_str)
    entry_dec = parse_decimal(entry_price)
    usd_vnd_dec = parse_decimal(usd_vnd)

    ticks = 0
    try:
        while max_ticks is None or ticks < max_ticks:
            if stop_event and stop_event.is_set():
                _cancel_trailing_on_stop(client, cfg, trailing_algo_id, send_notify, active_log)
                return "stopped"

            ticks += 1
            try:
                state = client.get_algo_order_state(trailing_algo_id)
            except Exception as exc:
                active_log.warning("Kiểm tra trạng thái Trailing Stop lỗi tạm thời (sẽ thử lại): %s", exc)
                _wait(stop_event, cfg.poll_interval_sec)
                continue

            if not isinstance(state, str):
                active_log.debug(
                    "Bỏ qua theo dõi Trailing Stop (algoId=%s): get_algo_order_state không trả về chuỗi.",
                    trailing_algo_id,
                )
                return "untracked"

            if state == "effective":
                sell_price_dec: Decimal | None = None
                try:
                    raw_px = client.get_last_price(cfg.symbol)
                    if isinstance(raw_px, (int, float)) and not isinstance(raw_px, bool) and math.isfinite(raw_px) and raw_px > 0:
                        sell_price_dec = parse_decimal(raw_px)
                except Exception as exc:
                    active_log.warning("Lấy giá bán Trailing Stop lỗi (vẫn gửi thông báo): %s", exc)

                if (
                    sell_price_dec is not None
                    and sell_size_dec is not None
                    and sell_size_dec > 0
                    and entry_dec is not None
                    and usd_vnd_dec is not None
                ):
                    proceeds_usd = sell_price_dec * sell_size_dec
                    proceeds_vnd = proceeds_usd * usd_vnd_dec
                    pnl_usd = (sell_price_dec - entry_dec) * sell_size_dec
                    pnl_vnd = pnl_usd * usd_vnd_dec
                    dot = "🟢" if pnl_usd >= 0 else "🔴"
                    sign = "+" if pnl_usd >= 0 else "-"
                    msg = (
                        f"✅ **[{cfg.symbol}]** Đã bán Trailing Stop!\n"
                        f"Giá bán: **{_fmt_price(sell_price_dec)} USDT** | "
                        f"Thu về: **{proceeds_usd:,.2f} USDT** (~**{proceeds_vnd:,.0f} đ**)\n"
                        f"Lời/Lỗ: {dot} **{sign}${abs(pnl_usd):,.2f}** (**{sign}{abs(pnl_vnd):,.0f} đ**)"
                    )
                else:
                    msg = f"✅ **[{cfg.symbol}]** Đã bán Trailing Stop! (algoId={trailing_algo_id})"

                active_log.info(msg)
                send_notify(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)
                return "trailing_filled"

            if state in ("canceled", "order_failed"):
                msg = (
                    f"🛑 **[{cfg.symbol}]** Lệnh Trailing Stop đã kết thúc "
                    f"(trạng thái={state}, algoId={trailing_algo_id})."
                )
                active_log.info(msg)
                send_notify(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)
                return f"trailing_{state}"

            _wait(stop_event, cfg.poll_interval_sec)
    except KeyboardInterrupt:
        _cancel_trailing_on_stop(client, cfg, trailing_algo_id, send_notify, active_log)
        return "stopped"

    return "max_ticks_reached"
