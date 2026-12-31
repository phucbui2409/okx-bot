import logging
import math
import threading
import time
from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN
from typing import Any

from core.config import DEFAULT_DCA_RATIOS, Config
from core.notifier import notify
from core.okx_client import OKXClient

log = logging.getLogger(__name__)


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


def _extract_fill_price(item: dict[str, Any], fallback_price: float) -> float:
    raw = item.get("avgPx")
    if raw not in (None, ""):
        try:
            px = float(raw)
            if math.isfinite(px) and px > 0:
                return px
        except (TypeError, ValueError):
            pass
    return fallback_price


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
    """Parse '30,30,40' into a validated list of positive percentages summing to 100."""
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
        avg_price = float((total_quote_spent / total_base_size).quantize(Decimal("0.00000001")))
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

    def _validate(self) -> list[Decimal]:
        cfg = self.cfg
        numeric_fields = (cfg.dca_total_usdt, cfg.dca_drop_pct, cfg.poll_interval_sec)
        if not all(math.isfinite(v) for v in numeric_fields):
            raise ValueError("Các tham số số DCA phải là giá trị hữu hạn hợp lệ")
        if cfg.dca_total_usdt <= 0:
            raise ValueError("DCA_TOTAL_USDT phải > 0")
        if not (0 < cfg.dca_drop_pct < 100):
            raise ValueError("DCA_DROP_PCT phải nằm trong khoảng (0, 100)")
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

    def _finish_stopped(
        self,
        filled_orders: int,
        total_orders: int,
        total_quote_spent: Decimal,
        total_base_size: Decimal,
        fills: list[tuple[float, float, float]],
    ) -> DCAResult:
        cfg = self.cfg
        res = _build_result("stopped", filled_orders, total_orders, total_quote_spent, total_base_size, fills)
        if filled_orders > 0:
            msg = (
                f"🛑 [{cfg.symbol}] Đã dừng DCA giữa chừng!\n"
                f"Đã mua: {filled_orders}/{total_orders} nhịp | "
                f"Tổng chi: {_fmt_num(res.total_quote_spent)} USDT | "
                f"Tổng coin ước tính: {_fmt_num(res.total_base_size)} | "
                f"Giá TB: {_fmt_num(res.avg_entry_price)}"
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
        quote_amounts = self._validate()
        cfg = self.cfg
        total_orders = len(quote_amounts)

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

        try:
            while filled_orders < total_orders and (max_ticks is None or ticks < max_ticks):
                if stop_event and stop_event.is_set():
                    return self._finish_stopped(
                        filled_orders, total_orders, total_quote_spent, total_base_size, fills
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

                if filled_orders > 0 and cfg.trigger_pct > 0:
                    avg_now = float(total_quote_spent / total_base_size)
                    early_trigger_price = _calc_price(avg_now, cfg.trigger_pct)
                    if last_price >= early_trigger_price:
                        res = _build_result(
                            "completed",
                            filled_orders,
                            total_orders,
                            total_quote_spent,
                            total_base_size,
                            fills,
                        )
                        msg = (
                            f"🚀 [{cfg.symbol}] Giá tăng đạt +{_fmt_num(cfg.trigger_pct)}% "
                            f"(~{_fmt_num(last_price)} >= {_fmt_num(early_trigger_price)}) "
                            f"khi mới mua {filled_orders}/{total_orders} nhịp! "
                            f"Dừng gom DCA sớm & bàn giao ngay sang {cfg.active_skill}.\n"
                            f"Tổng chi: {_fmt_num(res.total_quote_spent)} USDT | "
                            f"Coin ước tính: {_fmt_num(res.total_base_size)} | "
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
                                f"Tổng coin ước tính: {_fmt_num(res.total_base_size)} | "
                                f"Giá TB: {_fmt_num(res.avg_entry_price)}"
                            )
                        log.error(alert)
                        notify(cfg.discord_webhook_url, alert, bell_enabled=cfg.bell_enabled)
                        return res

                    item = buy_resp["data"][0]
                    ord_id = str(item.get("ordId", ""))
                    fill_price = _extract_fill_price(item, last_price)
                    base_bought = quote_amt / Decimal(str(fill_price))

                    filled_orders += 1
                    total_quote_spent += quote_amt
                    total_base_size += base_bought
                    fills.append((fill_price, float(quote_amt), float(base_bought)))

                    avg_now = total_quote_spent / total_base_size
                    if filled_orders < total_orders:
                        next_target_price = _calc_price(fill_price, -cfg.dca_drop_pct)
                        msg = (
                            f"🛒 [{cfg.symbol}] Đã mua DCA nhịp {filled_orders}/{total_orders}!\n"
                            f"Chi: {quote_str} USDT | Giá khớp ~{_fmt_num(fill_price)} | "
                            f"Coin ước tính: +{_fmt_num(base_bought)} (tổng {_fmt_num(total_base_size)})\n"
                            f"Giá TB hiện tại: {_fmt_num(avg_now)} | "
                            f"Nhịp tiếp theo khi giá <= {_fmt_num(next_target_price)} (-{_fmt_num(cfg.dca_drop_pct)}%) | "
                            f"ordId: {ord_id}"
                        )
                    else:
                        next_target_price = None
                        msg = (
                            f"✅ [{cfg.symbol}] Hoàn tất DCA {filled_orders}/{total_orders} nhịp!\n"
                            f"Nhịp cuối: {quote_str} USDT tại ~{_fmt_num(fill_price)} | ordId: {ord_id}\n"
                            f"Tổng chi: {_fmt_num(total_quote_spent)} USDT | "
                            f"Tổng coin ước tính: {_fmt_num(total_base_size)} | "
                            f"Giá mua TB: {_fmt_num(avg_now)}"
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
                filled_orders, total_orders, total_quote_spent, total_base_size, fills
            )

        if stop_event and stop_event.is_set():
            return self._finish_stopped(
                filled_orders, total_orders, total_quote_spent, total_base_size, fills
            )
        return _build_result(
            "max_ticks_reached",
            filled_orders,
            total_orders,
            total_quote_spent,
            total_base_size,
            fills,
        )
