import unittest
from unittest.mock import MagicMock, patch

from core.config import Config
from skills.sl_to_trailing import SLToTrailingSkill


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
        client.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "12345"}]}
        client.get_last_price.side_effect = [49900.0, 50200.0, 50500.0]
        client.cancel_algo_order.return_value = {"code": "0", "data": [{"algoId": "12345"}]}
        client.place_trailing_stop.return_value = {"code": "0", "data": [{"algoId": "99999"}]}

        skill = SLToTrailingSkill(client, _make_cfg())
        result = skill.run()

        self.assertEqual(result, "switched_to_trailing")
        client.place_stop_loss.assert_called_once_with("BTC-USDT", "0.02", "49500.00")
        client.cancel_algo_order.assert_called_once_with("BTC-USDT", "12345")
        client.place_trailing_stop.assert_called_once_with("BTC-USDT", "0.02", "0.0150")
        mock_notify.assert_called_once()

    @patch("skills.sl_to_trailing.notify")
    def test_stops_safely_if_cancel_sl_fails(self, mock_notify: MagicMock) -> None:
        client = MagicMock()
        client.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "12345"}]}
        client.get_last_price.return_value = 50600.0
        client.cancel_algo_order.side_effect = RuntimeError("already filled")

        skill = SLToTrailingSkill(client, _make_cfg())
        result = skill.run()

        self.assertEqual(result, "sl_cancel_failed")
        client.place_trailing_stop.assert_not_called()
        mock_notify.assert_called_once()

    def test_rejects_invalid_config(self) -> None:
        client = MagicMock()
        skill = SLToTrailingSkill(client, _make_cfg(entry_price=0.0))
        with self.assertRaises(ValueError):
            skill.run()

    def test_max_ticks_without_trigger(self) -> None:
        client = MagicMock()
        client.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "12345"}]}
        client.get_last_price.return_value = 49800.0

        skill = SLToTrailingSkill(client, _make_cfg())
        result = skill.run(max_ticks=3)

        self.assertEqual(result, "max_ticks_reached")
        client.cancel_algo_order.assert_not_called()
        client.place_trailing_stop.assert_not_called()


if __name__ == "__main__":
    unittest.main()
