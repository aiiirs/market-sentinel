import sys
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import market_sentinel as sentinel


SHANGHAI = ZoneInfo("Asia/Shanghai")


RULES = (sentinel.SpreadRule("纳斯达克", "美国50", 5, "可以转回纳指"),
         sentinel.SpreadRule("标普500", "道琼斯", 5, "可以转入标普500"))


class FakeConfig:
    direct_quotes = True
    poll_seconds = 300
    cooldown_seconds = 1800
    summary_interval_seconds = 0
    health_cooldown_seconds = 3600
    failure_alert_after_rounds = 3
    random_delay_min_seconds = 0
    random_delay_max_seconds = 0
    max_retries = 1
    retry_delay_seconds = 0
    request_timeout_seconds = 1
    webhook_url = "https://example.invalid/main"
    health_webhook_url = "https://example.invalid/health"
    exchange_calendar = "XSHG"
    summary_groups = ("标普500", "纳斯达克", "南方东证ETF")
    spread_alerts = sentinel.SpreadConfig(False, (), 1800)
    etfs = {"513500": sentinel.EtfConfig("513500", "测试 ETF", 0.8, "标普500")}


class MarketSentinelTests(unittest.TestCase):
    def test_spread_defaults_load_from_public_example(self):
        example = Path(__file__).resolve().parents[1] / "config.example.toml"
        with patch.dict(os.environ, {"MARKET_SENTINEL_FEISHU_WEBHOOK": "https://example.invalid/main"}):
            config = sentinel.load_config(example)
        self.assertEqual(config.spread_alerts.rules, RULES)
        self.assertFalse(config.spread_alerts.enabled)

    def test_akshare_discount_rate_is_converted_to_premium_rate(self):
        # 2.649 / 2.4829 - 1 is about +6.69%, while AKShare's discount field
        # reports -6.69 for the same quote.
        self.assertAlmostEqual(sentinel.premium_rate_from_values(2.649, 2.4829, -6.69), 6.69)
        self.assertAlmostEqual(sentinel.premium_rate_from_values(1.858, 1.8644, 0.34), -0.34)
        self.assertAlmostEqual(
            sentinel.premium_rate_from_values(1.858, 1.8644, None), (1.858 - 1.8644) / 1.8644 * 100
        )

    def test_trading_time_boundaries(self):
        self.assertTrue(sentinel.is_trading_time(datetime(2026, 8, 3, 9, 30, tzinfo=SHANGHAI)))
        self.assertTrue(sentinel.is_trading_time(datetime(2026, 8, 3, 11, 29, 59, tzinfo=SHANGHAI)))
        self.assertFalse(sentinel.is_trading_time(datetime(2026, 8, 3, 11, 30, tzinfo=SHANGHAI)))
        self.assertFalse(sentinel.is_trading_time(datetime(2026, 8, 3, 12, 0, tzinfo=SHANGHAI)))
        self.assertTrue(sentinel.is_trading_time(datetime(2026, 8, 3, 13, 0, tzinfo=SHANGHAI)))
        self.assertFalse(sentinel.is_trading_time(datetime(2026, 8, 3, 15, 0, tzinfo=SHANGHAI)))

    def test_state_store_cooldown_persists(self):
        now = datetime(2026, 8, 3, 10, 0, tzinfo=SHANGHAI)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            state = sentinel.StateStore(path)
            state.mark_sent("etf_alerts", "513500", now)
            restored = sentinel.StateStore(path)
            self.assertTrue(restored.in_cooldown("etf_alerts", "513500", 1800, now + timedelta(minutes=29)))
            self.assertFalse(restored.in_cooldown("etf_alerts", "513500", 1800, now + timedelta(minutes=30)))

    def test_low_premium_sends_once_in_cooldown(self):
        now = datetime(2026, 8, 3, 10, 0, tzinfo=SHANGHAI)
        quote = sentinel.Quote("513500", "测试 ETF", 1.0, 1.01, -0.99)
        with tempfile.TemporaryDirectory() as directory:
            config = FakeConfig()
            config.state_file = Path(directory) / "state.json"
            monitor = sentinel.Monitor(config, sentinel.StateStore(config.state_file))
            with patch("market_sentinel.fetch_quotes", return_value={"513500": quote}), patch(
                "market_sentinel.send_card"
            ) as send_card:
                monitor.run_once(now)
                monitor.run_once(now + timedelta(minutes=1))
            self.assertEqual(send_card.call_count, 1)

    def test_summary_sends_every_configured_interval(self):
        now = datetime(2026, 8, 3, 10, 0, tzinfo=SHANGHAI)
        quotes = {
            "513500": sentinel.Quote("513500", "测试 ETF A", 1.1, 1.0, 10.0),
            "513650": sentinel.Quote("513650", "测试 ETF B", 1.09, 1.0, 9.0),
        }
        with tempfile.TemporaryDirectory() as directory:
            config = FakeConfig()
            config.summary_interval_seconds = 1800
            config.state_file = Path(directory) / "state.json"
            config.etfs = {
                "513500": sentinel.EtfConfig("513500", "测试 ETF A", 0.8, "标普500"),
                "513650": sentinel.EtfConfig("513650", "测试 ETF B", 0.8, "标普500"),
            }
            monitor = sentinel.Monitor(config, sentinel.StateStore(config.state_file))
            with patch("market_sentinel.fetch_quotes", return_value=quotes), patch(
                "market_sentinel.send_card"
            ) as send_card:
                monitor.run_once(now)
                monitor.run_once(now + timedelta(minutes=29))
                monitor.run_once(now + timedelta(minutes=30))
            self.assertEqual(send_card.call_count, 2)
            first_card = send_card.call_args_list[0].args[1]
            content = first_card["card"]["elements"][0]["content"]
            self.assertEqual(first_card["card"]["header"]["title"]["content"], "MarketSentinel · ETF 实时溢价汇总")
            self.assertIn("**标普500：** +9.00% 至 +10.00%｜**告警阈值：** ≤ 0.80%", content)
            self.assertIn("**纳斯达克 溢价：** 未知", content)
            self.assertNotIn("513500", content)
            self.assertNotIn("价格", content)

    def test_summary_includes_spreads_even_above_threshold(self):
        now = datetime(2026, 8, 3, 10, 0, tzinfo=SHANGHAI)
        config = FakeConfig()
        config.spread_alerts = sentinel.SpreadConfig(True, RULES, 1800)
        groups = ["纳斯达克", "纳斯达克", "美国50", "美国50", "标普500", "道琼斯"]
        config.etfs = {str(i): sentinel.EtfConfig(str(i), g, 1, g) for i, g in enumerate(groups)}
        quotes = {str(i): sentinel.Quote(str(i), groups[i], 1, 1, rate)
                  for i, rate in enumerate([12, 10, 2, 4, 3, 4])}

        def content():
            return sentinel.summary_card(quotes, config, now)["card"]["elements"][0]["content"]

        text = content()
        self.assertIn("纳斯达克－美国50：** +6.00", text)
        self.assertIn("标普500－道琼斯：** -1.00", text)
        self.assertEqual(text.count("小于 5.00"), 2)
        quotes["5"] = sentinel.UnavailableQuote("5", "道琼斯", "停牌中")
        self.assertIn("标普500－道琼斯：** 停牌中", content())
        del quotes["5"]
        self.assertIn("标普500－道琼斯：** 未知", content())

    def test_single_quote_group_summary_shows_only_premium(self):
        now = datetime(2026, 8, 3, 10, 0, tzinfo=SHANGHAI)
        config = FakeConfig()
        config.summary_groups = ("日本东证",)
        config.etfs = {"513800": sentinel.EtfConfig("513800", "日本东证指数ETF南方", -2.0, "日本东证")}
        quote = sentinel.Quote("513800", "日本东证指数ETF南方", 1.866, 1.8697, -0.20)
        content = sentinel.summary_card({"513800": quote}, config, now)["card"]["elements"][0]["content"]
        self.assertIn("**日本东证 溢价：** -0.20%｜**告警阈值：** ≤ -2.00%", content)
        self.assertNotIn("513800", content)
        self.assertNotIn("价格", content)
        self.assertNotIn("IOPV", content)

    def test_morning_no_trade_is_unknown_even_with_stale_price_and_iopv(self):
        now = datetime(2026, 8, 3, 9, 35, tzinfo=SHANGHAI)
        quote = sentinel._quote_or_unavailable(
            "513500", "测试 ETF", 1.0, 1.01, 0.99, 0, "-", None, now,
        )
        self.assertIsInstance(quote, sentinel.UnavailableQuote)
        self.assertEqual(quote.reason, "停牌中")

    def test_previous_day_snapshot_is_unknown_despite_nonzero_volume(self):
        now = datetime(2026, 8, 3, 9, 35, tzinfo=SHANGHAI)
        yesterday = datetime(2026, 7, 31, 14, 59, tzinfo=SHANGHAI).timestamp()
        quote = sentinel._quote_or_unavailable(
            "513500", "测试 ETF", 1.0, 1.01, 0.99, 1000, 1.0, yesterday, now,
        )
        self.assertIsInstance(quote, sentinel.UnavailableQuote)
        self.assertEqual(quote.reason, "行情未更新")

    def test_resume_after_first_trade_restores_premium(self):
        now = datetime(2026, 8, 3, 10, 35, tzinfo=SHANGHAI)
        quote = sentinel._quote_or_unavailable(
            "513500", "测试 ETF", 1.0, 1.01, 0.99, 1000, 1.0, now.timestamp(), now,
        )
        self.assertIsInstance(quote, sentinel.Quote)
        self.assertAlmostEqual(quote.premium_rate, -0.99)

    def test_targeted_source_keeps_suspended_like_quote_unknown(self):
        config = FakeConfig()
        response = type("Response", (), {})()
        response.raise_for_status = lambda: None
        response.json = lambda: {"rc": 0, "data": {"diff": [{
            "f12": "513500", "f2": 1.0, "f441": 1.01, "f402": 0.99,
            "f5": 0, "f17": "-", "f124": None,
        }]}}
        with patch("requests.Session.get", return_value=response) as get:
            quotes = sentinel.fetch_quotes(config)
        self.assertIsInstance(quotes["513500"], sentinel.UnavailableQuote)
        self.assertIn("f5", get.call_args.kwargs["params"]["fields"])
        self.assertIn("f124", get.call_args.kwargs["params"]["fields"])

    def test_unavailable_etf_is_excluded_from_alerts_and_group_range(self):
        now = datetime(2026, 8, 3, 9, 35, tzinfo=SHANGHAI)
        quotes = {
            "513500": sentinel.UnavailableQuote("513500", "测试 ETF A", "停牌中"),
            "513650": sentinel.Quote("513650", "测试 ETF B", 1.10, 1.0, 10.0),
        }
        with tempfile.TemporaryDirectory() as directory:
            config = FakeConfig()
            config.summary_interval_seconds = 1800
            config.state_file = Path(directory) / "state.json"
            config.etfs = {
                "513500": sentinel.EtfConfig("513500", "测试 ETF A", 0.8, "标普500"),
                "513650": sentinel.EtfConfig("513650", "测试 ETF B", 0.8, "标普500"),
            }
            monitor = sentinel.Monitor(config, sentinel.StateStore(config.state_file))
            with patch("market_sentinel.fetch_quotes", return_value=quotes), patch(
                "market_sentinel.send_card"
            ) as send_card:
                monitor.run_once(now)
            self.assertEqual(send_card.call_count, 1)
            content = send_card.call_args.args[1]["card"]["elements"][0]["content"]
            self.assertIn("**标普500 溢价：** +10.00%", content)
            self.assertNotIn("**停牌中：**", content)
            self.assertNotIn("513500", content)

    def test_entire_group_suspended_shows_suspended_premium(self):
        now = datetime(2026, 8, 3, 9, 35, tzinfo=SHANGHAI)
        config = FakeConfig()
        config.etfs = {
            "513500": sentinel.EtfConfig("513500", "测试 ETF A", 0.8, "标普500"),
            "513650": sentinel.EtfConfig("513650", "测试 ETF B", 0.8, "标普500"),
        }
        quotes = {
            "513500": sentinel.UnavailableQuote("513500", "测试 ETF A", "停牌中"),
            "513650": sentinel.UnavailableQuote("513650", "测试 ETF B", "停牌中"),
        }
        content = sentinel.summary_card(quotes, config, now)["card"]["elements"][0]["content"]
        self.assertIn("**标普500 溢价：** 停牌中", content)
        self.assertNotIn("**停牌中：**", content)
        self.assertNotIn("513500", content)
        self.assertNotIn("513650", content)

    def test_valid_group_omits_unavailable_subtitles(self):
        now = datetime(2026, 8, 3, 9, 35, tzinfo=SHANGHAI)
        config = FakeConfig()
        config.etfs = {
            "513500": sentinel.EtfConfig("513500", "测试 ETF A", 0.8, "标普500"),
            "513650": sentinel.EtfConfig("513650", "测试 ETF B", 0.8, "标普500"),
        }
        quotes = {
            "513500": sentinel.Quote("513500", "测试 ETF A", 1.1, 1.0, 10.0),
            "513650": sentinel.UnavailableQuote("513650", "测试 ETF B", "行情未更新"),
        }
        content = sentinel.summary_card(quotes, config, now)["card"]["elements"][0]["content"]
        self.assertIn("**标普500 溢价：** +10.00%", content)
        self.assertNotIn("**溢价未知：**", content)
        self.assertNotIn("513650", content)

    def test_source_failure_health_alert_after_configured_rounds(self):
        now = datetime(2026, 8, 3, 10, 0, tzinfo=SHANGHAI)
        with tempfile.TemporaryDirectory() as directory:
            config = FakeConfig()
            config.state_file = Path(directory) / "state.json"
            monitor = sentinel.Monitor(config, sentinel.StateStore(config.state_file))
            with patch("market_sentinel.fetch_quotes", side_effect=RuntimeError("offline")), patch(
                "market_sentinel.send_card"
            ) as send_card:
                monitor.run_once(now)
                monitor.run_once(now + timedelta(minutes=5))
                self.assertEqual(send_card.call_count, 0)
                monitor.run_once(now + timedelta(minutes=10))
            self.assertEqual(send_card.call_count, 1)

    def test_spread_boundary_and_independent_repeat(self):
        now = datetime(2026, 8, 3, 10, 0, tzinfo=SHANGHAI)
        with tempfile.TemporaryDirectory() as directory:
            config = FakeConfig()
            config.state_file = Path(directory) / "state.json"
            config.spread_alerts = sentinel.SpreadConfig(True, RULES, 1800)
            config.etfs = {
                "159632": sentinel.EtfConfig("159632", "纳指低", 8.0, "纳斯达克"),
                "513390": sentinel.EtfConfig("513390", "纳指高", 8.0, "纳斯达克"),
                "513850": sentinel.EtfConfig("513850", "美国50低", 6.0, "美国50"),
                "159577": sentinel.EtfConfig("159577", "美国50高", 6.0, "美国50"),
            }
            quotes = {
                "159632": sentinel.Quote("159632", "纳指低", 1, 1, 7.0),
                "513390": sentinel.Quote("513390", "纳指高", 1, 1, 14.0),
                "513850": sentinel.Quote("513850", "美国50低", 1, 1, 3.0),
                "159577": sentinel.Quote("159577", "美国50高", 1, 1, 4.0),
            }
            monitor = sentinel.Monitor(config, sentinel.StateStore(config.state_file))
            with patch("market_sentinel.send_card") as send_card:
                quotes["159632"] = sentinel.Quote("159632", "低", 1, 1, 9)
                monitor._send_spread_alert(quotes, now)
                send_card.assert_not_called()  # 9 - 4 == 5; reverse signal ignored
                quotes["159632"] = sentinel.Quote("159632", "低", 1, 1, 7)
                for code, group, premium in (("513500", "标普500", 5.99), ("513400", "道琼斯", 1)):
                    config.etfs[code] = sentinel.EtfConfig(code, group, 1, group)
                    quotes[code] = sentinel.Quote(code, group, 1, 1, premium)
                monitor._send_spread_alert(quotes, now)
                self.assertEqual(send_card.call_count, 2)
                self.assertIn("可以转回纳指", str(send_card.call_args_list[0]))
                self.assertIn("可以转入标普500", str(send_card.call_args_list[1]))
                monitor = sentinel.Monitor(config, sentinel.StateStore(config.state_file))
                quotes["159632"] = sentinel.Quote("159632", "低", 1, 1, 6.51)
                monitor._send_spread_alert(quotes, now + timedelta(minutes=5))
                self.assertEqual(send_card.call_count, 2)
                quotes["159632"] = sentinel.Quote("159632", "低", 1, 1, 6.5)
                monitor._send_spread_alert(quotes, now + timedelta(minutes=6))
                self.assertEqual(send_card.call_count, 3)
                # Only the unchanged S&P pair is due at minute 30.
                monitor._send_spread_alert(quotes, now + timedelta(minutes=30))
                self.assertEqual(send_card.call_count, 4)
                self.assertIn("可以转入标普500", str(send_card.call_args))
                quotes["159632"] = sentinel.Quote("159632", "低", 1, 1, 8)
                monitor._send_spread_alert(quotes, now + timedelta(minutes=36))
                self.assertEqual(send_card.call_count, 5)
                monitor._send_spread_alert(quotes, now + timedelta(days=1))
                self.assertEqual(send_card.call_count, 7)

    def test_spread_alert_skips_missing_group_and_does_not_advance_on_send_failure(self):
        now = datetime(2026, 8, 3, 10, 0, tzinfo=SHANGHAI)
        with tempfile.TemporaryDirectory() as directory:
            config = FakeConfig()
            config.state_file = Path(directory) / "state.json"
            config.spread_alerts = sentinel.SpreadConfig(True, RULES, 1800)
            config.etfs = {
                "513390": sentinel.EtfConfig("513390", "纳指", 8.0, "纳斯达克"),
                "513850": sentinel.EtfConfig("513850", "美国50", 6.0, "美国50"),
            }
            monitor = sentinel.Monitor(config, sentinel.StateStore(config.state_file))
            quotes = {
                "513390": sentinel.Quote("513390", "纳指", 1, 1, 7.0),
                "513850": sentinel.UnavailableQuote("513850", "美国50", "停牌中"),
            }
            with patch("market_sentinel.send_card") as send_card:
                monitor._send_spread_alert(quotes, now)
                send_card.assert_not_called()
            quotes["513850"] = sentinel.Quote("513850", "美国50", 1, 1, 4.0)
            with patch("market_sentinel.send_card", side_effect=RuntimeError("offline")):
                monitor._send_spread_alert(quotes, now)
            self.assertTrue(monitor.push_failed)
            self.assertFalse(monitor.state.data.get("spread_alerts"))


    def test_invalid_and_stale_quotes(self):
        now = datetime(2026, 8, 3, 13, 1, tzinfo=SHANGHAI)
        for stamp in (None, "-", now - timedelta(minutes=11), now + timedelta(minutes=2), now.replace(hour=11)):
            q = sentinel._quote_or_unavailable("1", "A", 1, 1, 0, 5, 1, stamp, now)
            self.assertIsInstance(q, sentinel.UnavailableQuote)

    def test_snapshot_supplements_only_fresh_non_suspended_rows(self):
        now = datetime(2026, 8, 3, 10, 0, tzinfo=SHANGHAI)
        row = dict(price=1.05, iopv=1, volume=4, open=1, timestamp=now.timestamp())
        path = unittest.mock.Mock()
        path.read_text.return_value = sentinel.json.dumps({"513500": row})
        quotes = {}
        sentinel.fill_from_snapshot(FakeConfig(), quotes, path, now)
        self.assertAlmostEqual(quotes["513500"].premium_rate, 5.0)
        quotes.clear()
        sentinel.fill_from_snapshot(FakeConfig(), quotes, path, now + timedelta(minutes=11))
        self.assertFalse(quotes)
        quotes["513500"] = sentinel.UnavailableQuote("513500", "A", "停牌中")
        sentinel.fill_from_snapshot(FakeConfig(), quotes, path, now)
        self.assertEqual(quotes["513500"].reason, "停牌中")

    def test_alert_and_logs_do_not_leak_exception_text(self):
        now = datetime(2026, 12, 14, 10, tzinfo=SHANGHAI)
        config = FakeConfig()
        config.failure_alert_after_rounds = 1
        with tempfile.TemporaryDirectory() as directory:
            monitor = sentinel.Monitor(config, sentinel.StateStore(Path(directory)/"state"))
            with patch("market_sentinel.fetch_quotes", side_effect=RuntimeError("PRIVATE_TEST_VALUE")), \
                 patch("market_sentinel.send_card") as send, self.assertLogs("market_sentinel") as logs:
                monitor.run_once(now)
            send.assert_called_once()
            self.assertNotIn("PRIVATE_TEST_VALUE", str(send.call_args) + str(logs.output))

    def test_all_stale_trigger_health_not_price_alert(self):
        now = datetime(2026, 12, 14, 10, tzinfo=SHANGHAI)
        quotes = {"513500": sentinel.UnavailableQuote("513500", "A", "行情未更新")}
        with tempfile.TemporaryDirectory() as directory:
            monitor = sentinel.Monitor(FakeConfig(), sentinel.StateStore(Path(directory)/"state"))
            with patch("market_sentinel.fetch_quotes", return_value=quotes), \
                 patch("market_sentinel.send_card") as send:
                for n in range(4):
                    monitor.run_once(now + timedelta(minutes=5*n))
            send.assert_called_once()
            self.assertIn("数据源异常", str(send.call_args))

    @patch("sse_calendar.download", side_effect=OSError)
    def test_expired_calendar_pauses_only_market(self, download):
        with tempfile.TemporaryDirectory() as directory, patch("exchange_calendars.get_calendar") as calendar:
            monitor = sentinel.Monitor(FakeConfig(), sentinel.StateStore(Path(directory) / "test"))
            now = datetime(2026, 12, 14, 10, tzinfo=SHANGHAI)
            calendar.return_value.last_session.date.return_value = now.date() + timedelta(days=17)
            with patch.object(monitor, "run_once") as poll, patch("market_sentinel.send_card") as send:
                monitor.tick(now)
                monitor.tick(now + timedelta(hours=2))
                monitor.tick(now + timedelta(days=20))
                poll.assert_called_once()
                self.assertEqual(send.call_count, 2)


if __name__ == "__main__":
    unittest.main()
