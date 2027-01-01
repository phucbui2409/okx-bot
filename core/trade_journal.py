from datetime import datetime, timedelta, timezone
import json
import logging
import math
from pathlib import Path
import threading
from typing import Any

log = logging.getLogger(__name__)

DEFAULT_TRADES_PATH = Path(__file__).resolve().parent.parent / "logs" / "trades.jsonl"
DEFAULT_USD_VND = 25800.0

_JOURNAL_LOCK = threading.Lock()


def _parse_iso_timestamp(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _to_finite_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def record_trade(entry: dict[str, Any], path: str | Path = DEFAULT_TRADES_PATH) -> Path:
    """Append a single executed trade record as JSONL."""
    target = Path(path)
    record = dict(entry)
    record.setdefault("timestamp", datetime.now(timezone.utc).isoformat())
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with _JOURNAL_LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(line)
    return target


def summarize_trades(
    days: int | float | None = None,
    demo: bool | None = None,
    path: str | Path = DEFAULT_TRADES_PATH,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Aggregate trade statistics from JSONL journal (optionally filtered by `days` and `demo`)."""
    target = Path(path)
    if days is not None and (not math.isfinite(float(days)) or float(days) <= 0):
        raise ValueError("days phải > 0")

    empty = {
        "total_trades": 0,
        "wins": 0,
        "win_rate": 0.0,
        "total_pnl_usd": 0.0,
        "total_pnl_vnd": 0.0,
    }
    if not target.exists():
        return empty

    cutoff: datetime | None = None
    if days is not None:
        ref_now = now.astimezone(timezone.utc) if (now and now.tzinfo) else (
            now.replace(tzinfo=timezone.utc) if now else datetime.now(timezone.utc)
        )
        cutoff = ref_now - timedelta(days=float(days))

    total_trades = 0
    wins = 0
    total_pnl_usd = 0.0
    total_pnl_vnd = 0.0

    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        log.warning("Không đọc được nhật ký giao dịch (%s): %s", target, exc)
        return empty

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue

        if cutoff is not None:
            ts = _parse_iso_timestamp(item.get("timestamp"))
            if ts is None or ts < cutoff:
                continue

        if demo is not None:
            raw_demo = item.get("demo")
            if not isinstance(raw_demo, bool) or raw_demo is not bool(demo):
                continue

        pnl_usd = _to_finite_float(item.get("pnl_usd"))
        if pnl_usd is None:
            continue
        pnl_vnd = _to_finite_float(item.get("pnl_vnd"))
        if pnl_vnd is None:
            pnl_vnd = pnl_usd * DEFAULT_USD_VND

        total_trades += 1
        if pnl_usd > 0:
            wins += 1
        total_pnl_usd += pnl_usd
        total_pnl_vnd += pnl_vnd

    win_rate = (wins / total_trades) * 100.0 if total_trades > 0 else 0.0
    return {
        "total_trades": total_trades,
        "wins": wins,
        "win_rate": round(win_rate, 2),
        "total_pnl_usd": round(total_pnl_usd, 6),
        "total_pnl_vnd": round(total_pnl_vnd, 2),
    }


def format_summary_message(
    summary: dict[str, Any],
    title: str = "Báo cáo tổng kết giao dịch",
) -> str:
    """Format a compact Discord summary with bold highlights, green/red dot, and VND conversion."""
    total_trades = int(summary.get("total_trades", 0) or 0)
    wins = int(summary.get("wins", 0) or 0)
    win_rate = float(summary.get("win_rate", 0.0) or 0.0)
    total_pnl_usd = float(summary.get("total_pnl_usd", 0.0) or 0.0)
    total_pnl_vnd = float(summary.get("total_pnl_vnd", 0.0) or 0.0)

    if total_trades <= 0:
        return f"📊 **{title}**\nChưa có giao dịch nào được ghi nhận."

    dot = "🟢" if total_pnl_usd >= 0 else "🔴"
    sign = "+" if total_pnl_usd >= 0 else "-"
    return (
        f"📊 **{title}**\n"
        f"Số lệnh: **{total_trades}** | Thắng: **{wins}/{total_trades}** (**{win_rate:.1f}%**)\n"
        f"Tổng Lời/Lỗ: {dot} **{sign}${abs(total_pnl_usd):,.2f}** (**{sign}{abs(total_pnl_vnd):,.0f} đ**)"
    )
