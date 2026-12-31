import io
from contextlib import redirect_stdout
import unittest
from unittest.mock import MagicMock, patch

import backtest
from backtest import (
    BacktestParams,
    Candle,
    fetch_candles,
    format_report,
    parse_okx_candles,
    run_backtest,
)


def _c(ts: int, o: float, h: float, l: float, c: float) -> Candle:
    return Candle(ts=ts, open=o, high=h, low=l, close=c)


class TestBacktest(unittest.TestCase):
    def test_parse_okx_candles_sorts_ascending_and_deduplicates(self) -> None:
        raw = [
            ["3000", "105", "108", "104", "107", "10"],
            ["1000", "100", "102", "99", "101", "12"],
            ["2000", "101", "106", "100", "105", "15"],
            ["2000", "101", "106", "100", "105", "15"],
            ["4000", "bad"],
        ]
        candles = parse_okx_candles(raw)
        self.assertEqual([c.ts for c in candles], [1000, 2000, 3000])
        self.assertEqual(candles[0].open, 100.0)
        self.assertEqual(candles[-1].close, 107.0)

    def test_fetch_candles_uses_public_endpoint_and_handles_pagination(self) -> None:
        mock_client = MagicMock()
        resp = MagicMock()
        resp.json.return_value = {
            "code": "0",
            "msg": "",
            "data": [
                ["2000", "102", "104", "101", "103"],
                ["1000", "100", "103", "99", "102"],
            ],
        }
        mock_client.get.return_value = resp

        candles = fetch_candles("btc-usdt", bar="15m", limit=2, client=mock_client)
        self.assertEqual([c.ts for c in candles], [1000, 2000])
        mock_client.get.assert_called_once_with(
            "/api/v5/market/candles",
            params={"instId": "BTC-USDT", "bar": "15m", "limit": "2"},
        )

    def test_fetch_candles_raises_on_okx_error(self) -> None:
        mock_client = MagicMock()
        resp = MagicMock()
        resp.json.return_value = {"code": "51001", "msg": "Instrument ID does not exist", "data": []}
        mock_client.get.return_value = resp

        with self.assertRaises(RuntimeError):
            fetch_candles("INVALID-USDT", bar="15m", limit=10, client=mock_client)

    def test_step_trailing_sl_step_and_trailing_with_two_way_fee(self) -> None:
        # Trade 1 (idx 0..1): entry=100, idx0 hits step 1 (+1% -> SL 100.25) and step 2 (+2% -> SL 101.0),
        # idx1 drops to 100.5 -> exits at step SL 101.0 (+1.0% gross, ~+0.798% net after 0.10% x 2 fee).
        # Trade 2 (idx 2..4): entry=100, idx2 triggers trailing at +4% (high=105, close=104.8 > 104.16),
        # idx3 pushes peak to 110 (trail_stop=109.12, close=109.5),
        # idx4 low=108.5 <= 109.12 -> exits at 109.12 (+9.12% gross).
        candles = [
            _c(1, 100.0, 102.5, 99.5, 102.0),
            _c(2, 102.0, 102.2, 100.5, 100.8),
            _c(3, 100.0, 105.0, 99.8, 104.8),
            _c(4, 104.8, 110.0, 104.5, 109.5),
            _c(5, 109.5, 109.6, 108.5, 108.8),
        ]
        params = BacktestParams(
            skill="step_trailing",
            sl_pct=1.0,
            sl_steps="1.0:0.25,2.0:1.0,3.5:2.2",
            trigger_pct=4.0,
            callback_pct=0.8,
            fee_pct=0.10,
        )
        report = run_backtest(candles, params, symbol="BTC-USDT", bar="15m")

        self.assertEqual(report.total_trades, 2)
        self.assertEqual(report.wins, 2)
        self.assertEqual(report.losses, 0)
        self.assertAlmostEqual(report.win_rate, 100.0, places=6)

        t1, t2 = report.trades
        self.assertEqual(t1.reason, "step_sl")
        self.assertAlmostEqual(t1.exit_price, 101.0, places=6)
        expected_r1 = 1.01 * (0.999 ** 2)
        self.assertAlmostEqual(t1.net_return_ratio, expected_r1, places=8)

        self.assertEqual(t2.reason, "trailing")
        self.assertAlmostEqual(t2.exit_price, 110.0 * 0.992, places=6)
        expected_r2 = (110.0 * 0.992 / 100.0) * (0.999 ** 2)
        self.assertAlmostEqual(t2.net_return_ratio, expected_r2, places=8)

        expected_net_pnl = (expected_r1 * expected_r2 - 1.0) * 100.0
        self.assertAlmostEqual(report.net_pnl_pct, expected_net_pnl, places=6)
        self.assertAlmostEqual(report.max_drawdown_pct, 0.0, places=6)

    def test_step_trailing_pure_mode_when_trigger_is_zero(self) -> None:
        candles = [
            _c(1, 100.0, 106.0, 99.5, 105.0),  # hits highest step 3.5:2.2 -> SL=102.2
            _c(2, 105.0, 105.5, 102.0, 102.1),  # exits at step SL 102.2 (no trailing switch)
        ]
        params = BacktestParams(
            skill="step_trailing",
            sl_pct=1.0,
            sl_steps="1.0:0.25,2.0:1.0,3.5:2.2",
            trigger_pct=0.0,
            callback_pct=0.0,
            fee_pct=0.10,
        )
        report = run_backtest(candles, params)
        self.assertEqual(report.total_trades, 1)
        self.assertEqual(report.trades[0].reason, "step_sl")
        self.assertAlmostEqual(report.trades[0].exit_price, 102.2, places=6)

    def test_partial_tp_trailing_blended_exit_and_drawdown(self) -> None:
        # Trade 1 (idx 0): SL hit immediately -> exit at 99.0 (-1% gross, ~-1.198% net)
        # Trade 2 (idx 1..2): entry=100, idx1 hits trigger +4% (104.0), sells 50% at 104.0, peak=106.0,
        #   idx2 drops below 106.0 * 0.99 = 104.94 -> remaining 50% exits at 104.94.
        #   Blended exit = 0.5 * 104.0 + 0.5 * 104.94 = 104.47.
        # Trade 3 (idx 3): SL hit again -> exit at 99.0 -> tests max_drawdown after equity peak.
        candles = [
            _c(1, 100.0, 100.5, 98.5, 99.2),
            _c(2, 100.0, 106.0, 99.5, 105.5),
            _c(3, 105.5, 105.8, 104.0, 104.5),
            _c(4, 100.0, 100.2, 98.0, 98.5),
        ]
        params = BacktestParams(
            skill="partial_tp_trailing",
            sl_pct=1.0,
            partial_pct=50.0,
            trigger_pct=4.0,
            callback_pct=1.0,
            fee_pct=0.10,
        )
        report = run_backtest(candles, params, symbol="ETH-USDT", bar="15m")

        self.assertEqual(report.total_trades, 3)
        self.assertEqual(report.wins, 1)
        self.assertEqual(report.losses, 2)
        self.assertAlmostEqual(report.win_rate, 100.0 / 3.0, places=6)

        t1, t2, t3 = report.trades
        self.assertEqual(t1.reason, "sl")
        self.assertAlmostEqual(t1.exit_price, 99.0, places=6)

        self.assertEqual(t2.reason, "partial_tp_trailing")
        expected_blended = 0.5 * 104.0 + 0.5 * (106.0 * 0.99)
        self.assertAlmostEqual(t2.exit_price, expected_blended, places=6)

        self.assertEqual(t3.reason, "sl")
        # Both loss trades drop ~1.198% from peak; verify max_drawdown_pct matches exact equity drop
        loss_ratio = 0.99 * (0.999 ** 2)
        expected_dd_pct = (1.0 - loss_ratio) * 100.0
        self.assertAlmostEqual(report.max_drawdown_pct, expected_dd_pct, places=6)

    def test_empty_candles_and_validation_errors(self) -> None:
        report = run_backtest([], BacktestParams(skill="step_trailing"))
        self.assertEqual(report.total_trades, 0)
        self.assertEqual(report.win_rate, 0.0)
        self.assertEqual(report.net_pnl_pct, 0.0)
        self.assertEqual(report.max_drawdown_pct, 0.0)

        with self.assertRaises(ValueError):
            run_backtest([], BacktestParams(skill="unknown"))
        with self.assertRaises(ValueError):
            run_backtest([], BacktestParams(skill="step_trailing", sl_steps=""))
        with self.assertRaises(ValueError):
            run_backtest([], BacktestParams(skill="partial_tp_trailing", trigger_pct=0.0))
        with self.assertRaises(ValueError):
            run_backtest([], BacktestParams(skill="partial_tp_trailing", partial_pct=100.0))
        with self.assertRaises(ValueError):
            run_backtest([], BacktestParams(skill="step_trailing", fee_pct=-0.1))

    @patch("backtest.fetch_candles")
    def test_cli_main_prints_summary_report(self, mock_fetch: MagicMock) -> None:
        mock_fetch.return_value = [
            _c(1, 100.0, 102.5, 99.5, 102.0),
            _c(2, 102.0, 102.2, 100.5, 100.8),
        ]
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = backtest.main(["--symbol", "BTC-USDT", "--bar", "15m", "--limit", "2", "--skill", "step_trailing"])

        self.assertEqual(rc, 0)
        output = buf.getvalue()
        self.assertIn("BTC-USDT", output)
        self.assertIn("step_trailing", output)
        self.assertIn("Số lệnh mô phỏng", output)
        self.assertIn("Tỷ lệ thắng", output)
        self.assertIn("Tổng lãi/lỗ ròng", output)
        self.assertIn("Sụt giảm tối đa", output)
        self.assertIn("step_sl=1", format_report(run_backtest(mock_fetch.return_value, BacktestParams())))


if __name__ == "__main__":
    unittest.main()
