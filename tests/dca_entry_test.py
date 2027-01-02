from dataclasses import replace
from decimal import Decimal, ROUND_DOWN
import threading
import unittest
from unittest.mock import MagicMock, call, patch

from core.config import Config
from skills.common import notify_algo_filled
from skills.dca_entry import DCAEntrySkill, DCAResult, parse_dca_ratios
from skills.partial_tp_trailing import PartialTPTrailingSkill
from skills.step_trailing import StepTrailingSkill


def _make_cfg(**overrides) -> Config:
    base = dict(
        api_key="k",
        secret_key="s",
        passphrase="p",
        demo=True,
        symbol="BTC-USDT",
        entry_price=0.0,
        size_base=0.0,
        sl_pct=1.0,
        trigger_pct=1.5,
        callback_pct=0.8,
        poll_interval_sec=0.0,
        sl_steps="1.0:0.2,2.0:1.0",
        partial_pct=50.0,
        active_skill="partial_tp_trailing",
        dca_enabled=True,
        dca_total_usdt=1000.0,
        dca_ratios="30,30,40",
        dca_drop_pct=1.0,
    )
    base.update(overrides)
    return Config(**base)


class TestDCAEntrySkill(unittest.TestCase):
    def setUp(self) -> None:
        for target in (
            "skills.common.record_trade",
            "skills.partial_tp_trailing.save_state",
            "skills.partial_tp_trailing.clear_state",
            "skills.partial_tp_trailing.record_trade",
            "skills.step_trailing.save_state",
            "skills.step_trailing.clear_state",
        ):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)

    @patch("skills.dca_entry.notify")
    def test_three_tranches_split_and_stepped_drops(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        # Nhịp 1: mua ngay 300 USDT @ 50000 -> mục tiêu nhịp 2: 49500 (-1%)
        # Giá 49800, 49600 chưa đạt -> 49500 mua nhịp 2: 300 USDT -> mục tiêu nhịp 3: 49005 (-1%)
        # Giá 49200 chưa đạt -> 49005 mua nhịp 3: 400 USDT
        client.get_last_price.side_effect = [50000.0, 49800.0, 49600.0, 49500.0, 49200.0, 49005.0]
        client.place_market_buy.side_effect = [
            {"code": "0", "data": [{"ordId": "b1", "sCode": "0"}]},
            {"code": "0", "data": [{"ordId": "b2", "sCode": "0"}]},
            {"code": "0", "data": [{"ordId": "b3", "sCode": "0"}]},
        ]

        res = DCAEntrySkill(client, _make_cfg()).run()

        self.assertIsInstance(res, DCAResult)
        self.assertEqual(res.status, "completed")
        self.assertEqual(res.filled_orders, 3)
        self.assertEqual(res.total_orders, 3)
        self.assertEqual(res.total_quote_spent, 1000.0)
        self.assertEqual(
            client.place_market_buy.call_args_list,
            [
                call("BTC-USDT", "300"),
                call("BTC-USDT", "300"),
                call("BTC-USDT", "400"),
            ],
        )

        expected_base = (
            Decimal("300") / Decimal("50000")
            + Decimal("300") / Decimal("49500")
            + Decimal("400") / Decimal("49005")
        )
        expected_base_q = float(expected_base.quantize(Decimal("0.00000001"), rounding=ROUND_DOWN))
        expected_avg = float((Decimal("1000") / expected_base).quantize(Decimal("0.00000001")))
        self.assertEqual(res.total_base_size, expected_base_q)
        self.assertEqual(res.avg_entry_price, expected_avg)
        self.assertEqual(mock_notify.call_count, 3)

    @patch("skills.dca_entry.notify")
    def test_next_drop_uses_previous_fill_price(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        # Nhịp 1 @ 50000 (target2 = 49500)
        # Nhịp 2 tụt sâu @ 49000 -> target3 phải tính -1% từ 49000 = 48510 (không mua ở 48800)
        client.get_last_price.side_effect = [50000.0, 49000.0, 48800.0, 48510.0]
        client.place_market_buy.side_effect = [
            {"code": "0", "data": [{"ordId": "b1", "sCode": "0"}]},
            {"code": "0", "data": [{"ordId": "b2", "sCode": "0"}]},
            {"code": "0", "data": [{"ordId": "b3", "sCode": "0"}]},
        ]

        res = DCAEntrySkill(client, _make_cfg()).run()

        self.assertEqual(res.status, "completed")
        self.assertEqual(res.filled_orders, 3)
        self.assertEqual([f[0] for f in res.fills], [50000.0, 49000.0, 48510.0])
        self.assertEqual(mock_notify.call_count, 3)

    @patch("skills.dca_entry.notify")
    def test_uses_avg_px_from_okx_response_when_present(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.get_last_price.side_effect = [50000.0, 49000.0]
        client.place_market_buy.side_effect = [
            {"code": "0", "data": [{"ordId": "b1", "sCode": "0", "avgPx": "50100"}]},
            {"code": "0", "data": [{"ordId": "b2", "sCode": "0", "avgPx": "49050"}]},
        ]

        cfg = _make_cfg(dca_total_usdt=200.0, dca_ratios="50,50", dca_drop_pct=2.0)
        res = DCAEntrySkill(client, cfg).run()

        self.assertEqual(res.status, "completed")
        self.assertEqual([f[0] for f in res.fills], [50100.0, 49050.0])

    @patch("skills.dca_entry.notify")
    def test_uses_actual_fill_and_deducts_base_fee_from_get_order(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.get_last_price.side_effect = [50000.0, 49500.0]
        client.place_market_buy.side_effect = [
            {"code": "0", "data": [{"ordId": "b1", "sCode": "0"}]},
            {"code": "0", "data": [{"ordId": "b2", "sCode": "0"}]},
        ]
        # Nhịp 1: fee tính bằng base coin (BTC) -> trừ abs(fee) khỏi accFillSz
        # Nhịp 2: fee tính bằng USDT -> không trừ khỏi accFillSz
        client.get_order.side_effect = [
            {"ordId": "b1", "state": "filled", "avgPx": "50010", "accFillSz": "0.01", "fee": "-0.00001", "feeCcy": "BTC"},
            {"ordId": "b2", "state": "filled", "avgPx": "49500", "accFillSz": "0.0101", "fee": "-0.5", "feeCcy": "USDT"},
        ]

        cfg = _make_cfg(dca_total_usdt=1000.0, dca_ratios="50,50", dca_drop_pct=1.0)
        res = DCAEntrySkill(client, cfg).run()

        self.assertEqual(res.status, "completed")
        self.assertEqual(res.filled_orders, 2)
        self.assertEqual([f[0] for f in res.fills], [50010.0, 49500.0])
        expected_base = Decimal("0.00999") + Decimal("0.0101")
        expected_avg = float((Decimal("1000") / expected_base).quantize(Decimal("0.00000001")))
        self.assertEqual(res.total_base_size, float(expected_base))
        self.assertEqual(res.avg_entry_price, expected_avg)
        self.assertEqual(
            client.get_order.call_args_list,
            [call("BTC-USDT", "b1"), call("BTC-USDT", "b2")],
        )
        self.assertEqual(mock_notify.call_count, 2)

    @patch("skills.dca_entry.notify")
    def test_falls_back_when_get_order_fails(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.get_last_price.side_effect = [50000.0]
        client.place_market_buy.return_value = {"code": "0", "data": [{"ordId": "b1", "sCode": "0"}]}
        client.get_order.side_effect = RuntimeError("temporary network glitch")

        cfg = _make_cfg(dca_total_usdt=500.0, dca_ratios="100", dca_drop_pct=1.0)
        res = DCAEntrySkill(client, cfg).run()

        self.assertEqual(res.status, "completed")
        self.assertEqual(res.total_base_size, 0.01)
        self.assertEqual(res.avg_entry_price, 50000.0)
        self.assertEqual(mock_notify.call_count, 1)

    @patch("skills.dca_entry.notify")
    def test_early_handoff_when_price_reaches_trigger_pct(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        # Nhịp 1 mua 500 USDT @ 50000 -> avg_price=50000, trigger +1.5% = 50750
        # Tick 2 giá 50600 chưa chạm -> Tick 3 giá 50750 kích hoạt bàn giao sớm (mới mua 1/2 nhịp)
        client.get_last_price.side_effect = [50000.0, 50600.0, 50750.0]
        client.place_market_buy.return_value = {"code": "0", "data": [{"ordId": "b1", "sCode": "0"}]}

        cfg = _make_cfg(dca_total_usdt=1000.0, dca_ratios="50,50", dca_drop_pct=0.8, trigger_pct=1.5)
        res = DCAEntrySkill(client, cfg).run()

        self.assertEqual(res.status, "completed")
        self.assertEqual(res.filled_orders, 1)
        self.assertEqual(res.total_orders, 2)
        self.assertEqual(res.total_quote_spent, 500.0)
        self.assertEqual(res.total_base_size, 0.01)
        self.assertEqual(res.avg_entry_price, 50000.0)
        client.place_market_buy.assert_called_once_with("BTC-USDT", "500")
        self.assertEqual(mock_notify.call_count, 2)
        self.assertIn("bàn giao ngay", mock_notify.call_args_list[-1].args[1])

    @patch("skills.dca_entry.notify")
    def test_early_handoff_uses_first_sl_step_when_step_trailing_and_trigger_pct_zero(
        self, mock_notify: MagicMock
    ) -> None:
        client = MagicMock()
        # Nhịp 1 mua 500 USDT @ 50000; TRIGGER_PCT=0 với step_trailing + SL_STEPS bậc đầu +1.0% => 50500
        # Tick 2 giá 50400 chưa chạm -> Tick 3 giá 50500 kích hoạt bàn giao sớm, không bị kẹt chờ vô hạn
        client.get_last_price.side_effect = [50000.0, 50400.0, 50500.0]
        client.place_market_buy.return_value = {"code": "0", "data": [{"ordId": "b1", "sCode": "0"}]}

        cfg = _make_cfg(
            active_skill="step_trailing",
            sl_steps="1.0:0.25,2.0:1.0,3.5:2.2",
            dca_total_usdt=1000.0,
            dca_ratios="50,50",
            dca_drop_pct=0.8,
            trigger_pct=0.0,
            callback_pct=0.0,
        )
        res = DCAEntrySkill(client, cfg).run()

        self.assertEqual(res.status, "completed")
        self.assertEqual(res.filled_orders, 1)
        self.assertEqual(res.total_orders, 2)
        self.assertEqual(res.total_quote_spent, 500.0)
        self.assertEqual(res.total_base_size, 0.01)
        self.assertEqual(res.avg_entry_price, 50000.0)
        client.place_market_buy.assert_called_once_with("BTC-USDT", "500")
        self.assertEqual(mock_notify.call_count, 2)
        handoff_msg = mock_notify.call_args_list[-1].args[1]
        self.assertIn("+1%", handoff_msg)
        self.assertIn("bàn giao ngay", handoff_msg)

    @patch("skills.dca_entry.notify")
    def test_stop_event_before_first_buy(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        ev = threading.Event()
        ev.set()

        res = DCAEntrySkill(client, _make_cfg()).run(stop_event=ev)

        self.assertEqual(res.status, "stopped")
        self.assertEqual(res.filled_orders, 0)
        self.assertEqual(res.total_quote_spent, 0.0)
        self.assertEqual(res.total_base_size, 0.0)
        self.assertEqual(res.avg_entry_price, 0.0)
        client.get_last_price.assert_not_called()
        client.place_market_buy.assert_not_called()
        mock_notify.assert_called_once()
        self.assertIn("0/3", mock_notify.call_args.args[1])

    @patch("skills.dca_entry.notify")
    def test_stop_event_midway_after_partial_fills_reports_exact_bought(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        ev = threading.Event()
        prices = iter([50000.0, 49800.0])

        def fake_price(_symbol: str) -> float:
            px = next(prices)
            if px == 49800.0:
                ev.set()
            return px

        client.get_last_price.side_effect = fake_price
        client.place_market_buy.return_value = {"code": "0", "data": [{"ordId": "b1", "sCode": "0"}]}

        res = DCAEntrySkill(client, _make_cfg()).run(stop_event=ev)

        self.assertEqual(res.status, "stopped")
        self.assertEqual(res.filled_orders, 1)
        self.assertEqual(res.total_orders, 3)
        self.assertEqual(res.total_quote_spent, 300.0)
        self.assertEqual(res.total_base_size, 0.006)
        self.assertEqual(res.avg_entry_price, 50000.0)
        client.place_market_buy.assert_called_once_with("BTC-USDT", "300")
        self.assertEqual(mock_notify.call_count, 2)
        stop_msg = mock_notify.call_args_list[-1].args[1]
        self.assertIn("1/3", stop_msg)
        self.assertIn("300", stop_msg)
        self.assertIn("50000", stop_msg)

    @patch("skills.dca_entry.notify")
    def test_retries_transient_price_error_and_completes(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.get_last_price.side_effect = [
            RuntimeError("network timeout"),
            50000.0,
            RuntimeError("502 bad gateway"),
            49500.0,
        ]
        client.place_market_buy.side_effect = [
            {"code": "0", "data": [{"ordId": "b1", "sCode": "0"}]},
            {"code": "0", "data": [{"ordId": "b2", "sCode": "0"}]},
        ]

        cfg = _make_cfg(dca_total_usdt=500.0, dca_ratios="40,60", dca_drop_pct=1.0)
        res = DCAEntrySkill(client, cfg).run()

        self.assertEqual(res.status, "completed")
        self.assertEqual(res.filled_orders, 2)
        self.assertEqual(res.total_quote_spent, 500.0)
        self.assertEqual(mock_notify.call_count, 2)

    @patch("skills.dca_entry.notify")
    def test_buy_failure_midway_returns_partial_result_and_alerts(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.get_last_price.side_effect = [50000.0, 49500.0]
        client.place_market_buy.side_effect = [
            {"code": "0", "data": [{"ordId": "b1", "sCode": "0"}]},
            RuntimeError("insufficient USDT"),
        ]

        res = DCAEntrySkill(client, _make_cfg()).run()

        self.assertEqual(res.status, "buy_failed")
        self.assertEqual(res.filled_orders, 1)
        self.assertEqual(res.total_quote_spent, 300.0)
        self.assertEqual(res.total_base_size, 0.006)
        self.assertEqual(res.avg_entry_price, 50000.0)
        self.assertEqual(mock_notify.call_count, 2)
        self.assertIn("1/3", mock_notify.call_args_list[-1].args[1])

    @patch("skills.dca_entry.notify")
    def test_max_ticks_reached_returns_partial_result(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.get_last_price.side_effect = [50000.0, 50100.0, 50200.0]
        client.place_market_buy.return_value = {"code": "0", "data": [{"ordId": "b1", "sCode": "0"}]}

        res = DCAEntrySkill(client, _make_cfg()).run(max_ticks=3)

        self.assertEqual(res.status, "max_ticks_reached")
        self.assertEqual(res.filled_orders, 1)
        self.assertEqual(res.total_quote_spent, 300.0)
        self.assertEqual(mock_notify.call_count, 1)

    @patch("skills.step_trailing.notify")
    @patch("skills.partial_tp_trailing.notify")
    @patch("skills.dca_entry.notify")
    def test_dca_handoff_to_both_exit_skills(
        self, _dca_notify: MagicMock, _ptp_notify: MagicMock, _step_notify: MagicMock
    ) -> None:
        # 50/50 of 1000 USDT @ 50000 & 50000 -> total_base=0.02, avg_entry=50000
        for skill_cls, skill_id in [
            (PartialTPTrailingSkill, "partial_tp_trailing"),
            (StepTrailingSkill, "step_trailing"),
        ]:
            with self.subTest(skill=skill_id):
                client = MagicMock()
                client.get_last_price.side_effect = [50000.0, 49500.0, 50000.0]
                client.place_market_buy.side_effect = [
                    {"code": "0", "data": [{"ordId": "b1", "sCode": "0"}]},
                    {"code": "0", "data": [{"ordId": "b2", "sCode": "0"}]},
                ]
                client.place_stop_loss.side_effect = [
                    {"code": "0", "data": [{"algoId": "sl_temp1", "sCode": "0"}]},
                    {"code": "0", "data": [{"algoId": "sl_exit", "sCode": "0"}]},
                ]
                client.cancel_algo_order.return_value = {"code": "0", "data": [{"sCode": "0"}]}

                cfg = _make_cfg(
                    active_skill=skill_id,
                    dca_total_usdt=1000.0,
                    dca_ratios="50,50",
                    dca_drop_pct=1.0,
                    sl_pct=1.5,
                )
                dca_res = DCAEntrySkill(client, cfg).run()
                self.assertEqual(dca_res.status, "completed")
                # SL tạm nhịp 1 đã được hủy trước khi mua nhịp 2 -> sạch số dư bàn giao sang Exit skill
                client.cancel_algo_order.assert_called_once_with("BTC-USDT", "sl_temp1")

                exit_cfg = replace(cfg, entry_price=dca_res.avg_entry_price, size_base=dca_res.total_base_size)
                exit_res = skill_cls(client, exit_cfg).run(max_ticks=1)
                self.assertEqual(exit_res, "max_ticks_reached")
                self.assertEqual(client.place_stop_loss.call_count, 2)
                sl_args = client.place_stop_loss.call_args.args
                self.assertEqual(sl_args[0], "BTC-USDT")
                self.assertEqual(float(sl_args[1]), dca_res.total_base_size)

    @patch("skills.dca_entry.notify")
    def test_temp_sl_places_updates_with_rounding_and_cleans_up_before_final_tranche(
        self, mock_notify: MagicMock
    ) -> None:
        client = MagicMock()
        client.get_instrument_filters.return_value = {"tickSz": "0.1", "lotSz": "0.0001", "minSz": "0.001"}
        client.get_last_price.side_effect = [50000.0, 49500.0, 49005.0]
        client.place_market_buy.side_effect = [
            {"code": "0", "data": [{"ordId": "b1", "sCode": "0"}]},
            {"code": "0", "data": [{"ordId": "b2", "sCode": "0"}]},
            {"code": "0", "data": [{"ordId": "b3", "sCode": "0"}]},
        ]
        client.place_stop_loss.side_effect = [
            {"code": "0", "data": [{"algoId": "temp_sl_1", "sCode": "0"}]},
            {"code": "0", "data": [{"algoId": "temp_sl_2", "sCode": "0"}]},
        ]
        client.cancel_algo_order.return_value = {"code": "0", "data": [{"sCode": "0"}]}

        cfg = _make_cfg(dca_total_usdt=1000.0, dca_ratios="30,30,40", dca_drop_pct=1.0, sl_pct=1.5)
        res = DCAEntrySkill(client, cfg).run()

        self.assertEqual(res.status, "completed")
        self.assertEqual(res.filled_orders, 3)
        # Nhịp 1: 300/50000 = 0.006 -> SL -1.5% = 49250
        # Nhịp 2: hủy temp_sl_1 -> mua 300/49500 = 0.00606060... -> tổng 0.0120606... làm tròn lotSz 0.0001 -> 0.012
        #         avg = 600 / 0.012060606... = 49748.74371859 -> SL -1.5% = 49002.5125... làm tròn tickSz 0.1 -> 49002.5
        # Nhịp 3 (cuối): hủy temp_sl_2 -> mua nhịp cuối -> không đặt SL tạm nữa để bàn giao sang Exit skill
        self.assertEqual(
            client.place_stop_loss.call_args_list,
            [
                call("BTC-USDT", "0.006", "49250"),
                call("BTC-USDT", "0.012", "49002.5"),
            ],
        )
        self.assertEqual(
            client.cancel_algo_order.call_args_list,
            [
                call("BTC-USDT", "temp_sl_1"),
                call("BTC-USDT", "temp_sl_2"),
            ],
        )
        self.assertIn("SL tạm bảo vệ", mock_notify.call_args_list[0].args[1])
        self.assertIn("SL tạm bảo vệ", mock_notify.call_args_list[1].args[1])

    @patch("skills.dca_entry.notify")
    def test_temp_sl_cancel_failure_before_next_tranche_stops_safely_without_duplicate_buy(
        self, mock_notify: MagicMock
    ) -> None:
        client = MagicMock()
        client.get_last_price.side_effect = [50000.0, 49500.0]
        client.place_market_buy.return_value = {"code": "0", "data": [{"ordId": "b1", "sCode": "0"}]}
        client.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "temp_sl_1", "sCode": "0"}]}
        client.cancel_algo_order.side_effect = RuntimeError("order already filled")

        res = DCAEntrySkill(client, _make_cfg(dca_ratios="50,50", dca_drop_pct=1.0, sl_pct=1.5)).run()

        self.assertEqual(res.status, "sl_cancel_failed")
        self.assertEqual(res.filled_orders, 1)
        client.place_market_buy.assert_called_once_with("BTC-USDT", "500")
        client.cancel_algo_order.assert_called_once_with("BTC-USDT", "temp_sl_1")
        self.assertIn("Dừng an toàn không mua trùng", mock_notify.call_args_list[-1].args[1])

    @patch("skills.dca_entry.notify")
    def test_temp_sl_canceled_cleanly_on_early_handoff_and_stop_event(self, mock_notify: MagicMock) -> None:
        # 1) Early handoff cancels temp SL before returning completed
        client = MagicMock()
        client.get_last_price.side_effect = [50000.0, 50750.0]
        client.place_market_buy.return_value = {"code": "0", "data": [{"ordId": "b1", "sCode": "0"}]}
        client.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "temp_sl_early", "sCode": "0"}]}
        client.cancel_algo_order.return_value = {"code": "0", "data": [{"sCode": "0"}]}

        res = DCAEntrySkill(client, _make_cfg(dca_ratios="50,50", dca_drop_pct=0.8, trigger_pct=1.5, sl_pct=1.0)).run()
        self.assertEqual(res.status, "completed")
        self.assertEqual(res.filled_orders, 1)
        client.cancel_algo_order.assert_called_once_with("BTC-USDT", "temp_sl_early")

        # 2) stop_event cancels temp SL cleanly
        ev = threading.Event()
        client2 = MagicMock()
        prices = iter([50000.0, 49800.0])

        def fake_price(_symbol: str) -> float:
            px = next(prices)
            if px == 49800.0:
                ev.set()
            return px

        client2.get_last_price.side_effect = fake_price
        client2.place_market_buy.return_value = {"code": "0", "data": [{"ordId": "b1", "sCode": "0"}]}
        client2.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "temp_sl_stop", "sCode": "0"}]}
        client2.cancel_algo_order.return_value = {"code": "0", "data": [{"sCode": "0"}]}

        res_stop = DCAEntrySkill(client2, _make_cfg(dca_ratios="50,50", dca_drop_pct=0.8, sl_pct=1.0)).run(stop_event=ev)
        self.assertEqual(res_stop.status, "stopped")
        client2.cancel_algo_order.assert_called_once_with("BTC-USDT", "temp_sl_stop")
        self.assertIn("temp_sl_stop", mock_notify.call_args_list[-1].args[1])

    @patch("skills.dca_entry.notify")
    def test_temp_sl_skipped_when_sl_pct_zero_and_detects_sl_filled(self, mock_notify: MagicMock) -> None:
        # 1) sl_pct=0 -> không gọi place_stop_loss
        client = MagicMock()
        client.get_last_price.side_effect = [50000.0, 49500.0]
        client.place_market_buy.side_effect = [
            {"code": "0", "data": [{"ordId": "b1", "sCode": "0"}]},
            {"code": "0", "data": [{"ordId": "b2", "sCode": "0"}]},
        ]
        res = DCAEntrySkill(client, _make_cfg(dca_ratios="50,50", sl_pct=0.0)).run()
        self.assertEqual(res.status, "completed")
        client.place_stop_loss.assert_not_called()

        # 2) Giá rơi chạm SL tạm và trạng thái là effective -> dừng an toàn với sl_filled & gọi notify_algo_filled
        client2 = MagicMock()
        client2.get_last_price.side_effect = [50000.0, 49200.0]
        client2.place_market_buy.return_value = {"code": "0", "data": [{"ordId": "b1", "sCode": "0"}]}
        client2.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "temp_sl_hit", "sCode": "0"}]}
        client2.get_algo_order_state.return_value = "effective"
        client2.get_algo_order.return_value = {"algoId": "temp_sl_hit", "actualPx": "49200", "actualSz": "0.01"}
        with patch("skills.dca_entry.notify_algo_filled", wraps=notify_algo_filled) as spy_notify_filled:
            res_sl = DCAEntrySkill(client2, _make_cfg(dca_ratios="50,50", dca_drop_pct=1.0, sl_pct=1.5)).run()
        self.assertEqual(res_sl.status, "sl_filled")
        self.assertEqual(res_sl.filled_orders, 1)
        client2.place_market_buy.assert_called_once()
        spy_notify_filled.assert_called_once()
        final_msg = mock_notify.call_args_list[-1].args[1]
        self.assertIn("SL tạm DCA", final_msg)
        self.assertIn("🔴", final_msg)
        self.assertIn("**49,200 USDT**", final_msg)
        # cost=500, gross=492, dca_enabled=True -> buy_fee=0, sell_fee=0.492 -> proceeds=491.51, pnl=-$8.49
        self.assertIn("**491.51 USDT**", final_msg)
        self.assertIn("**-$8.49**", final_msg)
        self.assertIn("đ**", final_msg)
        self.assertIn("đã trừ phí ~$0.49", final_msg)

        # 3) SL tạm bị canceled / order_failed -> trả về sl_canceled / sl_order_failed (KHÔNG phải sl_filled)
        for state in ("canceled", "order_failed"):
            with self.subTest(state=state):
                mock_notify.reset_mock()
                client3 = MagicMock()
                client3.get_last_price.side_effect = [50000.0, 49200.0]
                client3.place_market_buy.return_value = {"code": "0", "data": [{"ordId": "b1", "sCode": "0"}]}
                client3.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "temp_sl_end", "sCode": "0"}]}
                client3.get_algo_order_state.return_value = state
                with patch("skills.dca_entry.notify_algo_filled") as spy_filled:
                    res_end = DCAEntrySkill(
                        client3, _make_cfg(dca_ratios="50,50", dca_drop_pct=1.0, sl_pct=1.5)
                    ).run()
                self.assertEqual(res_end.status, f"sl_{state}")
                self.assertEqual(res_end.filled_orders, 1)
                spy_filled.assert_not_called()
                self.assertEqual(mock_notify.call_count, 2)

    @patch("skills.dca_entry.notify")
    def test_temp_sl_skipped_when_temp_sl_price_gte_next_target_price(self, mock_notify: MagicMock) -> None:
        # 1) DCA_DROP_PCT (1.5%) >= SL_PCT (1.0%) -> temp_sl (49500) >= next_target (49250) -> skip SL tạm
        client = MagicMock()
        client.get_last_price.side_effect = [50000.0, 49250.0]
        client.place_market_buy.side_effect = [
            {"code": "0", "data": [{"ordId": "b1", "sCode": "0"}]},
            {"code": "0", "data": [{"ordId": "b2", "sCode": "0"}]},
        ]
        cfg = _make_cfg(dca_ratios="50,50", dca_drop_pct=1.5, sl_pct=1.0)
        with self.assertLogs("skills.dca_entry", level="WARNING") as logs:
            res = DCAEntrySkill(client, cfg).run()

        self.assertEqual(res.status, "completed")
        self.assertEqual(res.filled_orders, 2)
        client.place_stop_loss.assert_not_called()
        self.assertTrue(any("Bỏ qua đặt SL tạm DCA" in line for line in logs.output))
        self.assertIn("Bỏ qua SL tạm", mock_notify.call_args_list[0].args[1])

        # 2) DCA 3 nhịp (SL_PCT=1.2%, DCA_DROP_PCT=1.0%):
        #    - Nhịp 1 @ 50000: next_target=49500, temp_sl=49400 < 49500 -> ĐẶT SL tạm
        #    - Nhịp 2 @ 49500: avg=49748.74, next_target=49005, temp_sl=49151.75 >= 49005 -> BỎ QUA SL tạm
        mock_notify.reset_mock()
        client2 = MagicMock()
        client2.get_last_price.side_effect = [50000.0, 49500.0, 49005.0]
        client2.place_market_buy.side_effect = [
            {"code": "0", "data": [{"ordId": "b1", "sCode": "0"}]},
            {"code": "0", "data": [{"ordId": "b2", "sCode": "0"}]},
            {"code": "0", "data": [{"ordId": "b3", "sCode": "0"}]},
        ]
        client2.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "temp_sl_1", "sCode": "0"}]}
        client2.cancel_algo_order.return_value = {"code": "0", "data": [{"sCode": "0"}]}
        cfg3 = _make_cfg(dca_ratios="30,30,40", dca_drop_pct=1.0, sl_pct=1.2)
        with self.assertLogs("skills.dca_entry", level="WARNING") as logs2:
            res3 = DCAEntrySkill(client2, cfg3).run()

        self.assertEqual(res3.status, "completed")
        self.assertEqual(res3.filled_orders, 3)
        client2.place_stop_loss.assert_called_once()
        client2.cancel_algo_order.assert_called_once_with("BTC-USDT", "temp_sl_1")
        self.assertTrue(any("Bỏ qua đặt SL tạm DCA" in line for line in logs2.output))
        self.assertIn("Bỏ qua SL tạm", mock_notify.call_args_list[1].args[1])

    @patch("skills.dca_entry.notify")
    def test_temp_sl_place_error_sends_discord_alert(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.get_last_price.side_effect = [50000.0, 49600.0]
        client.place_market_buy.side_effect = [
            {"code": "0", "data": [{"ordId": "b1", "sCode": "0"}]},
            {"code": "0", "data": [{"ordId": "b2", "sCode": "0"}]},
        ]
        client.place_stop_loss.side_effect = RuntimeError("OKX 51008 insufficient balance")

        cfg = _make_cfg(dca_ratios="50,50", dca_drop_pct=0.8, sl_pct=1.5)
        res = DCAEntrySkill(client, cfg).run()

        self.assertEqual(res.status, "completed")
        self.assertEqual(res.filled_orders, 2)
        client.place_stop_loss.assert_called_once()
        sent_messages = [c.args[1] for c in mock_notify.call_args_list]
        self.assertTrue(
            any("Đặt SL tạm bảo vệ DCA" in m and "KHÔNG có SL bảo vệ" in m for m in sent_messages),
            f"Expected Discord alert on _place_temp_sl failure, got: {sent_messages}",
        )

    def test_parse_dca_ratios_validation(self) -> None:
        self.assertEqual(parse_dca_ratios("30,30,40"), [30.0, 30.0, 40.0])
        self.assertEqual(parse_dca_ratios(" 33.33, 33.33, 33.34 "), [33.33, 33.33, 33.34])
        self.assertEqual(parse_dca_ratios("100"), [100.0])

        for bad in ["", "   ", "50,30", "50,60", "0,100", "-10,110", "abc,50", "50,50,", "nan,100", "inf,0"]:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_dca_ratios(bad)

    def test_rejects_invalid_config(self) -> None:
        client = MagicMock()
        bad_cases = [
            {"dca_total_usdt": 0.0},
            {"dca_total_usdt": -100.0},
            {"dca_total_usdt": float("nan")},
            {"dca_drop_pct": 0.0},
            {"dca_drop_pct": 100.0},
            {"dca_drop_pct": -1.0},
            {"dca_ratios": ""},
            {"dca_ratios": "40,40"},
            {"trigger_pct": -0.5},
            {"trigger_pct": float("nan")},
            {"trigger_pct": float("inf")},
            {"poll_interval_sec": -0.5},
        ]
        for bad in bad_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    DCAEntrySkill(client, _make_cfg(**bad)).run()


if __name__ == "__main__":
    unittest.main()
