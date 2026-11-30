from datetime import date, datetime, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from stock_analysis.models import MARKET_TZ, DataError, DailyPrice, MarketQueryResult
from stock_analysis.providers.hithink import HiThinkProvider
from stock_analysis.services import MarketService
from stock_analysis.storage import MarketStorage


class ReportDataTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.storage = MarketStorage(Path(temp.name) / "test.duckdb")
        self.provider = Mock(source="hithink")
        self.service = MarketService(self.storage, self.provider)
        self.local = MarketService(self.storage)
        self.first = date(2026, 11, 27)
        self.end = date(2026, 11, 30)
        self.now = datetime.combine(self.end, time(18), MARKET_TZ)

    def response(self, name, params, data, fetched_at=None):
        self.provider.query.return_value = MarketQueryResult(
            "hithink", "test", params, fetched_at or self.now, data,
        )
        return self.service.query(name, params)

    def test_index_default_transmitted(self):
        provider = HiThinkProvider()
        with patch.object(provider, "_request", return_value={"item": []}) as request:
            provider.query("index-daily", {"thscode": "000300.SH", "start": self.first, "end": self.end})
        self.assertEqual(request.call_args.args[-1]["interval"], "1d")

    def test_membership_observations_and_cutoff(self):
        p = {"thscode": "881281.TI"}
        epoch = int(self.now.timestamp() * 1000)
        a = {"thscode": "002709.SZ", "name": "天赐材料"}
        b = {"thscode": "300750.SZ", "name": "宁德时代"}
        self.response("sector-members", p, {"timestamp": epoch, "item": [a]})
        self.response("sector-members", p, {"timestamp": epoch, "item": [b]}, self.now + timedelta(minutes=1))
        early = self.local.sector_member_history(p["thscode"], self.now)["observations"]
        self.assertEqual(len(early), 1)
        self.assertIsNone(early[0]["added_since_previous"])
        history = self.local.sector_member_history(p["thscode"], self.now + timedelta(minutes=1))["observations"]
        self.assertEqual(history[-1]["added_since_previous"], ["300750.SZ"])
        self.assertEqual(history[-1]["removed_since_previous"], ["002709.SZ"])

    def test_board_relative_returns_reuse_cached_wider_window(self):
        symbol = "002709.SZ"
        code = "881281.TI"
        self.response("stock-sectors", {"thscode": symbol}, {"item": [
            {"thscode": symbol, "index_list": [{"thscode": code, "type": "industry", "name": "电池"}]}
        ]})
        prices = []
        index_rows = []
        for day, stock_px, index_px in [(self.first, 10, 100), (self.end, 11, 105)]:
            when = datetime.combine(day, time(15), MARKET_TZ)
            prices.append(DailyPrice(symbol, day, when, "forward", stock_px, stock_px, stock_px,
                                     stock_px, 1, 1, "CNY", "hithink", self.now))
            index_rows.append({"date_ms": int(when.timestamp() * 1000), "open_price": index_px,
                               "close_price": index_px, "low_price": index_px, "high_price": index_px,
                               "volume": 1, "turnover": 1})
        with self.storage.connect() as con, self.storage.transaction(con):
            self.storage.save_daily(con, prices)
        params = {"thscode": code, "start": self.first - timedelta(days=1), "end": self.end, "interval": "1d"}
        self.response("index-daily", params, {"thscode": code, "interval": "1d", "item": index_rows})
        result = self.local.stock_sector_performance(symbol, self.first, self.end)
        self.assertAlmostEqual(result["performance"][0]["relative_pp"], 5.0)
        bad = {"thscode": "000300.SH", "item": index_rows}
        with self.assertRaises(DataError):
            self.response("index-daily", params, bad)
