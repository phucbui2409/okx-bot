import unittest
from unittest.mock import MagicMock

import httpx

from core.okx_client import OKXClient


class TestOKXClient(unittest.TestCase):
    def test_strips_whitespace_from_credentials(self) -> None:
        client = OKXClient(" key ", " secret\n", " pass ", demo=True)
        try:
            self.assertEqual(client.api_key, "key")
            self.assertEqual(client.secret_key, "secret")
            self.assertEqual(client.passphrase, "pass")
        finally:
            client.close()

    def test_headers_include_demo_flag_only_in_demo_mode(self) -> None:
        demo_client = OKXClient("k", "s", "p", demo=True)
        live_client = OKXClient("k", "s", "p", demo=False)
        try:
            self.assertEqual(demo_client._headers("GET", "/api/v5/account/balance").get("x-simulated-trading"), "1")
            self.assertNotIn("x-simulated-trading", live_client._headers("GET", "/api/v5/account/balance"))
        finally:
            demo_client.close()
            live_client.close()

    def test_post_sends_compact_utf8_json_matching_signature(self) -> None:
        client = OKXClient("k", "secret", "p", demo=True)
        try:
            captured: dict = {}

            def fake_post(path: str, content: bytes, headers: dict[str, str]) -> httpx.Response:
                captured["path"] = path
                captured["content"] = content
                captured["headers"] = headers
                req = httpx.Request("POST", f"https://www.okx.com{path}", content=content, headers=headers)
                return httpx.Response(200, request=req, json={"code": "0", "data": [{"algoId": "1", "sCode": "0"}]})

            client._client.post = MagicMock(side_effect=fake_post)
            res = client.place_stop_loss("BTC-USDT", "0.02", "49500")
            self.assertEqual(res["data"][0]["algoId"], "1")

            body_bytes = captured["content"]
            self.assertIsInstance(body_bytes, bytes)
            body_str = body_bytes.decode("utf-8")
            self.assertNotIn(": ", body_str)
            self.assertNotIn(", ", body_str)

            ts = captured["headers"]["OK-ACCESS-TIMESTAMP"]
            expected_sign = client._sign(ts, "POST", "/api/v5/trade/order-algo", body_str)
            self.assertEqual(captured["headers"]["OK-ACCESS-SIGN"], expected_sign)
            self.assertEqual(captured["headers"]["x-simulated-trading"], "1")
        finally:
            client.close()

    def test_handle_response_surfaces_okx_error_code_and_hint_on_401(self) -> None:
        req = httpx.Request("POST", "https://www.okx.com/api/v5/trade/order-algo")
        resp = httpx.Response(
            401,
            request=req,
            json={"code": "50123", "msg": "This API Key does not have trading permission for the Crypto"},
        )
        with self.assertRaises(RuntimeError) as ctx:
            OKXClient._handle_response(resp, "place_stop_loss", check_item_code=True)
        err = str(ctx.exception)
        self.assertIn("HTTP 401", err)
        self.assertIn("code=50123", err)
        self.assertIn("This API Key does not have trading permission for the Crypto", err)
        self.assertIn("Crypto", err)
        self.assertIn("Gợi ý:", err)

    def test_handle_response_falls_back_to_http_status_error_for_non_json(self) -> None:
        req = httpx.Request("POST", "https://www.okx.com/api/v5/trade/order-algo")
        resp = httpx.Response(502, request=req, text="Bad Gateway")
        with self.assertRaises(httpx.HTTPStatusError):
            OKXClient._handle_response(resp, "place_stop_loss", check_item_code=True)


if __name__ == "__main__":
    unittest.main()
