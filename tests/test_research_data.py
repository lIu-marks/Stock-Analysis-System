from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from stock_analysis.models import MARKET_TZ, DataError, MarketQueryResult
from stock_analysis.research_data import stock_research_data
from stock_analysis.services import MarketService
from stock_analysis.storage import MarketStorage


def milliseconds(when):
    return int(when.timestamp() * 1000)


class ResearchDataTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        storage = MarketStorage(Path(temp.name) / "research.duckdb")
        self.provider = Mock(source="hithink")
        self.remote = MarketService(storage, self.provider)
        self.local = MarketService(storage)
        self.stock = "002709.SZ"
        self.observed = datetime(2026, 3, 13, 15, tzinfo=MARKET_TZ)
        self.cutoff = self.observed + timedelta(hours=1)

    def save(self, name, params, data, when=None):
        self.provider.query.return_value = MarketQueryResult(
            "hithink", f"/test/{name}", params, when or self.observed, data,
        )
        return self.remote.query(name, params)

    def test_financial_disclosure_and_later_revision_are_excluded(self):
        params = {"thscode": self.stock, "period": "quarterly", "limit": 20}
        end = datetime(2025, 12, 31, tzinfo=MARKET_TZ)
        known = {"thscode": self.stock, "period": "quarterly", "fiscal_year": 2025, "fiscal_period": "FY",
                 "currency": "CNY", "period_end_ms": milliseconds(end), "report_date_ms": milliseconds(self.observed),
                 "operating_income": 100}
        unknown = {**known, "fiscal_period": "Q3", "period_end_ms": milliseconds(end.replace(month=9, day=30)),
                   "report_date_ms": None}
        not_disclosed = {**known, "fiscal_period": "Q2", "period_end_ms": milliseconds(end.replace(month=6, day=30)),
                         "report_date_ms": milliseconds(self.cutoff + timedelta(days=1))}
        for name in ("income-statement", "balance-sheet", "cash-flow-statement"):
            self.save(name, params, {"item": [known, unknown, not_disclosed]})
        self.save("income-statement", params, {"item": [{**known, "operating_income": 120}]},
                  self.cutoff + timedelta(minutes=1))
        self.save("financial-indicators", {"thscode": self.stock, "report": "2025-4"},
                  {"thscode": self.stock, "report": "2025-4", "abilities": []})
        historical = stock_research_data(self.local, self.stock, as_of=self.cutoff)
        self.assertEqual(historical["indicator_report"], "2025-4")
        self.assertEqual([x["operating_income"] for x in historical["statements"]["income-statement"]], [100])
        later = stock_research_data(self.local, self.stock, as_of=self.cutoff + timedelta(minutes=2))
        self.assertEqual(later["statements"]["income-statement"][0]["operating_income"], 120)

    def test_snapshot_market_time_and_observation_cutoffs(self):
        params = {"thscodes": self.stock}
        quote = {"thscode": self.stock, "pe_ttm": 15, "pe_mrq": None, "pb_mrq": 2,
                 "ps_ttm": 2, "pcf_ttm": 3}
        self.save("valuation", params, {"timestamp": milliseconds(self.observed), "item": [quote]})
        self.save("valuation", params, {"timestamp": milliseconds(self.cutoff + timedelta(hours=1)),
                                        "item": [{**quote, "pe_ttm": 90}]}, self.observed + timedelta(minutes=1))
        self.save("stock-anomaly", params, {"timestamp": milliseconds(self.observed), "item": []})
        output = stock_research_data(self.local, self.stock, as_of=self.cutoff)
        self.assertEqual(output["valuation"]["item"][0]["pe_ttm"], 15)
        self.assertEqual(output["anomaly"]["item"], [])
        self.assertNotIn("stock-anomaly", output["unavailable"])
        earlier = stock_research_data(self.local, self.stock, as_of=self.observed - timedelta(minutes=1))
        self.assertIsNone(earlier["valuation"])

    def test_hot_rank_validation(self):
        params = {"thscode": self.stock, "start_date": self.observed.date(), "end_date": self.cutoff.date()}
        row = {"thscode": self.stock, "date": self.observed.date().isoformat(),
               "date_ms": milliseconds(self.observed), "rank": 11}
        data = {"timestamp": milliseconds(self.observed), "item": [row]}
        self.save("stock-hot-rank", params, data)
        with self.assertRaises(DataError):
            self.save("stock-hot-rank", params, {**data, "item": [row, row]})
        result = stock_research_data(self.local, self.stock, as_of=self.cutoff)
        self.assertEqual([row["rank"] for row in result["hot_rank"]], [11])
