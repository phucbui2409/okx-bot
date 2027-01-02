import math
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from core.config import Config, load_config
import gui
from skills.dca_entry import DCAResult
from skills.market_scanner import MarketScannerSkill, ScanResult, parse_watchlist, score_candidate
from skills.trend_filter import TrendSnapshot, evaluate_trend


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
        trend_filter_enabled=False,
        trend_timeframe="15m",
        trend_ema_fast=9,
        trend_ema_slow=21,
        trend_rsi_period=14,
        trend_rsi_min=35.0,
        trend_rsi_max=68.0,
        trend_htf_bar="",
        trend_vol_ratio=0.0,
        scanner_enabled=True,
        watchlist="BTC-USDT,ETH-USDT,SOL-USDT",
        scanner_stop_on_buy=True,
    )
    base.update(overrides)
    return Config(**base)


def _uptrend_moderate_rsi_closes() -> list[float]:
    closes = [100.0]
    pattern = [0.6, -0.35, 0.5, -0.25, 0.4, -0.3]
    for i in range(60):
        closes.append(round(closes[-1] + pattern[i % len(pattern)], 4))
    return closes


def _downtrend_closes() -> list[float]:
    return [150.0 - i * 0.8 for i in range(40)]


def _overbought_closes() -> list[float]:
    return [100.0 + i * 1.5 for i in range(40)]


class TestParseWatchlistAndConfig(unittest.TestCase):
    def test_parse_watchlist_trim_upper_dedup_and_empty_rejection(self) -> None:
        self.assertEqual(
            parse_watchlist(" btc-usdt , eth-usdt, BTC-USDT , , sol-usdt "),
            ["BTC-USDT", "ETH-USDT", "SOL-USDT"],
        )
        self.assertEqual(parse_watchlist("doge-usdt"), ["DOGE-USDT"])

        for bad in ("", "   ", ",", " , , "):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_watchlist(bad)

    def test_load_config_scanner_defaults_and_overrides(self) -> None:
        keys = ("SCANNER_ENABLED", "WATCHLIST", "SCANNER_STOP_ON_BUY")
        saved = {k: os.environ.pop(k, None) for k in keys}
        try:
            with tempfile.TemporaryDirectory() as tmp:
                env_path = Path(tmp) / ".env"
                env_path.write_text("SYMBOL=BTC-USDT\n", encoding="utf-8")
                cfg = load_config(env_path, override=True)
                self.assertFalse(cfg.scanner_enabled)
                self.assertEqual(cfg.watchlist, "BTC-USDT,ETH-USDT,SOL-USDT")
                self.assertTrue(cfg.scanner_stop_on_buy)

                env_path.write_text(
                    "SCANNER_ENABLED=1\nWATCHLIST=SOL-USDT,DOGE-USDT\nSCANNER_STOP_ON_BUY=0\n",
                    encoding="utf-8",
                )
                cfg2 = load_config(env_path, override=True)
                self.assertTrue(cfg2.scanner_enabled)
                self.assertEqual(cfg2.watchlist, "SOL-USDT,DOGE-USDT")
                self.assertFalse(cfg2.scanner_stop_on_buy)
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


