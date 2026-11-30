import unittest
from dataclasses import replace
from datetime import datetime, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import duckdb

from stock_analysis.models import MARKET_TZ, DailyPrice, DataError, ProviderError, StockInfo
from stock_analysis.providers.hithink import HiThinkProvider
from stock_analysis.services import MarketService
from stock_analysis.storage import MarketStorage


class DailySyncTests(unittest.TestCase):
    def test_batch_retry_timeout_limit_and_permission(self):
        class UpstreamError(Exception):
            def __init__(self, code):
                self.code = code

        call = Mock(side_effect=[TimeoutError(), UpstreamError(4001), {"item": []}])
        sdk = SimpleNamespace(
            prices_historical_batch=call, FuyaoApiError=UpstreamError, RETRY_CODES={4001},
            requests=SimpleNamespace(ConnectionError=ConnectionError, Timeout=TimeoutError),
        )
        with patch.dict("os.environ", {"HITHINK_FINANCE_API_KEY": "test-key"}), patch(
            "stock_analysis.providers.hithink._load_sdk", return_value=(sdk, "test"),
        ), patch("stock_analysis.providers.hithink.sleep") as sleep:
            provider = HiThinkProvider()
            self.assertEqual(provider._request("历史日K", "prices_historical_batch"), {"item": []})
            self.assertEqual([args.args[0] for args in sleep.call_args_list], [1, 2])
            call.reset_mock(side_effect=True)
            call.side_effect = UpstreamError(2004)
            with self.assertRaises(ProviderError) as error:
                provider._request("历史日K", "prices_historical_batch")
            self.assertEqual(error.exception.code, 2004)
            call.assert_called_once()

    def test_action_revisions_refresh_prior_bars_and_keep_version(self):
        first = datetime(2026, 11, 23, 15, tzinfo=MARKET_TZ)
        second = first + timedelta(days=1)
        symbol = "002938.SZ"

        class Provider:
            source = "hithink"
            revision = False

            def get_corporate_actions(self, code):
                return [{"ex_date_ms": 1}] if self.revision else []

            def get_trade_calendar(self, start, end):
                return [t.date() for t in (first, second) if start <= t.date() <= end]

            def get_daily(self, code, start, end, adjust):
                return [DailyPrice(code, t.date(), t, adjust, 50, 52, 49,
                                   50 if self.revision else 51, 1000, 51000, "CNY", self.source,
                                   second if self.revision else first)
                        for t in (first, second) if start <= t.date() <= end]

        with TemporaryDirectory() as tmp, patch("stock_analysis.services.datetime") as clock:
            clock.now.return_value = first
            provider = Provider()
            storage = MarketStorage(Path(tmp) / "db.duckdb")
            service = MarketService(storage, provider)
            service.sync(symbol, first.date(), first.date(), "forward")
            clock.now.return_value = second
            provider.revision = True
            with patch.object(storage, "save_daily", side_effect=duckdb.IOException("write failed")):
                with self.assertRaises(duckdb.IOException):
                    service.sync(symbol, second.date(), second.date(), "forward")
            self.assertEqual(service.daily(symbol, first.date(), first.date(), "forward")[0]["close"], 51)
            result = service.sync(symbol, second.date(), second.date(), "forward")
            self.assertEqual(result["requested_windows"], [(first.date(), second.date())])
            self.assertEqual(service.daily(symbol, first.date(), first.date(), "forward")[0]["close"], 50)
            self.assertEqual(service.daily_as_of(symbol, first.date(), second.date(), "forward", first)[0]["close"], 51)

    def test_new_listing_and_weekend_are_handled_separately(self):
        listed = datetime(2026, 11, 27, 15, tzinfo=MARKET_TZ)
        weekend = listed + timedelta(days=1)
        symbol = "002938.SZ"

        class Provider:
            source = "hithink"
            get_trade_calendar = Mock(return_value=[listed.date()])

            def get_security(self, code):
                return StockInfo(code, "测试证券", self.source, listed), listed.date()

            def get_daily(self, code, start, end, adjust):
                return [DailyPrice(code, listed.date(), listed, adjust, 50, 52, 49, 51,
                                   1000, 51000, "CNY", self.source, listed)]

        with TemporaryDirectory() as tmp, patch("stock_analysis.services.datetime") as clock:
            clock.now.return_value = weekend
            provider = Provider()
            service = MarketService(MarketStorage(Path(tmp) / "db.duckdb"), provider)
            result = service.initialize_daily(symbol, weekend.date())
            provider.get_trade_calendar.assert_called_once_with(listed.date(), weekend.date())
            for row in result.values():
                self.assertEqual(row["verified_rows"], 1)
                self.assertEqual(row["before_listing_until"], listed.date() - timedelta(days=1))
                self.assertEqual(row["no_bar_dates"], [])

    def test_incremental_gap_version_and_staging_failure(self):
        day = datetime(2026, 11, 23, 15, tzinfo=MARKET_TZ)
        days = [(day + timedelta(days=index)).date() for index in range(3)]
        symbol = "002938.SZ"
        checked = datetime(2026, 11, 30, 17, tzinfo=MARKET_TZ)
        original = {
            date: DailyPrice(symbol, date, datetime.combine(date, time(15), MARKET_TZ),
                             "none", 50, 52, 49, 51, 1000, 51000, "CNY", "hithink", checked)
            for date in days
        }
        provider = Mock(source="hithink")
        provider.get_trade_calendar.return_value = days
        provider.get_daily.return_value = [original[days[0]], original[days[2]]]
        with TemporaryDirectory() as tmp, patch("stock_analysis.services.datetime") as clock:
            clock.now.return_value = checked
            storage = MarketStorage(Path(tmp) / "db.duckdb")
            service = MarketService(storage, provider)
            first = service.sync(symbol, days[0], days[-1])
            self.assertEqual(first["no_bar_dates"], [days[1]])
            provider.get_daily.return_value = [original[days[1]]]
            clock.now.return_value += timedelta(minutes=1)
            repaired = service.sync(symbol, days[0], days[-1])
            self.assertEqual(repaired["requested_windows"], [(days[1], days[1])])
            provider.get_trade_calendar.assert_called_once()
            self.assertEqual(repaired["verified_rows"], 3)
            historical_time = clock.now.return_value
            revised = replace(original[days[1]], close=52, updated_at=historical_time)
            clock.now.return_value += timedelta(minutes=1)
            provider.get_daily.return_value = [revised]
            with patch.object(storage, "read_staged_daily", return_value=[]):
                with self.assertRaises(DataError):
                    service.sync(symbol, days[1], days[1], refresh=True)
            self.assertEqual(service.daily(symbol, days[1], days[1])[0]["close"], 51)
            service.sync(symbol, days[1], days[1], refresh=True)
            self.assertEqual(service.daily(symbol, days[1], days[1])[0]["close"], 52)
            self.assertEqual(service.daily_as_of(symbol, days[1], days[1], "none", historical_time)[0]["close"], 51)

    def test_same_day_bar_can_be_retried_after_close(self):
        closed = datetime(2026, 11, 30, 15, tzinfo=MARKET_TZ)
        day = closed.date()
        symbol = "002938.SZ"
        bar = DailyPrice(symbol, day, closed, "none", 50, 52, 49, 51,
                         1000, 51000, "CNY", "hithink", closed)
        provider = Mock(source="hithink")
        provider.get_trade_calendar.return_value = [day]
        provider.get_daily.side_effect = [[], [bar]]

        with TemporaryDirectory() as temp, patch("stock_analysis.services.datetime") as clock:
            storage = MarketStorage(Path(temp) / "test.duckdb")
            service = MarketService(storage, provider)

            clock.now.return_value = closed.replace(hour=14, minute=59)
            before_close = service.sync(symbol, day, day)
            self.assertEqual(before_close["effective_end_date"], day - timedelta(days=1))
            provider.get_trade_calendar.assert_not_called()
            provider.get_daily.assert_not_called()

            clock.now.return_value = closed
            unpublished = service.sync(symbol, day, day)
            self.assertEqual(unpublished["effective_end_date"], day)
            self.assertEqual(unpublished["no_bar_dates"], [day])
            self.assertEqual(unpublished["written_rows"], 0)

            clock.now.return_value = datetime.combine(day, time(15, 10), MARKET_TZ)
            published = service.sync(symbol, day, day)
            self.assertEqual(published["written_rows"], 1)
            provider.get_daily.assert_called_with(symbol, day, day, "none")
            self.assertEqual(service.daily(symbol, day, day)[0]["close"], 51)
