import logging
import math
import threading
import time
from dataclasses import dataclass
from decimal import Decimal

from core.config import Config
from core.notifier import notify
from core.okx_client import OKXClient

log = logging.getLogger(__name__)

DEFAULT_SL_STEPS = "1.0:0.2,2.0:1.0,4.0:2.5"


def _fmt_num(value: float, max_decimals: int = 8) -> str:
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


@dataclass(frozen=True, slots=True)
class SLStep:
    gain_pct: float
    sl_pct: float


def parse_sl_steps(raw: str, initial_sl_pct: float) -> list[SLStep]:
    """Parse '1.0:0.2,2.0:1.0,4.0:2.5' into a sorted, validated list of SL steps."""
    text = raw.strip()
    if not text:
        return []

    steps: list[SLStep] = []
    for part in text.split(","):
        item = part.strip()
        if not item or ":" not in item:
            raise ValueError(f"SL_STEPS sai định dạng ở '{item}' (cần dạng tăng:sl, vd 1.0:0.2)")
        gain_raw, sl_raw = item.split(":", 1)
        try:
            gain_pct = float(gain_raw.strip())
            sl_pct = float(sl_raw.strip())
        except ValueError as exc:
            raise ValueError(f"SL_STEPS chứa giá trị không phải số ở '{item}'") from exc

        if not (math.isfinite(gain_pct) and math.isfinite(sl_pct)):
            raise ValueError(f"SL_STEPS chứa giá trị không hợp lệ ở '{item}'")
        if gain_pct <= 0:
            raise ValueError(f"SL_STEPS: ngưỡng tăng ({gain_pct}%) phải > 0")
        if sl_pct <= -initial_sl_pct:
            raise ValueError(
                f"SL_STEPS: mức SL mới ({sl_pct}%) phải cao hơn SL ban đầu (-{initial_sl_pct}%)"
            )
        if sl_pct >= gain_pct:
            raise ValueError(
                f"SL_STEPS: mức SL mới ({sl_pct}%) phải nhỏ hơn ngưỡng tăng ({gain_pct}%)"
            )
        steps.append(SLStep(gain_pct=gain_pct, sl_pct=sl_pct))

    steps.sort(key=lambda s: s.gain_pct)
    for prev, curr in zip(steps, steps[1:]):
        if curr.gain_pct == prev.gain_pct:
            raise ValueError(f"SL_STEPS bị trùng ngưỡng tăng {curr.gain_pct}%")
        if curr.sl_pct <= prev.sl_pct:
            raise ValueError(
                f"SL_STEPS: mức SL phải tăng dần ({prev.gain_pct}:{prev.sl_pct} → {curr.gain_pct}:{curr.sl_pct})"
            )
    return steps


