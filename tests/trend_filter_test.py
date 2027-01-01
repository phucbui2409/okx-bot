import threading
import unittest
from unittest.mock import MagicMock, patch

from core.config import Config
from skills.trend_filter import (
    TrendFilterSkill,
    TrendResult,
    TrendSnapshot,
    calc_ema,
    calc_rsi,
    evaluate_trend,
)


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
        trigger_pct=4.0,
        callback_pct=0.8,
        poll_interval_sec=0.0,
        discord_webhook_url="https://discord.example/hook",
        bell_enabled=False,
        sl_steps="1.0:0.25,2.0:1.0,3.5:2.2",
        partial_pct=50.0,
        active_skill="step_trailing",
        dca_enabled=True,
        dca_total_usdt=1000.0,
        dca_ratios="50,50",
        dca_drop_pct=0.8,
        trend_filter_enabled=True,
        trend_timeframe="15m",
        trend_ema_fast=9,
        trend_ema_slow=21,
        trend_rsi_period=14,
        trend_rsi_min=35.0,
        trend_rsi_max=68.0,
    )
    base.update(overrides)
    return Config(**base)


def _uptrend_moderate_rsi_closes() -> list[float]:
    # Gentle upward staircase with small pullbacks -> EMA9 > EMA21 and RSI14 comfortably inside [35, 68]
    closes = [100.0]
    pattern = [0.6, -0.35, 0.5, -0.25, 0.4, -0.3]
    for i in range(60):
        closes.append(round(closes[-1] + pattern[i % len(pattern)], 4))
    return closes


def _downtrend_closes() -> list[float]:
    return [150.0 - i * 0.8 for i in range(40)]


def _overbought_closes() -> list[float]:
    return [100.0 + i * 1.5 for i in range(40)]


