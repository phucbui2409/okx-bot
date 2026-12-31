import base64
import hashlib
import hmac
import json
from datetime import datetime, timezone
from typing import Any

import httpx


class OKXClient:
    """Minimal, keep-alive OKX v5 REST client."""

    BASE_URL = "https://www.okx.com"

    def __init__(self, api_key: str, secret_key: str, passphrase: str, demo: bool = True) -> None:
        self.api_key = api_key
        self.secret_key = secret_key
        self.passphrase = passphrase
        self.demo = demo
        self._client = httpx.Client(base_url=self.BASE_URL, timeout=5.0)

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

    @staticmethod
    def _ensure_ok(data: dict[str, Any], action: str) -> dict[str, Any]:
        if data.get("code") != "0":
            raise RuntimeError(f"OKX {action} failed: {data.get('msg')} | data={data.get('data')}")
        return data

    def get_last_price(self, inst_id: str) -> float:
        path = f"/api/v5/market/ticker?instId={inst_id}"
        resp = self._client.get(path)
        resp.raise_for_status()
        data = self._ensure_ok(resp.json(), "get_last_price")
        return float(data["data"][0]["last"])

    def place_stop_loss(self, inst_id: str, sz: str, sl_trigger_px: str) -> dict[str, Any]:
        path = "/api/v5/trade/order-algo"
        body_dict = {
            "instId": inst_id,
            "tdMode": "cash",
            "side": "sell",
            "ordType": "conditional",
            "sz": sz,
            "slTriggerPx": sl_trigger_px,
            "slOrdPx": "-1",
        }
        body = json.dumps(body_dict)
        resp = self._client.post(path, content=body, headers=self._headers("POST", path, body))
        resp.raise_for_status()
        return self._ensure_ok(resp.json(), "place_stop_loss")

    def cancel_algo_order(self, inst_id: str, algo_id: str) -> dict[str, Any]:
        path = "/api/v5/trade/cancel-algos"
        body = json.dumps([{"instId": inst_id, "algoId": algo_id}])
        resp = self._client.post(path, content=body, headers=self._headers("POST", path, body))
        resp.raise_for_status()
        return self._ensure_ok(resp.json(), "cancel_algo_order")

    def place_trailing_stop(self, inst_id: str, sz: str, callback_ratio: str) -> dict[str, Any]:
        path = "/api/v5/trade/order-algo"
        body_dict = {
            "instId": inst_id,
            "tdMode": "cash",
            "side": "sell",
            "ordType": "move_order_stop",
            "sz": sz,
            "callbackRatio": callback_ratio,
        }
        body = json.dumps(body_dict)
        resp = self._client.post(path, content=body, headers=self._headers("POST", path, body))
        resp.raise_for_status()
        return self._ensure_ok(resp.json(), "place_trailing_stop")