class StepTrailingSkill:
    """Place fixed SL, step SL upward along SL_STEPS, and optionally switch to Trailing Stop."""

    name = "step_trailing"

    def __init__(self, client: OKXClient, cfg: Config) -> None:
        self.client = client
        self.cfg = cfg

    def _validate(self) -> list[SLStep]:
        cfg = self.cfg
        numeric_fields = (
            cfg.entry_price,
            cfg.size_base,
            cfg.sl_pct,
            cfg.trigger_pct,
            cfg.callback_pct,
            cfg.poll_interval_sec,
        )
        if not all(math.isfinite(v) for v in numeric_fields):
            raise ValueError("Các tham số số phải là giá trị hữu hạn hợp lệ")
        if cfg.entry_price <= 0 or cfg.size_base <= 0:
            raise ValueError("ENTRY_PRICE và SIZE_BASE phải > 0")
        if not (0 < cfg.sl_pct < 100):
            raise ValueError("SL_PCT phải nằm trong khoảng (0, 100)")
        if cfg.poll_interval_sec < 0:
            raise ValueError("POLL_INTERVAL_SEC phải >= 0")

        steps = parse_sl_steps(cfg.sl_steps, cfg.sl_pct)
        if not steps:
            raise ValueError(
                f"SL_STEPS không được để trống cho skill step_trailing (vd: {DEFAULT_SL_STEPS})"
            )

        if cfg.trigger_pct < 0:
            raise ValueError("TRIGGER_PCT phải >= 0")
        if cfg.trigger_pct > 0 and not (0 < cfg.callback_pct < 100):
            raise ValueError("CALLBACK_PCT phải nằm trong khoảng (0, 100)")
        return steps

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
        steps = self._validate()
        cfg = self.cfg
        current_sl_price = _calc_price(cfg.entry_price, -cfg.sl_pct)
        current_sl_str = _fmt_num(current_sl_price)
        trigger_price = _calc_price(cfg.entry_price, cfg.trigger_pct) if cfg.trigger_pct > 0 else None
        step_targets = [
            (step, _calc_price(cfg.entry_price, step.gain_pct), _calc_price(cfg.entry_price, step.sl_pct))
            for step in steps
        ]
        current_step_idx = -1

        sz = _fmt_num(cfg.size_base)
        callback_ratio = _fmt_num(cfg.callback_pct / 100.0, max_decimals=4) if trigger_price is not None else ""

        log.info(
            "Start %s | %s entry=%s sl=%s steps=%s trigger=%s callback=%s%%",
            self.name,
            cfg.symbol,
            _fmt_num(cfg.entry_price),
            current_sl_str,
            cfg.sl_steps,
            _fmt_num(trigger_price) if trigger_price is not None else "off",
            _fmt_num(cfg.callback_pct) if trigger_price is not None else "off",
        )

        sl_resp = self.client.place_stop_loss(cfg.symbol, sz, current_sl_str)
        algo_id = sl_resp["data"][0]["algoId"]
        log.info("SL placed | algoId=%s triggerPx=%s", algo_id, current_sl_str)
        notify(
            cfg.discord_webhook_url,
            f"📌 [{cfg.symbol}] Đã đặt lệnh Stop-Loss!\n"
            f"Giá kích hoạt SL: {current_sl_str} | Số lượng: {sz} | algoId: {algo_id}",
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

                if last_price <= current_sl_price:
                    try:
                        state = self.client.get_algo_order_state(algo_id)
                    except Exception as exc:
                        log.warning("Kiểm tra trạng thái SL lỗi tạm thời: %s", exc)
                        state = ""
                    if state in ("effective", "canceled", "order_failed"):
                        step_info = f" (bậc {current_step_idx + 1})" if current_step_idx >= 0 else ""
                        msg = (
                            f"🛑 [{cfg.symbol}] Lệnh SL{step_info} đã kết thúc (trạng thái={state}) "
                            f"tại giá ~{_fmt_num(last_price)}! Bot tự dừng."
                        )
                        log.info(msg)
                        notify(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)
                        return "sl_filled"

                if trigger_price is not None and last_price >= trigger_price:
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
                        alert = (
                            f"🚨 [{cfg.symbol}] Đặt Trailing Stop LỖI sau khi đã hủy SL: {exc}. "
                            f"Đang thử đặt lại SL ({current_sl_str})!"
                        )
                        try:
                            fallback_resp = self.client.place_stop_loss(cfg.symbol, sz, current_sl_str)
                            algo_id = fallback_resp["data"][0]["algoId"]
                            alert += f" | Đã đặt lại SL (algoId={algo_id})."
                        except Exception as sl_exc:
                            alert += f" | Đặt lại SL cũng LỖI: {sl_exc} — VỊ THẾ ĐANG KHÔNG CÓ SL!"
                        log.error(alert)
                        notify(cfg.discord_webhook_url, alert, bell_enabled=cfg.bell_enabled)
                        return "trailing_failed"

                    msg = (
                        f"🔔 [{cfg.symbol}] Đã hủy SL & đặt Trailing Stop bán!\n"
                        f"Giá kích hoạt: {_fmt_num(last_price)} | SL: {sz} | Callback: {_fmt_num(cfg.callback_pct)}%"
                    )
                    log.info("Trailing Stop placed | callbackRatio=%s", callback_ratio)
                    notify(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)
                    return "switched_to_trailing"

                target_idx = current_step_idx
                for idx in range(current_step_idx + 1, len(step_targets)):
                    if last_price >= step_targets[idx][1]:
                        target_idx = idx
                    else:
                        break

                if target_idx > current_step_idx:
                    step, _, new_sl_price = step_targets[target_idx]
                    new_sl_str = _fmt_num(new_sl_price)
                    log.info(
                        "Step %d/%d hit! last=%s (+%s%%) -> moving SL %s -> %s",
                        target_idx + 1,
                        len(step_targets),
                        _fmt_num(last_price),
                        _fmt_num(step.gain_pct),
                        current_sl_str,
                        new_sl_str,
                    )
                    try:
                        self.client.cancel_algo_order(cfg.symbol, algo_id)
                    except Exception as exc:
                        msg = (
                            f"⚠️ [{cfg.symbol}] Hủy SL cũ lỗi khi dời bậc {target_idx + 1} "
                            f"(có thể SL đã khớp bán): {exc}"
                        )
                        log.warning(msg)
                        notify(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)
                        return "sl_cancel_failed"

                    try:
                        new_sl_resp = self.client.place_stop_loss(cfg.symbol, sz, new_sl_str)
                        algo_id = new_sl_resp["data"][0]["algoId"]
                    except Exception as exc:
                        alert = (
                            f"🚨 [{cfg.symbol}] Đặt SL mới bậc {target_idx + 1} ({new_sl_str}) LỖI "
                            f"sau khi đã hủy SL cũ: {exc}. Đang thử đặt lại SL cũ ({current_sl_str})!"
                        )
                        try:
                            fallback_resp = self.client.place_stop_loss(cfg.symbol, sz, current_sl_str)
                            algo_id = fallback_resp["data"][0]["algoId"]
                            alert += f" | Đã đặt lại SL cũ (algoId={algo_id})."
                        except Exception as sl_exc:
                            alert += f" | Đặt lại SL cũ cũng LỖI: {sl_exc} — VỊ THẾ ĐANG KHÔNG CÓ SL!"
                        log.error(alert)
                        notify(cfg.discord_webhook_url, alert, bell_enabled=cfg.bell_enabled)
                        return "sl_step_failed"

                    old_sl_str = current_sl_str
                    current_sl_price = new_sl_price
                    current_sl_str = new_sl_str
                    current_step_idx = target_idx
                    sl_sign = "+" if step.sl_pct > 0 else ""
                    msg = (
                        f"📈 [{cfg.symbol}] Đã dời SL bậc {current_step_idx + 1}/{len(step_targets)} "
                        f"(giá chạm +{_fmt_num(step.gain_pct)}%)!\n"
                        f"SL: {old_sl_str} → {current_sl_str} ({sl_sign}{_fmt_num(step.sl_pct)}%) | "
                        f"Giá: {_fmt_num(last_price)} | algoId: {algo_id}"
                    )
                    log.info(
                        "SL moved | step=%d algoId=%s triggerPx=%s",
                        current_step_idx + 1,
                        algo_id,
                        current_sl_str,
                    )
                    notify(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)

                _wait(stop_event, cfg.poll_interval_sec)
        except KeyboardInterrupt:
            self._cancel_and_notify_on_stop(algo_id)
            return "stopped"

        return "max_ticks_reached"