class TestTrendIndicators(unittest.TestCase):
    def test_calc_ema_sma_init_and_recursion(self) -> None:
        # period=3, k=2/(3+1)=0.5
        # SMA(10, 20, 30) = 20 -> next 40: 20 + 0.5*(40-20) = 30 -> next 50: 30 + 0.5*(50-30) = 40
        self.assertAlmostEqual(calc_ema([10.0, 20.0, 30.0], 3), 20.0, places=9)
        self.assertAlmostEqual(calc_ema([10.0, 20.0, 30.0, 40.0], 3), 30.0, places=9)
        self.assertAlmostEqual(calc_ema([10.0, 20.0, 30.0, 40.0, 50.0], 3), 40.0, places=9)

    def test_calc_ema_validation(self) -> None:
        with self.assertRaises(ValueError):
            calc_ema([10.0, 20.0], 3)
        with self.assertRaises(ValueError):
            calc_ema([10.0, 20.0], 0)
        with self.assertRaises(ValueError):
            calc_ema([10.0, 20.0], True)

    def test_calc_rsi_wilder_and_edge_cases(self) -> None:
        # Flat series -> 50.0
        self.assertAlmostEqual(calc_rsi([100.0] * 20, period=14), 50.0, places=9)
        # Monotonic up -> 100.0
        self.assertAlmostEqual(calc_rsi([100.0 + i for i in range(20)], period=14), 100.0, places=9)
        # Monotonic down -> 0.0
        self.assertAlmostEqual(calc_rsi([200.0 - i for i in range(20)], period=14), 0.0, places=9)

        # Manual Wilder RSI check with period=2:
        # deltas: +2, -1, +3 -> init avg_gain=1.0, avg_loss=0.5
        # next delta=+3: avg_gain=(1.0*1 + 3)/2 = 2.0, avg_loss=(0.5*1 + 0)/2 = 0.25 -> RS=8 -> RSI=800/9
        rsi = calc_rsi([10.0, 12.0, 11.0, 14.0], period=2)
        self.assertAlmostEqual(rsi, 100.0 - (100.0 / 9.0), places=9)

    def test_calc_rsi_validation(self) -> None:
        with self.assertRaises(ValueError):
            calc_rsi([10.0, 11.0, 12.0], period=3)
        with self.assertRaises(ValueError):
            calc_rsi([10.0, 11.0], period=0)
        with self.assertRaises(ValueError):
            calc_rsi([10.0, 11.0], period=False)

    def test_evaluate_trend_pass_and_reject_cases(self) -> None:
        ok_snap = evaluate_trend(_uptrend_moderate_rsi_closes())
        self.assertIsInstance(ok_snap, TrendSnapshot)
        self.assertTrue(ok_snap.passed)
        self.assertGreater(ok_snap.ema_fast, ok_snap.ema_slow)
        self.assertGreater(ok_snap.close, ok_snap.ema_slow)
        self.assertGreaterEqual(ok_snap.rsi, 35.0)
        self.assertLessEqual(ok_snap.rsi, 68.0)
        self.assertEqual(ok_snap.reason, "OK")

        down_snap = evaluate_trend(_downtrend_closes())
        self.assertFalse(down_snap.passed)
        self.assertLessEqual(down_snap.ema_fast, down_snap.ema_slow)
        self.assertLessEqual(down_snap.close, down_snap.ema_slow)
        self.assertIn("EMA9 <= EMA21", down_snap.reason)
        self.assertIn("Close <= EMA21", down_snap.reason)
        self.assertIn("RSI < 35", down_snap.reason)

        ob_snap = evaluate_trend(_overbought_closes())
        self.assertFalse(ob_snap.passed)
        self.assertGreater(ob_snap.ema_fast, ob_snap.ema_slow)
        self.assertGreater(ob_snap.rsi, 68.0)
        self.assertIn("RSI > 68", ob_snap.reason)

        # Nến cuối gãy gấp xuống dưới EMA chậm dù EMA nhanh vẫn > EMA chậm và RSI vẫn trong vùng hợp lệ
        sharp_drop = [100.0 + i * 0.4 for i in range(40)] + [111.2]
        drop_snap = evaluate_trend(sharp_drop)
        self.assertFalse(drop_snap.passed)
        self.assertGreater(drop_snap.ema_fast, drop_snap.ema_slow)
        self.assertLessEqual(drop_snap.close, drop_snap.ema_slow)
        self.assertGreaterEqual(drop_snap.rsi, 35.0)
        self.assertLessEqual(drop_snap.rsi, 68.0)
        self.assertEqual(drop_snap.reason, "Close <= EMA21")


