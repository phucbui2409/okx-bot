import threading
import unittest
from unittest.mock import MagicMock, patch

from core.config import Config
from core.okx_client import OKXClient
from skills.sl_to_trailing import SLToTrailingSkill


def _make_cfg(**overrides) -> Config:
    base = dict(
        api_key="k",
        secret_key="s",
        passphrase="p",
        demo=True,
        symbol="BTC-USDT",
        entry_price=50000.0,
        size_base=0.02,
        sl_pct=1.0,
        trigger_pct=1.0,
        callback_pct=1.5,
        poll_interval_sec=0.0,
    )
    base.update(overrides)
    return Config(**base)


class TestSLToTrailingSkill(unittest.TestCase):
    @patch("skills.sl_to_trailing.notify")
    def test_switches_to_trailing_when_trigger_hit(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "12345", "sCode": "0"}]}
        client.get_last_price.side_effect = [49900.0, 50200.0, 50500.0]
        client.cancel_algo_order.return_value = {"code": "0", "data": [{"algoId": "12345", "sCode": "0"}]}
        client.place_trailing_stop.return_value = {"code": "0", "data": [{"algoId": "99999", "sCode": "0"}]}

        skill = SLToTrailingSkill(client, _make_cfg())
        result = skill.run()

        self.assertEqual(result, "switched_to_trailing")
        client.place_stop_loss.assert_called_once_with("BTC-USDT", "0.02", "49500")
        client.cancel_algo_order.assert_called_once_with("BTC-USDT", "12345")
        client.place_trailing_stop.assert_called_once_with("BTC-USDT", "0.02", "0.015")
        self.assertEqual(mock_notify.call_count, 2)

    @patch("skills.sl_to_trailing.notify")
    def test_stops_safely_if_cancel_sl_fails(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "12345", "sCode": "0"}]}
        client.get_last_price.return_value = 50600.0
        client.cancel_algo_order.side_effect = RuntimeError("already filled")

        skill = SLToTrailingSkill(client, _make_cfg())
        result = skill.run()

        self.assertEqual(result, "sl_cancel_failed")
        client.place_trailing_stop.assert_not_called()
        self.assertEqual(mock_notify.call_count, 2)

    @patch("skills.sl_to_trailing.notify")
    def test_replaces_sl_if_trailing_stop_fails(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "12345", "sCode": "0"}]}
        client.get_last_price.return_value = 50600.0
        client.cancel_algo_order.return_value = {"code": "0", "data": [{"algoId": "12345", "sCode": "0"}]}
        client.place_trailing_stop.side_effect = RuntimeError("API error")

        skill = SLToTrailingSkill(client, _make_cfg())
        result = skill.run()

        self.assertEqual(result, "trailing_failed")
        self.assertEqual(client.place_stop_loss.call_count, 2)
        self.assertEqual(mock_notify.call_count, 2)

    def test_rejects_invalid_config(self) -> None:
        client = MagicMock()
        for bad in [{"entry_price": 0.0}, {"sl_pct": 100.0}, {"trigger_pct": 0.0}, {"callback_pct": 0.0}]:
            with self.assertRaises(ValueError):
                SLToTrailingSkill(client, _make_cfg(**bad)).run()

    @patch("skills.sl_to_trailing.notify")
    def test_stop_event_stops_loop(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "12345", "sCode": "0"}]}
        client.cancel_algo_order.return_value = {"code": "0", "data": [{"algoId": "12345", "sCode": "0"}]}
        ev = threading.Event()
        ev.set()

        result = SLToTrailingSkill(client, _make_cfg()).run(stop_event=ev)
        self.assertEqual(result, "stopped")
        client.get_last_price.assert_not_called()
        client.cancel_algo_order.assert_called_once_with("BTC-USDT", "12345")
        self.assertEqual(mock_notify.call_count, 2)

    @patch("skills.sl_to_trailing.notify")
    def test_detects_sl_filled_when_price_drops(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "12345", "sCode": "0"}]}
        client.get_last_price.return_value = 49400.0
        client.get_algo_order_state.return_value = "effective"

        result = SLToTrailingSkill(client, _make_cfg()).run()
        self.assertEqual(result, "sl_filled")
        client.get_algo_order_state.assert_called_once_with("12345")
        client.cancel_algo_order.assert_not_called()
        client.place_trailing_stop.assert_not_called()
        self.assertEqual(mock_notify.call_count, 2)

    def test_ensure_ok_rejects_bad_scode(self) -> None:
        with self.assertRaises(RuntimeError):
            OKXClient._ensure_ok(
                {"code": "0", "data": [{"sCode": "51006", "sMsg": "Order price invalid"}]},
                "place_stop_loss",
                check_item_code=True,
            )


if __name__ == "__main__":
    unittest.main()
