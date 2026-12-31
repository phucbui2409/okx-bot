import logging
import threading
import time
from decimal import Decimal

from core.config import Config
from core.notifier import notify
from core.okx_client import OKXClient

log = logging.getLogger(__name__)


def _fmt_num(value: float, max_decimals: int = 8) -> str:
    d = Decimal(f"{value:.{max_decimals}f}").normalize()
    s = format(d, "f")
    return s if s != "-0" else "0"


class SLToTrailingSkill:
    """Place fixed SL, then switch to Trailing Stop once price rises by trigger_pct%."""

    name = "sl_to_trailing"

    def __init__(self, client: OKXClient, cfg: Config) -> None:
        self.client = client
        self.cfg = cfg

    def _validate(self) -> None:
        cfg = self.cfg
        if cfg.entry_price <= 0 or cfg.size_base <= 0:
            raise ValueError("ENTRY_PRICE và SIZE_BASE phải > 0")
        if not (0 < cfg.sl_pct < 100):
            raise ValueError("SL_PCT phải nằm trong khoảng (0, 100)")
        if cfg.trigger_pct <= 0:
            raise ValueError("TRIGGER_PCT phải > 0")
        if cfg.callback_pct <= 0 or cfg.callback_pct >= 100:
            raise ValueError("CALLBACK_PCT phải nằm trong khoảng (0, 100)")
        if cfg.poll_interval_sec < 0:
            raise ValueError("POLL_INTERVAL_SEC phải >= 0")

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

    def run(
        self,
        max_ticks: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> str:
        self._validate()
        cfg = self.cfg
        sl_price = cfg.entry_price * (1.0 - cfg.sl_pct / 100.0)
        trigger_price = cfg.entry_price * (1.0 + cfg.trigger_pct / 100.0)
        sl_str = _fmt_num(sl_price)
        sz = _fmt_num(cfg.size_base)
        callback_ratio = _fmt_num(cfg.callback_pct / 100.0, max_decimals=4)

        log.info(
            "Start %s | %s entry=%s sl=%s trigger=%s callback=%s%%",
            self.name,
            cfg.symbol,
            _fmt_num(cfg.entry_price),
            sl_str,
            _fmt_num(trigger_price),
            _fmt_num(cfg.callback_pct),
        )

        sl_resp = self.client.place_stop_loss(cfg.symbol, sz, sl_str)
        algo_id = sl_resp["data"][0]["algoId"]
        log.info("SL placed | algoId=%s triggerPx=%s", algo_id, sl_str)
        notify(
            cfg.discord_webhook_url,
            f"📌 [{cfg.symbol}] Đã đặt lệnh Stop-Loss!\n"
            f"Giá kích hoạt SL: {sl_str} | Số lượng: {sz} | algoId: {algo_id}",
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
                    time.sleep(cfg.poll_interval_sec)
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
                        "Trigger hit! last=%s >= %s -> switching to Trailing Stop",
                        _fmt_num(last_price),
                        _fmt_num(trigger_price),
                    )
                    try:
                        self.client.cancel_algo_order(cfg.symbol, algo_id)
                    except Exception as exc:
                        msg = f"⚠️ [{cfg.symbol}] Hủy SL lỗi (có thể SL đã khớp bán): {exc}"
                        log.warning(msg)
                        notify(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)
                        return "sl_cancel_failed"

                    try:
                        self.client.place_trailing_stop(cfg.symbol, sz, callback_ratio)
                    except Exception as exc:
                        alert = f"🚨 [{cfg.symbol}] Đặt Trailing Stop LỖI sau khi đã hủy SL: {exc}. Đang thử đặt lại SL!"
                        log.error(alert)
                        try:
                            self.client.place_stop_loss(cfg.symbol, sz, sl_str)
                        except Exception as sl_exc:
                            alert += f" | Đặt lại SL cũng LỖI: {sl_exc}"
                        notify(cfg.discord_webhook_url, alert, bell_enabled=cfg.bell_enabled)
                        return "trailing_failed"

                    msg = (
                        f"🔔 [{cfg.symbol}] Đã hủy SL & đặt Trailing Stop bán!\n"
                        f"Giá kích hoạt: {_fmt_num(last_price)} | SL: {sz} | Callback: {_fmt_num(cfg.callback_pct)}%"
                    )
                    log.info("Trailing Stop placed | callbackRatio=%s", callback_ratio)
                    notify(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)
                    return "switched_to_trailing"

                if stop_event:
                    stop_event.wait(cfg.poll_interval_sec)
                else:
                    time.sleep(cfg.poll_interval_sec)
        except KeyboardInterrupt:
            self._cancel_and_notify_on_stop(algo_id)
            return "stopped"

        return "max_ticks_reached"
