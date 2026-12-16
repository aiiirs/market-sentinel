"""Synthetic annual table; no live endpoints or production state."""
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import market_sentinel as monitor
from sse_calendar import session_status


def table():
    periods = [
        ("元旦", "1月1日至1月3日", "1月5日"),
        ("春节", "2月15日至2月23日", "2月24日"),
        ("清明节", "4月4日至4月6日", "4月7日"),
        ("劳动节", "5月1日至5月5日", "5月6日"),
        ("端午节", "6月19日至6月21日", "6月22日"),
        ("中秋节", "9月25日", "9月28日"),
        ("国庆节", "10月1日至10月7日", "10月8日"),
    ]
    rows = "".join(f"<tr><td>{name}：</td><td>{period}休市，{start}起照常开市。</td></tr>"
                   for name, period, start in periods)
    return f"<strong>2026年休市安排</strong><table>{rows}</table>"


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "state.json"
        self.state = monitor.StateStore(self.path)
        self.now = datetime(2025, 12, 16, 10, tzinfo=monitor.SHANGHAI)
        local = patch("exchange_calendars.get_calendar")
        self.local = local.start().return_value
        self.addCleanup(local.stop)
        self.local.last_session.date.return_value = date(2025, 12, 31)
        self.local.is_session.return_value = True
        fetch = patch("sse_calendar.download", return_value=table())
        self.fetch = fetch.start()
        self.addCleanup(fetch.stop)

    def status(self, now):
        return session_status(now, "XSHG", self.state)

    def test_rollover_survives_restart_and_network_failure(self):
        self.assertEqual(self.status(self.now), (True, date(2026, 12, 31)))
        self.state = monitor.StateStore(self.path)
        self.fetch.side_effect = OSError
        for day, expected in ((1, False), (4, False), (5, True)):
            self.assertEqual(self.status(self.now.replace(year=2026, month=1, day=day))[0], expected)
        self.local.is_session.assert_called_once()
        # Initial load, then each offline check (all more than six hours apart).
        self.assertEqual(self.fetch.call_count, 4)

    def test_stale_or_incomplete_table_never_extends_coverage(self):
        self.fetch.return_value = table().replace("中秋节", "未知")
        self.assertEqual(self.status(self.now)[1], date(2025, 12, 31))
        self.fetch.return_value = table().replace("2026年", "2025年")
        with self.assertRaises(ValueError):
            self.status(self.now.replace(year=2026, month=1, day=5))

    def test_invalid_update_keeps_previous_table(self):
        self.status(self.now)
        self.fetch.return_value = table().replace("1月5日", "1月8日")
        now = self.now.replace(year=2026, month=1, day=5)
        self.assertTrue(self.status(now)[0])
        self.assertTrue(self.state.data["sse_calendar"]["failed"])

    def test_expired_calendar_recovers_without_restart(self):
        now = self.now.replace(year=2026, month=1, day=5)
        self.fetch.side_effect = [OSError(), table()]
        for minutes in (0, 59):
            with self.assertRaises(ValueError):
                self.status(now + timedelta(minutes=minutes))
        self.assertTrue(self.status(now + timedelta(hours=1))[0])
        self.assertEqual(self.fetch.call_count, 2)

    def test_intervals_shorten_toward_expiry(self):
        self.fetch.return_value = "missing"
        for days, hours in ((100, 168), (15, 24), (3, 6)):
            now = self.now.replace(day=31) - timedelta(days=days)
            self.state.data["sse_calendar"] = {"checked": now.timestamp()}
            self.fetch.reset_mock()
            self.status(now + timedelta(hours=hours, minutes=-1))
            self.fetch.assert_not_called()
            self.status(now + timedelta(hours=hours))
            self.fetch.assert_called_once()
