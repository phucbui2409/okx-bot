import logging
import math
import threading
from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN
from typing import Any

from core.config import DEFAULT_DCA_RATIOS, Config
from core.notifier import notify
from core.okx_client import OKXClient
from skills.common import (
    ALGO_STATE_CHECK_INTERVAL,
    _calc_price,
    _fmt_num,
    _wait,
    extract_algo_id,
    fetch_instrument_filters,
    notify_algo_filled,
    parse_decimal,
    round_to_step,
    step_decimals,
)
from skills.step_trailing import parse_sl_steps

log = logging.getLogger(__name__)


def _extract_fill_price(item: dict[str, Any], fallback_price: float) -> float:
    px = parse_decimal(item.get("avgPx"))
    if px is not None and px > 0:
        return float(px)
    return fallback_price


def _calc_avg_price(total_quote_spent: Decimal, total_base_size: Decimal) -> float:
    return float((total_quote_spent / total_base_size).quantize(Decimal("0.00000001")))


@dataclass(frozen=True, slots=True)
class DCAResult:
    status: str
    filled_orders: int
    total_orders: int
    total_quote_spent: float
    total_base_size: float
    avg_entry_price: float
    fills: tuple[tuple[float, float, float], ...] = ()


def parse_dca_ratios(raw: str) -> list[float]:
    """Parse '50,50' into a validated list of positive percentages summing to 100."""
    text = raw.strip()
    if not text:
        raise ValueError(f"DCA_RATIOS không được để trống (vd: {DEFAULT_DCA_RATIOS})")

    ratios: list[float] = []
    total = Decimal(0)
    for part in text.split(","):
        item = part.strip()
        if not item:
            raise ValueError(f"DCA_RATIOS chứa phần tử rỗng trong '{raw}'")
        try:
            val = float(item)
        except ValueError as exc:
            raise ValueError(f"DCA_RATIOS chứa giá trị không phải số: '{item}'") from exc
        if not math.isfinite(val) or val <= 0:
            raise ValueError(f"DCA_RATIOS: mỗi tỷ lệ ({item}) phải là số > 0")
        ratios.append(val)
        total += Decimal(str(val))

    if abs(total - Decimal(100)) > Decimal("0.0001"):
        raise ValueError(f"Tổng DCA_RATIOS phải bằng 100% (hiện tại: {_fmt_num(total)}%)")
    return ratios


def _build_result(
    status: str,
    filled_orders: int,
    total_orders: int,
    total_quote_spent: Decimal,
    total_base_size: Decimal,
    fills: list[tuple[float, float, float]],
) -> DCAResult:
    if filled_orders > 0 and total_base_size > 0:
        avg_price = _calc_avg_price(total_quote_spent, total_base_size)
        base_quantized = float(total_base_size.quantize(Decimal("0.00000001"), rounding=ROUND_DOWN))
        quote_quantized = float(total_quote_spent.quantize(Decimal("0.00000001")))
    else:
        avg_price = 0.0
        base_quantized = 0.0
        quote_quantized = 0.0
    return DCAResult(
        status=status,
        filled_orders=filled_orders,
        total_orders=total_orders,
        total_quote_spent=quote_quantized,
        total_base_size=base_quantized,
        avg_entry_price=avg_price,
        fills=tuple(fills),
    )


