import logging
import math
import threading
from decimal import Decimal
from typing import Any

from core.config import Config
from core.notifier import notify
from core.okx_client import OKXClient
from core.state import clear_state, save_state
from core.trade_journal import record_trade
from skills.common import (
    ALGO_STATE_CHECK_INTERVAL,
    DEFAULT_SPOT_FEE_PCT,
    DEFAULT_USD_VND,
    _calc_price,
    _extract_positive_decimal,
    _fmt_num,
    _resolve_sell_fee_usd,
    _to_fee_rate,
    _unwrap_dict,
    _wait,
    cancel_and_notify_on_stop,
    extract_algo_id,
    fetch_instrument_filters,
    notify_algo_filled,
    parse_decimal,
    round_to_step,
    step_decimals,
    watch_trailing_and_notify,
)

log = logging.getLogger(__name__)


class PartialTPTrailingSkill:
    """Place fixed SL; at +TRIGGER_PCT%, cancel SL, market-sell PARTIAL_PCT%, and trail the rest."""

    name = "partial_tp_trailing"

    def __init__(self, client: OKXClient, cfg: Config) -> None:
        self.client = client
        self.cfg = cfg

    def _persist_state(self, **fields: object) -> None:
        payload = {"skill": self.name, "symbol": self.cfg.symbol, **fields}
        try:
            save_state(payload)
        except Exception as exc:
            log.warning("Lưu state thất bại (bỏ qua): %s", exc)

    def _clear_state(self) -> None:
        try:
            clear_state()
        except Exception as exc:
            log.warning("Xóa state thất bại (bỏ qua): %s", exc)

    def _record_partial_tp_trade(self, sell_resp: Any, sell_size_str: str, fallback_price: float) -> None:
        cfg = self.cfg
        sell_item = _unwrap_dict(sell_resp)
        ord_id = ""
        if sell_item:
            raw_ord_id = sell_item.get("ordId")
            if isinstance(raw_ord_id, str) and raw_ord_id.strip():
                ord_id = raw_ord_id.strip()

        order_info: dict[str, Any] | None = None
        if ord_id:
            get_order_fn = getattr(self.client, "get_order", None)
            if callable(get_order_fn):
                try:
                    order_info = _unwrap_dict(get_order_fn(cfg.symbol, ord_id))
                except Exception as exc:
                    log.warning("Đọc chi tiết fill lệnh chốt lời %s lỗi (dùng fallback): %s", ord_id, exc)

        sell_price_dec = (
            _extract_positive_decimal(order_info, "avgPx", "fillPx")
            or _extract_positive_decimal(sell_item, "avgPx", "fillPx")
            or parse_decimal(fallback_price)
        )
        actual_size_dec = (
            _extract_positive_decimal(order_info, "accFillSz")
            or _extract_positive_decimal(sell_item, "accFillSz")
        )
        qty_dec = actual_size_dec if actual_size_dec is not None else parse_decimal(sell_size_str)
        entry_dec = parse_decimal(cfg.entry_price)
        usd_vnd_dec = parse_decimal(DEFAULT_USD_VND)

        if (
            sell_price_dec is None
            or sell_price_dec <= 0
            or qty_dec is None
            or qty_dec <= 0
            or entry_dec is None
            or usd_vnd_dec is None
        ):
            return

        cost_usd = entry_dec * qty_dec
        gross_proceeds_usd = sell_price_dec * qty_dec
        actual_sell_fee = _resolve_sell_fee_usd(order_info, cfg.symbol, sell_price_dec)
        if actual_sell_fee is None:
            actual_sell_fee = _resolve_sell_fee_usd(sell_item, cfg.symbol, sell_price_dec)
        sell_fee_rate = _to_fee_rate(DEFAULT_SPOT_FEE_PCT)
        buy_fee_rate = _to_fee_rate(0.0 if getattr(cfg, "dca_enabled", False) else DEFAULT_SPOT_FEE_PCT)
        sell_fee_usd = actual_sell_fee if actual_sell_fee is not None else gross_proceeds_usd * sell_fee_rate
        buy_fee_usd = cost_usd * buy_fee_rate
        total_fee_usd = buy_fee_usd + sell_fee_usd

        proceeds_usd = gross_proceeds_usd - sell_fee_usd
        pnl_usd = (gross_proceeds_usd - cost_usd) - total_fee_usd
        pnl_vnd = pnl_usd * usd_vnd_dec

        try:
            record_trade(
                {
                    "symbol": cfg.symbol,
                    "skill": self.name,
                    "label": f"Partial TP ({_fmt_num(cfg.partial_pct)}%)",
                    "algo_id": ord_id,
                    "entry_price": float(entry_dec),
                    "sell_price": float(sell_price_dec),
                    "size": float(qty_dec),
                    "proceeds_usd": float(proceeds_usd),
                    "fee_usd": float(total_fee_usd),
                    "pnl_usd": float(pnl_usd),
                    "pnl_vnd": float(pnl_vnd),
                    "demo": bool(getattr(cfg, "demo", True)),
                }
            )
        except Exception as exc:
            log.warning("Ghi nhật ký giao dịch chốt lời 1 phần lỗi (bỏ qua): %s", exc)

    def validate(self) -> tuple[Decimal, Decimal, Decimal]:
        cfg = self.cfg
        numeric_fields = (
            cfg.entry_price,
            cfg.size_base,
            cfg.sl_pct,
            cfg.trigger_pct,
            cfg.callback_pct,
            cfg.partial_pct,
            cfg.poll_interval_sec,
        )
        if not all(math.isfinite(v) for v in numeric_fields):
            raise ValueError("Các tham số số phải là giá trị hữu hạn hợp lệ")
        if cfg.entry_price <= 0 or cfg.size_base <= 0:
            raise ValueError("ENTRY_PRICE và SIZE_BASE phải > 0")
        if not (0 < cfg.sl_pct < 100):
            raise ValueError("SL_PCT phải nằm trong khoảng (0, 100)")
        if cfg.trigger_pct <= 0:
            raise ValueError("TRIGGER_PCT phải > 0")
        if not (0 < cfg.callback_pct < 100):
            raise ValueError("CALLBACK_PCT phải nằm trong khoảng (0, 100)")
        if _fmt_num(cfg.callback_pct / 100.0, max_decimals=4) == "0":
            raise ValueError("CALLBACK_PCT quá nhỏ (callbackRatio sau quy đổi = 0, tối thiểu >= 0.01%)")
        if not (0 < cfg.partial_pct < 100):
            raise ValueError("PARTIAL_PCT phải nằm trong khoảng (0, 100)")
        if cfg.poll_interval_sec < 0:
            raise ValueError("POLL_INTERVAL_SEC phải >= 0")

        total_sz = Decimal(str(cfg.size_base))
        partial_sz = (total_sz * Decimal(str(cfg.partial_pct)) / Decimal(100)).quantize(Decimal("0.00000001"))
        remain_sz = total_sz - partial_sz
        if partial_sz <= 0 or remain_sz <= 0:
            raise ValueError("Số lượng chia chốt lời và phần còn lại đều phải > 0")
        return total_sz, partial_sz, remain_sz

    def _validate(self) -> tuple[Decimal, Decimal, Decimal]:
        return self.validate()

    def _restore_sl(self, sz_str: str, sl_str: str, prefix: str) -> None:
        cfg = self.cfg
        alert = prefix
        try:
            fallback_resp = self.client.place_stop_loss(cfg.symbol, sz_str, sl_str)
            fallback_id = fallback_resp["data"][0]["algoId"]
            self._persist_state(
                status="sl_restored",
                order_type="stop_loss",
                algo_id=fallback_id,
                entry_price=cfg.entry_price,
                size=sz_str,
                sl_price=sl_str,
            )
            alert += f" | Đã đặt lại SL cho {sz_str} (algoId={fallback_id})."
        except Exception as sl_exc:
            alert += f" | Đặt lại SL cũng LỖI: {sl_exc} — VỊ THẾ ({sz_str}) ĐANG KHÔNG CÓ SL!"
        log.error(alert)
        notify(cfg.discord_webhook_url, alert, bell_enabled=cfg.bell_enabled)

    def run(
        self,
        max_ticks: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> str:
        total_sz, partial_sz, remain_sz = self.validate()
        cfg = self.cfg

        tick_sz, lot_sz, min_sz = fetch_instrument_filters(self.client, cfg.symbol, logger=log)
        px_decimals = step_decimals(tick_sz)
        sz_decimals = step_decimals(lot_sz)

        if lot_sz is not None:
            total_sz = round_to_step(total_sz, lot_sz)
            partial_sz = round_to_step(total_sz * Decimal(str(cfg.partial_pct)) / Decimal(100), lot_sz)
            remain_sz = round_to_step(total_sz - partial_sz, lot_sz)
            if total_sz <= 0 or partial_sz <= 0 or remain_sz <= 0:
                raise ValueError("Số lượng chia chốt lời và phần còn lại sau khi làm tròn theo lotSz phải > 0")

        if min_sz is not None:
            if total_sz < min_sz:
                raise ValueError(
                    f"Tổng số lượng đặt SL ({_fmt_num(total_sz, max_decimals=sz_decimals)}) nhỏ hơn mức tối thiểu "
                    f"minSz của sàn ({_fmt_num(min_sz)}) cho {cfg.symbol}"
                )
            if partial_sz < min_sz or remain_sz < min_sz:
                raise ValueError(
                    f"Số lượng chốt lời ({_fmt_num(partial_sz, max_decimals=sz_decimals)}) hoặc phần Trailing còn lại "
                    f"({_fmt_num(remain_sz, max_decimals=sz_decimals)}) nhỏ hơn mức tối thiểu minSz của sàn "
                    f"({_fmt_num(min_sz)}) cho {cfg.symbol}"
                )

        sl_price_dec = round_to_step(_calc_price(cfg.entry_price, -cfg.sl_pct), tick_sz)
        if sl_price_dec <= 0:
            raise ValueError("Giá SL sau khi làm tròn theo tickSz phải > 0")
        sl_price = float(sl_price_dec)
        sl_str = _fmt_num(sl_price_dec, max_decimals=px_decimals)
        trigger_price = _calc_price(cfg.entry_price, cfg.trigger_pct)

        sz_total = _fmt_num(total_sz, max_decimals=sz_decimals)
        sz_partial = _fmt_num(partial_sz, max_decimals=sz_decimals)
        sz_remain = _fmt_num(remain_sz, max_decimals=sz_decimals)
        callback_ratio = _fmt_num(cfg.callback_pct / 100.0, max_decimals=4)

        log.info(
            "Start %s | %s entry=%s sl=%s trigger=%s partial=%s%% (%s/%s) callback=%s%%",
            self.name,
            cfg.symbol,
            _fmt_num(cfg.entry_price),
            sl_str,
            _fmt_num(trigger_price),
            _fmt_num(cfg.partial_pct),
            sz_partial,
            sz_remain,
            _fmt_num(cfg.callback_pct),
        )

        sl_resp = self.client.place_stop_loss(cfg.symbol, sz_total, sl_str)
        algo_id = sl_resp["data"][0]["algoId"]
        self._persist_state(
            status="sl_active",
            order_type="stop_loss",
            algo_id=algo_id,
            entry_price=cfg.entry_price,
            size=sz_total,
            sl_price=sl_str,
        )
        log.info("SL placed | algoId=%s triggerPx=%s sz=%s", algo_id, sl_str, sz_total)
        notify(
            cfg.discord_webhook_url,
            f"📌 [{cfg.symbol}] Đã đặt lệnh Stop-Loss!\n"
            f"Giá kích hoạt SL: {sl_str} | Số lượng: {sz_total} | algoId: {algo_id}",
            bell_enabled=cfg.bell_enabled,
        )

        ticks = 0
        try:
            while max_ticks is None or ticks < max_ticks:
                if stop_event and stop_event.is_set():
                    cancel_and_notify_on_stop(self.client, cfg, algo_id, notify_fn=notify, logger=log)
                    self._clear_state()
                    return "stopped"

                ticks += 1
                try:
                    last_price = self.client.get_last_price(cfg.symbol)
                except Exception as exc:
                    log.warning("Lấy giá lỗi tạm thời (sẽ thử lại): %s", exc)
                    _wait(stop_event, cfg.poll_interval_sec)
                    continue

                if not math.isfinite(last_price) or last_price <= 0:
                    log.warning("Giá nhận về không hợp lệ (%s), sẽ thử lại", last_price)
                    _wait(stop_event, cfg.poll_interval_sec)
                    continue

                if last_price <= sl_price or ticks % ALGO_STATE_CHECK_INTERVAL == 0:
                    try:
                        state = self.client.get_algo_order_state(algo_id)
                    except Exception as exc:
                        log.warning("Kiểm tra trạng thái SL lỗi tạm thời: %s", exc)
                        state = ""
                    if state == "effective":
                        notify_algo_filled(
                            self.client,
                            cfg,
                            algo_id,
                            sz_total,
                            cfg.entry_price,
                            label="Stop-Loss",
                            notify_fn=notify,
                            logger=log,
                        )
                        self._clear_state()
                        return "sl_filled"
                    if state in ("canceled", "order_failed"):
                        msg = (
                            f"🛑 **[{cfg.symbol}]** Lệnh SL đã kết thúc (trạng thái={state}) "
                            f"tại giá ~{_fmt_num(last_price)}! Bot tự dừng."
                        )
                        log.info(msg)
                        notify(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)
                        self._clear_state()
                        return f"sl_{state}"

                if last_price >= trigger_price:
                    log.info(
                        "Trigger hit! last=%s >= %s -> cancel SL, sell %s (%s%%), trail %s",
                        _fmt_num(last_price),
                        _fmt_num(trigger_price),
                        sz_partial,
                        _fmt_num(cfg.partial_pct),
                        sz_remain,
                    )
                    try:
                        self.client.cancel_algo_order(cfg.symbol, algo_id)
                    except Exception as exc:
                        msg = f"⚠️ [{cfg.symbol}] Hủy SL lỗi (có thể SL đã khớp bán): {exc}"
                        log.warning(msg)
                        notify(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)
                        return "sl_cancel_failed"

                    try:
                        sell_resp = self.client.place_market_sell(cfg.symbol, sz_partial)
                    except Exception as exc:
                        self._restore_sl(
                            sz_total,
                            sl_str,
                            f"🚨 [{cfg.symbol}] Bán chốt lời {sz_partial} ({_fmt_num(cfg.partial_pct)}%) LỖI "
                            f"sau khi đã hủy SL: {exc}. Đang thử đặt lại SL ({sl_str}) cho toàn bộ {sz_total}!",
                        )
                        return "partial_tp_failed"

                    self._record_partial_tp_trade(sell_resp, sz_partial, last_price)

                    try:
                        trailing_resp = self.client.place_trailing_stop(cfg.symbol, sz_remain, callback_ratio)
                    except Exception as exc:
                        self._restore_sl(
                            sz_remain,
                            sl_str,
                            f"🚨 [{cfg.symbol}] Đã bán chốt lời {sz_partial} nhưng đặt Trailing Stop cho phần còn lại "
                            f"({sz_remain}) LỖI: {exc}. Đang thử đặt lại SL ({sl_str}) cho phần còn lại!",
                        )
                        return "trailing_failed"

                    msg = (
                        f"💰 [{cfg.symbol}] Chốt lời {_fmt_num(cfg.partial_pct)}% & bật Trailing Stop phần còn lại!\n"
                        f"Giá kích hoạt: {_fmt_num(last_price)} | Đã bán Market: {sz_partial} | "
                        f"Trailing: {sz_remain} (Callback {_fmt_num(cfg.callback_pct)}%)"
                    )
                    log.info(
                        "Partial TP sold (%s) & Trailing Stop placed (%s, callbackRatio=%s)",
                        sz_partial,
                        sz_remain,
                        callback_ratio,
                    )
                    notify(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)

                    trailing_algo_id = extract_algo_id(trailing_resp)
                    self._persist_state(
                        status="trailing_active",
                        order_type="trailing_stop",
                        algo_id=trailing_algo_id,
                        entry_price=cfg.entry_price,
                        size=sz_remain,
                        callback_ratio=callback_ratio,
                    )
                    remaining_ticks = max(0, max_ticks - ticks) if max_ticks is not None else None
                    watch_status = watch_trailing_and_notify(
                        self.client,
                        cfg,
                        trailing_algo_id,
                        sz_remain,
                        cfg.entry_price,
                        stop_event=stop_event,
                        max_ticks=remaining_ticks,
                        notify_fn=notify,
                        logger=log,
                    )
                    if watch_status in ("trailing_filled", "trailing_canceled", "trailing_order_failed", "stopped"):
                        self._clear_state()
                    if watch_status in ("untracked", "max_ticks_reached"):
                        return "partial_tp_and_trailing"
                    return watch_status

                _wait(stop_event, cfg.poll_interval_sec)
        except KeyboardInterrupt:
            cancel_and_notify_on_stop(self.client, cfg, algo_id, notify_fn=notify, logger=log)
            self._clear_state()
            return "stopped"

        return "max_ticks_reached"
