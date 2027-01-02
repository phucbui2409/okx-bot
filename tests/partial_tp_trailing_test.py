import threading
import unittest
from unittest.mock import MagicMock, call, patch

from core.config import Config
from skills.partial_tp_trailing import PartialTPTrailingSkill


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
        partial_pct=50.0,
        poll_interval_sec=0.0,
        active_skill="partial_tp_trailing",
    )
    base.update(overrides)
    return Config(**base)


class TestPartialTPTrailingSkill(unittest.TestCase):
    def setUp(self) -> None:
        self._mock_io: dict[str, MagicMock] = {}
        for target in (
            "skills.partial_tp_trailing.save_state",
            "skills.partial_tp_trailing.clear_state",
            "skills.partial_tp_trailing.record_trade",
            "skills.common.record_trade",
        ):
            patcher = patch(target)
            self._mock_io[target] = patcher.start()
            self.addCleanup(patcher.stop)

    @patch("skills.partial_tp_trailing.notify")
    def test_partial_tp_and_trailing_when_trigger_hit(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "sl1", "sCode": "0"}]}
        client.get_last_price.side_effect = [49900.0, 50200.0, 50500.0]
        client.cancel_algo_order.return_value = {"code": "0", "data": [{"algoId": "sl1", "sCode": "0"}]}
        client.place_market_sell.return_value = {"code": "0", "data": [{"ordId": "m1", "sCode": "0"}]}
        client.place_trailing_stop.return_value = {"code": "0", "data": [{"algoId": "tr1", "sCode": "0"}]}

        result = PartialTPTrailingSkill(client, _make_cfg()).run()

        self.assertEqual(result, "partial_tp_and_trailing")
        client.place_stop_loss.assert_called_once_with("BTC-USDT", "0.02", "49500")
        client.cancel_algo_order.assert_called_once_with("BTC-USDT", "sl1")
        client.place_market_sell.assert_called_once_with("BTC-USDT", "0.01")
        client.place_trailing_stop.assert_called_once_with("BTC-USDT", "0.01", "0.015")
        self.assertEqual(mock_notify.call_count, 2)
        self._mock_io["skills.partial_tp_trailing.record_trade"].assert_called_once()
        entry = self._mock_io["skills.partial_tp_trailing.record_trade"].call_args.args[0]
        self.assertEqual(entry["symbol"], "BTC-USDT")
        self.assertEqual(entry["skill"], "partial_tp_trailing")
        self.assertEqual(entry["algo_id"], "m1")
        self.assertAlmostEqual(entry["sell_price"], 50500.0, places=4)
        self.assertAlmostEqual(entry["size"], 0.01, places=6)
        self.assertTrue(entry["demo"])
        # cost=500, gross=505, buy_fee=0.5, sell_fee=0.505 -> pnl = 5 - 1.005 = 3.995
        self.assertAlmostEqual(entry["pnl_usd"], 3.995, places=4)

    @patch("skills.partial_tp_trailing.notify")
    def test_partial_tp_records_actual_fill_from_get_order_even_if_trailing_fails(
        self, mock_notify: MagicMock
    ) -> None:
        client = MagicMock()
        client.place_stop_loss.side_effect = [
            {"code": "0", "data": [{"algoId": "sl1", "sCode": "0"}]},
            {"code": "0", "data": [{"algoId": "sl_remain", "sCode": "0"}]},
        ]
        client.get_last_price.return_value = 51000.0
        client.cancel_algo_order.return_value = {"code": "0", "data": [{"sCode": "0"}]}
        client.place_market_sell.return_value = {"code": "0", "data": [{"ordId": "m_live_1", "sCode": "0"}]}
        client.get_order.return_value = {
            "ordId": "m_live_1",
            "avgPx": "51200",
            "accFillSz": "0.01",
            "fee": "-0.40",
            "feeCcy": "USDT",
        }
        client.place_trailing_stop.side_effect = RuntimeError("trailing rejected")

        cfg = _make_cfg(demo=False, dca_enabled=True)
        result = PartialTPTrailingSkill(client, cfg).run()

        self.assertEqual(result, "trailing_failed")
        mock_record = self._mock_io["skills.partial_tp_trailing.record_trade"]
        mock_record.assert_called_once()
        entry = mock_record.call_args.args[0]
        self.assertFalse(entry["demo"])
        self.assertEqual(entry["algo_id"], "m_live_1")
        self.assertAlmostEqual(entry["sell_price"], 51200.0, places=4)
        # dca_enabled=True -> buy_fee=0, sell_fee=0.40 -> pnl = (512 - 500) - 0.40 = 11.60
        self.assertAlmostEqual(entry["pnl_usd"], 11.60, places=4)
        self.assertEqual(mock_notify.call_count, 2)

    @patch("skills.partial_tp_trailing.notify")
    def test_custom_partial_pct_preserves_exact_total_size(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "sl1", "sCode": "0"}]}
        client.get_last_price.return_value = 51000.0
        client.cancel_algo_order.return_value = {"code": "0", "data": [{"sCode": "0"}]}
        client.place_market_sell.return_value = {"code": "0", "data": [{"ordId": "m1", "sCode": "0"}]}
        client.place_trailing_stop.return_value = {"code": "0", "data": [{"algoId": "tr1", "sCode": "0"}]}

        cfg = _make_cfg(size_base=0.03, partial_pct=33.33, callback_pct=0.8)
        result = PartialTPTrailingSkill(client, cfg).run()

        self.assertEqual(result, "partial_tp_and_trailing")
        client.place_market_sell.assert_called_once_with("BTC-USDT", "0.009999")
        client.place_trailing_stop.assert_called_once_with("BTC-USDT", "0.020001", "0.008")
        self.assertEqual(mock_notify.call_count, 2)

    @patch("skills.partial_tp_trailing.notify")
    def test_detects_sl_filled_when_price_drops(self, mock_notify: MagicMock) -> None:
        from skills.common import notify_algo_filled

        for state in ("effective", "canceled", "order_failed"):
            with self.subTest(state=state):
                mock_notify.reset_mock()
                client = MagicMock()
                client.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "sl1", "sCode": "0"}]}
                client.get_last_price.return_value = 49400.0
                client.get_algo_order_state.return_value = state

                with patch("skills.partial_tp_trailing.notify_algo_filled", wraps=notify_algo_filled) as spy_filled:
                    result = PartialTPTrailingSkill(client, _make_cfg()).run()

                expected_status = "sl_filled" if state == "effective" else f"sl_{state}"
                self.assertEqual(result, expected_status)
                client.get_algo_order_state.assert_called_once_with("sl1")
                client.cancel_algo_order.assert_not_called()
                client.place_market_sell.assert_not_called()
                client.place_trailing_stop.assert_not_called()
                self.assertEqual(mock_notify.call_count, 2)
                if state == "effective":
                    spy_filled.assert_called_once()
                    self.assertIsInstance(spy_filled.call_args.args[3], str)
                    self.assertEqual(spy_filled.call_args.args[3], "0.02")
                else:
                    spy_filled.assert_not_called()

    @patch("skills.partial_tp_trailing.notify")
    def test_stops_safely_if_cancel_sl_fails(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "sl1", "sCode": "0"}]}
        client.get_last_price.return_value = 50600.0
        client.cancel_algo_order.side_effect = RuntimeError("already filled")

        result = PartialTPTrailingSkill(client, _make_cfg()).run()

        self.assertEqual(result, "sl_cancel_failed")
        client.place_market_sell.assert_not_called()
        client.place_trailing_stop.assert_not_called()
        self.assertEqual(mock_notify.call_count, 2)

    @patch("skills.partial_tp_trailing.notify")
    def test_restores_full_sl_if_market_sell_fails(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.place_stop_loss.side_effect = [
            {"code": "0", "data": [{"algoId": "sl1", "sCode": "0"}]},
            {"code": "0", "data": [{"algoId": "sl_restore", "sCode": "0"}]},
        ]
        client.get_last_price.return_value = 50600.0
        client.cancel_algo_order.return_value = {"code": "0", "data": [{"sCode": "0"}]}
        client.place_market_sell.side_effect = RuntimeError("market sell rejected")

        result = PartialTPTrailingSkill(client, _make_cfg()).run()

        self.assertEqual(result, "partial_tp_failed")
        self.assertEqual(
            client.place_stop_loss.call_args_list,
            [
                call("BTC-USDT", "0.02", "49500"),
                call("BTC-USDT", "0.02", "49500"),
            ],
        )
        client.place_trailing_stop.assert_not_called()
        self.assertEqual(mock_notify.call_count, 2)
        self.assertIn("sl_restore", mock_notify.call_args_list[-1].args[1])

    @patch("skills.partial_tp_trailing.notify")
    def test_restores_remaining_sl_if_trailing_stop_fails(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.place_stop_loss.side_effect = [
            {"code": "0", "data": [{"algoId": "sl1", "sCode": "0"}]},
            {"code": "0", "data": [{"algoId": "sl_remain", "sCode": "0"}]},
        ]
        client.get_last_price.return_value = 50600.0
        client.cancel_algo_order.return_value = {"code": "0", "data": [{"sCode": "0"}]}
        client.place_market_sell.return_value = {"code": "0", "data": [{"ordId": "m1", "sCode": "0"}]}
        client.place_trailing_stop.side_effect = RuntimeError("trailing rejected")

        result = PartialTPTrailingSkill(client, _make_cfg()).run()

        self.assertEqual(result, "trailing_failed")
        client.place_market_sell.assert_called_once_with("BTC-USDT", "0.01")
        self.assertEqual(
            client.place_stop_loss.call_args_list,
            [
                call("BTC-USDT", "0.02", "49500"),
                call("BTC-USDT", "0.01", "49500"),
            ],
        )
        self.assertEqual(mock_notify.call_count, 2)
        self.assertIn("sl_remain", mock_notify.call_args_list[-1].args[1])

    @patch("skills.partial_tp_trailing.notify")
    def test_alerts_when_both_trailing_and_fallback_sl_fail(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.place_stop_loss.side_effect = [
            {"code": "0", "data": [{"algoId": "sl1", "sCode": "0"}]},
            RuntimeError("fallback SL failed"),
        ]
        client.get_last_price.return_value = 50600.0
        client.cancel_algo_order.return_value = {"code": "0", "data": [{"sCode": "0"}]}
        client.place_market_sell.return_value = {"code": "0", "data": [{"ordId": "m1", "sCode": "0"}]}
        client.place_trailing_stop.side_effect = RuntimeError("trailing rejected")

        result = PartialTPTrailingSkill(client, _make_cfg()).run()

        self.assertEqual(result, "trailing_failed")
        self.assertIn("KHÔNG CÓ SL", mock_notify.call_args_list[-1].args[1])

    @patch("skills.partial_tp_trailing.notify")
    def test_stop_event_cancels_sl_and_notifies(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "sl1", "sCode": "0"}]}
        client.cancel_algo_order.return_value = {"code": "0", "data": [{"sCode": "0"}]}
        ev = threading.Event()
        ev.set()

        result = PartialTPTrailingSkill(client, _make_cfg()).run(stop_event=ev)

        self.assertEqual(result, "stopped")
        client.get_last_price.assert_not_called()
        client.cancel_algo_order.assert_called_once_with("BTC-USDT", "sl1")
        self.assertEqual(mock_notify.call_count, 2)

    @patch("skills.partial_tp_trailing.notify")
    def test_retries_transient_price_error_and_reaches_max_ticks(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "sl1", "sCode": "0"}]}
        client.get_last_price.side_effect = [RuntimeError("timeout"), 50100.0]

        result = PartialTPTrailingSkill(client, _make_cfg()).run(max_ticks=2)

        self.assertEqual(result, "max_ticks_reached")
        self.assertEqual(client.get_last_price.call_count, 2)
        self.assertEqual(mock_notify.call_count, 1)

    @patch("skills.partial_tp_trailing.notify")
    def test_rounds_sl_and_sizes_with_tick_and_lot_filters(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.get_instrument_filters.return_value = {"tickSz": "0.1", "lotSz": "0.001"}
        client.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "sl1", "sCode": "0"}]}
        client.get_last_price.return_value = 51000.0
        client.cancel_algo_order.return_value = {"code": "0", "data": [{"sCode": "0"}]}
        client.place_market_sell.return_value = {"code": "0", "data": [{"ordId": "m1", "sCode": "0"}]}
        client.place_trailing_stop.return_value = {"code": "0", "data": [{"algoId": "tr1", "sCode": "0"}]}

        # entry=50000.37, sl -1% = 49500.3663 -> tickSz 0.1 => 49500.3
        # size=0.0259 -> lotSz 0.001 => total=0.025, partial 50% = 0.0125 => 0.012, remain = 0.013
        cfg = _make_cfg(entry_price=50000.37, size_base=0.0259, partial_pct=50.0, callback_pct=0.8)
        result = PartialTPTrailingSkill(client, cfg).run()

        self.assertEqual(result, "partial_tp_and_trailing")
        client.place_stop_loss.assert_called_once_with("BTC-USDT", "0.025", "49500.3")
        client.place_market_sell.assert_called_once_with("BTC-USDT", "0.012")
        client.place_trailing_stop.assert_called_once_with("BTC-USDT", "0.013", "0.008")
        self.assertEqual(mock_notify.call_count, 2)

    @patch("skills.partial_tp_trailing.notify")
    def test_ignores_invalid_prices_and_checks_algo_state_every_10_ticks(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "sl1", "sCode": "0"}]}
        # Tick 1: NaN, Tick 2: <= 0, Ticks 3..10: giá > sl_price nhưng tick 10 kiểm tra định kỳ thấy SL bị hủy
        client.get_last_price.side_effect = [float("nan"), -10.0] + [50100.0] * 8
        client.get_algo_order_state.return_value = "canceled"

        result = PartialTPTrailingSkill(client, _make_cfg()).run()

        self.assertEqual(result, "sl_canceled")
        client.get_algo_order_state.assert_called_once_with("sl1")
        self.assertEqual(mock_notify.call_count, 2)

    @patch("skills.partial_tp_trailing.notify")
    def test_rejects_size_below_min_sz(self, mock_notify: MagicMock) -> None:
        for size_base in (0.0005, 0.0015):
            with self.subTest(size_base=size_base):
                client = MagicMock()
                client.get_instrument_filters.return_value = {
                    "tickSz": "0.1",
                    "lotSz": "0.0001",
                    "minSz": "0.001",
                }
                cfg = _make_cfg(size_base=size_base, partial_pct=50.0)
                with self.assertRaises(ValueError) as ctx:
                    PartialTPTrailingSkill(client, cfg).run()
                self.assertIn("minSz", str(ctx.exception))
                client.place_stop_loss.assert_not_called()
        mock_notify.assert_not_called()

    def test_rejects_invalid_config(self) -> None:
        client = MagicMock()
        bad_cases = [
            {"entry_price": 0.0},
            {"size_base": 0.0},
            {"sl_pct": 0.0},
            {"sl_pct": 100.0},
            {"trigger_pct": 0.0},
            {"callback_pct": 0.0},
            {"callback_pct": 0.001},
            {"callback_pct": 100.0},
            {"partial_pct": 0.0},
            {"partial_pct": 100.0},
            {"poll_interval_sec": -1.0},
            {"partial_pct": float("nan")},
        ]
        for bad in bad_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    PartialTPTrailingSkill(client, _make_cfg(**bad)).run()


if __name__ == "__main__":
    unittest.main()
