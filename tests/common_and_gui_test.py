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
from skills.common import fetch_instrument_filters, round_to_step
from skills.dca_entry import DCAResult


class TestCommonConfigAndGui(unittest.TestCase):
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
        )

        gui.BotDashboard._run_worker(fake_dashboard, cfg)

        mock_step_cls.return_value.run.assert_not_called()
        mock_client_cls.return_value.close.assert_called_once()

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


if __name__ == "__main__":
    unittest.main()
