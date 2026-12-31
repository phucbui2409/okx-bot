from decimal import Decimal
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from core.config import Config, load_config
import gui
from skills.common import round_to_step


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
            keys = ("SYMBOL", "DCA_RATIOS", "DCA_DROP_PCT", "TRIGGER_PCT", "CALLBACK_PCT")
            saved = {k: os.environ.pop(k, None) for k in keys}
            try:
                cfg = load_config(env_path, override=True)
                self.assertEqual(cfg.symbol, "ETH-USDT")
                self.assertEqual(cfg.dca_ratios, "50,50")
                self.assertEqual(cfg.dca_drop_pct, 0.8)
                self.assertEqual(cfg.trigger_pct, 1.5)
                self.assertEqual(cfg.callback_pct, 0.8)
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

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


if __name__ == "__main__":
    unittest.main()
