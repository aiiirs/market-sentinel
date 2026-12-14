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
                report.build_report(self.now, day, {})

    def test_holiday(self):
        self.assertEqual(str(report.latest_close(self.now.replace(day=26))), "2026-12-24")
