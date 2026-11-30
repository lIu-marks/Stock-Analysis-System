from datetime import date, datetime, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import duckdb

from stock_analysis.models import MARKET_TZ, DailyPrice, ProviderError, StockInfo
from stock_analysis.moneyflow import DEFINITION, GROUPS, FlowComparison, MoneyFlowService
from stock_analysis.services import MarketService
from stock_analysis.storage import MarketStorage


SYMBOL = "002709.SZ"
START, END = date(2026, 11, 24), date(2026, 11, 26)
DAYS = [START + timedelta(days=offset) for offset in range(3)]
NOW = datetime.combine(END, time(18), MARKET_TZ)


def make_row(day, sign=1):
    row = {"日期": day, "收盘价": 10.0, "涨跌幅": 0.0}
    for size, amount in zip(GROUPS.values(), (120, 100, 20, -50, -70)):
        row[f"{size}净流入-净额"] = amount * sign
        row[f"{size}净流入-净占比"] = amount * sign / 100
    return row


def independent(observation, upstream="independent-fixture", sign=1):
    scope, symbol, interval, day, timestamp, _ = observation
    fields = {size: {"net_cny": amount * sign, "net_pct": amount * sign / 100}
              for size, amount in zip(GROUPS, (120, 100, 20, -50, -70))}
    return FlowComparison(upstream, DEFINITION, scope, symbol, interval, day, timestamp, fields, "fixture-reference")


class FixtureProvider:
    data_source = "akshare"
    upstream_source = "eastmoney"

    def __init__(self):
        self.raw = [make_row(day) for day in DAYS]
        self.calls = 0

    def fetch(self, scope, interval, symbol, policy):
        self.calls += 1
        return "fixture", "test", self.raw


class MoneyFlowTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.storage = MarketStorage(Path(temp.name) / "test.duckdb")
        self.provider = FixtureProvider()
        self.market = MarketService(self.storage)
        with self.storage.connect() as con, self.storage.transaction(con):
            self.storage.save_stocks(con, [StockInfo(SYMBOL, "天赐材料", "hithink", NOW)])
            self.storage.save_trading_days(con, "hithink", DAYS, NOW)
            con.execute("INSERT INTO calendar_coverage VALUES (?,?,?,?)", ("hithink", START, END, NOW))
            self.storage.save_daily(con, [
                DailyPrice(SYMBOL, day, datetime.combine(day, time(15), MARKET_TZ), "none",
                           10, 10, 10, 10, 100, 1000, "CNY", "hithink", NOW)
                for day in DAYS
            ])

    def read(self, service):
        return service.query("stock", SYMBOL, "eastmoney", "daily", START, END)

    def test_validated_ingestion_idempotency_and_cumulative(self):
        service = MoneyFlowService(self.market, self.provider, comparison=independent)
        first = service.sync("stock", SYMBOL, "daily", START, END)
        self.assertEqual(first["formal_written"], 3)
        self.assertEqual(first["staged_written"], 0)
        again = service.sync("stock", SYMBOL, "daily", START, END, refresh=True)
        self.assertEqual(again["formal_written"], 0)
        cached = service.sync("stock", SYMBOL, "daily", START, END)
        self.assertEqual(cached["requested_days"], 0)
        self.assertEqual(self.provider.calls, 2)
        read = self.read(service)
        self.assertEqual(read["windows"]["3"]["net_cny"]["main"], 360)
        self.assertIsNone(read["windows"]["5"]["net_cny"])
        self.assertIsNone(read["rows"][0]["payload"]["money"]["main"]["inflow_cny"])
        self.assertIsNotNone(read["rows"][0]["validation_reference"])

    def test_same_source_and_price_only_isolated(self):
        service = MoneyFlowService(self.market, self.provider,
                                   comparison=lambda row: independent(row, "eastmoney"))
        result = service.sync("stock", SYMBOL, "daily", START, END)
        self.assertEqual(result["validation"], {"PARTIAL": 3})
        self.assertEqual(result["staged_written"], 3)
        self.assertEqual(self.read(service)["rows"], [])
        same = service.sync("stock", SYMBOL, "daily", START, END, refresh=True)
        self.assertEqual(same["staged_written"], 0)

    def test_conflict_and_write_failure_preserve_previous_record(self):
        service = MoneyFlowService(self.market, self.provider, comparison=independent)
        service.sync("stock", SYMBOL, "daily", START, END)
        self.provider.raw = [make_row(day, -1) for day in DAYS]
        conflict = service.sync("stock", SYMBOL, "daily", START, END, refresh=True)
        self.assertEqual(conflict["validation"], {"CONFLICT": 3})
        self.assertEqual(self.read(service)["windows"]["3"]["net_cny"]["main"], 360)
        with patch("stock_analysis.moneyflow.save_observations", side_effect=duckdb.IOException("fixture")):
            with self.assertRaises(duckdb.IOException):
                service.sync("stock", SYMBOL, "daily", START, END, refresh=True)
        self.assertEqual(self.read(service)["last_sync"]["status"], "failed")
        self.assertEqual(self.read(service)["windows"]["3"]["net_cny"]["main"], 360)

    def test_provider_error_and_conflicting_duplicate(self):
        service = MoneyFlowService(self.market, self.provider)
        self.provider.raw.append(make_row(START + timedelta(days=1)))
        self.provider.raw[-1]["主力净流入-净额"] = 9999
        result = service.sync("stock", SYMBOL, "daily", START, END, refresh=True)
        self.assertEqual(result["validation"], {"PARTIAL": 2, "CONFLICT": 1})
        with patch.object(self.provider, "fetch", side_effect=ProviderError("超时")):
            with self.assertRaises(ProviderError):
                service.sync("stock", SYMBOL, "daily", START, END, refresh=True)
        self.assertEqual(self.read(service)["last_sync"]["details"]["reason"], "超时")

    def test_unverified_and_missing_day_stay_distinct(self):
        self.provider.raw = [make_row(DAYS[0])]
        service = MoneyFlowService(self.market, self.provider)
        with patch.object(service, "_context", return_value=({SYMBOL: "天赐材料"}, {})):
            result = service.sync("stock", SYMBOL, "daily", START, END)
        self.assertEqual(result["validation"], {"UNVERIFIED": 1})
        self.assertEqual(result["unconfirmed_missing_days"], DAYS[1:])
        self.assertEqual(self.read(service)["rows"], [])
