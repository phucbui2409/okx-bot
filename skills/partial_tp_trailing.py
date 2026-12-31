import logging
import math
import threading
import time
from decimal import Decimal

from core.config import Config
from core.notifier import notify
from core.okx_client import OKXClient

log = logging.getLogger(__name__)


def _fmt_num(value: float | Decimal, max_decimals: int = 8) -> str:
    d = Decimal(f"{value:.{max_decimals}f}").normalize()
    s = format(d, "f")
    return s if s != "-0" else "0"


def _calc_price(entry_price: float, pct: float) -> float:
    return float(Decimal(str(entry_price)) * (Decimal(1) + Decimal(str(pct)) / Decimal(100)))


def _wait(stop_event: threading.Event | None, seconds: float) -> None:
    if stop_event:
        stop_event.wait(seconds)
    else:
        time.sleep(seconds)


class PartialTPTrailingSkill:
    """Place fixed SL; at +TRIGGER_PCT%, cancel SL, market-sell PARTIAL_PCT%, and trail the rest."""

    name = "partial_tp_trailing"

    def __init__(self, client: OKXClient, cfg: Config) -> None:
        self.client = client
        self.cfg = cfg

    def _validate(self) -> tuple[Decimal, Decimal, Decimal]:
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

    def _cancel_and_notify_on_stop(self, algo_id: str) -> None:
        cfg = self.cfg
        try:
            self.client.cancel_algo_order(cfg.symbol, algo_id)
            msg = f"🛑 [{cfg.symbol}] Đã dừng bot & tự động hủy lệnh SL (algoId={algo_id})."
            log.info(msg)
        except Exception as exc:
            msg = f"⚠️ [{cfg.symbol}] Đã dừng bot nhưng hủy SL (algoId={algo_id}) lỗi: {exc}"
            log.warning(msg)
        notify(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)

    def _restore_sl(self, sz_str: str, sl_str: str, prefix: str) -> None:
        cfg = self.cfg
        alert = prefix
        try:
            fallback_resp = self.client.place_stop_loss(cfg.symbol, sz_str, sl_str)
            fallback_id = fallback_resp["data"][0]["algoId"]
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
        total_sz, partial_sz, remain_sz = self._validate()
        cfg = self.cfg

        sl_price = _calc_price(cfg.entry_price, -cfg.sl_pct)
        sl_str = _fmt_num(sl_price)
        trigger_price = _calc_price(cfg.entry_price, cfg.trigger_pct)

        sz_total = _fmt_num(total_sz)
        sz_partial = _fmt_num(partial_sz)
        sz_remain = _fmt_num(remain_sz)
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
                    self._cancel_and_notify_on_stop(algo_id)
                    return "stopped"

                ticks += 1
                try:
                    last_price = self.client.get_last_price(cfg.symbol)
                except Exception as exc:
                    log.warning("Lấy giá lỗi tạm thời (sẽ thử lại): %s", exc)
                    _wait(stop_event, cfg.poll_interval_sec)
                    continue

                if last_price <= sl_price:
                    try:
                        state = self.client.get_algo_order_state(algo_id)
                    except Exception as exc:
                        log.warning("Kiểm tra trạng thái SL lỗi tạm thời: %s", exc)
                        state = ""
                    if state in ("effective", "canceled", "order_failed"):
                        msg = (
                            f"🛑 [{cfg.symbol}] Lệnh SL đã kết thúc (trạng thái={state}) "
                            f"tại giá ~{_fmt_num(last_price)}! Bot tự dừng."
                        )
                        log.info(msg)
                        notify(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)
                        return "sl_filled"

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
                        self.client.place_market_sell(cfg.symbol, sz_partial)
                    except Exception as exc:
                        self._restore_sl(
                            sz_total,
                            sl_str,
                            f"🚨 [{cfg.symbol}] Bán chốt lời {sz_partial} ({_fmt_num(cfg.partial_pct)}%) LỖI "
                            f"sau khi đã hủy SL: {exc}. Đang thử đặt lại SL ({sl_str}) cho toàn bộ {sz_total}!",
                        )
                        return "partial_tp_failed"

                    try:
                        self.client.place_trailing_stop(cfg.symbol, sz_remain, callback_ratio)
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
                    return "partial_tp_and_trailing"

                _wait(stop_event, cfg.poll_interval_sec)
        except KeyboardInterrupt:
            self._cancel_and_notify_on_stop(algo_id)
            return "stopped"

        return "max_ticks_reached"
