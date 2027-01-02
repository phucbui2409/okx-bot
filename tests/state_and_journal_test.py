from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from core.config import Config
from core.state import clear_state, load_state, save_state
from core.trade_journal import (
    DEFAULT_USD_VND,
    format_summary_message,
    record_trade,
    summarize_trades,
)
from core import ws_feed
from core.ws_feed import OKXPriceFeed, OKX_WS_PUBLIC_DEMO, OKX_WS_PUBLIC_LIVE
import gui
from skills.common import notify_algo_filled
from skills.partial_tp_trailing import PartialTPTrailingSkill
from skills.step_trailing import StepTrailingSkill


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


class TestStatePersistence(unittest.TestCase):
    def test_save_load_clear_state_atomic_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state" / "bot_state.json"
            self.assertIsNone(load_state(state_path))
            self.assertFalse(clear_state(state_path))

            original = {"skill": "step_trailing", "symbol": "BTC-USDT", "algo_id": "sl0", "sl_price": "49500"}
            written = save_state(original, state_path)
            self.assertEqual(written, state_path)
            self.assertNotIn("updated_at", original)

            # Không để sót file .tmp sau atomic replace
            leftover_tmp = list(state_path.parent.glob("*.tmp"))
            self.assertEqual(leftover_tmp, [])

            loaded = load_state(state_path)
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded["algo_id"], "sl0")
            self.assertEqual(loaded["sl_price"], "49500")
            self.assertIn("updated_at", loaded)

            # Ghi đè nguyên tử cập nhật giá trị mới
            save_state({"skill": "step_trailing", "algo_id": "sl1", "sl_price": "50125"}, state_path)
            loaded2 = load_state(state_path)
            assert loaded2 is not None
            self.assertEqual(loaded2["algo_id"], "sl1")
            self.assertEqual(loaded2["sl_price"], "50125")

            # Xóa state
            self.assertTrue(clear_state(state_path))
            self.assertIsNone(load_state(state_path))
            self.assertFalse(clear_state(state_path))

    def test_load_state_handles_corrupt_or_non_dict_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_json = Path(tmp) / "bad.json"
            bad_json.write_text("{not valid json", encoding="utf-8")
            self.assertIsNone(load_state(bad_json))

            list_json = Path(tmp) / "list.json"
            list_json.write_text("[1, 2, 3]", encoding="utf-8")
            self.assertIsNone(load_state(list_json))

    @patch("skills.common.record_trade")
    @patch("skills.step_trailing.notify")
    @patch("skills.step_trailing.clear_state")
    @patch("skills.step_trailing.save_state")
    def test_step_trailing_saves_and_clears_state_across_lifecycle(
        self,
        mock_save: MagicMock,
        mock_clear: MagicMock,
        _mock_notify: MagicMock,
        _mock_record: MagicMock,
    ) -> None:
        # 1) Đặt SL -> dời bậc -> bật Trailing -> khớp Trailing => save 3 lần, clear 1 lần
        client = MagicMock()
        client.place_stop_loss.side_effect = [
            {"code": "0", "data": [{"algoId": "sl0", "sCode": "0"}]},
            {"code": "0", "data": [{"algoId": "sl1", "sCode": "0"}]},
        ]
        client.get_last_price.side_effect = [50500.0, 51000.0, 51200.0]
        client.cancel_algo_order.return_value = {"code": "0", "data": [{"sCode": "0"}]}
        client.place_trailing_stop.return_value = {"code": "0", "data": [{"algoId": "tr1", "sCode": "0"}]}
        client.get_algo_order_state.return_value = "effective"

        res = StepTrailingSkill(client, _make_cfg()).run(max_ticks=5)
        self.assertEqual(res, "trailing_filled")
        saved_payloads = [c.args[0] for c in mock_save.call_args_list]
        self.assertEqual([p["algo_id"] for p in saved_payloads], ["sl0", "sl1", "tr1"])
        self.assertEqual([p["order_type"] for p in saved_payloads], ["stop_loss", "stop_loss", "trailing_stop"])
        mock_clear.assert_called_once()

        # 2) Kết thúc ở các trạng thái stopped / canceled / order_failed đều gọi clear_state()
        for end_case in ("stopped", "canceled", "order_failed"):
            with self.subTest(end_case=end_case):
                mock_save.reset_mock()
                mock_clear.reset_mock()
                c = MagicMock()
                c.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "sl0", "sCode": "0"}]}
                if end_case == "stopped":
                    ev = threading.Event()
                    ev.set()
                    status = StepTrailingSkill(c, _make_cfg()).run(stop_event=ev)
                    self.assertEqual(status, "stopped")
                else:
                    c.get_last_price.return_value = 49400.0
                    c.get_algo_order_state.return_value = end_case
                    status = StepTrailingSkill(c, _make_cfg()).run()
                    self.assertEqual(status, f"sl_{end_case}")
                mock_save.assert_called_once()
                mock_clear.assert_called_once()

    @patch("skills.partial_tp_trailing.record_trade")
    @patch("skills.common.record_trade")
    @patch("skills.partial_tp_trailing.notify")
    @patch("skills.partial_tp_trailing.clear_state")
    @patch("skills.partial_tp_trailing.save_state")
    def test_partial_tp_trailing_saves_and_clears_state(
        self,
        mock_save: MagicMock,
        mock_clear: MagicMock,
        _mock_notify: MagicMock,
        mock_common_record: MagicMock,
        mock_partial_record: MagicMock,
    ) -> None:
        client = MagicMock()
        client.place_stop_loss.return_value = {"code": "0", "data": [{"algoId": "sl0", "sCode": "0"}]}
        client.get_last_price.side_effect = [51000.0, 51500.0]
        client.cancel_algo_order.return_value = {"code": "0", "data": [{"sCode": "0"}]}
        client.place_market_sell.return_value = {"code": "0", "data": [{"ordId": "m1", "sCode": "0"}]}
        client.place_trailing_stop.return_value = {"code": "0", "data": [{"algoId": "tr0", "sCode": "0"}]}
        client.get_algo_order_state.return_value = "effective"

        res = PartialTPTrailingSkill(client, _make_cfg(active_skill="partial_tp_trailing")).run(max_ticks=5)
        self.assertEqual(res, "trailing_filled")
        saved_payloads = [c.args[0] for c in mock_save.call_args_list]
        self.assertEqual([p["algo_id"] for p in saved_payloads], ["sl0", "tr0"])
        self.assertEqual([p["order_type"] for p in saved_payloads], ["stop_loss", "trailing_stop"])
        mock_clear.assert_called_once()
        mock_partial_record.assert_called_once()
        mock_common_record.assert_called_once()


