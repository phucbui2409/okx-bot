import logging
import math
import threading
from dataclasses import dataclass
from decimal import Decimal

from core.config import DEFAULT_SL_STEPS, Config
from core.notifier import notify
from core.okx_client import OKXClient
from core.state import clear_state, save_state
from skills.common import (
    ALGO_STATE_CHECK_INTERVAL,
    _calc_price,
    _fmt_num,
    _wait,
    cancel_and_notify_on_stop,
    extract_algo_id,
    fetch_instrument_filters,
    notify_algo_filled,
    round_to_step,
    step_decimals,
    watch_trailing_and_notify,
)

log = logging.getLogger(__name__)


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

    def validate(self) -> list[SLStep]:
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
        if cfg.trigger_pct > 0:
            if not (0 < cfg.callback_pct < 100):
                raise ValueError("CALLBACK_PCT phải nằm trong khoảng (0, 100)")
            if _fmt_num(cfg.callback_pct / 100.0, max_decimals=4) == "0":
                raise ValueError("CALLBACK_PCT quá nhỏ (callbackRatio sau quy đổi = 0, tối thiểu >= 0.01%)")
        return steps

    def _validate(self) -> list[SLStep]:
        return self.validate()

    def run(
        self,
        max_ticks: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> str:
        steps = self.validate()
        cfg = self.cfg

        tick_sz, lot_sz, min_sz = fetch_instrument_filters(self.client, cfg.symbol, logger=log)
        px_decimals = step_decimals(tick_sz)
        sz_decimals = step_decimals(lot_sz)

        size_dec = round_to_step(Decimal(str(cfg.size_base)), lot_sz)
        if size_dec <= 0:
            raise ValueError("SIZE_BASE sau khi làm tròn theo lotSz phải > 0")
        if min_sz is not None and size_dec < min_sz:
            raise ValueError(
                f"Số lượng đặt lệnh ({_fmt_num(size_dec, max_decimals=sz_decimals)}) nhỏ hơn mức tối thiểu "
                f"minSz của sàn ({_fmt_num(min_sz)}) cho {cfg.symbol}"
            )
        sz = _fmt_num(size_dec, max_decimals=sz_decimals)

        current_sl_dec = round_to_step(_calc_price(cfg.entry_price, -cfg.sl_pct), tick_sz)
        if current_sl_dec <= 0:
            raise ValueError("Giá SL sau khi làm tròn theo tickSz phải > 0")
        current_sl_price = float(current_sl_dec)
        current_sl_str = _fmt_num(current_sl_dec, max_decimals=px_decimals)

        trigger_price = _calc_price(cfg.entry_price, cfg.trigger_pct) if cfg.trigger_pct > 0 else None
        step_targets: list[tuple[SLStep, float, float, str]] = []
        for step in steps:
            step_sl_dec = round_to_step(_calc_price(cfg.entry_price, step.sl_pct), tick_sz)
            step_targets.append(
                (
                    step,
                    _calc_price(cfg.entry_price, step.gain_pct),
                    float(step_sl_dec),
                    _fmt_num(step_sl_dec, max_decimals=px_decimals),
                )
            )
        current_step_idx = -1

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
        self._persist_state(
            status="sl_active",
            order_type="stop_loss",
            algo_id=algo_id,
            entry_price=cfg.entry_price,
            size=sz,
            sl_price=current_sl_str,
            step_idx=current_step_idx,
        )
        log.info("SL placed | algoId=%s triggerPx=%s", algo_id, current_sl_str)
        notify(
            cfg.discord_webhook_url,
            f"📌 **[{cfg.symbol}]** Đã đặt lệnh Stop-Loss!\n"
            f"**Giá kích hoạt SL:** {current_sl_str} | Số lượng: {sz}",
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

                if last_price <= current_sl_price or ticks % ALGO_STATE_CHECK_INTERVAL == 0:
                    try:
                        state = self.client.get_algo_order_state(algo_id)
                    except Exception as exc:
                        log.warning("Kiểm tra trạng thái SL lỗi tạm thời: %s", exc)
                        state = ""
                    if state == "effective":
                        step_info = f" (bậc {current_step_idx + 1})" if current_step_idx >= 0 else ""
                        notify_algo_filled(
                            self.client,
                            cfg,
                            algo_id,
                            sz,
                            cfg.entry_price,
                            label=f"Stop-Loss{step_info}",
                            notify_fn=notify,
                            logger=log,
                        )
                        self._clear_state()
                        return "sl_filled"
                    if state in ("canceled", "order_failed"):
                        step_info = f" (bậc {current_step_idx + 1})" if current_step_idx >= 0 else ""
                        msg = (
                            f"🛑 **[{cfg.symbol}]** Lệnh SL{step_info} đã kết thúc (trạng thái={state}) "
                            f"tại giá ~{_fmt_num(last_price)}! Bot tự dừng."
                        )
                        log.info(msg)
                        notify(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)
                        self._clear_state()
                        return f"sl_{state}"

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
                        trailing_resp = self.client.place_trailing_stop(cfg.symbol, sz, callback_ratio)
                    except Exception as exc:
                        alert = (
                            f"🚨 [{cfg.symbol}] Đặt Trailing Stop LỖI sau khi đã hủy SL: {exc}. "
                            f"Đang thử đặt lại SL ({current_sl_str})!"
                        )
                        try:
                            fallback_resp = self.client.place_stop_loss(cfg.symbol, sz, current_sl_str)
                            algo_id = fallback_resp["data"][0]["algoId"]
                            self._persist_state(
                                status="sl_restored",
                                order_type="stop_loss",
                                algo_id=algo_id,
                                entry_price=cfg.entry_price,
                                size=sz,
                                sl_price=current_sl_str,
                                step_idx=current_step_idx,
                            )
                            alert += f" | Đã đặt lại SL (algoId={algo_id})."
                        except Exception as sl_exc:
                            alert += f" | Đặt lại SL cũng LỖI: {sl_exc} — VỊ THẾ ĐANG KHÔNG CÓ SL!"
                        log.error(alert)
                        notify(cfg.discord_webhook_url, alert, bell_enabled=cfg.bell_enabled)
                        return "trailing_failed"

                    msg = (
                        f"🔔 **[{cfg.symbol}]** Đã hủy SL & đặt Trailing Stop bán!\n"
                        f"**Giá kích hoạt:** {_fmt_num(last_price)} | Số lượng: {sz} | Callback: *{_fmt_num(cfg.callback_pct)}%*"
                    )
                    log.info("Trailing Stop placed | callbackRatio=%s", callback_ratio)
                    notify(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)

                    trailing_algo_id = extract_algo_id(trailing_resp)
                    self._persist_state(
                        status="trailing_active",
                        order_type="trailing_stop",
                        algo_id=trailing_algo_id,
                        entry_price=cfg.entry_price,
                        size=sz,
                        callback_ratio=callback_ratio,
                        step_idx=current_step_idx,
                    )
                    remaining_ticks = max(0, max_ticks - ticks) if max_ticks is not None else None
                    watch_status = watch_trailing_and_notify(
                        self.client,
                        cfg,
                        trailing_algo_id,
                        sz,
                        cfg.entry_price,
                        stop_event=stop_event,
                        max_ticks=remaining_ticks,
                        notify_fn=notify,
                        logger=log,
                    )
                    if watch_status in ("trailing_filled", "trailing_canceled", "trailing_order_failed", "stopped"):
                        self._clear_state()
                    if watch_status in ("untracked", "max_ticks_reached"):
                        return "switched_to_trailing"
                    return watch_status

                target_idx = current_step_idx
                for idx in range(current_step_idx + 1, len(step_targets)):
                    if last_price >= step_targets[idx][1]:
                        target_idx = idx
                    else:
                        break

                if target_idx > current_step_idx:
                    step, _, new_sl_price, new_sl_str = step_targets[target_idx]
                    if new_sl_price <= current_sl_price:
                        current_step_idx = target_idx
                        _wait(stop_event, cfg.poll_interval_sec)
                        continue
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
                            self._persist_state(
                                status="sl_restored",
                                order_type="stop_loss",
                                algo_id=algo_id,
                                entry_price=cfg.entry_price,
                                size=sz,
                                sl_price=current_sl_str,
                                step_idx=current_step_idx,
                            )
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
                    self._persist_state(
                        status="sl_active",
                        order_type="stop_loss",
                        algo_id=algo_id,
                        entry_price=cfg.entry_price,
                        size=sz,
                        sl_price=current_sl_str,
                        step_idx=current_step_idx,
                    )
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
            cancel_and_notify_on_stop(self.client, cfg, algo_id, notify_fn=notify, logger=log)
            self._clear_state()
            return "stopped"

        return "max_ticks_reached"
