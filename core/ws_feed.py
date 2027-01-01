import asyncio
import json
import logging
import math
import threading
import time
from typing import Any

try:
    import websockets  # type: ignore[import-not-found]
except ImportError:
    websockets = None

log = logging.getLogger(__name__)

OKX_WS_PUBLIC_LIVE = "wss://ws.okx.com:8443/ws/v5/public"
OKX_WS_PUBLIC_DEMO = "wss://wspap.okx.com:8443/ws/v5/public?brokerId=9999"
DEFAULT_STALE_SEC = 5.0
_RECONNECT_DELAY_SEC = 2.0
_PING_INTERVAL_SEC = 15.0


class OKXPriceFeed:
    """Lightweight OKX public WebSocket ticker feed with automatic REST fallback.

    If the optional `websockets` package is installed, receives real-time ticker prices
    in a daemon background thread. If `websockets` is unavailable, disconnected, fails,
    or the cached price is older than `stale_sec` (default 5s), transparently falls back
    to `client.get_last_price(inst_id)`.
    """

    def __init__(
        self,
        client: Any,
        inst_id: str,
        demo: bool | None = None,
        stale_sec: float = DEFAULT_STALE_SEC,
        ws_url: str | None = None,
    ) -> None:
        self.client = client
        self.inst_id = inst_id.strip().upper()
        self.demo = bool(getattr(client, "demo", True)) if demo is None else bool(demo)
        self.stale_sec = float(stale_sec)
        self.ws_url = ws_url or (OKX_WS_PUBLIC_DEMO if self.demo else OKX_WS_PUBLIC_LIVE)

        self._lock = threading.Lock()
        self._last_price: float | None = None
        self._last_ts: float = 0.0
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    @staticmethod
    def websockets_available() -> bool:
        return websockets is not None

    def __enter__(self) -> "OKXPriceFeed":
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    def start(self) -> bool:
        """Start background WebSocket listener if `websockets` is installed."""
        if websockets is None:
            log.debug("Thư viện websockets chưa cài đặt — OKXPriceFeed dùng REST fallback.")
            return False
        if self._thread and self._thread.is_alive():
            return True
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name=f"okx-ws-{self.inst_id}",
            daemon=True,
        )
        self._thread.start()
        return True

    def stop(self) -> None:
        """Stop background WebSocket listener cleanly."""
        self._stop_event.set()
        thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._thread = None

    def _update_price(self, price: float, ts: float | None = None) -> None:
        if not isinstance(price, (int, float)) or isinstance(price, bool):
            return
        val = float(price)
        if not math.isfinite(val) or val <= 0:
            return
        with self._lock:
            self._last_price = val
            self._last_ts = time.monotonic() if ts is None else float(ts)

    @staticmethod
    def _parse_ticker_price(raw_msg: Any) -> float | None:
        if not isinstance(raw_msg, str) or not raw_msg or raw_msg == "pong":
            return None
        try:
            payload = json.loads(raw_msg)
        except ValueError:
            return None
        if not isinstance(payload, dict):
            return None
        items = payload.get("data")
        if not isinstance(items, list) or not items or not isinstance(items[0], dict):
            return None
        raw_last = items[0].get("last")
        if raw_last is None or raw_last == "":
            return None
        try:
            price = float(raw_last)
        except (TypeError, ValueError):
            return None
        return price if (math.isfinite(price) and price > 0) else None

    def is_fresh(self, now: float | None = None) -> bool:
        cur = time.monotonic() if now is None else float(now)
        with self._lock:
            return self._last_price is not None and (cur - self._last_ts) <= self.stale_sec

    def get_last_price(self, inst_id: str | None = None) -> float:
        """Return fresh WebSocket price if available, else fall back to REST."""
        target = (inst_id or self.inst_id).strip().upper()
        if target == self.inst_id:
            now = time.monotonic()
            with self._lock:
                if self._last_price is not None and (now - self._last_ts) <= self.stale_sec:
                    return self._last_price
        return self.client.get_last_price(target)

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                asyncio.run(self._listen_once())
            except Exception as exc:
                if not self._stop_event.is_set():
                    log.warning("OKX WebSocket price feed lỗi (fallback REST): %s", exc)
            if not self._stop_event.is_set():
                self._stop_event.wait(_RECONNECT_DELAY_SEC)

    async def _listen_once(self) -> None:
        if websockets is None:
            return
        sub_msg = json.dumps(
            {
                "op": "subscribe",
                "args": [{"channel": "tickers", "instId": self.inst_id}],
            },
            separators=(",", ":"),
        )
        async with websockets.connect(self.ws_url, open_timeout=5, close_timeout=2) as ws:
            await ws.send(sub_msg)
            last_activity = time.monotonic()
            while not self._stop_event.is_set():
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                except asyncio.TimeoutError:
                    if time.monotonic() - last_activity >= _PING_INTERVAL_SEC:
                        await ws.send("ping")
                        last_activity = time.monotonic()
                    continue
                last_activity = time.monotonic()
                price = self._parse_ticker_price(raw)
                if price is not None:
                    self._update_price(price)