class TestTradeJournalAndSummary(unittest.TestCase):
    def test_record_summarize_and_format_trades(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trades_path = Path(tmp) / "logs" / "trades.jsonl"
            now = datetime(2026, 4, 15, 12, 0, 0, tzinfo=timezone.utc)

            # File chưa tồn tại -> tổng kết rỗng
            empty = summarize_trades(path=trades_path, now=now)
            self.assertEqual(empty["total_trades"], 0)
            self.assertEqual(empty["wins"], 0)
            self.assertEqual(empty["win_rate"], 0.0)
            self.assertIn("Chưa có giao dịch", format_summary_message(empty, "Báo cáo ngày"))

            # Ghi 3 giao dịch: 1 cũ hơn 10 ngày, 1 trong 3 ngày, 1 trong 2 giờ
            record_trade(
                {
                    "timestamp": (now - timedelta(days=10)).isoformat(),
                    "symbol": "BTC-USDT",
                    "pnl_usd": 30.0,
                    "pnl_vnd": 774000.0,
                },
                path=trades_path,
            )
            record_trade(
                {
                    "timestamp": (now - timedelta(days=3)).isoformat().replace("+00:00", "Z"),
                    "symbol": "ETH-USDT",
                    "pnl_usd": -10.0,
                    "pnl_vnd": -258000.0,
                },
                path=trades_path,
            )
            # Thiếu pnl_vnd -> tự quy đổi theo DEFAULT_USD_VND
            record_trade(
                {
                    "timestamp": (now - timedelta(hours=2)).isoformat(),
                    "symbol": "SOL-USDT",
                    "pnl_usd": 15.0,
                },
                path=trades_path,
            )
            # Thêm 1 dòng hỏng để kiểm tra khả năng bỏ qua an toàn
            with trades_path.open("a", encoding="utf-8") as fh:
                fh.write("{corrupt-line\n\n")

            all_summary = summarize_trades(days=None, path=trades_path, now=now)
            self.assertEqual(all_summary["total_trades"], 3)
            self.assertEqual(all_summary["wins"], 2)
            self.assertAlmostEqual(all_summary["win_rate"], 66.67, places=2)
            self.assertAlmostEqual(all_summary["total_pnl_usd"], 35.0, places=4)
            self.assertAlmostEqual(all_summary["total_pnl_vnd"], 774000.0 - 258000.0 + 15.0 * DEFAULT_USD_VND, places=1)

            week_summary = summarize_trades(days=7, path=trades_path, now=now)
            self.assertEqual(week_summary["total_trades"], 2)
            self.assertEqual(week_summary["wins"], 1)
            self.assertAlmostEqual(week_summary["win_rate"], 50.0, places=2)
            self.assertAlmostEqual(week_summary["total_pnl_usd"], 5.0, places=4)

            day_summary = summarize_trades(days=1, path=trades_path, now=now)
            self.assertEqual(day_summary["total_trades"], 1)
            self.assertEqual(day_summary["wins"], 1)
            self.assertAlmostEqual(day_summary["win_rate"], 100.0, places=2)
            self.assertAlmostEqual(day_summary["total_pnl_usd"], 15.0, places=4)

            msg_profit = format_summary_message(week_summary, title="Báo cáo tuần (7 ngày)")
            self.assertIn("**Báo cáo tuần (7 ngày)**", msg_profit)
            self.assertIn("🟢", msg_profit)
            self.assertIn("**+$5.00**", msg_profit)
            self.assertIn("đ**", msg_profit)

            msg_loss = format_summary_message(
                {
                    "total_trades": 2,
                    "wins": 0,
                    "win_rate": 0.0,
                    "total_pnl_usd": -12.5,
                    "total_pnl_vnd": -322500.0,
                },
                title="Báo cáo ngày (24h)",
            )
            self.assertIn("🔴", msg_loss)
            self.assertIn("**-$12.50**", msg_loss)
            self.assertIn("**-322,500 đ**", msg_loss)

            with self.assertRaises(ValueError):
                summarize_trades(days=0, path=trades_path, now=now)

    def test_summarize_trades_filters_by_demo_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trades_path = Path(tmp) / "logs" / "trades.jsonl"
            now = datetime(2026, 4, 15, 12, 0, 0, tzinfo=timezone.utc)

            record_trade(
                {"timestamp": (now - timedelta(hours=3)).isoformat(), "symbol": "BTC-USDT", "pnl_usd": 20.0, "demo": True},
                path=trades_path,
            )
            record_trade(
                {"timestamp": (now - timedelta(hours=2)).isoformat(), "symbol": "ETH-USDT", "pnl_usd": -5.0, "demo": False},
                path=trades_path,
            )
            record_trade(
                {"timestamp": (now - timedelta(hours=1)).isoformat(), "symbol": "SOL-USDT", "pnl_usd": 12.0, "demo": False},
                path=trades_path,
            )
            # Bản ghi cũ không có trường demo -> chỉ tính khi demo=None
            record_trade(
                {"timestamp": (now - timedelta(minutes=30)).isoformat(), "symbol": "XRP-USDT", "pnl_usd": 3.0},
                path=trades_path,
            )

            all_sum = summarize_trades(days=1, demo=None, path=trades_path, now=now)
            self.assertEqual(all_sum["total_trades"], 4)
            self.assertAlmostEqual(all_sum["total_pnl_usd"], 30.0, places=4)

            demo_sum = summarize_trades(days=1, demo=True, path=trades_path, now=now)
            self.assertEqual(demo_sum["total_trades"], 1)
            self.assertEqual(demo_sum["wins"], 1)
            self.assertAlmostEqual(demo_sum["total_pnl_usd"], 20.0, places=4)

            live_sum = summarize_trades(days=1, demo=False, path=trades_path, now=now)
            self.assertEqual(live_sum["total_trades"], 2)
            self.assertEqual(live_sum["wins"], 1)
            self.assertAlmostEqual(live_sum["win_rate"], 50.0, places=2)
            self.assertAlmostEqual(live_sum["total_pnl_usd"], 7.0, places=4)

    @patch("skills.common.notify")
    @patch("skills.common.record_trade")
    def test_notify_algo_filled_records_trade_when_execution_data_complete(
        self,
        mock_record: MagicMock,
        mock_notify: MagicMock,
    ) -> None:
        client = MagicMock()
        client.get_last_price.return_value = 51000.0
        cfg = _make_cfg(dca_enabled=False)

        notify_algo_filled(
            client,
            cfg,
            algo_id="tr_log_1",
            sell_size_str="0.02",
            entry_price=50000.0,
            label="Trailing Stop",
            usd_vnd=25800.0,
            fee_pct=0.10,
        )

        mock_notify.assert_called_once()
        mock_record.assert_called_once()
        entry = mock_record.call_args.args[0]
        self.assertEqual(entry["symbol"], "BTC-USDT")
        self.assertEqual(entry["algo_id"], "tr_log_1")
        self.assertEqual(entry["label"], "Trailing Stop")
        self.assertAlmostEqual(entry["sell_price"], 51000.0, places=4)
        self.assertAlmostEqual(entry["pnl_usd"], 17.98, places=2)
        self.assertAlmostEqual(entry["pnl_vnd"], 463884.0, places=0)

        # Không có giá bán -> không ghi bản ghi thiếu dữ liệu
        mock_record.reset_mock()
        bad_client = MagicMock()
        bad_client.get_last_price.side_effect = RuntimeError("network")
        notify_algo_filled(
            bad_client,
            cfg,
            algo_id="tr_log_2",
            sell_size_str="0.02",
            entry_price=50000.0,
        )
        mock_record.assert_not_called()

    @patch("gui.notify", return_value=True)
    @patch("gui.summarize_trades")
    def test_gui_send_trade_summary_posts_to_discord(
        self,
        mock_summarize: MagicMock,
        mock_notify: MagicMock,
    ) -> None:
        mock_summarize.return_value = {
            "total_trades": 2,
            "wins": 2,
            "win_rate": 100.0,
            "total_pnl_usd": 25.0,
            "total_pnl_vnd": 645000.0,
        }
        for is_demo, mode_tag in ((True, "Demo"), (False, "Live")):
            with self.subTest(demo=is_demo):
                mock_summarize.reset_mock()
                mock_notify.reset_mock()
                fake_dash = MagicMock()
                fake_dash._closing = True
                fake_dash.webhook_var.get.return_value = "https://discord.example/hook"
                fake_dash.bell_var.get.return_value = False
                fake_dash.demo_var.get.return_value = is_demo

                done = threading.Event()

                def _capture(*_args, **_kwargs):
                    done.set()
                    return True

                mock_notify.side_effect = _capture
                gui.BotDashboard._send_trade_summary(fake_dash, 7, "Báo cáo tuần (7 ngày)")
                self.assertTrue(done.wait(timeout=2.0))

                mock_summarize.assert_called_once_with(days=7, demo=is_demo)
                mock_notify.assert_called_once()
                sent_msg = mock_notify.call_args.args[1]
                self.assertIn(f"**Báo cáo tuần (7 ngày) [{mode_tag}]**", sent_msg)
                self.assertIn("🟢", sent_msg)
                self.assertIn("**+$25.00**", sent_msg)


class TestOKXPriceFeed(unittest.TestCase):
    def test_falls_back_to_rest_when_websockets_missing_or_stale_or_other_symbol(self) -> None:
        client = MagicMock()
        client.demo = True
        client.get_last_price.return_value = 50123.45

        with patch.object(ws_feed, "websockets", None):
            feed = OKXPriceFeed(client, "btc-usdt", stale_sec=5.0)
            self.assertEqual(feed.ws_url, OKX_WS_PUBLIC_DEMO)
            self.assertFalse(feed.start())
            self.assertFalse(feed.is_fresh())

            # Chưa có giá WS -> fallback REST
            self.assertEqual(feed.get_last_price(), 50123.45)
            client.get_last_price.assert_called_once_with("BTC-USDT")

            # Cập nhật giá WS mới (còn tươi <= 5s) -> trả trực tiếp, KHÔNG gọi REST
            client.get_last_price.reset_mock()
            feed._update_price(50999.0)
            self.assertTrue(feed.is_fresh())
            self.assertEqual(feed.get_last_price("BTC-USDT"), 50999.0)
            client.get_last_price.assert_not_called()

            # Yêu cầu cặp khác -> fallback REST
            client.get_last_price.return_value = 3100.5
            self.assertEqual(feed.get_last_price("ETH-USDT"), 3100.5)
            client.get_last_price.assert_called_once_with("ETH-USDT")

            # Giá WS cũ hơn stale_sec (> 5s) -> tự fallback REST
            client.get_last_price.reset_mock()
            client.get_last_price.return_value = 50200.0
            feed._update_price(50999.0, ts=time.monotonic() - 6.0)
            self.assertFalse(feed.is_fresh())
            self.assertEqual(feed.get_last_price(), 50200.0)
            client.get_last_price.assert_called_once_with("BTC-USDT")

            feed.stop()

    def test_live_url_and_ticker_message_parsing(self) -> None:
        client = MagicMock()
        client.demo = False
        feed = OKXPriceFeed(client, "ETH-USDT")
        self.assertEqual(feed.ws_url, OKX_WS_PUBLIC_LIVE)

        valid_msg = json.dumps({"arg": {"channel": "tickers", "instId": "ETH-USDT"}, "data": [{"last": "3250.75"}]})
        self.assertEqual(OKXPriceFeed._parse_ticker_price(valid_msg), 3250.75)
        self.assertIsNone(OKXPriceFeed._parse_ticker_price("pong"))
        self.assertIsNone(OKXPriceFeed._parse_ticker_price(json.dumps({"event": "subscribe"})))
        self.assertIsNone(OKXPriceFeed._parse_ticker_price("{bad-json"))
        self.assertIsNone(OKXPriceFeed._parse_ticker_price(json.dumps({"data": [{"last": "-1"}]})))
        self.assertIsNone(OKXPriceFeed._parse_ticker_price(json.dumps({"data": [{"last": "NaN"}]})))


if __name__ == "__main__":
    unittest.main()
