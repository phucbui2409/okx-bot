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

    def test_place_market_buy_payload_and_signature(self) -> None:
        client = OKXClient("k", "secret", "p", demo=True)
        try:
            captured: dict = {}

            def fake_post(path: str, content: bytes, headers: dict[str, str]) -> httpx.Response:
                captured["path"] = path
                captured["content"] = content
                captured["headers"] = headers
                req = httpx.Request("POST", f"https://www.okx.com{path}", content=content, headers=headers)
                return httpx.Response(200, request=req, json={"code": "0", "data": [{"ordId": "b1", "sCode": "0"}]})

            client._client.post = MagicMock(side_effect=fake_post)
            res = client.place_market_buy("BTC-USDT", "300")
            self.assertEqual(res["data"][0]["ordId"], "b1")
            self.assertEqual(captured["path"], "/api/v5/trade/order")
            body_str = captured["content"].decode("utf-8")
            self.assertIn('"ordType":"market"', body_str)
            self.assertIn('"side":"buy"', body_str)
            self.assertIn('"sz":"300"', body_str)
            self.assertIn('"tgtCcy":"quote_ccy"', body_str)

            ts = captured["headers"]["OK-ACCESS-TIMESTAMP"]
            expected_sign = client._sign(ts, "POST", "/api/v5/trade/order", body_str)
            self.assertEqual(captured["headers"]["OK-ACCESS-SIGN"], expected_sign)
        finally:
            client.close()

    def test_place_market_sell_payload_and_signature(self) -> None:
        client = OKXClient("k", "secret", "p", demo=True)
        try:
            captured: dict = {}

            def fake_post(path: str, content: bytes, headers: dict[str, str]) -> httpx.Response:
                captured["path"] = path
                captured["content"] = content
                captured["headers"] = headers
                req = httpx.Request("POST", f"https://www.okx.com{path}", content=content, headers=headers)
                return httpx.Response(200, request=req, json={"code": "0", "data": [{"ordId": "m1", "sCode": "0"}]})

            client._client.post = MagicMock(side_effect=fake_post)
            res = client.place_market_sell("BTC-USDT", "0.01")
            self.assertEqual(res["data"][0]["ordId"], "m1")
            self.assertEqual(captured["path"], "/api/v5/trade/order")
            body_str = captured["content"].decode("utf-8")
            self.assertIn('"ordType":"market"', body_str)
            self.assertIn('"side":"sell"', body_str)
            self.assertIn('"sz":"0.01"', body_str)
            self.assertIn('"tgtCcy":"base_ccy"', body_str)

            ts = captured["headers"]["OK-ACCESS-TIMESTAMP"]
            expected_sign = client._sign(ts, "POST", "/api/v5/trade/order", body_str)
            self.assertEqual(captured["headers"]["OK-ACCESS-SIGN"], expected_sign)
        finally:
            client.close()

    def test_ensure_ok_rejects_bad_scode(self) -> None:
        with self.assertRaises(RuntimeError):
            OKXClient._ensure_ok(
                {"code": "0", "data": [{"sCode": "51006", "sMsg": "Order price invalid"}]},
                "place_stop_loss",
                check_item_code=True,
            )

    def test_ensure_ok_compares_scode_as_string(self) -> None:
        ok_data = OKXClient._ensure_ok(
            {"code": "0", "data": [{"sCode": 0, "ordId": "1"}]},
            "place_stop_loss",
            check_item_code=True,
        )
        self.assertEqual(ok_data["data"][0]["ordId"], "1")
        with self.assertRaises(RuntimeError):
            OKXClient._ensure_ok(
                {"code": "0", "data": [{"sCode": 51006, "sMsg": "Order price invalid"}]},
                "place_stop_loss",
                check_item_code=True,
            )

    def test_get_order_sends_signed_request_and_returns_item(self) -> None:
        client = OKXClient("k", "secret", "p", demo=True)
        try:
            captured: dict = {}

            def fake_get(path: str, headers: dict[str, str]) -> httpx.Response:
                captured["path"] = path
                captured["headers"] = headers
                req = httpx.Request("GET", f"https://www.okx.com{path}", headers=headers)
                return httpx.Response(
                    200,
                    request=req,
                    json={
                        "code": "0",
                        "data": [
                            {
                                "ordId": "b1",
                                "state": "filled",
                                "avgPx": "50123.4",
                                "accFillSz": "0.005985",
                                "fee": "-0.00000598",
                                "feeCcy": "BTC",
                            }
                        ],
                    },
                )

            client._client.get = MagicMock(side_effect=fake_get)
            order = client.get_order("BTC-USDT", "b1")
            self.assertEqual(captured["path"], "/api/v5/trade/order?instId=BTC-USDT&ordId=b1")
            self.assertEqual(order["avgPx"], "50123.4")
            self.assertEqual(order["accFillSz"], "0.005985")
            ts = captured["headers"]["OK-ACCESS-TIMESTAMP"]
            expected_sign = client._sign(ts, "GET", captured["path"])
            self.assertEqual(captured["headers"]["OK-ACCESS-SIGN"], expected_sign)
        finally:
            client.close()

    def test_get_algo_order_and_state_sends_signed_request(self) -> None:
        client = OKXClient("k", "secret", "p", demo=True)
        try:
            captured: dict = {}

            def fake_get(path: str, headers: dict[str, str]) -> httpx.Response:
                captured["path"] = path
                captured["headers"] = headers
                req = httpx.Request("GET", f"https://www.okx.com{path}", headers=headers)
                return httpx.Response(
                    200,
                    request=req,
                    json={
                        "code": "0",
                        "data": [{"algoId": "a1", "state": "effective", "actualPx": "51234.5", "ordId": "o1"}],
                    },
                )

            client._client.get = MagicMock(side_effect=fake_get)
            item = client.get_algo_order("a1")
            self.assertEqual(captured["path"], "/api/v5/trade/order-algo?algoId=a1")
            self.assertEqual(item["actualPx"], "51234.5")
            self.assertEqual(item["ordId"], "o1")
            self.assertEqual(client.get_algo_order_state("a1"), "effective")
        finally:
            client.close()

    def test_get_instrument_filters_fetches_and_caches(self) -> None:
        client = OKXClient("k", "secret", "p", demo=True)
        try:
            def fake_get(path: str, headers: dict[str, str]) -> httpx.Response:
                req = httpx.Request("GET", f"https://www.okx.com{path}", headers=headers)
                return httpx.Response(
                    200,
                    request=req,
                    json={
                        "code": "0",
                        "data": [{"instId": "BTC-USDT", "tickSz": "0.1", "lotSz": "0.00001", "minSz": "0.0001"}],
                    },
                )

            mock_get = MagicMock(side_effect=fake_get)
            client._client.get = mock_get

            f1 = client.get_instrument_filters("BTC-USDT")
            f2 = client.get_instrument_filters("BTC-USDT")

            self.assertEqual(f1, {"tickSz": "0.1", "lotSz": "0.00001", "minSz": "0.0001"})
            self.assertEqual(f2, f1)
            mock_get.assert_called_once_with(
                "/api/v5/public/instruments?instType=SPOT&instId=BTC-USDT",
                headers={"x-simulated-trading": "1"},
            )
        finally:
            client.close()

    def test_handle_response_falls_back_to_http_status_error_for_non_json(self) -> None:
        req = httpx.Request("POST", "https://www.okx.com/api/v5/trade/order-algo")
        resp = httpx.Response(502, request=req, text="Bad Gateway")
        with self.assertRaises(httpx.HTTPStatusError):
            OKXClient._handle_response(resp, "place_stop_loss", check_item_code=True)

    def test_get_last_price_resets_client_and_retries_once_on_read_timeout(self) -> None:
        client = OKXClient("k", "secret", "p", demo=True)
        try:
            self.assertEqual(client._client.timeout, httpx.Timeout(10.0, connect=5.0))

            old_client = MagicMock()
            old_client.get.side_effect = httpx.ReadTimeout("The read operation timed out")

            req = httpx.Request("GET", "https://www.okx.com/api/v5/market/ticker?instId=BTC-USDT")
            ok_resp = httpx.Response(200, request=req, json={"code": "0", "data": [{"last": "68000.5"}]})
            new_client = MagicMock()
            new_client.get.return_value = ok_resp

            client._client.close()
            client._client = old_client
            client._new_client = MagicMock(return_value=new_client)

            price = client.get_last_price("BTC-USDT")

            self.assertEqual(price, 68000.5)
            old_client.get.assert_called_once_with(
                "/api/v5/market/ticker?instId=BTC-USDT",
                headers={"x-simulated-trading": "1"},
            )
            old_client.close.assert_called_once()
            client._new_client.assert_called_once()
            self.assertIs(client._client, new_client)
            new_client.get.assert_called_once_with(
                "/api/v5/market/ticker?instId=BTC-USDT",
                headers={"x-simulated-trading": "1"},
            )
        finally:
            client.close()

    def test_get_last_price_raises_when_retry_also_times_out(self) -> None:
        client = OKXClient("k", "secret", "p", demo=False)
        try:
            old_client = MagicMock()
            old_client.get.side_effect = httpx.ReadTimeout("first timeout")
            new_client = MagicMock()
            new_client.get.side_effect = httpx.ReadTimeout("second timeout")

            client._client.close()
            client._client = old_client
            client._new_client = MagicMock(return_value=new_client)

            with self.assertRaises(httpx.ReadTimeout):
                client.get_last_price("BTC-USDT")

            old_client.close.assert_called_once()
            client._new_client.assert_called_once()
            new_client.get.assert_called_once_with("/api/v5/market/ticker?instId=BTC-USDT", headers={})
        finally:
            client.close()

    def test_get_candles_filters_unconfirmed_and_sorts_old_to_new(self) -> None:
        client = OKXClient("k", "secret", "p", demo=True)
        try:
            rows = [
                ["3000", "102", "104", "101", "103.5", "10", "10", "1000", "0"],  # nến đang chạy
                ["2000", "101", "103", "100", "102.0", "10", "10", "1000", "1"],
                ["1000", "100", "102", "99", "101.25", "10", "10", "1000", "1"],
            ]

            def fake_get(path: str, headers: dict[str, str]) -> httpx.Response:
                req = httpx.Request("GET", f"https://www.okx.com{path}", headers=headers)
                return httpx.Response(200, request=req, json={"code": "0", "data": rows})

            mock_get = MagicMock(side_effect=fake_get)
            client._client.get = mock_get

            closed = client.get_candles("BTC-USDT", bar="15m", limit=50, closed_only=True)
            self.assertEqual(closed, [101.25, 102.0])
            mock_get.assert_called_with(
                "/api/v5/market/candles?instId=BTC-USDT&bar=15m&limit=50",
                headers={"x-simulated-trading": "1"},
            )

            all_candles = client.get_candles("BTC-USDT", bar="15m", limit=50, closed_only=False)
            self.assertEqual(all_candles, [101.25, 102.0, 103.5])

            with self.assertRaises(ValueError):
                client.get_candles("BTC-USDT", limit=0)
        finally:
            client.close()

    def test_get_candles_with_volume_filters_unconfirmed_and_sorts_old_to_new(self) -> None:
        client = OKXClient("k", "secret", "p", demo=True)
        try:
            rows = [
                ["3000", "102", "104", "101", "103.5", "55.5", "10", "1000", "0"],  # nến đang chạy
                ["2000", "101", "103", "100", "102.0", "20.25", "10", "1000", "1"],
                ["1000", "100", "102", "99", "101.25", "12.5", "10", "1000", "1"],
            ]

            def fake_get(path: str, headers: dict[str, str]) -> httpx.Response:
                req = httpx.Request("GET", f"https://www.okx.com{path}", headers=headers)
                return httpx.Response(200, request=req, json={"code": "0", "data": rows})

            mock_get = MagicMock(side_effect=fake_get)
            client._client.get = mock_get

            closed = client.get_candles_with_volume("BTC-USDT", bar="15m", limit=50, closed_only=True)
            self.assertEqual(closed, [(1000, 101.25, 12.5), (2000, 102.0, 20.25)])
            mock_get.assert_called_with(
                "/api/v5/market/candles?instId=BTC-USDT&bar=15m&limit=50",
                headers={"x-simulated-trading": "1"},
            )

            all_candles = client.get_candles_with_volume("BTC-USDT", bar="15m", limit=50, closed_only=False)
            self.assertEqual(all_candles, [(1000, 101.25, 12.5), (2000, 102.0, 20.25), (3000, 103.5, 55.5)])

            with self.assertRaises(ValueError):
                client.get_candles_with_volume("BTC-USDT", limit=0)
        finally:
            client.close()

    def test_get_candles_resets_client_and_retries_once_on_transient_error(self) -> None:
        client = OKXClient("k", "secret", "p", demo=False)
        try:
            old_client = MagicMock()
            old_client.get.side_effect = httpx.RemoteProtocolError("Server disconnected")

            req = httpx.Request("GET", "https://www.okx.com/api/v5/market/candles?instId=BTC-USDT&bar=15m&limit=100")
            ok_resp = httpx.Response(
                200,
                request=req,
                json={
                    "code": "0",
                    "data": [
                        ["2000", "100", "102", "99", "101.5", "1", "1", "100", "1"],
                        ["1000", "99", "101", "98", "100.0", "1", "1", "100", "1"],
                    ],
                },
            )
            new_client = MagicMock()
            new_client.get.return_value = ok_resp

            client._client.close()
            client._client = old_client
            client._new_client = MagicMock(return_value=new_client)

            closes = client.get_candles("BTC-USDT")

            self.assertEqual(closes, [100.0, 101.5])
            old_client.close.assert_called_once()
            client._new_client.assert_called_once()
            new_client.get.assert_called_once_with(
                "/api/v5/market/candles?instId=BTC-USDT&bar=15m&limit=100",
                headers={},
            )
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main()
