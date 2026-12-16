import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import market_sentinel as m


class FallbackTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 16, 10, 0, tzinfo=m.SHANGHAI)
        self.codes = ["513500", "159696", "513400"]
        self.config = SimpleNamespace(etfs={c: m.EtfConfig(c, "ETF", 1, "test") for c in self.codes})
        self.symbols = m.tencent_symbols(self.codes)
        self.row = [""] * 88
        for key, value in {2: "513500", 3: "1.1", 5: "1", 6: "10", 30: "20261216100000",
                           61: "ETF", 77: "10", 78: "1", 81: "2", 82: "CNY"}.items():
            self.row[key] = value

    def parse(self, now=None):
        line = 'v_sh513500="' + "~".join(self.row) + '";'
        return m.parse_tencent("bad;" + line, self.symbols, self.config, now or self.now)

    def test_parsing(self):
        self.assertIn("sz159696", self.symbols)
        item = self.parse()["513500"]
        self.assertAlmostEqual(item.premium_rate, 10)
        self.assertEqual(item.iopv, 1)
        self.row[77] = "-10"
        self.assertFalse(self.parse())
        self.row[78] = ""
        self.assertTrue(m.needs_quote(self.parse()["513500"]))

    def test_stale_and_halt(self):
        stale = self.parse(self.now + timedelta(minutes=11))
        self.assertTrue(m.needs_quote(stale["513500"]))
        self.row[5] = self.row[6] = "0"
        self.assertEqual(self.parse()["513500"].reason, "停牌中")

    @patch("market_sentinel.fetch_quotes_from_akshare")
    @patch("market_sentinel.fetch_tencent_quotes")
    @patch("market_sentinel.fetch_targeted_quotes")
    def test_partial_and_recovery(self, primary, tencent, ak):
        a, b, c = self.codes
        first = m.Quote(a, "A", 1, 1, 0)
        second = m.Quote(b, "B", 2, 2, 0)
        halted = m.UnavailableQuote(c, "C", "停牌中")
        full = {a: first, b: second, c: halted}
        primary.side_effect = [{a: first, c: halted}, OSError(), full.copy()]
        tencent.return_value = full
        self.assertEqual(m.fetch_quotes(self.config), full)
        tencent.assert_called_once_with(self.config, [b])
        self.assertEqual(m.fetch_quotes(self.config), full)
        self.assertEqual(m.fetch_quotes(self.config), full)
        self.assertEqual(tencent.call_count, 2)
        ak.assert_not_called()

    @patch("market_sentinel.fetch_quotes_from_akshare")
    @patch("market_sentinel.fetch_tencent_quotes")
    @patch("market_sentinel.fetch_targeted_quotes", side_effect=OSError)
    def test_last_resort_cannot_erase_good_data(self, primary, tencent, ak):
        a, b, c = self.codes
        quote = m.Quote(a, "A", 1, 1, 0)
        tencent.return_value = {a: quote}
        ak.return_value = {b: m.Quote(b, "B", 2, 2, 0)}
        self.assertEqual(set(m.fetch_quotes(self.config)), {a, b})
        ak.side_effect = OSError()
        self.assertEqual(m.fetch_quotes(self.config), {a: quote})