class DCAEntrySkill:
    """Split capital across market-buy tranches on successive drops and return average entry."""

    name = "dca_entry"

    def __init__(self, client: OKXClient, cfg: Config) -> None:
        self.client = client
        self.cfg = cfg

    def validate(self) -> list[Decimal]:
        cfg = self.cfg
        numeric_fields = (cfg.dca_total_usdt, cfg.dca_drop_pct, cfg.trigger_pct, cfg.poll_interval_sec)
        if not all(math.isfinite(v) for v in numeric_fields):
            raise ValueError("Các tham số số DCA phải là giá trị hữu hạn hợp lệ")
        if cfg.dca_total_usdt <= 0:
            raise ValueError("DCA_TOTAL_USDT phải > 0")
        if not (0 < cfg.dca_drop_pct < 100):
            raise ValueError("DCA_DROP_PCT phải nằm trong khoảng (0, 100)")
        if cfg.trigger_pct < 0:
            raise ValueError("TRIGGER_PCT phải >= 0")
        if cfg.poll_interval_sec < 0:
            raise ValueError("POLL_INTERVAL_SEC phải >= 0")

        ratios = parse_dca_ratios(cfg.dca_ratios)
        total_quote = Decimal(str(cfg.dca_total_usdt))
        quote_amounts: list[Decimal] = []
        allocated = Decimal(0)
        for idx, ratio in enumerate(ratios):
            if idx == len(ratios) - 1:
                amt = (total_quote - allocated).quantize(Decimal("0.00000001"))
            else:
                amt = (total_quote * Decimal(str(ratio)) / Decimal(100)).quantize(Decimal("0.00000001"))
                allocated += amt
            if amt <= 0:
                raise ValueError("Số vốn USDT mỗi nhịp DCA phải > 0")
            quote_amounts.append(amt)
        return quote_amounts

    def _validate(self) -> list[Decimal]:
        return self.validate()

    def _resolve_early_handoff_pct(self) -> float:
        cfg = self.cfg
        if cfg.trigger_pct > 0:
            return cfg.trigger_pct
        if cfg.trigger_pct == 0 and cfg.active_skill == "step_trailing" and cfg.sl_steps.strip():
            steps = parse_sl_steps(cfg.sl_steps, cfg.sl_pct)
            if steps:
                return steps[0].gain_pct
        return 0.0

    def _unwrap_order(self, raw_order: Any) -> dict[str, Any] | None:
        if not isinstance(raw_order, dict):
            return None
        data = raw_order.get("data")
        if isinstance(data, list) and data and isinstance(data[0], dict):
            return data[0]
        return raw_order

    def _resolve_fill(
        self,
        ord_id: str,
        buy_item: dict[str, Any],
        quote_amt: Decimal,
        fallback_price: float,
        stop_event: threading.Event | None,
    ) -> tuple[float, Decimal]:
        order_info: dict[str, Any] | None = None
        if ord_id:
            try:
                order_info = self._unwrap_order(self.client.get_order(self.cfg.symbol, ord_id))
                if (
                    order_info is not None
                    and str(order_info.get("state", "")) == "live"
                    and parse_decimal(order_info.get("accFillSz")) in (None, Decimal(0))
                ):
                    _wait(stop_event, min(0.2, self.cfg.poll_interval_sec))
                    order_info = self._unwrap_order(self.client.get_order(self.cfg.symbol, ord_id))
            except Exception as exc:
                log.warning("Lấy chi tiết fill lệnh %s lỗi tạm thời (dùng fallback): %s", ord_id, exc)

        fill_price = _extract_fill_price(order_info, 0.0) if order_info else 0.0
        if fill_price <= 0:
            fill_price = _extract_fill_price(buy_item, fallback_price)

        acc_fill = parse_decimal(order_info.get("accFillSz")) if order_info else None
        if acc_fill is not None and acc_fill > 0:
            base_ccy = self.cfg.symbol.split("-", 1)[0].strip().upper()
            fee_ccy = str(order_info.get("feeCcy", "")).strip().upper() if order_info else ""
            fee_dec = parse_decimal(order_info.get("fee")) if order_info else None
            if fee_ccy == base_ccy and fee_dec is not None:
                net_fill = acc_fill - abs(fee_dec)
                if net_fill > 0:
                    acc_fill = net_fill
            base_bought = acc_fill
        else:
            base_bought = quote_amt / Decimal(str(fill_price))

        return fill_price, base_bought

    def _place_temp_sl(
        self,
        total_base_size: Decimal,
        avg_price: float,
        next_target_price: float | None,
        tick_sz: Decimal | None,
        lot_sz: Decimal | None,
        min_sz: Decimal | None,
    ) -> tuple[str, float, str, str, str]:
        cfg = self.cfg
        if not (math.isfinite(cfg.sl_pct) and 0 < cfg.sl_pct < 100):
            return "", 0.0, "", "", ""
        place_fn = getattr(self.client, "place_stop_loss", None)
        if not callable(place_fn):
            return "", 0.0, "", "", ""

        px_decimals = step_decimals(tick_sz)
        sz_decimals = step_decimals(lot_sz)
        sl_size_dec = round_to_step(total_base_size, lot_sz)
        sl_price_dec = round_to_step(_calc_price(avg_price, -cfg.sl_pct), tick_sz)
        if sl_size_dec <= 0 or sl_price_dec <= 0:
            log.warning("Bỏ qua đặt SL tạm DCA: số lượng hoặc giá SL sau làm tròn <= 0")
            return "", 0.0, "", "", ""
        if min_sz is not None and sl_size_dec < min_sz:
            log.warning(
                "Bỏ qua đặt SL tạm DCA: số lượng %s < minSz (%s) của %s",
                _fmt_num(sl_size_dec, max_decimals=sz_decimals),
                _fmt_num(min_sz),
                cfg.symbol,
            )
            return "", 0.0, "", "", ""

        sz_str = _fmt_num(sl_size_dec, max_decimals=sz_decimals)
        sl_str = _fmt_num(sl_price_dec, max_decimals=px_decimals)
        if next_target_price is not None and sl_price_dec >= Decimal(str(next_target_price)):
            next_str = _fmt_num(next_target_price)
            log.warning(
                "Bỏ qua đặt SL tạm DCA cho %s: giá SL tạm (%s) >= giá mua DCA tiếp theo (%s) "
                "(SL_PCT=%s%%, DCA_DROP_PCT=%s%%)",
                cfg.symbol,
                sl_str,
                next_str,
                _fmt_num(cfg.sl_pct),
                _fmt_num(cfg.dca_drop_pct),
            )
            sl_note = f"\n⚠️ Bỏ qua SL tạm: giá SL (**{sl_str}**) >= nhịp DCA tiếp theo (**{next_str}**)"
            return "", 0.0, "", "", sl_note

        try:
            resp = place_fn(cfg.symbol, sz_str, sl_str)
        except Exception as exc:
            alert = (
                f"⚠️ **[{cfg.symbol}]** Đặt SL tạm bảo vệ DCA (sz={sz_str}, sl={sl_str}) LỖI: {exc} "
                f"— vị thế tạm thời KHÔNG có SL bảo vệ!"
            )
            log.warning(alert)
            notify(cfg.discord_webhook_url, alert, bell_enabled=cfg.bell_enabled)
            return "", 0.0, "", "", ""

        algo_id = extract_algo_id(resp)
        if not algo_id:
            if isinstance(resp, dict):
                alert = (
                    f"⚠️ **[{cfg.symbol}]** Đặt SL tạm bảo vệ DCA (sz={sz_str}, sl={sl_str}) "
                    f"không nhận được algoId: {resp} — vị thế tạm thời KHÔNG có SL bảo vệ!"
                )
                log.warning(alert)
                notify(cfg.discord_webhook_url, alert, bell_enabled=cfg.bell_enabled)
            return "", 0.0, "", "", ""
        log.info("DCA temp SL placed | algoId=%s sz=%s triggerPx=%s", algo_id, sz_str, sl_str)
        sl_line = f"\n🛡️ SL tạm bảo vệ: **{sl_str}** (*-{_fmt_num(cfg.sl_pct)}%*)"
        return algo_id, float(sl_price_dec), sl_str, sz_str, sl_line

    def _cancel_temp_sl(self, temp_sl_algo_id: str) -> tuple[bool, str]:
        if not temp_sl_algo_id:
            return True, ""
        cancel_fn = getattr(self.client, "cancel_algo_order", None)
        if not callable(cancel_fn):
            return True, ""
        try:
            resp = cancel_fn(self.cfg.symbol, temp_sl_algo_id)
        except Exception as exc:
            return False, str(exc)

        if isinstance(resp, dict):
            code = str(resp.get("code", "0"))
            if code != "0":
                return False, f"code={code} ({resp.get('msg', '')})"
            items = resp.get("data")
            if isinstance(items, list) and items and isinstance(items[0], dict):
                s_code = str(items[0].get("sCode", "0"))
                if s_code != "0":
                    return False, f"sCode={s_code} ({items[0].get('sMsg', '')})"
        log.info("DCA temp SL canceled | algoId=%s", temp_sl_algo_id)
        return True, ""

    def _finish_stopped(
        self,
        filled_orders: int,
        total_orders: int,
        total_quote_spent: Decimal,
        total_base_size: Decimal,
        fills: list[tuple[float, float, float]],
        temp_sl_algo_id: str = "",
    ) -> DCAResult:
        cfg = self.cfg
        sl_note = ""
        if temp_sl_algo_id:
            canceled, err = self._cancel_temp_sl(temp_sl_algo_id)
            if canceled:
                sl_note = f"\nĐã hủy SL tạm (algoId={temp_sl_algo_id})."
            else:
                log.warning("Dừng DCA nhưng hủy SL tạm (algoId=%s) lỗi: %s", temp_sl_algo_id, err)
                sl_note = f"\n⚠️ Hủy SL tạm (algoId={temp_sl_algo_id}) lỗi: {err}"

        res = _build_result("stopped", filled_orders, total_orders, total_quote_spent, total_base_size, fills)
        if filled_orders > 0:
            msg = (
                f"🛑 [{cfg.symbol}] Đã dừng DCA giữa chừng!\n"
                f"Đã mua: {filled_orders}/{total_orders} nhịp | "
                f"Tổng chi: {_fmt_num(res.total_quote_spent)} USDT | "
                f"Tổng coin: {_fmt_num(res.total_base_size)} | "
                f"Giá TB: {_fmt_num(res.avg_entry_price)}{sl_note}"
            )
        else:
            msg = f"🛑 [{cfg.symbol}] Đã dừng DCA trước khi mua nhịp nào (0/{total_orders})."
        log.info(msg)
        notify(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)
        return res

    def run(
        self,
        max_ticks: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> DCAResult:
        quote_amounts = self.validate()
        cfg = self.cfg
        total_orders = len(quote_amounts)
        early_handoff_pct = self._resolve_early_handoff_pct()
        use_temp_sl = total_orders > 1 and math.isfinite(cfg.sl_pct) and 0 < cfg.sl_pct < 100
        tick_sz: Decimal | None = None
        lot_sz: Decimal | None = None
        min_sz: Decimal | None = None
        if use_temp_sl:
            tick_sz, lot_sz, min_sz = fetch_instrument_filters(self.client, cfg.symbol, logger=log)

        log.info(
            "Start %s | %s total=%s USDT ratios=%s drop=%s%%",
            self.name,
            cfg.symbol,
            _fmt_num(cfg.dca_total_usdt),
            cfg.dca_ratios,
            _fmt_num(cfg.dca_drop_pct),
        )

        ticks = 0
        filled_orders = 0
        total_quote_spent = Decimal(0)
        total_base_size = Decimal(0)
        next_target_price: float | None = None
        fills: list[tuple[float, float, float]] = []
        temp_sl_algo_id = ""
        temp_sl_price = 0.0
        temp_sl_sz = ""

        try:
            while filled_orders < total_orders and (max_ticks is None or ticks < max_ticks):
                if stop_event and stop_event.is_set():
                    return self._finish_stopped(
                        filled_orders,
                        total_orders,
                        total_quote_spent,
                        total_base_size,
                        fills,
                        temp_sl_algo_id=temp_sl_algo_id,
                    )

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

                if temp_sl_algo_id and (last_price <= temp_sl_price or ticks % ALGO_STATE_CHECK_INTERVAL == 0):
                    try:
                        sl_state = self.client.get_algo_order_state(temp_sl_algo_id)
                    except Exception as exc:
                        log.warning("Kiểm tra trạng thái SL tạm DCA lỗi tạm thời: %s", exc)
                        sl_state = ""
                    if isinstance(sl_state, str) and sl_state == "effective":
                        res = _build_result(
                            "sl_filled",
                            filled_orders,
                            total_orders,
                            total_quote_spent,
                            total_base_size,
                            fills,
                        )
                        notify_algo_filled(
                            self.client,
                            cfg,
                            temp_sl_algo_id,
                            temp_sl_sz or _fmt_num(total_base_size),
                            res.avg_entry_price,
                            label=f"SL tạm DCA ({filled_orders}/{total_orders} nhịp)",
                            notify_fn=notify,
                            logger=log,
                        )
                        return res
                    if isinstance(sl_state, str) and sl_state in ("canceled", "order_failed"):
                        res = _build_result(
                            f"sl_{sl_state}",
                            filled_orders,
                            total_orders,
                            total_quote_spent,
                            total_base_size,
                            fills,
                        )
                        msg = (
                            f"🛑 **[{cfg.symbol}]** Lệnh SL tạm DCA đã kết thúc (trạng thái={sl_state}, "
                            f"algoId={temp_sl_algo_id}) tại giá ~{_fmt_num(last_price)}! "
                            f"Đã mua {filled_orders}/{total_orders} nhịp — dừng DCA an toàn."
                        )
                        log.info(msg)
                        notify(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)
                        return res

                if filled_orders > 0 and early_handoff_pct > 0:
                    avg_price = _calc_avg_price(total_quote_spent, total_base_size)
                    early_trigger_price = _calc_price(avg_price, early_handoff_pct)
                    if last_price >= early_trigger_price:
                        if temp_sl_algo_id:
                            canceled, err = self._cancel_temp_sl(temp_sl_algo_id)
                            if not canceled:
                                res = _build_result(
                                    "sl_cancel_failed",
                                    filled_orders,
                                    total_orders,
                                    total_quote_spent,
                                    total_base_size,
                                    fills,
                                )
                                alert = (
                                    f"⚠️ [{cfg.symbol}] Hủy SL tạm (algoId={temp_sl_algo_id}) lỗi trước khi bàn giao sớm "
                                    f"(có thể SL đã khớp bán): {err}. Dừng an toàn không bàn giao trùng!"
                                )
                                log.warning(alert)
                                notify(cfg.discord_webhook_url, alert, bell_enabled=cfg.bell_enabled)
                                return res
                            temp_sl_algo_id = ""
                            temp_sl_price = 0.0
                            temp_sl_sz = ""

                        res = _build_result(
                            "completed",
                            filled_orders,
                            total_orders,
                            total_quote_spent,
                            total_base_size,
                            fills,
                        )
                        msg = (
                            f"🚀 [{cfg.symbol}] Giá tăng đạt +{_fmt_num(early_handoff_pct)}% "
                            f"(~{_fmt_num(last_price)} >= {_fmt_num(early_trigger_price)}) "
                            f"khi mới mua {filled_orders}/{total_orders} nhịp! "
                            f"Dừng gom DCA sớm & bàn giao ngay sang {cfg.active_skill}.\n"
                            f"Tổng chi: {_fmt_num(res.total_quote_spent)} USDT | "
                            f"Tổng coin: {_fmt_num(res.total_base_size)} | "
                            f"Giá TB: {_fmt_num(res.avg_entry_price)}"
                        )
                        log.info(msg)
                        notify(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)
                        return res

                should_buy = filled_orders == 0 or (
                    next_target_price is not None and last_price <= next_target_price
                )
                if should_buy:
                    quote_amt = quote_amounts[filled_orders]
                    quote_str = _fmt_num(quote_amt)
                    tranche_num = filled_orders + 1

                    if temp_sl_algo_id:
                        canceled, err = self._cancel_temp_sl(temp_sl_algo_id)
                        if not canceled:
                            res = _build_result(
                                "sl_cancel_failed",
                                filled_orders,
                                total_orders,
                                total_quote_spent,
                                total_base_size,
                                fills,
                            )
                            alert = (
                                f"⚠️ [{cfg.symbol}] Hủy SL tạm (algoId={temp_sl_algo_id}) lỗi trước khi mua nhịp "
                                f"{tranche_num}/{total_orders} (có thể SL đã khớp bán): {err}. "
                                f"Dừng an toàn không mua trùng!"
                            )
                            log.warning(alert)
                            notify(cfg.discord_webhook_url, alert, bell_enabled=cfg.bell_enabled)
                            return res
                        temp_sl_algo_id = ""
                        temp_sl_price = 0.0
                        temp_sl_sz = ""

                    try:
                        buy_resp = self.client.place_market_buy(cfg.symbol, quote_str)
                    except Exception as exc:
                        res = _build_result(
                            "buy_failed",
                            filled_orders,
                            total_orders,
                            total_quote_spent,
                            total_base_size,
                            fills,
                        )
                        alert = (
                            f"🚨 [{cfg.symbol}] Mua DCA nhịp {tranche_num}/{total_orders} "
                            f"({quote_str} USDT) LỖI: {exc}"
                        )
                        if filled_orders > 0:
                            alert += (
                                f"\nĐã mua trước đó: {filled_orders}/{total_orders} nhịp | "
                                f"Tổng chi: {_fmt_num(res.total_quote_spent)} USDT | "
                                f"Tổng coin: {_fmt_num(res.total_base_size)} | "
                                f"Giá TB: {_fmt_num(res.avg_entry_price)}"
                            )
                        log.error(alert)
                        notify(cfg.discord_webhook_url, alert, bell_enabled=cfg.bell_enabled)
                        return res

                    item = buy_resp["data"][0]
                    ord_id = str(item.get("ordId", ""))
                    fill_price, base_bought = self._resolve_fill(
                        ord_id, item, quote_amt, last_price, stop_event
                    )

                    filled_orders += 1
                    total_quote_spent += quote_amt
                    total_base_size += base_bought
                    fills.append((fill_price, float(quote_amt), float(base_bought)))

                    avg_now = _calc_avg_price(total_quote_spent, total_base_size)
                    if filled_orders < total_orders:
                        next_target_price = _calc_price(fill_price, -cfg.dca_drop_pct)
                        sl_line = ""
                        if use_temp_sl:
                            temp_sl_algo_id, temp_sl_price, _temp_sl_str, temp_sl_sz, sl_line = self._place_temp_sl(
                                total_base_size, avg_now, next_target_price, tick_sz, lot_sz, min_sz
                            )
                        msg = (
                            f"🛒 **[{cfg.symbol}]** Đã mua DCA nhịp *{filled_orders}/{total_orders}*!\n"
                            f"Chi: 🔴 {quote_str} USDT | Giá khớp ~{_fmt_num(fill_price)} | "
                            f"🟢 Coin: +{_fmt_num(base_bought)} (**tổng** {_fmt_num(total_base_size)})\n"
                            f"Giá TB hiện tại: **{_fmt_num(avg_now)}** | "
                            f"Nhịp tiếp theo khi giá <= **{_fmt_num(next_target_price)}** (*-{_fmt_num(cfg.dca_drop_pct)}%*)"
                            f"{sl_line}"
                        )
                    else:
                        next_target_price = None
                        msg = (
                            f"✅ **[{cfg.symbol}]** Hoàn tất DCA *{filled_orders}/{total_orders}* nhịp!\n"
                            f"Nhịp cuối: 🔴 {quote_str} USDT tại ~{_fmt_num(fill_price)}\n"
                            f"Tổng chi: 🔴 {_fmt_num(total_quote_spent)} USDT | "
                            f"**Tổng coin:** 🟢 {_fmt_num(total_base_size)} | "
                            f"Giá mua TB: **{_fmt_num(avg_now)}**"
                        )
                    log.info(
                        "DCA filled %d/%d | %s quote=%s price=%s avg=%s total_base=%s ordId=%s",
                        filled_orders,
                        total_orders,
                        cfg.symbol,
                        quote_str,
                        _fmt_num(fill_price),
                        _fmt_num(avg_now),
                        _fmt_num(total_base_size),
                        ord_id,
                    )
                    notify(cfg.discord_webhook_url, msg, bell_enabled=cfg.bell_enabled)
                    if filled_orders == total_orders:
                        return _build_result(
                            "completed",
                            filled_orders,
                            total_orders,
                            total_quote_spent,
                            total_base_size,
                            fills,
                        )

                _wait(stop_event, cfg.poll_interval_sec)
        except KeyboardInterrupt:
            return self._finish_stopped(
                filled_orders,
                total_orders,
                total_quote_spent,
                total_base_size,
                fills,
                temp_sl_algo_id=temp_sl_algo_id,
            )

        if stop_event and stop_event.is_set():
            return self._finish_stopped(
                filled_orders,
                total_orders,
                total_quote_spent,
                total_base_size,
                fills,
                temp_sl_algo_id=temp_sl_algo_id,
            )
        return _build_result(
            "max_ticks_reached",
            filled_orders,
            total_orders,
            total_quote_spent,
            total_base_size,
            fills,
        )
