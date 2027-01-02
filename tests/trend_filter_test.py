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
        trend_htf_bar="",
        trend_vol_ratio=0.0,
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

    def test_evaluate_trend_populates_vol_ratio_when_volumes_given_even_with_min_zero(self) -> None:
        closes = _uptrend_moderate_rsi_closes()

        # vol_ratio_min=0.0 nhưng có volumes -> vẫn tính vol_ratio và không chặn khi vol thấp
        vols_high = [100.0] * (len(closes) - 1) + [250.0]
        snap_high = evaluate_trend(closes, volumes=vols_high, vol_ratio_min=0.0)
        self.assertTrue(snap_high.passed)
        self.assertAlmostEqual(snap_high.vol_ratio, 2.5, places=6)

        vols_low = [100.0] * (len(closes) - 1) + [30.0]
        snap_low = evaluate_trend(closes, volumes=vols_low, vol_ratio_min=0.0)
        self.assertTrue(snap_low.passed)
        self.assertAlmostEqual(snap_low.vol_ratio, 0.3, places=6)

        vols_zero = [0.0] * len(closes)
        snap_zero = evaluate_trend(closes, volumes=vols_zero, vol_ratio_min=0.0)
        self.assertTrue(snap_zero.passed)
        self.assertEqual(snap_zero.vol_ratio, 0.0)

        # volumes=None (client cũ chỉ có get_candles) -> vol_ratio vẫn là None
        snap_none = evaluate_trend(closes, volumes=None, vol_ratio_min=0.8)
        self.assertTrue(snap_none.passed)
        self.assertIsNone(snap_none.vol_ratio)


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
            {"trend_htf_bar": "2m"},
            {"trend_timeframe": "15m", "trend_htf_bar": "5m"},
            {"trend_timeframe": "15m", "trend_htf_bar": "15m"},
            {"trend_timeframe": "1H", "trend_htf_bar": "30m"},
            {"trend_timeframe": "1H", "trend_htf_bar": "1H"},
            {"trend_timeframe": "4H", "trend_htf_bar": "2H"},
            {"trend_timeframe": "4H", "trend_htf_bar": "4H"},
            {"trend_vol_ratio": -0.1},
            {"trend_vol_ratio": float("nan")},
            {"trend_vol_ratio": float("inf")},
            {"trend_vol_ratio": True},
            {"poll_interval_sec": -1.0},
        ]
        for bad in bad_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    TrendFilterSkill(client, _make_cfg(**bad)).validate()

        # Các khung HTF hợp lệ lớn hơn khung chính (gồm 2H, 1D và tắt bằng "") phải pass validate()
        for ok in (
            {"trend_timeframe": "15m", "trend_htf_bar": ""},
            {"trend_timeframe": "15m", "trend_htf_bar": "1H"},
            {"trend_timeframe": "1H", "trend_htf_bar": "2H"},
            {"trend_timeframe": "4H", "trend_htf_bar": "1D"},
        ):
            with self.subTest(ok=ok):
                TrendFilterSkill(client, _make_cfg(**ok)).validate()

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

    @patch("skills.trend_filter.notify")
    def test_htf_confirmation_blocks_bearish_htf_and_passes_bullish_htf(self, mock_notify: MagicMock) -> None:
        ltf_ok = _uptrend_moderate_rsi_closes()
        htf_bear = _downtrend_closes()
        htf_bull = _uptrend_moderate_rsi_closes()

        # 1) close_htf <= ema_slow_htf -> bị chặn dù khung 15m đạt
        client_block = MagicMock()
        client_block.get_candles.side_effect = lambda _sym, bar, limit, closed_only: (
            ltf_ok if bar == "15m" else htf_bear
        )
        cfg_htf = _make_cfg(trend_timeframe="15m", trend_htf_bar="1H", trend_vol_ratio=0.0)
        res_block = TrendFilterSkill(client_block, cfg_htf).run(max_ticks=1)

        self.assertEqual(res_block.status, "max_ticks_reached")
        self.assertIsNotNone(res_block.snapshot)
        self.assertFalse(res_block.snapshot.passed)
        self.assertLessEqual(res_block.snapshot.htf_close, res_block.snapshot.htf_ema_slow)
        self.assertIn("HTF(1H) Close <= EMA21", res_block.snapshot.reason)
        mock_notify.assert_not_called()

        # 2) close_htf > ema_slow_htf -> pass
        client_pass = MagicMock()
        client_pass.get_candles.side_effect = lambda _sym, bar, limit, closed_only: (
            ltf_ok if bar == "15m" else htf_bull
        )
        res_pass = TrendFilterSkill(client_pass, cfg_htf).run(max_ticks=1)

        self.assertEqual(res_pass.status, "passed")
        self.assertIsNotNone(res_pass.snapshot)
        self.assertTrue(res_pass.snapshot.passed)
        self.assertGreater(res_pass.snapshot.htf_close, res_pass.snapshot.htf_ema_slow)
        mock_notify.assert_called_once()
        self.assertIn("HTF(1H): **OK**", mock_notify.call_args.args[1])

        # 3) trend_htf_bar == "" -> tắt HTF, không gọi thêm khung lớn
        mock_notify.reset_mock()
        client_off = MagicMock()
        client_off.get_candles.return_value = ltf_ok
        cfg_off = _make_cfg(trend_timeframe="1H", trend_htf_bar="", trend_vol_ratio=0.0)
        res_off = TrendFilterSkill(client_off, cfg_off).run(max_ticks=1)
        self.assertEqual(res_off.status, "passed")
        client_off.get_candles.assert_called_once_with("BTC-USDT", bar="1H", limit=100, closed_only=True)

        # 4) trend_htf_bar <= trend_timeframe -> bị chặn ngay tại validate()
        for tf, htf in (("1H", "1H"), ("1H", "30m"), ("15m", "5m")):
            with self.subTest(tf=tf, htf=htf):
                with self.assertRaisesRegex(ValueError, "TREND_HTF_BAR"):
                    TrendFilterSkill(MagicMock(), _make_cfg(trend_timeframe=tf, trend_htf_bar=htf)).run(max_ticks=1)

    @patch("skills.trend_filter.notify")
    def test_volume_filter_blocks_low_volume_passes_sufficient_and_falls_back_on_legacy_client(
        self, mock_notify: MagicMock
    ) -> None:
        closes = _uptrend_moderate_rsi_closes()
        base_ts = 1_700_000_000_000

        def _with_vol(last_vol: float) -> list[tuple[int, float, float]]:
            vols = [100.0] * (len(closes) - 1) + [last_vol]
            return [(base_ts + i * 900_000, c, v) for i, (c, v) in enumerate(zip(closes, vols))]

        cfg_vol = _make_cfg(trend_htf_bar="", trend_vol_ratio=0.8)

        # 1) last_vol < 0.8 * avg_vol -> bị chặn
        client_low = MagicMock()
        client_low.get_candles_with_volume.return_value = _with_vol(70.0)
        res_low = TrendFilterSkill(client_low, cfg_vol).run(max_ticks=1)

        self.assertEqual(res_low.status, "max_ticks_reached")
        self.assertIsNotNone(res_low.snapshot)
        self.assertFalse(res_low.snapshot.passed)
        self.assertAlmostEqual(res_low.snapshot.vol_ratio, 0.70, places=6)
        self.assertIn("Vol 0.70x < 0.8x", res_low.snapshot.reason)
        client_low.get_candles.assert_not_called()
        mock_notify.assert_not_called()

        # 2) last_vol == 0.8 * avg_vol -> pass
        client_eq = MagicMock()
        client_eq.get_candles_with_volume.return_value = _with_vol(80.0)
        res_eq = TrendFilterSkill(client_eq, cfg_vol).run(max_ticks=1)

        self.assertEqual(res_eq.status, "passed")
        self.assertIsNotNone(res_eq.snapshot)
        self.assertTrue(res_eq.snapshot.passed)
        self.assertAlmostEqual(res_eq.snapshot.vol_ratio, 0.80, places=6)
        mock_notify.assert_called_once()
        self.assertIn("Vol: **0.80x**", mock_notify.call_args.args[1])

        # 3) trend_vol_ratio == 0 -> tắt lọc volume, vol thấp vẫn pass
        mock_notify.reset_mock()
        res_off = TrendFilterSkill(client_low, _make_cfg(trend_htf_bar="", trend_vol_ratio=0.0)).run(max_ticks=1)
        self.assertEqual(res_off.status, "passed")

        # 4) Fallback client chỉ có get_candles() (không có get_candles_with_volume) -> vẫn hoạt động bình thường
        class _LegacyClient:
            def get_candles(self, inst_id: str, bar: str = "15m", limit: int = 100, closed_only: bool = True):
                return list(closes)

        mock_notify.reset_mock()
        res_legacy = TrendFilterSkill(_LegacyClient(), cfg_vol).run(max_ticks=1)
        self.assertEqual(res_legacy.status, "passed")
        self.assertIsNone(res_legacy.snapshot.vol_ratio)
        mock_notify.assert_called_once()

    @patch("skills.trend_filter.notify")
    def test_suppresses_duplicate_wait_logs_for_same_candle_and_reason(self, mock_notify: MagicMock) -> None:
        down = _downtrend_closes()
        overbought = _overbought_closes()
        ts1 = 1_700_000_000_000
        ts2 = ts1 + 900_000

        def _pack(series: list[float], last_ts: int) -> list[tuple[int, float, float]]:
            n = len(series)
            return [(last_ts - (n - 1 - i) * 900_000, c, 100.0) for i, c in enumerate(series)]

        candle_a = _pack(down, ts1)
        candle_b_new_ts = _pack(down, ts2)
        candle_c_new_reason = _pack(overbought, ts2)

        client = MagicMock()
        # Tick 1..3: cùng (ts1, downtrend) -> chỉ log 1 lần
        # Tick 4..5: đổi sang ts2 (vẫn downtrend) -> log thêm 1 lần
        # Tick 6..7: cùng ts2 nhưng đổi sang overbought (reason đổi) -> log thêm 1 lần
        client.get_candles_with_volume.side_effect = [
            candle_a,
            candle_a,
            candle_a,
            candle_b_new_ts,
            candle_b_new_ts,
            candle_c_new_reason,
            candle_c_new_reason,
        ]

        cfg = _make_cfg(trend_htf_bar="", trend_vol_ratio=0.8)
        with self.assertLogs("skills.trend_filter", level="INFO") as cm:
            res = TrendFilterSkill(client, cfg).run(max_ticks=7)

        self.assertEqual(res.status, "max_ticks_reached")
        self.assertEqual(res.ticks, 7)
        wait_logs = [line for line in cm.output if "Chờ tín hiệu" in line]
        self.assertEqual(len(wait_logs), 3)
        self.assertIn("(lượt 1)", wait_logs[0])
        self.assertIn("(lượt 4)", wait_logs[1])
        self.assertIn("(lượt 6)", wait_logs[2])
        mock_notify.assert_not_called()

    @patch("skills.trend_filter.notify")
    def test_skip_candle_ts_blocks_same_candle_reentry_until_new_closed_candle(
        self, mock_notify: MagicMock
    ) -> None:
        up = _uptrend_moderate_rsi_closes()
        ts1 = 1_700_000_000_000
        ts2 = ts1 + 900_000

        def _pack(series: list[float], last_ts: int) -> list[tuple[int, float, float]]:
            n = len(series)
            return [(last_ts - (n - 1 - i) * 900_000, c, 120.0) for i, c in enumerate(series)]

        client = MagicMock()
        # Lượt 1-2: cùng cây nến ts1 đã giao dịch -> phải bỏ qua; Lượt 3: sang cây nến mới ts2 -> pass
        client.get_candles_with_volume.side_effect = [
            _pack(up, ts1),
            _pack(up, ts1),
            _pack(up, ts2),
        ]

        cfg = _make_cfg(trend_htf_bar="", trend_vol_ratio=0.8)
        res = TrendFilterSkill(client, cfg).run(max_ticks=5, skip_candle_ts=ts1)

        self.assertEqual(res.status, "passed")
        self.assertEqual(res.ticks, 3)
        self.assertEqual(res.bar_ts, ts2)
        mock_notify.assert_called_once()


if __name__ == "__main__":
    unittest.main()