class TestMarketScannerSkill(unittest.TestCase):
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
        ws_patcher = patch("core.ws_feed.websockets", None)
        ws_patcher.start()
        self.addCleanup(ws_patcher.stop)

    def test_validate_reuses_trend_validation_and_ignores_single_symbol(self) -> None:
        client = MagicMock()
        # symbol đơn lẻ để trống vẫn hợp lệ nếu WATCHLIST hợp lệ
        syms = MarketScannerSkill(client, _make_cfg(symbol="", watchlist=" btc-usdt, eth-usdt ")).validate()
        self.assertEqual(syms, ["BTC-USDT", "ETH-USDT"])

        with self.assertRaises(ValueError):
            MarketScannerSkill(client, _make_cfg(watchlist="   ")).validate()

        with self.assertRaises(ValueError):
            MarketScannerSkill(client, _make_cfg(trend_ema_fast=21, trend_ema_slow=9)).validate()

    @patch("skills.market_scanner.notify")
    def test_matches_second_coin_stops_immediately_and_notifies_discord(self, mock_notify: MagicMock) -> None:
        visited: list[str] = []

        class _FakeClient:
            def get_candles(self, inst_id: str, bar: str = "15m", limit: int = 100, closed_only: bool = True):
                visited.append(inst_id)
                if inst_id == "ETH-USDT":
                    return _uptrend_moderate_rsi_closes()
                return _downtrend_closes()

        res = MarketScannerSkill(
            _FakeClient(),
            _make_cfg(watchlist="BTC-USDT, ETH-USDT, SOL-USDT", scanner_stop_on_buy=True),
        ).run(max_ticks=2)

        self.assertIsInstance(res, ScanResult)
        self.assertEqual(res.status, "matched")
        self.assertEqual(res.symbol, "ETH-USDT")
        self.assertIsNotNone(res.snapshot)
        assert res.snapshot is not None
        self.assertTrue(res.snapshot.passed)
        self.assertIsNotNone(res.score)
        # R1: quét đủ cả vòng (gồm SOL-USDT) trước khi chọn đồng mạnh nhất ETH-USDT
        self.assertEqual(visited, ["BTC-USDT", "ETH-USDT", "SOL-USDT"])
        mock_notify.assert_called_once()
        msg = mock_notify.call_args.args[1]
        self.assertIn("🔍 **[ETH-USDT]** 🟢 Đạt tín hiệu từ Watchlist! Dừng quét các đồng khác & bắt đầu DCA!", msg)
        self.assertIn("| Điểm: **", msg)

        # Khi scanner_stop_on_buy=False vẫn trả về đồng pass nhưng thông báo không ghi dừng quét các đồng khác
        mock_notify.reset_mock()
        visited.clear()
        res_keep = MarketScannerSkill(
            _FakeClient(),
            _make_cfg(watchlist="BTC-USDT, ETH-USDT, SOL-USDT", scanner_stop_on_buy=False),
        ).run(max_ticks=2)
        self.assertEqual(res_keep.status, "matched")
        self.assertEqual(res_keep.symbol, "ETH-USDT")
        self.assertEqual(visited, ["BTC-USDT", "ETH-USDT", "SOL-USDT"])
        msg_keep = mock_notify.call_args.args[1]
        self.assertIn("🔍 **[ETH-USDT]** 🟢 Đạt tín hiệu từ Watchlist! Bắt đầu DCA!", msg_keep)
        self.assertNotIn("Dừng quét các đồng khác", msg_keep)

    @patch("skills.market_scanner.notify")
    def test_network_error_on_one_symbol_continues_scanning_others(self, mock_notify: MagicMock) -> None:
        visited: list[str] = []

        class _FlakyClient:
            def get_candles(self, inst_id: str, bar: str = "15m", limit: int = 100, closed_only: bool = True):
                visited.append(f"{inst_id}:{bar}")
                if inst_id == "BTC-USDT":
                    raise RuntimeError("network timeout")
                if inst_id == "ETH-USDT":
                    return _uptrend_moderate_rsi_closes()
                return _downtrend_closes()

        res = MarketScannerSkill(
            _FlakyClient(),
            _make_cfg(watchlist="BTC-USDT,ETH-USDT,SOL-USDT", trend_htf_bar="1H"),
        ).run(max_ticks=1)

        self.assertEqual(res.status, "matched")
        self.assertEqual(res.symbol, "ETH-USDT")
        self.assertEqual(
            visited,
            ["BTC-USDT:15m", "ETH-USDT:15m", "ETH-USDT:1H", "SOL-USDT:15m", "SOL-USDT:1H"],
        )
        mock_notify.assert_called_once()
        self.assertIn("HTF(1H): **OK**", mock_notify.call_args.args[1])

    @patch("skills.market_scanner._wait")
    @patch("skills.market_scanner.notify")
    def test_stop_event_keyboard_interrupt_max_ticks_and_poll_floor(
        self,
        mock_notify: MagicMock,
        mock_wait: MagicMock,
    ) -> None:
        # 1) stop_event set trước khi chạy
        client = MagicMock()
        ev = threading.Event()
        ev.set()
        res_stop = MarketScannerSkill(client, _make_cfg()).run(stop_event=ev)
        self.assertEqual(res_stop.status, "stopped")
        self.assertEqual(res_stop.ticks, 0)
        client.get_candles.assert_not_called()
        mock_notify.assert_called_once()

        # 2) KeyboardInterrupt giữa chừng
        mock_notify.reset_mock()
        kb_client = MagicMock()
        kb_client.get_candles_with_volume.side_effect = KeyboardInterrupt()
        res_kb = MarketScannerSkill(kb_client, _make_cfg()).run()
        self.assertEqual(res_kb.status, "stopped")
        self.assertEqual(res_kb.ticks, 1)
        mock_notify.assert_called_once()

        # 3) max_ticks_reached + sàn poll 15.0s khi poll_interval_sec > 0
        mock_notify.reset_mock()
        mock_wait.reset_mock()

        class _DownClient:
            def get_candles(self, inst_id: str, bar: str = "15m", limit: int = 100, closed_only: bool = True):
                return _downtrend_closes()

        res_max = MarketScannerSkill(
            _DownClient(),
            _make_cfg(watchlist="BTC-USDT,ETH-USDT", poll_interval_sec=1.0),
        ).run(max_ticks=2)
        self.assertEqual(res_max.status, "max_ticks_reached")
        self.assertEqual(res_max.ticks, 2)
        self.assertIsNotNone(res_max.snapshot)
        assert res_max.snapshot is not None
        self.assertFalse(res_max.snapshot.passed)
        mock_wait.assert_called_once_with(None, 15.0)
        mock_notify.assert_not_called()

        # 4) poll_interval_sec == 0 -> không sleep
        mock_wait.reset_mock()
        MarketScannerSkill(
            _DownClient(),
            _make_cfg(watchlist="BTC-USDT,ETH-USDT", poll_interval_sec=0.0),
        ).run(max_ticks=2)
        mock_wait.assert_not_called()

    @patch("skills.market_scanner.notify")
    def test_suppresses_duplicate_wait_logs_per_symbol_ts_and_reason(self, mock_notify: MagicMock) -> None:
        down = _downtrend_closes()
        overbought = _overbought_closes()
        ts1 = 1_700_000_000_000
        ts2 = ts1 + 900_000

        def _pack(series: list[float], last_ts: int) -> list[tuple[int, float, float]]:
            n = len(series)
            return [(last_ts - (n - 1 - i) * 900_000, c, 100.0) for i, c in enumerate(series)]

        calls = {"BTC-USDT": 0, "ETH-USDT": 0}

        class _VolClient:
            def get_candles_with_volume(
                self, inst_id: str, bar: str = "15m", limit: int = 100, closed_only: bool = True
            ):
                calls[inst_id] += 1
                idx = calls[inst_id]
                if inst_id == "BTC-USDT":
                    # lượt 1-2: cùng (ts1, down) -> log 1 lần; lượt 3: đổi reason overbought -> log thêm 1 lần
                    return _pack(down, ts1) if idx <= 2 else _pack(overbought, ts1)
                # ETH-USDT: lượt 1-2 cùng (ts1, down) -> log 1 lần; lượt 3 đổi sang ts2 -> log thêm 1 lần
                return _pack(down, ts1) if idx <= 2 else _pack(down, ts2)

        with self.assertLogs("skills.market_scanner", level="INFO") as cm:
            res = MarketScannerSkill(
                _VolClient(),
                _make_cfg(watchlist="BTC-USDT,ETH-USDT", trend_vol_ratio=0.8),
            ).run(max_ticks=3)

        self.assertEqual(res.status, "max_ticks_reached")
        wait_logs = [line for line in cm.output if "Quét [" in line]
        self.assertEqual(len(wait_logs), 4)
        mock_notify.assert_not_called()

    @patch("gui.StepTrailingSkill")
    @patch("gui.DCAEntrySkill")
    @patch("gui.TrendFilterSkill")
    @patch("gui.MarketScannerSkill")
    @patch("gui.OKXPriceFeed")
    @patch("gui.OKXClient")
    def test_gui_worker_scanner_flow_replaces_symbol_and_hands_off_to_dca_and_exit(
        self,
        mock_client_cls: MagicMock,
        mock_feed_cls: MagicMock,
        mock_scanner_cls: MagicMock,
        mock_trend_cls: MagicMock,
        mock_dca_cls: MagicMock,
        mock_step_cls: MagicMock,
    ) -> None:
        fake_dashboard = MagicMock()
        fake_dashboard._closing = True
        fake_dashboard._stop_event = threading.Event()
        fake_dashboard._build_skill = gui.BotDashboard._build_skill.__get__(fake_dashboard, gui.BotDashboard)

        mock_feed_cls.return_value.start.return_value = False
        mock_scanner_cls.return_value.name = "market_scanner"
        mock_scanner_cls.return_value.run.return_value = ScanResult(
            status="matched",
            symbol="SOL-USDT",
            snapshot=TrendSnapshot(180.0, 181.0, 179.0, 55.0, True, "OK"),
            ticks=1,
        )
        mock_dca_cls.return_value.name = "dca_entry"
        mock_dca_cls.return_value.run.return_value = DCAResult(
            status="completed",
            filled_orders=2,
            total_orders=2,
            total_quote_spent=1000.0,
            total_base_size=5.5,
            avg_entry_price=181.8,
        )
        mock_step_cls.return_value.name = "step_trailing"
        mock_step_cls.return_value.run.return_value = "trailing_filled"

        cfg = _make_cfg(
            symbol="BTC-USDT",
            dca_enabled=True,
            scanner_enabled=True,
            trend_filter_enabled=True,
            auto_loop=False,
        )
        gui.BotDashboard._run_worker(fake_dashboard, cfg)

        # Scanner chạy trước và bỏ qua TrendFilterSkill đơn lẻ
        mock_scanner_cls.return_value.validate.assert_called_once()
        mock_scanner_cls.return_value.run.assert_called_once()
        mock_trend_cls.assert_not_called()

        # OKXPriceFeed, DCA và Exit skill đều dùng symbol mới SOL-USDT từ Watchlist
        mock_feed_cls.assert_called_once_with(mock_client_cls.return_value, "SOL-USDT", demo=True)
        dca_run_cfg = mock_dca_cls.call_args_list[-1].args[1]
        self.assertEqual(dca_run_cfg.symbol, "SOL-USDT")
        exit_run_cfg = mock_step_cls.call_args_list[-1].args[1]
        self.assertEqual(exit_run_cfg.symbol, "SOL-USDT")
        self.assertEqual(exit_run_cfg.entry_price, 181.8)
        self.assertEqual(exit_run_cfg.size_base, 5.5)
        mock_feed_cls.return_value.stop.assert_called_once()
        mock_client_cls.return_value.close.assert_called_once()

    @patch("gui.notify")
    @patch("gui.StepTrailingSkill")
    @patch("gui.DCAEntrySkill")
    @patch("gui.MarketScannerSkill")
    @patch("gui.OKXClient")
    def test_gui_worker_scanner_stops_on_unmatched_and_prevalidates(
        self,
        mock_client_cls: MagicMock,
        mock_scanner_cls: MagicMock,
        mock_dca_cls: MagicMock,
        mock_step_cls: MagicMock,
        mock_notify: MagicMock,
    ) -> None:
        fake_dashboard = MagicMock()
        fake_dashboard._closing = True
        fake_dashboard._stop_event = threading.Event()
        fake_dashboard._build_skill = gui.BotDashboard._build_skill.__get__(fake_dashboard, gui.BotDashboard)

        # 1) Scanner bị dừng -> không chạy DCA lẫn Exit
        mock_scanner_cls.return_value.name = "market_scanner"
        mock_scanner_cls.return_value.run.return_value = ScanResult(status="stopped", symbol=None, snapshot=None, ticks=1)
        cfg = _make_cfg(dca_enabled=True, scanner_enabled=True)
        gui.BotDashboard._run_worker(fake_dashboard, cfg)
        mock_dca_cls.return_value.run.assert_not_called()
        mock_step_cls.return_value.run.assert_not_called()

        # 2) Scanner validate lỗi -> không chạy Scanner.run(), báo lỗi qua Discord
        mock_scanner_cls.reset_mock()
        mock_dca_cls.reset_mock()
        mock_scanner_cls.return_value.validate.side_effect = ValueError("WATCHLIST không được để trống")
        gui.BotDashboard._run_worker(fake_dashboard, cfg)
        mock_scanner_cls.return_value.run.assert_not_called()
        mock_dca_cls.return_value.run.assert_not_called()
        mock_notify.assert_called_once()
        self.assertIn("WATCHLIST", mock_notify.call_args.args[1])
        self.assertEqual(mock_client_cls.return_value.close.call_count, 2)

    @patch("gui.save_env_values")
    @patch("gui.load_config")
    def test_gui_scanner_sync_parse_and_save(
        self,
        mock_load_config: MagicMock,
        mock_save_env: MagicMock,
    ) -> None:
        mock_load_config.return_value = _make_cfg()

        class _Var:
            def __init__(self, val) -> None:
                self._val = val

            def get(self):
                return self._val

        fake_dash = MagicMock()
        fake_dash._selected_skill_id = gui.BotDashboard._selected_skill_id.__get__(fake_dash, gui.BotDashboard)
        fake_dash.skill_var = _Var(gui.SKILL_ID_TO_LABEL["step_trailing"])
        fake_dash.demo_var = _Var(True)
        fake_dash.dca_var = _Var(True)
        fake_dash.trend_var = _Var(False)
        fake_dash.scanner_var = _Var(True)
        fake_dash.scanner_stop_on_buy_var = _Var(True)
        fake_dash.webhook_var = _Var("")
        fake_dash.bell_var = _Var(False)
        fake_dash.api_key_var = _Var("k")
        fake_dash.secret_key_var = _Var("s")
        fake_dash.passphrase_var = _Var("p")
        fake_dash.entries = {
            k: MagicMock()
            for k in (
                "SYMBOL",
                "WATCHLIST",
                "PARTIAL_PCT",
                "SL_STEPS",
                "DCA_TOTAL_USDT",
                "DCA_RATIOS",
                "DCA_DROP_PCT",
                "ENTRY_PRICE",
                "SIZE_BASE",
                "TREND_EMA_FAST",
                "TREND_EMA_SLOW",
                "TREND_RSI_PERIOD",
                "TREND_RSI_MIN",
                "TREND_RSI_MAX",
                "TREND_VOL_RATIO",
            )
        }
        fake_dash.vars = {
            "SYMBOL": _Var("BTC-USDT"),
            "WATCHLIST": _Var("BTC-USDT,ETH-USDT,SOL-USDT"),
            "DCA_TOTAL_USDT": _Var("1000"),
            "DCA_RATIOS": _Var("50,50"),
            "DCA_DROP_PCT": _Var("0.8"),
            "ENTRY_PRICE": _Var(""),
            "SIZE_BASE": _Var(""),
            "SL_PCT": _Var("1.0"),
            "PARTIAL_PCT": _Var("50.0"),
            "SL_STEPS": _Var("1.0:0.25"),
            "TRIGGER_PCT": _Var("4.0"),
            "CALLBACK_PCT": _Var("0.8"),
            "POLL_INTERVAL_SEC": _Var("1.0"),
            "TREND_TIMEFRAME": _Var("15m"),
            "TREND_EMA_FAST": _Var("9"),
            "TREND_EMA_SLOW": _Var("21"),
            "TREND_RSI_PERIOD": _Var("14"),
            "TREND_RSI_MIN": _Var("35"),
            "TREND_RSI_MAX": _Var("68"),
            "TREND_HTF_BAR": _Var("1H"),
            "TREND_VOL_RATIO": _Var("0.8"),
        }

        gui.BotDashboard._sync_skill_fields(fake_dash)
        fake_dash.entries["WATCHLIST"].configure.assert_called_with(state="normal")
        fake_dash.entries["SYMBOL"].configure.assert_called_with(state="disabled")
        fake_dash.scanner_stop_on_buy_check.configure.assert_called_with(state="normal")
        # Bật scanner tự động mở các ô thông số EMA/RSI/HTF/Vol dù trend_var đang tắt
        fake_dash.entries["TREND_EMA_FAST"].configure.assert_called_with(state="normal")

        fake_dash._parse_cfg = gui.BotDashboard._parse_cfg.__get__(fake_dash, gui.BotDashboard)
        cfg = fake_dash._parse_cfg()
        self.assertIsNotNone(cfg)
        assert cfg is not None
        self.assertTrue(cfg.scanner_enabled)
        self.assertEqual(cfg.watchlist, "BTC-USDT,ETH-USDT,SOL-USDT")
        self.assertTrue(cfg.scanner_stop_on_buy)

        gui.BotDashboard._save_skill_cfg(fake_dash)
        mock_save_env.assert_called_once()
        saved = mock_save_env.call_args.args[0]
        self.assertEqual(saved["SCANNER_ENABLED"], "1")
        self.assertEqual(saved["WATCHLIST"], "BTC-USDT,ETH-USDT,SOL-USDT")
        self.assertEqual(saved["SCANNER_STOP_ON_BUY"], "1")

    @staticmethod
    def _scaled_uptrend_closes(scale: float = 1.0) -> list[float]:
        closes = [100.0]
        pattern = [0.6 * scale, -0.35 * scale, 0.5 * scale, -0.25 * scale, 0.4 * scale, -0.3 * scale]
        for i in range(60):
            closes.append(round(closes[-1] + pattern[i % len(pattern)], 6))
        return closes

    @staticmethod
    def _pack_candles(closes: list[float], last_vol: float, base_vol: float = 100.0) -> list[tuple[int, float, float]]:
        base_ts = 1_700_000_000_000
        vols = [base_vol] * (len(closes) - 1) + [last_vol]
        return [(base_ts + i * 900_000, c, v) for i, (c, v) in enumerate(zip(closes, vols))]

    @patch("skills.market_scanner.notify")
    def test_selects_highest_scoring_candidate_regardless_of_watchlist_order(self, mock_notify: MagicMock) -> None:
        weak_closes = self._scaled_uptrend_closes(0.4)
        med_closes = self._scaled_uptrend_closes(1.0)
        strong_closes = self._scaled_uptrend_closes(2.0)

        data_by_sym = {
            "WEAK-USDT": (weak_closes, 110.0),
            "MED-USDT": (med_closes, 150.0),
            "STRONG-USDT": (strong_closes, 260.0),
        }
        expected_scores = {
            sym: score_candidate(
                evaluate_trend(c, volumes=[100.0] * (len(c) - 1) + [lv], vol_ratio_min=0.8),
                c,
            )
            for sym, (c, lv) in data_by_sym.items()
        }
        self.assertGreater(expected_scores["STRONG-USDT"], expected_scores["MED-USDT"])
        self.assertGreater(expected_scores["MED-USDT"], expected_scores["WEAK-USDT"])

        orderings = [
            "STRONG-USDT,MED-USDT,WEAK-USDT",  # đầu danh sách
            "WEAK-USDT,STRONG-USDT,MED-USDT",  # giữa danh sách
            "WEAK-USDT,MED-USDT,STRONG-USDT",  # cuối danh sách
        ]
        for watchlist in orderings:
            with self.subTest(watchlist=watchlist):
                mock_notify.reset_mock()
                visited: list[str] = []

                class _Client:
                    def get_candles_with_volume(
                        self, inst_id: str, bar: str = "15m", limit: int = 100, closed_only: bool = True
                    ):
                        visited.append(inst_id)
                        closes, lv = data_by_sym[inst_id]
                        return TestMarketScannerSkill._pack_candles(closes, last_vol=lv)

                with self.assertLogs("skills.market_scanner", level="INFO") as cm:
                    res = MarketScannerSkill(
                        _Client(),
                        _make_cfg(watchlist=watchlist, trend_vol_ratio=0.8),
                    ).run(max_ticks=1)

                self.assertEqual(visited, watchlist.split(","))
                self.assertEqual(res.status, "matched")
                self.assertEqual(res.symbol, "STRONG-USDT")
                self.assertAlmostEqual(res.score, expected_scores["STRONG-USDT"], places=6)
                self.assertTrue(any("Scanner candidates ranked |" in line for line in cm.output))
                mock_notify.assert_called_once()
                self.assertIn("| Điểm: **", mock_notify.call_args.args[1])

    @patch("skills.market_scanner.notify")
    def test_both_vol_ratio_and_price_momentum_influence_selection(self, mock_notify: MagicMock) -> None:
        same_closes = self._scaled_uptrend_closes(1.0)
        fast_closes = self._scaled_uptrend_closes(2.0)

        # 1) Momentum bằng nhau, Vol ratio cao hơn thắng (ngay cả khi trend_vol_ratio=0.0)
        class _VolDiffClient:
            def get_candles_with_volume(
                self, inst_id: str, bar: str = "15m", limit: int = 100, closed_only: bool = True
            ):
                last_vol = 90.0 if inst_id == "AAA-USDT" else 280.0
                return TestMarketScannerSkill._pack_candles(same_closes, last_vol=last_vol)

        res_vol = MarketScannerSkill(
            _VolDiffClient(),
            _make_cfg(watchlist="AAA-USDT,BBB-USDT", trend_vol_ratio=0.0),
        ).run(max_ticks=1)
        self.assertEqual(res_vol.status, "matched")
        self.assertEqual(res_vol.symbol, "BBB-USDT")
        assert res_vol.snapshot is not None
        self.assertAlmostEqual(res_vol.snapshot.vol_ratio, 2.8, places=6)

        # 2) Vol ratio bằng nhau, momentum giá mạnh hơn thắng
        mock_notify.reset_mock()

        class _MomDiffClient:
            def get_candles_with_volume(
                self, inst_id: str, bar: str = "15m", limit: int = 100, closed_only: bool = True
            ):
                closes = same_closes if inst_id == "AAA-USDT" else fast_closes
                return TestMarketScannerSkill._pack_candles(closes, last_vol=150.0)

        res_mom = MarketScannerSkill(
            _MomDiffClient(),
            _make_cfg(watchlist="AAA-USDT,BBB-USDT", trend_vol_ratio=0.8),
        ).run(max_ticks=1)
        self.assertEqual(res_mom.status, "matched")
        self.assertEqual(res_mom.symbol, "BBB-USDT")

    @patch("skills.market_scanner.notify")
    def test_tie_breaks_by_watchlist_order_on_equal_score(self, mock_notify: MagicMock) -> None:
        closes = self._scaled_uptrend_closes(1.0)

        class _TieClient:
            def get_candles_with_volume(
                self, inst_id: str, bar: str = "15m", limit: int = 100, closed_only: bool = True
            ):
                return TestMarketScannerSkill._pack_candles(closes, last_vol=150.0)

        res_ab = MarketScannerSkill(
            _TieClient(),
            _make_cfg(watchlist="AAA-USDT,BBB-USDT", trend_vol_ratio=0.8),
        ).run(max_ticks=1)
        self.assertEqual(res_ab.status, "matched")
        self.assertEqual(res_ab.symbol, "AAA-USDT")

        mock_notify.reset_mock()
        res_ba = MarketScannerSkill(
            _TieClient(),
            _make_cfg(watchlist="BBB-USDT,AAA-USDT", trend_vol_ratio=0.8),
        ).run(max_ticks=1)
        self.assertEqual(res_ba.status, "matched")
        self.assertEqual(res_ba.symbol, "BBB-USDT")

    @patch("skills.market_scanner.notify")
    def test_legacy_get_candles_only_ranks_by_momentum_without_crashing(self, mock_notify: MagicMock) -> None:
        weak_closes = self._scaled_uptrend_closes(0.4)
        strong_closes = self._scaled_uptrend_closes(2.0)

        class _LegacyClient:
            def get_candles(self, inst_id: str, bar: str = "15m", limit: int = 100, closed_only: bool = True):
                return list(weak_closes if inst_id == "AAA-USDT" else strong_closes)

        res = MarketScannerSkill(
            _LegacyClient(),
            _make_cfg(watchlist="AAA-USDT,BBB-USDT", trend_vol_ratio=0.8),
        ).run(max_ticks=1)
        self.assertEqual(res.status, "matched")
        self.assertEqual(res.symbol, "BBB-USDT")
        assert res.snapshot is not None
        self.assertIsNone(res.snapshot.vol_ratio)
        self.assertAlmostEqual(res.score, score_candidate(res.snapshot, strong_closes), places=6)
        mock_notify.assert_called_once()

    @patch("skills.market_scanner.notify")
    def test_stop_event_during_last_symbol_returns_stopped_and_score_candidate_handles_non_finite(
        self, mock_notify: MagicMock
    ) -> None:
        ev = threading.Event()
        ok_closes = self._scaled_uptrend_closes(1.0)

        class _StopOnLastClient:
            def get_candles(self, inst_id: str, bar: str = "15m", limit: int = 100, closed_only: bool = True):
                if inst_id == "ETH-USDT":
                    ev.set()
                    return _downtrend_closes()
                return ok_closes

        res = MarketScannerSkill(
            _StopOnLastClient(),
            _make_cfg(watchlist="BTC-USDT,ETH-USDT"),
        ).run(max_ticks=1, stop_event=ev)
        self.assertEqual(res.status, "stopped")
        mock_notify.assert_called_once()
        self.assertIn("Đã dừng quét đa thị trường", mock_notify.call_args.args[1])

        bad_snap = TrendSnapshot(
            close=float("nan"),
            ema_fast=float("inf"),
            ema_slow=0.0,
            rsi=50.0,
            passed=True,
            reason="OK",
            vol_ratio=-1.5,
        )
        score = score_candidate(bad_snap, [100.0])
        self.assertTrue(math.isfinite(score))
        self.assertEqual(score, 0.0)

        inf_vol_snap = TrendSnapshot(
            close=105.0,
            ema_fast=104.0,
            ema_slow=102.0,
            rsi=55.0,
            passed=True,
            reason="OK",
            vol_ratio=float("inf"),
        )
        score2 = score_candidate(inf_vol_snap, [0.0, 105.0])
        self.assertTrue(math.isfinite(score2))
        self.assertGreater(score2, 0.0)

    @patch("skills.market_scanner.notify")
    def test_skip_candle_ts_skips_same_candle_traded_symbol_and_allows_other_or_next_candle(
        self, mock_notify: MagicMock
    ) -> None:
        up_strong = self._scaled_uptrend_closes(2.0)
        up_med = self._scaled_uptrend_closes(1.0)
        ts1 = 1_700_000_000_000
        ts2 = ts1 + 900_000

        def _pack(closes: list[float], last_ts: int, last_vol: float) -> list[tuple[int, float, float]]:
            n = len(closes)
            vols = [100.0] * (n - 1) + [last_vol]
            return [(last_ts - (n - 1 - i) * 900_000, c, v) for i, (c, v) in enumerate(zip(closes, vols))]

        # 1) BTC-USDT điểm cao nhất nhưng vẫn đang ở nến ts1 vừa giao dịch -> bỏ qua BTC-USDT, chọn ETH-USDT
        class _ClientOtherSymbol:
            def get_candles_with_volume(
                self, inst_id: str, bar: str = "15m", limit: int = 100, closed_only: bool = True
            ):
                if inst_id == "BTC-USDT":
                    return _pack(up_strong, ts1, 250.0)
                return _pack(up_med, ts1, 150.0)

        res_other = MarketScannerSkill(
            _ClientOtherSymbol(),
            _make_cfg(watchlist="BTC-USDT,ETH-USDT", trend_vol_ratio=0.8),
        ).run(max_ticks=1, skip_candle_ts={"BTC-USDT": ts1})
        self.assertEqual(res_other.status, "matched")
        self.assertEqual(res_other.symbol, "ETH-USDT")
        self.assertEqual(res_other.bar_ts, ts1)

        # 2) Chỉ có BTC-USDT đạt tín hiệu: lượt 1 vẫn ở ts1 -> bỏ qua; lượt 2 sang ts2 -> chọn BTC-USDT
        mock_notify.reset_mock()
        btc_calls = {"n": 0}

        class _ClientWaitNewCandle:
            def get_candles_with_volume(
                self, inst_id: str, bar: str = "15m", limit: int = 100, closed_only: bool = True
            ):
                if inst_id == "BTC-USDT":
                    btc_calls["n"] += 1
                    ts = ts1 if btc_calls["n"] == 1 else ts2
                    return _pack(up_strong, ts, 220.0)
                return _pack(_downtrend_closes(), ts1, 100.0)

        res_next = MarketScannerSkill(
            _ClientWaitNewCandle(),
            _make_cfg(watchlist="BTC-USDT,ETH-USDT", trend_vol_ratio=0.8),
        ).run(max_ticks=3, skip_candle_ts={"BTC-USDT": ts1})
        self.assertEqual(res_next.status, "matched")
        self.assertEqual(res_next.symbol, "BTC-USDT")
        self.assertEqual(res_next.ticks, 2)
        self.assertEqual(res_next.bar_ts, ts2)


if __name__ == "__main__":
    unittest.main()
