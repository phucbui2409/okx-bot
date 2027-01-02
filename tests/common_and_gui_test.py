from decimal import Decimal
import logging
from logging.handlers import RotatingFileHandler
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from core.config import Config, load_config
import gui
from skills.common import (
    fetch_instrument_filters,
    notify_algo_filled,
    round_to_step,
    watch_trailing_and_notify,
)
from skills.dca_entry import DCAResult
from skills.market_scanner import ScanResult
from skills.partial_tp_trailing import PartialTPTrailingSkill
from skills.step_trailing import StepTrailingSkill
from skills.trend_filter import TrendResult, TrendSnapshot


class TestCommonConfigAndGui(unittest.TestCase):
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

    def test_round_to_step_rounds_down_with_decimal(self) -> None:
        self.assertEqual(round_to_step(49500.789, "0.1"), Decimal("49500.7"))
        self.assertEqual(round_to_step(Decimal("0.009999"), Decimal("0.0001")), Decimal("0.0099"))
        self.assertEqual(round_to_step(100.74, "0.5"), Decimal("100.5"))
        self.assertEqual(round_to_step(12.34, None), Decimal("12.34"))

    def test_load_config_synced_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text("SYMBOL=eth-usdt\n", encoding="utf-8")
            keys = (
                "SYMBOL",
                "ACTIVE_SKILL",
                "SL_STEPS",
                "DCA_RATIOS",
                "DCA_DROP_PCT",
                "TRIGGER_PCT",
                "CALLBACK_PCT",
                "TREND_FILTER_ENABLED",
                "TREND_TIMEFRAME",
                "TREND_EMA_FAST",
                "TREND_EMA_SLOW",
                "TREND_RSI_PERIOD",
                "TREND_RSI_MIN",
                "TREND_RSI_MAX",
                "TREND_HTF_BAR",
                "TREND_VOL_RATIO",
            )
            saved = {k: os.environ.pop(k, None) for k in keys}
            try:
                cfg = load_config(env_path, override=True)
                self.assertEqual(cfg.symbol, "ETH-USDT")
                self.assertEqual(cfg.active_skill, "step_trailing")
                self.assertEqual(cfg.sl_steps, "1.0:0.25,2.0:1.0,3.5:2.2")
                self.assertEqual(cfg.dca_ratios, "50,50")
                self.assertEqual(cfg.dca_drop_pct, 0.8)
                self.assertEqual(cfg.trigger_pct, 4.0)
                self.assertEqual(cfg.callback_pct, 0.8)
                self.assertFalse(cfg.trend_filter_enabled)
                self.assertEqual(cfg.trend_timeframe, "15m")
                self.assertEqual(cfg.trend_ema_fast, 9)
                self.assertEqual(cfg.trend_ema_slow, 21)
                self.assertEqual(cfg.trend_rsi_period, 14)
                self.assertEqual(cfg.trend_rsi_min, 35.0)
                self.assertEqual(cfg.trend_rsi_max, 68.0)
                self.assertEqual(cfg.trend_htf_bar, "1H")
                self.assertEqual(cfg.trend_vol_ratio, 0.8)
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_load_config_reads_trend_filter_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text(
                "\n".join(
                    [
                        "TREND_FILTER_ENABLED=1",
                        "TREND_TIMEFRAME=1H",
                        "TREND_EMA_FAST=12",
                        "TREND_EMA_SLOW=26",
                        "TREND_RSI_PERIOD=10",
                        "TREND_RSI_MIN=40",
                        "TREND_RSI_MAX=65.5",
                        "TREND_HTF_BAR=4H",
                        "TREND_VOL_RATIO=1.2",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            keys = (
                "TREND_FILTER_ENABLED",
                "TREND_TIMEFRAME",
                "TREND_EMA_FAST",
                "TREND_EMA_SLOW",
                "TREND_RSI_PERIOD",
                "TREND_RSI_MIN",
                "TREND_RSI_MAX",
                "TREND_HTF_BAR",
                "TREND_VOL_RATIO",
            )
            saved = {k: os.environ.pop(k, None) for k in keys}
            try:
                cfg = load_config(env_path, override=True)
                self.assertTrue(cfg.trend_filter_enabled)
                self.assertEqual(cfg.trend_timeframe, "1H")
                self.assertEqual(cfg.trend_ema_fast, 12)
                self.assertEqual(cfg.trend_ema_slow, 26)
                self.assertEqual(cfg.trend_rsi_period, 10)
                self.assertEqual(cfg.trend_rsi_min, 40.0)
                self.assertEqual(cfg.trend_rsi_max, 65.5)
                self.assertEqual(cfg.trend_htf_bar, "4H")
                self.assertEqual(cfg.trend_vol_ratio, 1.2)

                # Để trống TREND_HTF_BAR và đặt TREND_VOL_RATIO=0 để tắt
                env_path.write_text("TREND_HTF_BAR=\nTREND_VOL_RATIO=0\n", encoding="utf-8")
                cfg_off = load_config(env_path, override=True)
                self.assertEqual(cfg_off.trend_htf_bar, "")
                self.assertEqual(cfg_off.trend_vol_ratio, 0.0)
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_fetch_instrument_filters_supports_dict_and_tuple_mocks(self) -> None:
        client = MagicMock()
        client.get_instrument_filters.return_value = ("0.1", "0.001")
        self.assertEqual(fetch_instrument_filters(client, "BTC-USDT"), (Decimal("0.1"), Decimal("0.001"), None))

        client.get_instrument_filters.return_value = ("0.1", "0.001", "0.01")
        self.assertEqual(
            fetch_instrument_filters(client, "BTC-USDT"),
            (Decimal("0.1"), Decimal("0.001"), Decimal("0.01")),
        )

        client.get_instrument_filters.return_value = {"tickSz": "0.1", "lotSz": "0.001"}
        self.assertEqual(fetch_instrument_filters(client, "BTC-USDT"), (Decimal("0.1"), Decimal("0.001"), None))

        client.get_instrument_filters.return_value = {"tickSz": "0.1", "lotSz": "0.001", "minSz": "0.005"}
        self.assertEqual(
            fetch_instrument_filters(client, "BTC-USDT"),
            (Decimal("0.1"), Decimal("0.001"), Decimal("0.005")),
        )

    @patch("gui.notify")
    @patch("gui.DCAEntrySkill")
    @patch("gui.OKXClient")
    def test_gui_worker_prevalidates_exit_skill_before_dca_and_notifies_on_error(
        self,
        mock_client_cls: MagicMock,
        mock_dca_cls: MagicMock,
        mock_notify: MagicMock,
    ) -> None:
        fake_dashboard = MagicMock()
        fake_dashboard._closing = True
        fake_dashboard._stop_event = threading.Event()
        fake_dashboard._build_skill = gui.BotDashboard._build_skill.__get__(fake_dashboard, gui.BotDashboard)

        # SL_STEPS rỗng khi chọn step_trailing -> phải bị chặn TRƯỚC khi chạy DCAEntrySkill.run()
        bad_cfg = Config(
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
            discord_webhook_url="https://discord.example/hook",
            bell_enabled=False,
            sl_steps="",
            partial_pct=50.0,
            active_skill="step_trailing",
            dca_enabled=True,
            dca_total_usdt=100.0,
            dca_ratios="50,50",
            dca_drop_pct=0.8,
        )

        gui.BotDashboard._run_worker(fake_dashboard, bad_cfg)

        mock_dca_cls.assert_not_called()
        mock_notify.assert_called_once()
        self.assertIn("SL_STEPS", mock_notify.call_args.args[1])
        mock_client_cls.return_value.close.assert_called_once()

    @patch("gui.StepTrailingSkill")
    @patch("gui.DCAEntrySkill")
    @patch("gui.OKXClient")
    def test_gui_worker_hands_off_on_partial_dca_buy_failed(
        self,
        mock_client_cls: MagicMock,
        mock_dca_cls: MagicMock,
        mock_step_cls: MagicMock,
    ) -> None:
        fake_dashboard = MagicMock()
        fake_dashboard._closing = True
        fake_dashboard._stop_event = threading.Event()
        fake_dashboard._build_skill = gui.BotDashboard._build_skill.__get__(fake_dashboard, gui.BotDashboard)

        mock_dca_cls.return_value.name = "dca_entry"
        mock_dca_cls.return_value.run.return_value = DCAResult(
            status="buy_failed",
            filled_orders=1,
            total_orders=2,
            total_quote_spent=500.0,
            total_base_size=0.01,
            avg_entry_price=50000.0,
        )
        mock_step_cls.return_value.name = "step_trailing"
        mock_step_cls.return_value.run.return_value = "sl_filled"

        cfg = Config(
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
            sl_steps="1.0:0.25,2.0:1.0,3.5:2.2",
            partial_pct=50.0,
            active_skill="step_trailing",
            dca_enabled=True,
            dca_total_usdt=1000.0,
            dca_ratios="50,50",
            dca_drop_pct=0.8,
            auto_loop=False,
        )

        with self.assertLogs(level="WARNING") as logs:
            gui.BotDashboard._run_worker(fake_dashboard, cfg)

        self.assertTrue(any("bảo vệ vốn" in line for line in logs.output))
        # StepTrailingSkill được gọi 2 lần: 1 lần pre-validate, 1 lần chạy thực tế với phần coin đã mua
        self.assertEqual(mock_step_cls.call_count, 2)
        actual_run_cfg = mock_step_cls.call_args_list[-1].args[1]
        self.assertEqual(actual_run_cfg.entry_price, 50000.0)
        self.assertEqual(actual_run_cfg.size_base, 0.01)
        mock_step_cls.return_value.run.assert_called_once()
        mock_client_cls.return_value.close.assert_called_once()

    @patch("gui.StepTrailingSkill")
    @patch("gui.DCAEntrySkill")
    @patch("gui.OKXClient")
    def test_gui_worker_does_not_handoff_when_dca_buy_failed_with_zero_fills(
        self,
        mock_client_cls: MagicMock,
        mock_dca_cls: MagicMock,
        mock_step_cls: MagicMock,
    ) -> None:
        fake_dashboard = MagicMock()
        fake_dashboard._closing = True
        fake_dashboard._stop_event = threading.Event()
        fake_dashboard._build_skill = gui.BotDashboard._build_skill.__get__(fake_dashboard, gui.BotDashboard)

        mock_dca_cls.return_value.name = "dca_entry"
        mock_dca_cls.return_value.run.return_value = DCAResult(
            status="buy_failed",
            filled_orders=0,
            total_orders=2,
            total_quote_spent=0.0,
            total_base_size=0.0,
            avg_entry_price=0.0,
        )

        cfg = Config(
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
            sl_steps="1.0:0.25,2.0:1.0,3.5:2.2",
            partial_pct=50.0,
            active_skill="step_trailing",
            dca_enabled=True,
            dca_total_usdt=1000.0,
            dca_ratios="50,50",
            dca_drop_pct=0.8,
            auto_loop=False,
        )

        gui.BotDashboard._run_worker(fake_dashboard, cfg)

        mock_step_cls.return_value.run.assert_not_called()
        mock_client_cls.return_value.close.assert_called_once()

    @patch("gui.notify")
    @patch("gui.TrendFilterSkill")
    @patch("gui.DCAEntrySkill")
    @patch("gui.OKXClient")
    def test_gui_worker_prevalidates_dca_and_trend_before_running(
        self,
        mock_client_cls: MagicMock,
        mock_dca_cls: MagicMock,
        mock_trend_cls: MagicMock,
        mock_notify: MagicMock,
    ) -> None:
        fake_dashboard = MagicMock()
        fake_dashboard._closing = True
        fake_dashboard._stop_event = threading.Event()
        fake_dashboard._build_skill = gui.BotDashboard._build_skill.__get__(fake_dashboard, gui.BotDashboard)

        # 1) DCA invalid -> chặn trước khi gọi TrendFilterSkill
        mock_dca_cls.return_value.validate.side_effect = ValueError("DCA_TOTAL_USDT phải > 0")
        cfg = self._make_trailing_cfg(
            entry_price=0.0,
            size_base=0.0,
            dca_enabled=True,
            dca_total_usdt=0.0,
            trend_filter_enabled=True,
        )
        gui.BotDashboard._run_worker(fake_dashboard, cfg)
        mock_trend_cls.assert_not_called()
        mock_dca_cls.return_value.run.assert_not_called()
        self.assertIn("DCA_TOTAL_USDT", mock_notify.call_args.args[1])

        # 2) DCA valid nhưng Trend invalid -> không chạy Trend.run() lẫn DCA.run()
        mock_notify.reset_mock()
        mock_dca_cls.reset_mock()
        mock_dca_cls.return_value.validate.side_effect = None
        mock_trend_cls.return_value.validate.side_effect = ValueError("TREND_EMA_FAST phải nhỏ hơn TREND_EMA_SLOW")
        cfg_bad_trend = self._make_trailing_cfg(
            entry_price=0.0,
            size_base=0.0,
            dca_enabled=True,
            dca_total_usdt=500.0,
            trend_filter_enabled=True,
            trend_ema_fast=21,
            trend_ema_slow=9,
        )
        gui.BotDashboard._run_worker(fake_dashboard, cfg_bad_trend)
        mock_trend_cls.return_value.validate.assert_called_once()
        mock_trend_cls.return_value.run.assert_not_called()
        mock_dca_cls.return_value.run.assert_not_called()
        self.assertIn("TREND_EMA_FAST", mock_notify.call_args.args[1])
        self.assertEqual(mock_client_cls.return_value.close.call_count, 2)

    @patch("gui.StepTrailingSkill")
    @patch("gui.TrendFilterSkill")
    @patch("gui.DCAEntrySkill")
    @patch("gui.OKXClient")
    def test_gui_worker_runs_trend_filter_before_dca_and_stops_if_not_passed(
        self,
        mock_client_cls: MagicMock,
        mock_dca_cls: MagicMock,
        mock_trend_cls: MagicMock,
        mock_step_cls: MagicMock,
    ) -> None:
        fake_dashboard = MagicMock()
        fake_dashboard._closing = True
        fake_dashboard._stop_event = threading.Event()
        fake_dashboard._build_skill = gui.BotDashboard._build_skill.__get__(fake_dashboard, gui.BotDashboard)

        call_order: list[str] = []
        mock_trend_cls.return_value.name = "trend_filter"
        mock_trend_cls.return_value.run.side_effect = lambda **_kw: (
            call_order.append("trend"),
            TrendResult(
                status="passed",
                ticks=1,
                snapshot=TrendSnapshot(50000.0, 50100.0, 49900.0, 55.0, True, "OK"),
            ),
        )[1]
        mock_dca_cls.return_value.name = "dca_entry"
        mock_dca_cls.return_value.run.side_effect = lambda **_kw: (
            call_order.append("dca"),
            DCAResult(
                status="completed",
                filled_orders=2,
                total_orders=2,
                total_quote_spent=1000.0,
                total_base_size=0.02,
                avg_entry_price=50000.0,
            ),
        )[1]
        mock_step_cls.return_value.name = "step_trailing"
        mock_step_cls.return_value.run.side_effect = lambda **_kw: (call_order.append("exit"), "sl_filled")[1]

        cfg = self._make_trailing_cfg(
            entry_price=0.0,
            size_base=0.0,
            dca_enabled=True,
            dca_total_usdt=1000.0,
            trend_filter_enabled=True,
            auto_loop=False,
        )
        gui.BotDashboard._run_worker(fake_dashboard, cfg)
        self.assertEqual(call_order, ["trend", "dca", "exit"])

        # Khi trend bị dừng -> KHÔNG chạy DCA lẫn exit skill
        mock_dca_cls.return_value.run.reset_mock()
        mock_step_cls.return_value.run.reset_mock()
        mock_trend_cls.return_value.run.side_effect = None
        mock_trend_cls.return_value.run.return_value = TrendResult(status="stopped", ticks=2)
        gui.BotDashboard._run_worker(fake_dashboard, cfg)
        mock_dca_cls.return_value.run.assert_not_called()
        mock_step_cls.return_value.run.assert_not_called()

        # Khi dca_enabled=False dù trend_filter_enabled=True -> bỏ qua cả Trend và DCA, chạy thẳng exit skill
        mock_trend_cls.reset_mock()
        mock_dca_cls.reset_mock()
        mock_step_cls.return_value.run.reset_mock()
        cfg_no_dca = self._make_trailing_cfg(
            entry_price=50000.0,
            size_base=0.02,
            dca_enabled=False,
            trend_filter_enabled=True,
        )
        gui.BotDashboard._run_worker(fake_dashboard, cfg_no_dca)
        mock_trend_cls.assert_not_called()
        mock_dca_cls.assert_not_called()
        mock_step_cls.return_value.run.assert_called_once()
        self.assertEqual(mock_client_cls.return_value.close.call_count, 3)

    def test_setup_file_logging_creates_logs_dir_and_rotating_handler(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "logs" / "bot.log"
            root_logger = logging.getLogger()
            old_level = root_logger.level
            handler = gui.setup_file_logging(log_path)
            try:
                self.assertIsInstance(handler, RotatingFileHandler)
                self.assertEqual(handler.maxBytes, 1_000_000)
                self.assertEqual(handler.backupCount, 3)
                self.assertEqual(handler.encoding, "utf-8")
                self.assertTrue(log_path.parent.is_dir())
                # Gọi lại không tạo handler trùng lặp
                self.assertIs(gui.setup_file_logging(log_path), handler)

                root_logger.setLevel(logging.INFO)
                logging.getLogger("test.gui_log").info("Ghi nhật ký tiếng Việt OK")
                handler.flush()
                content = log_path.read_text(encoding="utf-8")
                self.assertIn("Ghi nhật ký tiếng Việt OK", content)
            finally:
                root_logger.setLevel(old_level)
                if handler in root_logger.handlers:
                    root_logger.removeHandler(handler)
                handler.close()

    @staticmethod
    def _make_trailing_cfg(**overrides) -> Config:
        base = dict(
            api_key="k",
            secret_key="s",
            passphrase="p",
            demo=True,
            symbol="BTC-USDT",
            entry_price=50000.0,
            size_base=0.02,
            sl_pct=1.0,
            trigger_pct=2.0,
            callback_pct=0.8,
            poll_interval_sec=0.0,
            discord_webhook_url="https://discord.example/hook",
            bell_enabled=False,
            sl_steps="1.0:0.25",
            partial_pct=50.0,
            active_skill="step_trailing",
        )
        base.update(overrides)
        return Config(**base)

    @patch("skills.common.notify")
    def test_notify_algo_filled_profit_loss_vnd_bold_and_no_double_buy_fee(
        self, mock_notify: MagicMock
    ) -> None:
        # 1) Lời -> chấm 🟢, in đậm **, quy đổi VNĐ, trừ phí 2 chiều khi dca_enabled=False
        client_profit = MagicMock()
        client_profit.get_last_price.return_value = 51000.0
        cfg_manual = self._make_trailing_cfg(dca_enabled=False)

        notify_algo_filled(
            client_profit,
            cfg_manual,
            algo_id="sl_profit",
            sell_size_str="0.02",
            entry_price=50000.0,
            label="Stop-Loss",
            usd_vnd=25800.0,
            fee_pct=0.10,
        )
        msg_profit = mock_notify.call_args.args[1]
        self.assertIn("Đã bán Stop-Loss!", msg_profit)
        self.assertIn("🟢", msg_profit)
        self.assertNotIn("🔴", msg_profit)
        self.assertIn("**51,000 USDT**", msg_profit)
        self.assertIn("**1,018.98 USDT**", msg_profit)
        self.assertIn("**26,289,684 đ**", msg_profit)
        self.assertIn("**+$17.98**", msg_profit)
        self.assertIn("**+463,884 đ**", msg_profit)
        self.assertIn("đã trừ phí ~$2.02", msg_profit)

        # 2) Lỗ -> chấm 🔴, in đậm **, quy đổi VNĐ
        mock_notify.reset_mock()
        client_loss = MagicMock()
        client_loss.get_last_price.return_value = 49000.0
        notify_algo_filled(
            client_loss,
            cfg_manual,
            algo_id="sl_loss",
            sell_size_str="0.02",
            entry_price=50000.0,
            label="Stop-Loss",
            usd_vnd=25800.0,
            fee_pct=0.10,
        )
        msg_loss = mock_notify.call_args.args[1]
        self.assertIn("🔴", msg_loss)
        self.assertNotIn("🟢", msg_loss)
        self.assertIn("**49,000 USDT**", msg_loss)
        self.assertIn("**979.02 USDT**", msg_loss)
        self.assertIn("**25,258,716 đ**", msg_loss)
        self.assertIn("**-$21.98**", msg_loss)
        self.assertIn("**-567,084 đ**", msg_loss)
        self.assertIn("đã trừ phí ~$1.98", msg_loss)

        # 3) dca_enabled=True -> buy_fee_pct=0.0 tự động, KHÔNG tính đôi phí mua (~0.10%)
        mock_notify.reset_mock()
        cfg_dca = self._make_trailing_cfg(dca_enabled=True)
        notify_algo_filled(
            client_profit,
            cfg_dca,
            algo_id="sl_dca",
            sell_size_str="0.02",
            entry_price=50000.0,
            label="Stop-Loss",
            usd_vnd=25800.0,
            fee_pct=0.10,
        )
        msg_dca = mock_notify.call_args.args[1]
        # gross=1020, cost=1000, buy_fee=0.00, sell_fee=1.02 -> pnl = +18.98 (+489,684 đ)
        self.assertIn("🟢", msg_dca)
        self.assertIn("**1,018.98 USDT**", msg_dca)
        self.assertIn("**+$18.98**", msg_dca)
        self.assertIn("**+489,684 đ**", msg_dca)
        self.assertIn("đã trừ phí ~$1.02", msg_dca)

        # 4) Truyền tường minh buy_fee_pct=0.0 khi dca_enabled=False -> cũng không tính phí mua
        mock_notify.reset_mock()
        notify_algo_filled(
            client_profit,
            cfg_manual,
            algo_id="sl_nobuyfee",
            sell_size_str="0.02",
            entry_price=50000.0,
            label="Stop-Loss",
            usd_vnd=25800.0,
            fee_pct=0.10,
            buy_fee_pct=0.0,
        )
        msg_no_buy_fee = mock_notify.call_args.args[1]
        self.assertIn("**+$18.98**", msg_no_buy_fee)
        self.assertIn("đã trừ phí ~$1.02", msg_no_buy_fee)

        # 5) watch_trailing_and_notify gọi notify_algo_filled trực tiếp và cũng không tính đôi phí mua khi dca_enabled=True
        mock_notify.reset_mock()
        client_tr = MagicMock()
        client_tr.get_algo_order_state.return_value = "effective"
        client_tr.get_last_price.return_value = 51000.0
        status = watch_trailing_and_notify(
            client_tr,
            cfg_dca,
            trailing_algo_id="tr_dca",
            sell_size_str="0.02",
            entry_price=50000.0,
            usd_vnd=25800.0,
            fee_pct=0.10,
        )
        self.assertEqual(status, "trailing_filled")
        msg_tr_dca = mock_notify.call_args.args[1]
        self.assertIn("Đã bán Trailing Stop!", msg_tr_dca)
        self.assertIn("**+$18.98**", msg_tr_dca)
        self.assertIn("đã trừ phí ~$1.02", msg_tr_dca)

    @patch("skills.common.notify")
    def test_watch_trailing_and_notify_profit_green_bold_and_vnd(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.get_algo_order_state.side_effect = ["live", "effective"]
        client.get_last_price.return_value = 51000.0

        cfg = self._make_trailing_cfg()
        status = watch_trailing_and_notify(
            client,
            cfg,
            trailing_algo_id="tr_profit",
            sell_size_str="0.02",
            entry_price=50000.0,
            usd_vnd=25800.0,
        )

        self.assertEqual(status, "trailing_filled")
        self.assertEqual(client.get_algo_order_state.call_count, 2)
        client.get_last_price.assert_called_once_with("BTC-USDT")
        mock_notify.assert_called_once()
        msg = mock_notify.call_args.args[1]
        self.assertIn("🟢", msg)
        self.assertNotIn("🔴", msg)
        self.assertIn("**51,000 USDT**", msg)
        self.assertIn("**1,018.98 USDT**", msg)
        self.assertIn("**26,289,684 đ**", msg)
        self.assertIn("**+$17.98**", msg)
        self.assertIn("**+463,884 đ**", msg)
        self.assertIn("đã trừ phí ~$2.02", msg)

    @patch("skills.common.notify")
    def test_watch_trailing_and_notify_loss_red_bold_and_vnd(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.get_algo_order_state.return_value = "effective"
        client.get_last_price.return_value = 49541.6

        cfg = self._make_trailing_cfg()
        status = watch_trailing_and_notify(
            client,
            cfg,
            trailing_algo_id="tr_loss",
            sell_size_str="0.01",
            entry_price=50000.0,
            usd_vnd=25800.0,
        )

        self.assertEqual(status, "trailing_filled")
        mock_notify.assert_called_once()
        msg = mock_notify.call_args.args[1]
        self.assertIn("🔴", msg)
        self.assertNotIn("🟢", msg)
        self.assertIn("**49,541.6 USDT**", msg)
        self.assertIn("**494.92 USDT**", msg)
        self.assertIn("**12,768,951 đ**", msg)
        self.assertIn("**-$5.58**", msg)
        self.assertIn("**-143,949 đ**", msg)
        self.assertIn("đã trừ phí ~$1.00", msg)

    @patch("skills.common.notify")
    def test_watch_trailing_uses_executed_avg_px_and_actual_fee_from_order_and_algo(
        self, mock_notify: MagicMock
    ) -> None:
        cfg = self._make_trailing_cfg()

        # 1) Lấy avgPx và fee thực tế (USDT) từ get_order qua ordId của get_algo_order
        client = MagicMock()
        client.get_algo_order_state.return_value = "effective"
        client.get_algo_order.return_value = {"algoId": "tr_ord", "ordId": "o_sell_1", "actualPx": "51100"}
        client.get_order.return_value = {
            "ordId": "o_sell_1",
            "avgPx": "51200",
            "accFillSz": "0.02",
            "fee": "-0.80",
            "feeCcy": "USDT",
        }
        status = watch_trailing_and_notify(client, cfg, "tr_ord", "0.02", 50000.0, usd_vnd=25800.0, fee_pct=0.10)
        self.assertEqual(status, "trailing_filled")
        client.get_order.assert_called_once_with("BTC-USDT", "o_sell_1")
        client.get_last_price.assert_not_called()
        msg = mock_notify.call_args.args[1]
        # gross=1024, buy_fee=1.00, sell_fee=0.80 (thực tế) -> total_fee=1.80
        # proceeds=1023.20, pnl=24 - 1.80 = +22.20 (+572,760 đ)
        self.assertIn("**51,200 USDT**", msg)
        self.assertIn("**1,023.20 USDT**", msg)
        self.assertIn("**+$22.20**", msg)
        self.assertIn("**+572,760 đ**", msg)
        self.assertIn("đã trừ phí ~$1.80", msg)

        # 2) Lấy actualPx từ get_algo_order (không có ordId) và fee_pct=0 không trừ phí
        mock_notify.reset_mock()
        client2 = MagicMock()
        client2.get_algo_order_state.return_value = "effective"
        client2.get_algo_order.return_value = {"algoId": "tr_algo", "actualPx": "51000"}
        status2 = watch_trailing_and_notify(client2, cfg, "tr_algo", "0.02", 50000.0, usd_vnd=25800.0, fee_pct=0.0)
        self.assertEqual(status2, "trailing_filled")
        client2.get_last_price.assert_not_called()
        msg2 = mock_notify.call_args.args[1]
        self.assertIn("**51,000 USDT**", msg2)
        self.assertIn("**1,020.00 USDT**", msg2)
        self.assertIn("**+$20.00**", msg2)
        self.assertNotIn("đã trừ phí", msg2)

        # 3) get_algo_order lỗi -> fallback sang get_last_price() bình thường
        mock_notify.reset_mock()
        client3 = MagicMock()
        client3.get_algo_order_state.return_value = "effective"
        client3.get_algo_order.side_effect = RuntimeError("timeout")
        client3.get_last_price.return_value = 51000.0
        status3 = watch_trailing_and_notify(client3, cfg, "tr_fb", "0.02", 50000.0, usd_vnd=25800.0)
        self.assertEqual(status3, "trailing_filled")
        client3.get_last_price.assert_called_once_with("BTC-USDT")
        self.assertIn("**+$17.98**", mock_notify.call_args.args[1])

    @patch("skills.common.notify")
    def test_watch_trailing_and_notify_canceled_failed_and_stop_event(self, mock_notify: MagicMock) -> None:
        cfg = self._make_trailing_cfg()
        for state in ("canceled", "order_failed"):
            with self.subTest(state=state):
                mock_notify.reset_mock()
                client = MagicMock()
                client.get_algo_order_state.return_value = state

                status = watch_trailing_and_notify(client, cfg, "tr1", "0.02", 50000.0)

                self.assertEqual(status, f"trailing_{state}")
                client.get_last_price.assert_not_called()
                mock_notify.assert_called_once()
                self.assertIn(state, mock_notify.call_args.args[1])

        mock_notify.reset_mock()
        client = MagicMock()
        ev = threading.Event()
        ev.set()
        status = watch_trailing_and_notify(client, cfg, "tr_stop", "0.02", 50000.0, stop_event=ev)
        self.assertEqual(status, "stopped")
        client.cancel_algo_order.assert_called_once_with("BTC-USDT", "tr_stop")
        mock_notify.assert_called_once()

    @patch("skills.common.notify")
    def test_watch_trailing_and_notify_skips_empty_id_and_unconfigured_mock(self, mock_notify: MagicMock) -> None:
        cfg = self._make_trailing_cfg()
        client = MagicMock()

        self.assertEqual(watch_trailing_and_notify(client, cfg, "", "0.02", 50000.0), "untracked")
        client.get_algo_order_state.assert_not_called()

        self.assertEqual(watch_trailing_and_notify(client, cfg, "tr1", "0.02", 50000.0), "untracked")
        mock_notify.assert_not_called()

    @patch("skills.partial_tp_trailing.notify")
    @patch("skills.step_trailing.notify")
    def test_exit_skills_watch_trailing_until_filled_and_respect_remaining_ticks(
        self,
        mock_step_notify: MagicMock,
        mock_ptp_notify: MagicMock,
    ) -> None:
        # 1) StepTrailingSkill: trigger at tick 1 (+2% = 51000), trailing fills on next tick at 51500 -> profit 🟢
        step_client = MagicMock()
        step_client.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "sl0", "sCode": "0"}]}
        step_client.get_last_price.side_effect = [51000.0, 51500.0]
        step_client.cancel_algo_order.return_value = {"code": "0", "data": [{"sCode": "0"}]}
        step_client.place_trailing_stop.return_value = {"code": "0", "data": [{"algoId": "tr_step", "sCode": "0"}]}
        step_client.get_algo_order_state.side_effect = ["live", "effective"]

        step_res = StepTrailingSkill(step_client, self._make_trailing_cfg()).run(max_ticks=3)
        self.assertEqual(step_res, "trailing_filled")
        self.assertEqual(step_client.get_algo_order_state.call_count, 2)
        step_final_msg = mock_step_notify.call_args_list[-1].args[1]
        self.assertIn("🟢", step_final_msg)
        self.assertIn("**+$27.97**", step_final_msg)
        self.assertIn("**+721,626 đ**", step_final_msg)

        # 2) PartialTPTrailingSkill: trigger at tick 1, trailing fills at 49800 (dưới entry 50000) -> loss 🔴
        ptp_client = MagicMock()
        ptp_client.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "sl1", "sCode": "0"}]}
        ptp_client.get_last_price.side_effect = [51000.0, 49800.0]
        ptp_client.cancel_algo_order.return_value = {"code": "0", "data": [{"sCode": "0"}]}
        ptp_client.place_market_sell.return_value = {"code": "0", "data": [{"ordId": "m1", "sCode": "0"}]}
        ptp_client.place_trailing_stop.return_value = {"code": "0", "data": [{"algoId": "tr_ptp", "sCode": "0"}]}
        ptp_client.get_algo_order_state.return_value = "effective"

        ptp_cfg = self._make_trailing_cfg(active_skill="partial_tp_trailing")
        ptp_res = PartialTPTrailingSkill(ptp_client, ptp_cfg).run(max_ticks=2)
        self.assertEqual(ptp_res, "trailing_filled")
        ptp_final_msg = mock_ptp_notify.call_args_list[-1].args[1]
        self.assertIn("🔴", ptp_final_msg)
        self.assertIn("**-$3.00**", ptp_final_msg)
        self.assertIn("**-77,348 đ**", ptp_final_msg)

    @patch("gui.load_state")
    def test_gui_check_saved_state_warns_when_previous_state_exists(self, mock_load_state: MagicMock) -> None:
        fake_dashboard = MagicMock()

        # 1) Không có state cũ -> trả về None và không ghi cảnh báo
        mock_load_state.return_value = None
        self.assertIsNone(gui.BotDashboard._check_saved_state(fake_dashboard))
        mock_load_state.assert_called_once_with()

        # 2) Có state cũ từ phiên trước -> ghi 1 dòng WARNING chứa symbol, skill, algo_id
        mock_load_state.reset_mock()
        saved = {
            "symbol": "ETH-USDT",
            "skill": "step_trailing",
            "algo_id": "algo_999",
            "status": "sl_active",
            "sl_price": "2950",
        }
        mock_load_state.return_value = saved
        with self.assertLogs(level="WARNING") as cm:
            result = gui.BotDashboard._check_saved_state(fake_dashboard)
        self.assertEqual(result, saved)
        mock_load_state.assert_called_once_with()
        self.assertEqual(len(cm.output), 1)
        self.assertIn("ETH-USDT", cm.output[0])
        self.assertIn("step_trailing", cm.output[0])
        self.assertIn("algo_999", cm.output[0])

    @patch("gui.StepTrailingSkill")
    @patch("gui.OKXPriceFeed")
    @patch("gui.OKXClient")
    def test_gui_worker_uses_price_feed_proxy_and_always_stops_feed(
        self,
        mock_client_cls: MagicMock,
        mock_feed_cls: MagicMock,
        mock_step_cls: MagicMock,
    ) -> None:
        fake_dashboard = MagicMock()
        fake_dashboard._closing = True
        fake_dashboard._stop_event = threading.Event()
        fake_dashboard._build_skill = gui.BotDashboard._build_skill.__get__(fake_dashboard, gui.BotDashboard)

        mock_feed = mock_feed_cls.return_value
        mock_feed.start.return_value = True
        mock_feed.get_last_price.return_value = 50555.0
        mock_client = mock_client_cls.return_value
        mock_client.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "sl1"}]}

        captured_client = {}

        def _fake_step_init(skill_client, _cfg):
            captured_client["proxy"] = skill_client
            inst = MagicMock()
            inst.name = "step_trailing"
            inst.run.return_value = "sl_filled"
            return inst

        mock_step_cls.side_effect = _fake_step_init

        cfg = self._make_trailing_cfg()
        gui.BotDashboard._run_worker(fake_dashboard, cfg)

        mock_feed_cls.assert_called_once_with(mock_client, "BTC-USDT", demo=True)
        mock_feed.start.assert_called_once()
        mock_feed.stop.assert_called_once()
        mock_client.close.assert_called_once()

        # Proxy định tuyến get_last_price qua OKXPriceFeed và chuyển tiếp các method khác sang OKXClient
        proxy = captured_client["proxy"]
        self.assertEqual(proxy.get_last_price("BTC-USDT"), 50555.0)
        mock_feed.get_last_price.assert_called_once_with("BTC-USDT")
        mock_client.get_last_price.assert_not_called()
        self.assertEqual(proxy.place_stop_loss("BTC-USDT", "0.02", "49500"), {"code": "0", "data": [{"algoId": "sl1"}]})

        # Khi skill raise lỗi giữa chừng -> feed.stop() và client.close() vẫn được gọi trong finally
        mock_feed.stop.reset_mock()
        mock_client.close.reset_mock()
        mock_step_cls.side_effect = RuntimeError("boom")
        with patch("gui.notify"):
            gui.BotDashboard._run_worker(fake_dashboard, cfg)
        mock_feed.stop.assert_called_once()
        mock_client.close.assert_called_once()

    @patch("gui.save_env_values")
    @patch("gui.load_config")
    def test_gui_trend_htf_and_vol_ratio_sync_parse_and_save(
        self,
        mock_load_config: MagicMock,
        mock_save_env: MagicMock,
    ) -> None:
        self.assertEqual(gui.HTF_OPTIONS, ("", "15m", "30m", "1H", "2H", "4H", "1D"))
        mock_load_config.return_value = self._make_trailing_cfg()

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
        fake_dash.trend_var = _Var(True)
        fake_dash.webhook_var = _Var("")
        fake_dash.bell_var = _Var(False)
        fake_dash.api_key_var = _Var("k")
        fake_dash.secret_key_var = _Var("s")
        fake_dash.passphrase_var = _Var("p")
        fake_dash.entries = {
            k: MagicMock()
            for k in (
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
            "TREND_HTF_BAR": _Var("2H"),
            "TREND_VOL_RATIO": _Var("1.25"),
        }

        # Sync enable/disable khi trend bật rồi tắt
        gui.BotDashboard._sync_skill_fields(fake_dash)
        fake_dash.trend_htf_combo.configure.assert_called_with(state="readonly")
        fake_dash.entries["TREND_VOL_RATIO"].configure.assert_called_with(state="normal")

        fake_dash.trend_var = _Var(False)
        gui.BotDashboard._sync_skill_fields(fake_dash)
        fake_dash.trend_htf_combo.configure.assert_called_with(state="disabled")
        fake_dash.entries["TREND_VOL_RATIO"].configure.assert_called_with(state="disabled")

        # Parse & Save lưu đủ TREND_HTF_BAR và TREND_VOL_RATIO vào .env (qua mock)
        fake_dash.trend_var = _Var(True)
        fake_dash._parse_cfg = gui.BotDashboard._parse_cfg.__get__(fake_dash, gui.BotDashboard)
        cfg = fake_dash._parse_cfg()
        self.assertIsNotNone(cfg)
        assert cfg is not None
        self.assertEqual(cfg.trend_htf_bar, "2H")
        self.assertAlmostEqual(cfg.trend_vol_ratio, 1.25, places=6)

        gui.BotDashboard._save_skill_cfg(fake_dash)
        mock_save_env.assert_called_once()
        saved_updates = mock_save_env.call_args.args[0]
        self.assertEqual(saved_updates["TREND_HTF_BAR"], "2H")
        self.assertEqual(saved_updates["TREND_VOL_RATIO"], "1.25")

    def test_load_config_auto_loop_default_and_overrides(self) -> None:
        saved = os.environ.pop("AUTO_LOOP", None)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                env_path = Path(tmp) / ".env"
                env_path.write_text("SYMBOL=BTC-USDT\n", encoding="utf-8")
                cfg_default = load_config(env_path, override=True)
                self.assertTrue(cfg_default.auto_loop)

                for raw_val, expected in (("0", False), (" 0 ", False), ("1", True), (" 1 ", True), ("false", False)):
                    with self.subTest(raw_val=raw_val):
                        env_path.write_text(f"AUTO_LOOP={raw_val}\n", encoding="utf-8")
                        cfg = load_config(env_path, override=True)
                        self.assertIs(cfg.auto_loop, expected)
        finally:
            if saved is None:
                os.environ.pop("AUTO_LOOP", None)
            else:
                os.environ["AUTO_LOOP"] = saved

    @patch("gui.save_env_values")
    @patch("gui.load_config")
    def test_gui_auto_loop_sync_parse_and_save(
        self,
        mock_load_config: MagicMock,
        mock_save_env: MagicMock,
    ) -> None:
        mock_load_config.return_value = self._make_trailing_cfg()

        class _Var:
            def __init__(self, val) -> None:
                self._val = val

            def get(self):
                return self._val

        fake_dash = MagicMock()
        fake_dash._selected_skill_id = gui.BotDashboard._selected_skill_id.__get__(fake_dash, gui.BotDashboard)
        fake_dash._parse_cfg = gui.BotDashboard._parse_cfg.__get__(fake_dash, gui.BotDashboard)
        fake_dash.skill_var = _Var(gui.SKILL_ID_TO_LABEL["step_trailing"])
        fake_dash.demo_var = _Var(True)
        fake_dash.dca_var = _Var(True)
        fake_dash.auto_loop_var = _Var(True)
        fake_dash.trend_var = _Var(False)
        fake_dash.webhook_var = _Var("")
        fake_dash.bell_var = _Var(False)
        fake_dash.api_key_var = _Var("k")
        fake_dash.secret_key_var = _Var("s")
        fake_dash.passphrase_var = _Var("p")
        fake_dash.entries = {
            k: MagicMock()
            for k in (
                "SYMBOL",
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

        # dca_var=True -> auto_loop_check bật; dca_var=False -> auto_loop_check bị disable
        gui.BotDashboard._sync_skill_fields(fake_dash)
        fake_dash.auto_loop_check.configure.assert_called_with(state="normal")
        fake_dash.dca_var = _Var(False)
        gui.BotDashboard._sync_skill_fields(fake_dash)
        fake_dash.auto_loop_check.configure.assert_called_with(state="disabled")

        # _reset_buttons gọi _sync_skill_fields để khôi phục trạng thái điều khiển
        fake_dash.dca_var = _Var(True)
        gui.BotDashboard._reset_buttons(fake_dash)
        fake_dash._sync_skill_fields.assert_called_once()

        # Parse & Save khi Auto-loop BẬT rồi TẮT
        cfg_on = fake_dash._parse_cfg()
        self.assertIsNotNone(cfg_on)
        assert cfg_on is not None
        self.assertTrue(cfg_on.auto_loop)
        gui.BotDashboard._save_skill_cfg(fake_dash)
        self.assertEqual(mock_save_env.call_args.args[0]["AUTO_LOOP"], "1")

        mock_save_env.reset_mock()
        fake_dash.auto_loop_var = _Var(False)
        cfg_off = fake_dash._parse_cfg()
        self.assertIsNotNone(cfg_off)
        assert cfg_off is not None
        self.assertFalse(cfg_off.auto_loop)
        gui.BotDashboard._save_skill_cfg(fake_dash)
        self.assertEqual(mock_save_env.call_args.args[0]["AUTO_LOOP"], "0")

    @patch("gui.StepTrailingSkill")
    @patch("gui.TrendFilterSkill")
    @patch("gui.DCAEntrySkill")
    @patch("gui.MarketScannerSkill")
    @patch("gui.OKXPriceFeed")
    @patch("gui.OKXClient")
    def test_gui_worker_auto_loop_on_loops_after_sell_and_cleans_feed_per_cycle(
        self,
        mock_client_cls: MagicMock,
        mock_feed_cls: MagicMock,
        mock_scanner_cls: MagicMock,
        mock_dca_cls: MagicMock,
        mock_trend_cls: MagicMock,
        mock_step_cls: MagicMock,
    ) -> None:
        fake_dashboard = MagicMock()
        fake_dashboard._closing = False
        fake_dashboard._stop_event = threading.Event()
        fake_dashboard._build_skill = gui.BotDashboard._build_skill.__get__(fake_dashboard, gui.BotDashboard)

        # 1) Scanner + Auto-loop ON: chu kỳ 1 sl_filled -> chu kỳ 2 trailing_filled -> chu kỳ 3 dừng bằng stop_event
        mock_feed_cls.return_value.start.return_value = True
        mock_scanner_cls.return_value.name = "market_scanner"
        mock_scanner_cls.return_value.run.side_effect = [
            ScanResult("matched", "BTC-USDT", TrendSnapshot(50000.0, 50100.0, 49900.0, 55.0, True, "OK"), ticks=1),
            ScanResult("matched", "ETH-USDT", TrendSnapshot(3000.0, 3010.0, 2990.0, 56.0, True, "OK"), ticks=1),
            ScanResult("matched", "SOL-USDT", TrendSnapshot(150.0, 151.0, 149.0, 57.0, True, "OK"), ticks=1),
        ]
        mock_dca_cls.return_value.name = "dca_entry"
        mock_dca_cls.return_value.run.return_value = DCAResult("completed", 2, 2, 1000.0, 0.02, 50000.0)
        mock_step_cls.return_value.name = "step_trailing"

        def _exit_cycle3(**_kw) -> str:
            fake_dashboard._stop_event.set()
            return "stopped"

        mock_step_cls.return_value.run.side_effect = ["sl_filled", "trailing_filled", _exit_cycle3]

        cfg_scanner = self._make_trailing_cfg(
            entry_price=0.0,
            size_base=0.0,
            dca_enabled=True,
            dca_total_usdt=1000.0,
            scanner_enabled=True,
            auto_loop=True,
        )
        gui.BotDashboard._run_worker(fake_dashboard, cfg_scanner)

        self.assertEqual(mock_scanner_cls.return_value.validate.call_count, 1)
        self.assertEqual(mock_scanner_cls.return_value.run.call_count, 3)
        self.assertEqual(mock_step_cls.return_value.run.call_count, 3)
        self.assertEqual(
            [c.args[1] for c in mock_feed_cls.call_args_list],
            ["BTC-USDT", "ETH-USDT", "SOL-USDT"],
        )
        self.assertEqual(mock_feed_cls.return_value.stop.call_count, 3)
        mock_client_cls.return_value.close.assert_called_once()
        fake_dashboard.after.assert_called_once_with(0, fake_dashboard._reset_buttons)

        # 2) Trend filter + dca_res.status == "sl_filled" ở chu kỳ 1 -> bỏ qua exit skill, tự vòng sang chu kỳ 2
        fake_dashboard.after.reset_mock()
        fake_dashboard._stop_event = threading.Event()
        mock_client_cls.reset_mock()
        mock_feed_cls.reset_mock()
        mock_scanner_cls.reset_mock()
        mock_trend_cls.reset_mock()
        mock_dca_cls.reset_mock()
        mock_step_cls.reset_mock()

        mock_feed_cls.return_value.start.return_value = False
        mock_trend_cls.return_value.name = "trend_filter"
        mock_trend_cls.return_value.run.return_value = TrendResult(
            "passed", 1, TrendSnapshot(50000.0, 50100.0, 49900.0, 55.0, True, "OK")
        )
        mock_dca_cls.return_value.name = "dca_entry"
        mock_dca_cls.return_value.run.side_effect = [
            DCAResult("sl_filled", 1, 2, 500.0, 0.01, 50000.0),
            DCAResult("completed", 2, 2, 1000.0, 0.02, 50000.0),
        ]
        mock_step_cls.return_value.name = "step_trailing"
        mock_step_cls.return_value.run.side_effect = None
        mock_step_cls.return_value.run.return_value = "trailing_filled"

        cfg_trend = self._make_trailing_cfg(
            entry_price=0.0,
            size_base=0.0,
            dca_enabled=True,
            dca_total_usdt=1000.0,
            trend_filter_enabled=True,
            scanner_enabled=False,
            auto_loop=True,
        )
        gui.BotDashboard._run_worker(fake_dashboard, cfg_trend, max_cycles=2)

        self.assertEqual(mock_trend_cls.return_value.run.call_count, 2)
        self.assertEqual(mock_dca_cls.return_value.run.call_count, 2)
        # Chu kỳ 1 dca_res.status == "sl_filled" không gọi exit; chu kỳ 2 gọi exit 1 lần
        self.assertEqual(mock_step_cls.return_value.run.call_count, 1)
        self.assertEqual(mock_feed_cls.return_value.stop.call_count, 2)
        mock_client_cls.return_value.close.assert_called_once()

    @patch("gui.StepTrailingSkill")
    @patch("gui.DCAEntrySkill")
    @patch("gui.OKXPriceFeed")
    @patch("gui.OKXClient")
    def test_gui_worker_auto_loop_off_stops_cleanly_after_sell_and_resets_buttons(
        self,
        mock_client_cls: MagicMock,
        mock_feed_cls: MagicMock,
        mock_dca_cls: MagicMock,
        mock_step_cls: MagicMock,
    ) -> None:
        mock_feed_cls.return_value.start.return_value = False
        mock_dca_cls.return_value.name = "dca_entry"
        mock_step_cls.return_value.name = "step_trailing"

        for case, dca_status, exit_status in (
            ("exit_sl", "completed", "sl_filled"),
            ("exit_trailing", "completed", "trailing_filled"),
            ("dca_sl", "sl_filled", None),
        ):
            with self.subTest(case=case):
                mock_client_cls.reset_mock()
                mock_feed_cls.reset_mock()
                mock_dca_cls.return_value.run.reset_mock()
                mock_step_cls.return_value.run.reset_mock()

                fake_dashboard = MagicMock()
                fake_dashboard._closing = False
                fake_dashboard._stop_event = threading.Event()
                fake_dashboard._build_skill = gui.BotDashboard._build_skill.__get__(
                    fake_dashboard, gui.BotDashboard
                )

                mock_dca_cls.return_value.run.return_value = DCAResult(
                    dca_status, 2, 2, 1000.0, 0.02, 50000.0
                )
                if exit_status is not None:
                    mock_step_cls.return_value.run.return_value = exit_status

                cfg = self._make_trailing_cfg(
                    entry_price=0.0,
                    size_base=0.0,
                    dca_enabled=True,
                    dca_total_usdt=1000.0,
                    auto_loop=False,
                )
                gui.BotDashboard._run_worker(fake_dashboard, cfg)

                mock_dca_cls.return_value.run.assert_called_once()
                if exit_status is None:
                    mock_step_cls.return_value.run.assert_not_called()
                else:
                    mock_step_cls.return_value.run.assert_called_once()
                mock_feed_cls.return_value.stop.assert_called_once()
                mock_client_cls.return_value.close.assert_called_once()
                fake_dashboard.after.assert_called_once_with(0, fake_dashboard._reset_buttons)

    @patch("gui.StepTrailingSkill")
    @patch("gui.DCAEntrySkill")
    @patch("gui.OKXPriceFeed")
    @patch("gui.OKXClient")
    def test_gui_worker_auto_loop_does_not_loop_on_manual_stop_or_non_sell_statuses(
        self,
        mock_client_cls: MagicMock,
        mock_feed_cls: MagicMock,
        mock_dca_cls: MagicMock,
        mock_step_cls: MagicMock,
    ) -> None:
        mock_feed_cls.return_value.start.return_value = False
        mock_dca_cls.return_value.name = "dca_entry"
        mock_step_cls.return_value.name = "step_trailing"

        # 1) dca_enabled=False dù auto_loop=True -> chạy 1 lần rồi dừng (cả sl_filled và trailing_filled)
        for exit_status in ("sl_filled", "trailing_filled"):
            with self.subTest(manual_exit=exit_status):
                mock_client_cls.reset_mock()
                mock_feed_cls.reset_mock()
                mock_step_cls.return_value.run.reset_mock()
                fake_dashboard = MagicMock()
                fake_dashboard._closing = True
                fake_dashboard._stop_event = threading.Event()
                fake_dashboard._build_skill = gui.BotDashboard._build_skill.__get__(
                    fake_dashboard, gui.BotDashboard
                )
                mock_step_cls.return_value.run.return_value = exit_status

                gui.BotDashboard._run_worker(
                    fake_dashboard,
                    self._make_trailing_cfg(dca_enabled=False, auto_loop=True),
                )
                mock_step_cls.return_value.run.assert_called_once()
                mock_feed_cls.return_value.stop.assert_called_once()
                mock_client_cls.return_value.close.assert_called_once()

        # 2) Các trạng thái dừng / lỗi / mơ hồ (kể cả sl_canceled / sl_order_failed) -> không auto-loop
        for bad_exit in (
            "stopped",
            "sl_canceled",
            "sl_order_failed",
            "sl_cancel_failed",
            "trailing_failed",
            "trailing_canceled",
            "max_ticks_reached",
        ):
            with self.subTest(bad_exit=bad_exit):
                mock_client_cls.reset_mock()
                mock_feed_cls.reset_mock()
                mock_dca_cls.return_value.run.reset_mock()
                mock_step_cls.return_value.run.reset_mock()
                fake_dashboard = MagicMock()
                fake_dashboard._closing = True
                fake_dashboard._stop_event = threading.Event()
                fake_dashboard._build_skill = gui.BotDashboard._build_skill.__get__(
                    fake_dashboard, gui.BotDashboard
                )
                mock_dca_cls.return_value.run.return_value = DCAResult("completed", 2, 2, 1000.0, 0.02, 50000.0)
                mock_step_cls.return_value.run.return_value = bad_exit

                gui.BotDashboard._run_worker(
                    fake_dashboard,
                    self._make_trailing_cfg(
                        entry_price=0.0,
                        size_base=0.0,
                        dca_enabled=True,
                        dca_total_usdt=1000.0,
                        auto_loop=True,
                    ),
                )
                mock_dca_cls.return_value.run.assert_called_once()
                mock_step_cls.return_value.run.assert_called_once()
                mock_feed_cls.return_value.stop.assert_called_once()
                mock_client_cls.return_value.close.assert_called_once()

        # 3) dca_res.status == "buy_failed" (0 fills), "sl_cancel_failed", "sl_canceled", "sl_order_failed" -> không auto-loop
        for bad_dca in ("buy_failed", "sl_cancel_failed", "sl_canceled", "sl_order_failed"):
            with self.subTest(bad_dca=bad_dca):
                mock_client_cls.reset_mock()
                mock_feed_cls.reset_mock()
                mock_dca_cls.return_value.run.reset_mock()
                mock_step_cls.return_value.run.reset_mock()
                fake_dashboard = MagicMock()
                fake_dashboard._closing = True
                fake_dashboard._stop_event = threading.Event()
                fake_dashboard._build_skill = gui.BotDashboard._build_skill.__get__(
                    fake_dashboard, gui.BotDashboard
                )
                mock_dca_cls.return_value.run.return_value = DCAResult(bad_dca, 0, 2, 0.0, 0.0, 0.0)

                gui.BotDashboard._run_worker(
                    fake_dashboard,
                    self._make_trailing_cfg(
                        entry_price=0.0,
                        size_base=0.0,
                        dca_enabled=True,
                        dca_total_usdt=1000.0,
                        auto_loop=True,
                    ),
                )
                mock_dca_cls.return_value.run.assert_called_once()
                mock_step_cls.return_value.run.assert_not_called()
                mock_feed_cls.return_value.stop.assert_called_once()
                mock_client_cls.return_value.close.assert_called_once()

        # 4) stop_event được bật ngay trước khi exit skill trả về sl_filled -> dừng ngay không lặp
        mock_client_cls.reset_mock()
        mock_feed_cls.reset_mock()
        mock_dca_cls.return_value.run.reset_mock()
        mock_step_cls.return_value.run.reset_mock()
        fake_dashboard = MagicMock()
        fake_dashboard._closing = True
        fake_dashboard._stop_event = threading.Event()
        fake_dashboard._build_skill = gui.BotDashboard._build_skill.__get__(fake_dashboard, gui.BotDashboard)
        mock_dca_cls.return_value.run.return_value = DCAResult("completed", 2, 2, 1000.0, 0.02, 50000.0)

        def _set_stop_and_fill(**_kw) -> str:
            fake_dashboard._stop_event.set()
            return "sl_filled"

        mock_step_cls.return_value.run.side_effect = _set_stop_and_fill
        gui.BotDashboard._run_worker(
            fake_dashboard,
            self._make_trailing_cfg(
                entry_price=0.0,
                size_base=0.0,
                dca_enabled=True,
                dca_total_usdt=1000.0,
                auto_loop=True,
            ),
        )
        mock_step_cls.return_value.run.assert_called_once()
        mock_feed_cls.return_value.stop.assert_called_once()
        mock_client_cls.return_value.close.assert_called_once()

    @patch("gui.StepTrailingSkill")
    @patch("gui.TrendFilterSkill")
    @patch("gui.DCAEntrySkill")
    @patch("gui.MarketScannerSkill")
    @patch("gui.OKXPriceFeed")
    @patch("gui.OKXClient")
    def test_gui_worker_auto_loop_cooldown_skip_candle_ts_and_live_untick(
        self,
        mock_client_cls: MagicMock,
        mock_feed_cls: MagicMock,
        mock_scanner_cls: MagicMock,
        mock_dca_cls: MagicMock,
        mock_trend_cls: MagicMock,
        mock_step_cls: MagicMock,
    ) -> None:
        mock_feed_cls.return_value.start.return_value = False
        mock_scanner_cls.return_value.name = "market_scanner"
        mock_trend_cls.return_value.name = "trend_filter"
        mock_dca_cls.return_value.name = "dca_entry"
        mock_step_cls.return_value.name = "step_trailing"

        # 1) Scanner + poll_interval_sec > 0 -> nghỉ cooldown 60s giữa chu kỳ và truyền skip_candle_ts sang chu kỳ 2
        wait_calls: list[float] = []

        class _TrackingStopEvent:
            def __init__(self, stop_on_wait: bool = False) -> None:
                self._flag = False
                self._stop_on_wait = stop_on_wait

            def is_set(self) -> bool:
                return self._flag

            def set(self) -> None:
                self._flag = True

            def wait(self, timeout: float | None = None) -> bool:
                if timeout is not None:
                    wait_calls.append(timeout)
                if self._stop_on_wait:
                    self._flag = True
                    return True
                return self._flag

        ts1 = 1_700_000_000_000
        ts2 = ts1 + 900_000
        fake_dashboard = MagicMock()
        fake_dashboard._closing = True
        fake_dashboard._stop_event = _TrackingStopEvent(stop_on_wait=False)
        fake_dashboard._build_skill = gui.BotDashboard._build_skill.__get__(fake_dashboard, gui.BotDashboard)

        mock_scanner_cls.return_value.run.side_effect = [
            ScanResult("matched", "BTC-USDT", TrendSnapshot(50000.0, 50100.0, 49900.0, 55.0, True, "OK"), ticks=1, bar_ts=ts1),
            ScanResult("matched", "ETH-USDT", TrendSnapshot(3000.0, 3010.0, 2990.0, 56.0, True, "OK"), ticks=1, bar_ts=ts2),
        ]
        mock_dca_cls.return_value.run.return_value = DCAResult("completed", 2, 2, 1000.0, 0.02, 50000.0)
        mock_step_cls.return_value.run.side_effect = ["trailing_filled", "sl_filled"]

        cfg_scanner = self._make_trailing_cfg(
            entry_price=0.0,
            size_base=0.0,
            poll_interval_sec=1.0,
            dca_enabled=True,
            dca_total_usdt=1000.0,
            scanner_enabled=True,
            auto_loop=True,
        )
        gui.BotDashboard._run_worker(fake_dashboard, cfg_scanner, max_cycles=2)

        self.assertEqual(wait_calls, [gui.AUTO_LOOP_COOLDOWN_SEC])
        self.assertEqual(mock_scanner_cls.return_value.run.call_count, 2)
        first_call_kwargs = mock_scanner_cls.return_value.run.call_args_list[0].kwargs
        second_call_kwargs = mock_scanner_cls.return_value.run.call_args_list[1].kwargs
        self.assertNotIn("skip_candle_ts", first_call_kwargs)
        self.assertEqual(second_call_kwargs.get("skip_candle_ts"), {"BTC-USDT": ts1})

        # 2) TrendFilter + poll_interval_sec > 0 -> truyền skip_candle_ts=ts1 sang chu kỳ 2;
        #    nếu stop_event kích hoạt trong cooldown -> dừng ngay lập tức, không chạy chu kỳ 2
        wait_calls.clear()
        mock_trend_cls.return_value.run.reset_mock()
        mock_step_cls.return_value.run.reset_mock()
        fake_dash_stop = MagicMock()
        fake_dash_stop._closing = True
        fake_dash_stop._stop_event = _TrackingStopEvent(stop_on_wait=True)
        fake_dash_stop._build_skill = gui.BotDashboard._build_skill.__get__(fake_dash_stop, gui.BotDashboard)
        mock_trend_cls.return_value.run.return_value = TrendResult(
            "passed", 1, TrendSnapshot(50000.0, 50100.0, 49900.0, 55.0, True, "OK"), bar_ts=ts1
        )
        mock_step_cls.return_value.run.side_effect = None
        mock_step_cls.return_value.run.return_value = "sl_filled"

        cfg_trend = self._make_trailing_cfg(
            entry_price=0.0,
            size_base=0.0,
            poll_interval_sec=1.0,
            dca_enabled=True,
            dca_total_usdt=1000.0,
            trend_filter_enabled=True,
            scanner_enabled=False,
            auto_loop=True,
        )
        gui.BotDashboard._run_worker(fake_dash_stop, cfg_trend, max_cycles=2)
        self.assertEqual(wait_calls, [gui.AUTO_LOOP_COOLDOWN_SEC])
        self.assertEqual(mock_trend_cls.return_value.run.call_count, 1)

        # 3) TrendFilter chu kỳ 1 -> chu kỳ 2 truyền đúng skip_candle_ts=ts1
        wait_calls.clear()
        mock_trend_cls.return_value.run.reset_mock()
        fake_dash_trend2 = MagicMock()
        fake_dash_trend2._closing = True
        fake_dash_trend2._stop_event = _TrackingStopEvent(stop_on_wait=False)
        fake_dash_trend2._build_skill = gui.BotDashboard._build_skill.__get__(fake_dash_trend2, gui.BotDashboard)
        mock_trend_cls.return_value.run.side_effect = [
            TrendResult("passed", 1, TrendSnapshot(50000.0, 50100.0, 49900.0, 55.0, True, "OK"), bar_ts=ts1),
            TrendResult("passed", 2, TrendSnapshot(50500.0, 50400.0, 50100.0, 56.0, True, "OK"), bar_ts=ts2),
        ]
        gui.BotDashboard._run_worker(fake_dash_trend2, cfg_trend, max_cycles=2)
        self.assertEqual(wait_calls, [gui.AUTO_LOOP_COOLDOWN_SEC])
        self.assertEqual(mock_trend_cls.return_value.run.call_count, 2)
        self.assertNotIn("skip_candle_ts", mock_trend_cls.return_value.run.call_args_list[0].kwargs)
        self.assertEqual(mock_trend_cls.return_value.run.call_args_list[1].kwargs.get("skip_candle_ts"), ts1)

        # 4) Người dùng bỏ tick Auto-loop giữa chừng -> dừng êm sau chu kỳ 1, không cooldown và không chạy chu kỳ 2
        wait_calls.clear()
        mock_trend_cls.return_value.run.reset_mock()
        mock_step_cls.return_value.run.reset_mock()
        fake_dash_untick = MagicMock()
        fake_dash_untick._closing = True
        fake_dash_untick._stop_event = _TrackingStopEvent(stop_on_wait=False)
        fake_dash_untick._auto_loop_live = True
        fake_dash_untick._build_skill = gui.BotDashboard._build_skill.__get__(fake_dash_untick, gui.BotDashboard)
        mock_trend_cls.return_value.run.side_effect = None
        mock_trend_cls.return_value.run.return_value = TrendResult(
            "passed", 1, TrendSnapshot(50000.0, 50100.0, 49900.0, 55.0, True, "OK"), bar_ts=ts1
        )

        def _untick_mid_cycle(**_kw) -> str:
            fake_dash_untick._auto_loop_live = False
            return "trailing_filled"

        mock_step_cls.return_value.run.side_effect = _untick_mid_cycle
        gui.BotDashboard._run_worker(fake_dash_untick, cfg_trend, max_cycles=2)
        self.assertEqual(wait_calls, [])
        self.assertEqual(mock_trend_cls.return_value.run.call_count, 1)
        self.assertEqual(mock_step_cls.return_value.run.call_count, 1)

    @patch("gui.threading.Thread")
    def test_start_skill_keeps_auto_loop_checkbox_unlocked_when_dca_enabled(
        self, mock_thread_cls: MagicMock
    ) -> None:
        fake_dash = MagicMock()
        fake_dash._worker = None
        fake_dash._stop_event = threading.Event()
        fake_dash._parse_cfg.return_value = self._make_trailing_cfg(
            entry_price=0.0,
            size_base=0.0,
            dca_enabled=True,
            dca_total_usdt=1000.0,
            auto_loop=True,
        )
        fake_dash.entries = {
            k: MagicMock()
            for k in (
                "SYMBOL",
                "WATCHLIST",
                "TREND_EMA_FAST",
                "TREND_EMA_SLOW",
                "TREND_RSI_PERIOD",
                "TREND_RSI_MIN",
                "TREND_RSI_MAX",
                "TREND_VOL_RATIO",
            )
        }

        gui.BotDashboard._start_skill(fake_dash)

        fake_dash.auto_loop_check.configure.assert_called_with(state="normal")
        self.assertTrue(fake_dash._auto_loop_live)
        mock_thread_cls.return_value.start.assert_called_once()


if __name__ == "__main__":
    unittest.main()
