import logging
import time

from core.config import Config
from core.notifier import notify
from core.okx_client import OKXClient
from skills.base import BaseSkill

log = logging.getLogger(__name__)


class SLToTrailingSkill(BaseSkill):
    """Place fixed SL, then switch to Trailing Stop once price rises by trigger_pct%."""

    name = "sl_to_trailing"

    def __init__(self, client: OKXClient, cfg: Config) -> None:
        super().__init__(client)
        self.cfg = cfg

    def run(self, max_ticks: int | None = None) -> str:
        cfg = self.cfg
        if cfg.entry_price <= 0 or cfg.size_base <= 0:
            raise ValueError("ENTRY_PRICE và SIZE_BASE phải > 0")

        sl_price = cfg.entry_price * (1.0 - cfg.sl_pct / 100.0)
        trigger_price = cfg.entry_price * (1.0 + cfg.trigger_pct / 100.0)
        callback_ratio = f"{cfg.callback_pct / 100.0:.4f}"
        sz = f"{cfg.size_base}"

        log.info(
            "Start %s | %s entry=%.2f sl=%.2f trigger=%.2f callback=%.2f%%",
            self.name,
            cfg.symbol,
            cfg.entry_price,
            sl_price,
            trigger_price,
            cfg.callback_pct,
        )

        # 1. Đặt Stop-Loss cố định
        sl_resp = self.client.place_stop_loss(cfg.symbol, sz, f"{sl_price:.2f}")
        algo_id = sl_resp["data"][0]["algoId"]
        log.info("SL placed | algoId=%s triggerPx=%.2f", algo_id, sl_price)

        # 2. Theo dõi giá tới khi đạt ngưỡng +trigger_pct%
        ticks = 0
        try:
            while max_ticks is None or ticks < max_ticks:
                ticks += 1
                last_price = self.client.get_last_price(cfg.symbol)
                if last_price >= trigger_price:
                    log.info(
                        "Trigger hit! last=%.2f >= %.2f -> switching to Trailing Stop",
                        last_price,
                        trigger_price,
                    )
                    try:
                        self.client.cancel_algo_order(cfg.symbol, algo_id)
                    except Exception as exc:
                        msg = f"⚠️ [{cfg.symbol}] Hủy SL lỗi (có thể SL đã khớp bán): {exc}"
                        log.warning(msg)
                        notify(cfg.discord_webhook_url, msg)
                        return "sl_cancel_failed"
                    self.client.place_trailing_stop(cfg.symbol, sz, callback_ratio)
                    msg = (
                        f"🔔 [{cfg.symbol}] Đã hủy SL & đặt Trailing Stop bán!\n"
                        f"Giá kích hoạt: {last_price:.2f} | Số lượng: {sz} | Callback: {cfg.callback_pct:.2f}%"
                    )
                    log.info("Trailing Stop placed | callbackRatio=%s", callback_ratio)
                    notify(cfg.discord_webhook_url, msg)
                    return "switched_to_trailing"
                time.sleep(cfg.poll_interval_sec)
        except KeyboardInterrupt:
            log.info("Stopped by user (SL algoId=%s vẫn đang giữ nguyên trên sàn).", algo_id)
            return "stopped"

        return "max_ticks_reached"