class TestTrendFilterSkill(unittest.TestCase):
    def test_validate_rejects_invalid_configs(self) -> None:
        client = MagicMock()
        bad_cases = [
            {"trend_timeframe": "2m"},
            {"trend_timeframe": ""},
            {"trend_ema_fast": 0},
            {"trend_ema_fast": 21, "trend_ema_slow": 21},
            {"trend_ema_fast": 25, "trend_ema_slow": 21},
            {"trend_ema_slow": 300},
            {"trend_rsi_period": 1},
            {"trend_rsi_period": 300},
            {"trend_rsi_min": -1.0},
            {"trend_rsi_max": 101.0},
            {"trend_rsi_min": 70.0, "trend_rsi_max": 68.0},
            {"trend_rsi_min": 50.0, "trend_rsi_max": 50.0},
            {"trend_rsi_min": float("nan")},
            {"trend_rsi_max": float("inf")},
            {"poll_interval_sec": -1.0},
        ]
        for bad in bad_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    TrendFilterSkill(client, _make_cfg(**bad)).validate()

    @patch("skills.trend_filter.notify")
    def test_run_passes_immediately_and_notifies_discord(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.get_candles.return_value = _uptrend_moderate_rsi_closes()

        res = TrendFilterSkill(client, _make_cfg()).run()

        self.assertIsInstance(res, TrendResult)
        self.assertEqual(res.status, "passed")
        self.assertEqual(res.ticks, 1)
        self.assertIsNotNone(res.snapshot)
        self.assertTrue(res.snapshot.passed)
        client.get_candles.assert_called_once_with("BTC-USDT", bar="15m", limit=100, closed_only=True)
        mock_notify.assert_called_once()
        msg = mock_notify.call_args.args[1]
        self.assertIn("✅ **[BTC-USDT]** 🟢 Đạt tín hiệu lọc xu hướng (**15m**)! Bắt đầu DCA!", msg)
        self.assertIn("EMA9:", msg)
        self.assertIn("EMA21:", msg)
        self.assertIn("RSI14:", msg)

    @patch("skills.trend_filter.notify")
    def test_run_waits_through_failures_and_retries_transient_errors(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.get_candles.side_effect = [
            RuntimeError("timeout"),
            [100.0, 101.0],  # chưa đủ nến
            _downtrend_closes(),
            _overbought_closes(),
            _uptrend_moderate_rsi_closes(),
        ]

        res = TrendFilterSkill(client, _make_cfg()).run()

        self.assertEqual(res.status, "passed")
        self.assertEqual(res.ticks, 5)
        self.assertEqual(client.get_candles.call_count, 5)
        mock_notify.assert_called_once()

    @patch("skills.trend_filter._wait")
    @patch("skills.trend_filter.notify")
    def test_run_poll_interval_enforces_15s_floor_unless_zero(
        self, mock_notify: MagicMock, mock_wait: MagicMock
    ) -> None:
        client = MagicMock()
        client.get_candles.side_effect = [_downtrend_closes(), _uptrend_moderate_rsi_closes()]

        # poll_interval_sec=0 -> không gọi _wait
        TrendFilterSkill(client, _make_cfg(poll_interval_sec=0.0)).run()
        mock_wait.assert_not_called()

        # poll_interval_sec=1.0 -> ép tối thiểu 15.0 giây
        client.get_candles.side_effect = [_downtrend_closes(), _uptrend_moderate_rsi_closes()]
        TrendFilterSkill(client, _make_cfg(poll_interval_sec=1.0)).run()
        mock_wait.assert_called_once_with(None, 15.0)

        # poll_interval_sec=25.0 -> giữ nguyên 25.0 giây
        mock_wait.reset_mock()
        client.get_candles.side_effect = [_downtrend_closes(), _uptrend_moderate_rsi_closes()]
        TrendFilterSkill(client, _make_cfg(poll_interval_sec=25.0)).run()
        mock_wait.assert_called_once_with(None, 25.0)
        self.assertEqual(mock_notify.call_count, 3)

    @patch("skills.trend_filter.notify")
    def test_run_respects_stop_event_and_keyboard_interrupt_and_max_ticks(self, mock_notify: MagicMock) -> None:
        # 1) stop_event set before start
        client = MagicMock()
        ev = threading.Event()
        ev.set()
        res_stop = TrendFilterSkill(client, _make_cfg()).run(stop_event=ev)
        self.assertEqual(res_stop.status, "stopped")
        self.assertEqual(res_stop.ticks, 0)
        client.get_candles.assert_not_called()
        mock_notify.assert_called_once()

        # 2) KeyboardInterrupt during fetch
        mock_notify.reset_mock()
        client = MagicMock()
        client.get_candles.side_effect = KeyboardInterrupt()
        res_kb = TrendFilterSkill(client, _make_cfg()).run()
        self.assertEqual(res_kb.status, "stopped")
        self.assertEqual(res_kb.ticks, 1)
        mock_notify.assert_called_once()

        # 3) max_ticks reached without passing
        mock_notify.reset_mock()
        client = MagicMock()
        client.get_candles.return_value = _downtrend_closes()
        res_max = TrendFilterSkill(client, _make_cfg()).run(max_ticks=2)
        self.assertEqual(res_max.status, "max_ticks_reached")
        self.assertEqual(res_max.ticks, 2)
        self.assertIsNotNone(res_max.snapshot)
        self.assertFalse(res_max.snapshot.passed)
        mock_notify.assert_not_called()


if __name__ == "__main__":
    unittest.main()
