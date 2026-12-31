import threading
import unittest
from unittest.mock import MagicMock, call, patch

from core.config import Config
from core.okx_client import OKXClient
from skills.sl_to_trailing import SLToTrailingSkill, parse_sl_steps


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

    @patch("skills.sl_to_trailing.notify")
    def test_steps_sl_through_multiple_levels_then_switches_to_trailing(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.place_stop_loss.side_effect = [
            {"code": "0", "data": [{"algoId": "sl0", "sCode": "0"}]},
            {"code": "0", "data": [{"algoId": "sl1", "sCode": "0"}]},
            {"code": "0", "data": [{"algoId": "sl2", "sCode": "0"}]},
            {"code": "0", "data": [{"algoId": "sl3", "sCode": "0"}]},
        ]
        # entry=50000: +1%=50500 (SL +0.2%=50100), +2%=51000 (SL +1.0%=50500),
        # +4%=52000 (SL +2.5%=51250), trigger +5%=52500
        client.get_last_price.side_effect = [50200.0, 50500.0, 51100.0, 52000.0, 52500.0]
        client.cancel_algo_order.return_value = {"code": "0", "data": [{"sCode": "0"}]}
        client.place_trailing_stop.return_value = {"code": "0", "data": [{"algoId": "tr1", "sCode": "0"}]}

        cfg = _make_cfg(trigger_pct=5.0, sl_steps="1.0:0.2,2.0:1.0,4.0:2.5")
        result = SLToTrailingSkill(client, cfg).run()

        self.assertEqual(result, "switched_to_trailing")
        self.assertEqual(
            client.place_stop_loss.call_args_list,
            [
                call("BTC-USDT", "0.02", "49500"),
                call("BTC-USDT", "0.02", "50100"),
                call("BTC-USDT", "0.02", "50500"),
                call("BTC-USDT", "0.02", "51250"),
            ],
        )
        self.assertEqual(
            client.cancel_algo_order.call_args_list,
            [
                call("BTC-USDT", "sl0"),
                call("BTC-USDT", "sl1"),
                call("BTC-USDT", "sl2"),
                call("BTC-USDT", "sl3"),
            ],
        )
        client.place_trailing_stop.assert_called_once_with("BTC-USDT", "0.02", "0.015")
        # 1 initial SL + 3 step moves + 1 switch to trailing = 5 notifications
        self.assertEqual(mock_notify.call_count, 5)

    @patch("skills.sl_to_trailing.notify")
    def test_detects_sl_filled_at_higher_step_in_step_only_mode(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.place_stop_loss.side_effect = [
            {"code": "0", "data": [{"algoId": "sl0", "sCode": "0"}]},
            {"code": "0", "data": [{"algoId": "sl2", "sCode": "0"}]},
        ]
        # Price jumps directly past +2.0% (51000 -> moves SL directly to +1.0% = 50500),
        # then drops to 50400 (<= 50500) where stepped SL fills.
        client.get_last_price.side_effect = [51200.0, 50400.0]
        client.cancel_algo_order.return_value = {"code": "0", "data": [{"sCode": "0"}]}
        client.get_algo_order_state.return_value = "effective"

        cfg = _make_cfg(trigger_pct=0.0, callback_pct=0.0, sl_steps="1.0:0.2,2.0:1.0,4.0:2.5")
        result = SLToTrailingSkill(client, cfg).run()

        self.assertEqual(result, "sl_filled")
        self.assertEqual(
            client.place_stop_loss.call_args_list,
            [
                call("BTC-USDT", "0.02", "49500"),
                call("BTC-USDT", "0.02", "50500"),
            ],
        )
        client.cancel_algo_order.assert_called_once_with("BTC-USDT", "sl0")
        client.get_algo_order_state.assert_called_once_with("sl2")
        client.place_trailing_stop.assert_not_called()
        # 1 initial SL + 1 jump to step 2 + 1 sl_filled = 3 notifications
        self.assertEqual(mock_notify.call_count, 3)

    @patch("skills.sl_to_trailing.notify")
    def test_step_place_failure_attempts_fallback_and_alerts(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.place_stop_loss.side_effect = [
            {"code": "0", "data": [{"algoId": "sl0", "sCode": "0"}]},
            RuntimeError("new SL rejected"),
            {"code": "0", "data": [{"algoId": "sl_fallback", "sCode": "0"}]},
        ]
        client.get_last_price.return_value = 50600.0
        client.cancel_algo_order.return_value = {"code": "0", "data": [{"sCode": "0"}]}

        cfg = _make_cfg(trigger_pct=5.0, sl_steps="1.0:0.2,2.0:1.0")
        result = SLToTrailingSkill(client, cfg).run()

        self.assertEqual(result, "sl_step_failed")
        self.assertEqual(
            client.place_stop_loss.call_args_list,
            [
                call("BTC-USDT", "0.02", "49500"),
                call("BTC-USDT", "0.02", "50100"),
                call("BTC-USDT", "0.02", "49500"),
            ],
        )
        self.assertEqual(mock_notify.call_count, 2)
        self.assertIn("LỖI", mock_notify.call_args_list[-1].args[1])

    @patch("skills.sl_to_trailing.notify")
    def test_stop_after_step_cancels_latest_algo_id(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.place_stop_loss.side_effect = [
            {"code": "0", "data": [{"algoId": "sl0", "sCode": "0"}]},
            {"code": "0", "data": [{"algoId": "sl1", "sCode": "0"}]},
        ]
        ev = threading.Event()

        def fake_price(_symbol: str) -> float:
            ev.set()
            return 50550.0

        client.get_last_price.side_effect = fake_price
        client.cancel_algo_order.return_value = {"code": "0", "data": [{"sCode": "0"}]}

        cfg = _make_cfg(trigger_pct=0.0, callback_pct=0.0, sl_steps="1.0:0.2")
        result = SLToTrailingSkill(client, cfg).run(stop_event=ev)

        self.assertEqual(result, "stopped")
        self.assertEqual(
            client.cancel_algo_order.call_args_list,
            [call("BTC-USDT", "sl0"), call("BTC-USDT", "sl1")],
        )
        self.assertEqual(mock_notify.call_count, 3)

    @patch("skills.sl_to_trailing.notify")
    def test_backwards_compatible_with_empty_sl_steps(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "12345", "sCode": "0"}]}
        client.get_last_price.side_effect = [50100.0, 50500.0]
        client.cancel_algo_order.return_value = {"code": "0", "data": [{"algoId": "12345", "sCode": "0"}]}
        client.place_trailing_stop.return_value = {"code": "0", "data": [{"algoId": "99999", "sCode": "0"}]}

        cfg = _make_cfg(sl_steps="")
        result = SLToTrailingSkill(client, cfg).run()

        self.assertEqual(result, "switched_to_trailing")
        client.place_stop_loss.assert_called_once_with("BTC-USDT", "0.02", "49500")
        client.cancel_algo_order.assert_called_once_with("BTC-USDT", "12345")
        client.place_trailing_stop.assert_called_once_with("BTC-USDT", "0.02", "0.015")
        self.assertEqual(mock_notify.call_count, 2)

    def test_parse_sl_steps_validation(self) -> None:
        self.assertEqual(parse_sl_steps("", 1.0), [])
        parsed = parse_sl_steps(" 2.0:1.0, 1.0:0.2 ", 1.0)
        self.assertEqual([(s.gain_pct, s.sl_pct) for s in parsed], [(1.0, 0.2), (2.0, 1.0)])

        for bad in [
            "1.0",
            "abc:0.2",
            "1.0:0.2,",
            "0:0.0",
            "1.0:1.0",
            "1.0:-1.0",
            "1.0:0.5,1.0:0.6",
            "1.0:0.5,2.0:0.4",
            "nan:0.2",
        ]:
            with self.assertRaises(ValueError, msg=f"Expected ValueError for {bad!r}"):
                parse_sl_steps(bad, 1.0)


if __name__ == "__main__":
    unittest.main()
