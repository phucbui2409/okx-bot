import base64
import hashlib
import hmac
import json
import math
from datetime import datetime, timezone
from typing import Any

import httpx


class OKXClient:
    """Minimal, keep-alive OKX v5 REST client."""

    BASE_URL = "https://www.okx.com"
    _DEFAULT_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
    _TRANSIENT_PRICE_ERRORS = (httpx.ReadTimeout, httpx.ConnectTimeout, httpx.RemoteProtocolError)
    _ERROR_HINTS: dict[str, str] = {
        "50101": "API Key không khớp môi trường Demo/Live (kiểm tra lại Chế độ Demo / OKX_DEMO).",
        "50105": "Sai Passphrase (kiểm tra lại OKX_PASSPHRASE trong .env).",
        "50110": "IP hiện tại chưa nằm trong IP whitelist của API Key trên OKX.",
        "50111": "OKX_API_KEY không hợp lệ.",
        "50113": "Sai chữ ký HMAC (kiểm tra lại OKX_SECRET_KEY trong .env).",
        "50119": "API Key không tồn tại hoặc không khớp môi trường Demo/Live.",
        "50120": "API Key chưa có quyền Trade (vào OKX → API → Edit Key → bật quyền Trade).",
        "50123": (
            "API Key chưa có quyền giao dịch Crypto "
            "(vào OKX → Demo/Live → API → Edit Key → bật quyền Trade cho Crypto / All markets)."
        ),
    }

    def __init__(self, api_key: str, secret_key: str, passphrase: str, demo: bool = True) -> None:
        self.api_key = api_key.strip()
        self.secret_key = secret_key.strip()
        self.passphrase = passphrase.strip()
        self.demo = demo
        self._client = self._new_client()
        self._instrument_filters_cache: dict[str, dict[str, str]] = {}

    def _new_client(self) -> httpx.Client:
        return httpx.Client(base_url=self.BASE_URL, timeout=self._DEFAULT_TIMEOUT)

    def reset_client(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass
        self._client = self._new_client()

    def close(self) -> None:
        self._client.close()

    def _timestamp(self) -> str:
        return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def _sign(self, timestamp: str, method: str, request_path: str, body: str = "") -> str:
        payload = f"{timestamp}{method.upper()}{request_path}{body}".encode("utf-8")
        digest = hmac.new(self.secret_key.encode("utf-8"), payload, hashlib.sha256).digest()
        return base64.b64encode(digest).decode("utf-8")

    def _headers(self, method: str, request_path: str, body: str = "") -> dict[str, str]:
        ts = self._timestamp()
        headers = {
            "OK-ACCESS-KEY": self.api_key,
            "OK-ACCESS-SIGN": self._sign(ts, method, request_path, body),
            "OK-ACCESS-TIMESTAMP": ts,
            "OK-ACCESS-PASSPHRASE": self.passphrase,
            "Content-Type": "application/json",
        }
        if self.demo:
            headers["x-simulated-trading"] = "1"
        return headers

    @classmethod
    def _ensure_ok(cls, data: dict[str, Any], action: str, check_item_code: bool = False) -> dict[str, Any]:
        code = str(data.get("code", ""))
        if code != "0":
            hint = cls._ERROR_HINTS.get(code)
            suffix = f" | Gợi ý: {hint}" if hint else ""
            raise RuntimeError(
                f"OKX {action} failed (code={code}): {data.get('msg')} | data={data.get('data')}{suffix}"
            )
        items = data.get("data")
        if not items:
            raise RuntimeError(f"OKX {action} returned empty data: {data}")
        if check_item_code and str(items[0].get("sCode", "0")) != "0":
            raise RuntimeError(f"OKX {action} rejected: {items[0].get('sMsg')} (sCode={items[0].get('sCode')})")
        return data

    @classmethod
    def _handle_response(cls, resp: httpx.Response, action: str, check_item_code: bool = False) -> dict[str, Any]:
        data: Any = None
        try:
            data = resp.json()
        except ValueError:
            data = None

        if resp.is_error:
            if isinstance(data, dict) and ("code" in data or "msg" in data):
                code = str(data.get("code", ""))
                msg = data.get("msg", "")
                hint = cls._ERROR_HINTS.get(code)
                suffix = f" | Gợi ý: {hint}" if hint else ""
                raise RuntimeError(f"OKX {action} failed (HTTP {resp.status_code}, code={code}): {msg}{suffix}")
            resp.raise_for_status()

        if not isinstance(data, dict):
            raise RuntimeError(f"OKX {action} returned non-JSON response (HTTP {resp.status_code})")

        return cls._ensure_ok(data, action, check_item_code=check_item_code)

    def _post(self, path: str, payload: Any, action: str) -> dict[str, Any]:
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        resp = self._client.post(path, content=body.encode("utf-8"), headers=self._headers("POST", path, body))
        return self._handle_response(resp, action, check_item_code=True)

    def get_last_price(self, inst_id: str) -> float:
        path = f"/api/v5/market/ticker?instId={inst_id}"
        headers = {"x-simulated-trading": "1"} if self.demo else {}
        try:
            resp = self._client.get(path, headers=headers)
        except self._TRANSIENT_PRICE_ERRORS:
            self.reset_client()
            resp = self._client.get(path, headers=headers)
        data = self._handle_response(resp, "get_last_price")
        return float(data["data"][0]["last"])

    def _fetch_candles_raw(self, inst_id: str, bar: str, limit: int, action: str) -> list[Any]:
        if limit <= 0:
            raise ValueError("limit phải > 0")
        path = f"/api/v5/market/candles?instId={inst_id}&bar={bar}&limit={limit}"
        headers = {"x-simulated-trading": "1"} if self.demo else {}
        try:
            resp = self._client.get(path, headers=headers)
        except self._TRANSIENT_PRICE_ERRORS:
            self.reset_client()
            resp = self._client.get(path, headers=headers)
        data = self._handle_response(resp, action)
        return data["data"]

    def get_candles_with_volume(
        self,
        inst_id: str,
        bar: str = "15m",
        limit: int = 100,
        closed_only: bool = True,
    ) -> list[tuple[int, float, float]]:
        rows = self._fetch_candles_raw(inst_id, bar, limit, "get_candles_with_volume")
        by_ts: dict[int, tuple[float, float]] = {}
        for row in rows:
            if not isinstance(row, (list, tuple)) or len(row) < 6:
                continue
            if closed_only and len(row) > 8 and str(row[8]) == "0":
                continue
            ts = int(row[0])
            close = float(row[4])
            vol = float(row[5])
            if not math.isfinite(close) or close <= 0:
                continue
            if not math.isfinite(vol) or vol < 0:
                continue
            by_ts[ts] = (close, vol)
        return [(ts, by_ts[ts][0], by_ts[ts][1]) for ts in sorted(by_ts)]

    def get_candles(
        self,
        inst_id: str,
        bar: str = "15m",
        limit: int = 100,
        closed_only: bool = True,
    ) -> list[float]:
        rows = self._fetch_candles_raw(inst_id, bar, limit, "get_candles")
        by_ts: dict[int, float] = {}
        for row in rows:
            if not isinstance(row, (list, tuple)) or len(row) < 5:
                continue
            if closed_only and len(row) > 8 and str(row[8]) == "0":
                continue
            ts = int(row[0])
            close = float(row[4])
            if not math.isfinite(close) or close <= 0:
                continue
            by_ts[ts] = close
        return [by_ts[ts] for ts in sorted(by_ts)]

    def get_instrument_filters(self, inst_id: str) -> dict[str, str]:
        cached = self._instrument_filters_cache.get(inst_id)
        if cached is not None:
            return cached
        path = f"/api/v5/public/instruments?instType=SPOT&instId={inst_id}"
        headers = {"x-simulated-trading": "1"} if self.demo else {}
        resp = self._client.get(path, headers=headers)
        data = self._handle_response(resp, "get_instrument_filters")
        item = data["data"][0]
        filters = {
            "tickSz": str(item.get("tickSz", "")),
            "lotSz": str(item.get("lotSz", "")),
            "minSz": str(item.get("minSz", "")),
        }
        self._instrument_filters_cache[inst_id] = filters
        return filters

    def get_order(self, inst_id: str, ord_id: str) -> dict[str, Any]:
        path = f"/api/v5/trade/order?instId={inst_id}&ordId={ord_id}"
        resp = self._client.get(path, headers=self._headers("GET", path))
        data = self._handle_response(resp, "get_order")
        return data["data"][0]

    def get_algo_order(self, algo_id: str) -> dict[str, Any]:
        path = f"/api/v5/trade/order-algo?algoId={algo_id}"
        resp = self._client.get(path, headers=self._headers("GET", path))
        data = self._handle_response(resp, "get_algo_order")
        return data["data"][0]

    def get_algo_order_state(self, algo_id: str) -> str:
        return str(self.get_algo_order(algo_id).get("state", ""))

    def place_stop_loss(self, inst_id: str, sz: str, sl_trigger_px: str) -> dict[str, Any]:
        return self._post(
            "/api/v5/trade/order-algo",
            {
                "instId": inst_id,
                "tdMode": "cash",
                "side": "sell",
                "ordType": "conditional",
                "sz": sz,
                "slTriggerPx": sl_trigger_px,
                "slOrdPx": "-1",
            },
            "place_stop_loss",
        )

    def cancel_algo_order(self, inst_id: str, algo_id: str) -> dict[str, Any]:
        return self._post(
            "/api/v5/trade/cancel-algos",
            [{"instId": inst_id, "algoId": algo_id}],
            "cancel_algo_order",
        )

    def place_market_buy(self, inst_id: str, quote_sz: str) -> dict[str, Any]:
        return self._post(
            "/api/v5/trade/order",
            {
                "instId": inst_id,
                "tdMode": "cash",
                "side": "buy",
                "ordType": "market",
                "sz": quote_sz,
                "tgtCcy": "quote_ccy",
            },
            "place_market_buy",
        )

    def place_market_sell(self, inst_id: str, sz: str) -> dict[str, Any]:
        return self._post(
            "/api/v5/trade/order",
            {
                "instId": inst_id,
                "tdMode": "cash",
                "side": "sell",
                "ordType": "market",
                "sz": sz,
                "tgtCcy": "base_ccy",
            },
            "place_market_sell",
        )

    def place_trailing_stop(self, inst_id: str, sz: str, callback_ratio: str) -> dict[str, Any]:
        return self._post(
            "/api/v5/trade/order-algo",
            {
                "instId": inst_id,
                "tdMode": "cash",
                "side": "sell",
                "ordType": "move_order_stop",
                "sz": sz,
                "callbackRatio": callback_ratio,
            },
            "place_trailing_stop",
        )
