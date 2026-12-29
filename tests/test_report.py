import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import us_market_temperature as report


class ReportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)/"state.json"
        self.now = datetime(2026, 12, 15, 9, tzinfo=ZoneInfo("Asia/Singapore"))
        self.settings = {"schedule": {"hour": 9, "minute": 0}, "cycle": {}}

    def run_at(self, minutes, preview=False):
        report.tick(self.now + timedelta(minutes=minutes), self.settings, self.state, report.Heartbeat(), preview)

    @patch.object(report, "deliver")
    @patch.object(report, "build_report", return_value={})
    def test_retry_after_restart_and_dedup(self, build, send):
        send.side_effect = [RuntimeError(), None]
        for minute in (-1, 0, 4, 5, 6, 15):
            self.run_at(minute)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(json.loads(self.state.read_text())["sent"], "2026-12-14")

    @patch.object(report, "deliver")
    @patch.object(report, "build_report", side_effect=ValueError)
    def test_retry_budget(self, build, send):
        for minute in range(90):
            self.run_at(minute)
        self.assertEqual(build.call_count, 5)
        send.assert_called_once()
        self.assertIsNone(json.loads(self.state.read_text())["sent"])

    @patch.object(report, "deliver")
    @patch.object(report, "build_report", return_value={"card": {"elements": [{"content": "test"}]}})
    def test_preview_does_not_touch_state(self, build, send):
        self.run_at(-1, preview=True)
        self.assertFalse(self.state.exists())
        send.assert_not_called()

    def test_business_rejection(self):
        response = Mock()
        for body in ({"code": 1}, {}, {"StatusCode": 1}, {"code": 0, "StatusCode": 5}):
            response.json.return_value = body
            with self.assertRaises(RuntimeError):
                report.check_webhook(response)

    def test_stale_prices_block_delivery(self):
        day = report.latest_close(self.now)
        with patch.object(report, "hist", return_value=[(day, 1)]):
            with self.assertRaises(ValueError):
                report.build_report(self.now, day)

    def render(self, sp, ndx):
        day = report.latest_close(self.now)
        dates = [day - timedelta(days=n) for n in (10, 7, 6, 5, 4, 3, 0)]
        values = {"^GSPC": sp, "^NDX": ndx, "^DJI": [100]*7,
                  "^VIX": [15, 31, 22, 18, 17, 20, 16], "^VXN": [20, 35, 26, 22, 21, 25, 24]}
        with patch.object(report, "hist", side_effect=lambda symbol: list(zip(dates, values[symbol]))):
            return report.build_report(self.now, day)["card"]["elements"][0]["content"]

    def test_section_spacing_and_alignment(self):
        text = self.render([100, 90, 99, 100, 110, 88, 99], [100, 110, 88, 95, 110, 80, 100])
        sections = text.split("\n\u00a0\n")
        self.assertEqual(len(sections), 5)
        for section, count in zip(sections[1:], (3, 3, 2, 2)):
            lines = section.splitlines()
            self.assertTrue(lines[0].startswith("**"))
            self.assertEqual(sum(line.startswith("**") for line in lines[1:]), count)
            for line in lines[1:]:
                self.assertTrue(line.startswith(("**", "　• ", "调整周期：", "已持续：")), line)

    def test_active_and_previous(self):
        text = self.render([100, 90, 99, 100, 110, 88, 99], [100, 110, 88, 95, 110, 80, 100])
        quotes, rest = text.split("波动与情绪")
        volatility, rest = rest.split("当前市场调整")
        current, previous = rest.split("上轮市场调整")
        self.assertEqual(quotes.count("距离历史高点"), 3)
        self.assertEqual(text.count("道琼斯"), 1)
        self.assertNotIn("CNN", text)
        self.assertIn("VIX：31.00", volatility)
        self.assertIn("VXN：35.00", volatility)
        self.assertIn("已持续：2 个交易日", current)
        self.assertIn("距离本轮低点：+25.00%", current)
        self.assertIn("本轮最大回撤：-27.27%", current)
        self.assertIn("恢复前高耗时：2 个交易日", previous)
        self.assertIn("最大回撤：-20.00%", previous)
        self.assertIn("当前距上轮前高：-9.09%", previous)

    def test_full_recovery_and_no_independent_nasdaq_trigger(self):
        text = self.render([100, 90, 99, 100, 101, 102, 103], [100, 80, 70, 75, 80, 85, 90])
        self.assertNotIn("当前市场调整", text)
        self.assertIn("恢复前高耗时：尚未恢复", text)
        self.assertIn("最大回撤：-30.00%", text)

    def test_threshold_and_recovery_boundaries(self):
        def cycles(values):
            return report.market_cycles(list(enumerate(values)))
        self.assertEqual(cycles([100, 91, 100]), (None, None))
        self.assertEqual(cycles([100, 90, 99]), (None, 0))
        self.assertEqual(cycles([100, 90, 100]), ((0, 2), None))

    def test_ordered_peak_and_absolute_low(self):
        stats = report.drawdown(list(enumerate([70, 100, 80, 90, 100])), 0, 3)
        self.assertAlmostEqual(stats["loss"], -0.20)
        self.assertAlmostEqual(stats["bounce"], 90/70 - 1)
        self.assertEqual(stats["recovery"], 2)

    def test_holiday(self):
        self.assertEqual(str(report.latest_close(self.now.replace(day=26))), "2026-12-24")
