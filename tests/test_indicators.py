import io
import json
import re
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime, time, timedelta
from pathlib import Path
from statistics import fmean, pstdev
from tempfile import TemporaryDirectory
from unittest.mock import patch

import duckdb

from stock_analysis.cli import main
from stock_analysis.models import MARKET_TZ, DailyPrice
from stock_analysis.services import MarketService
from stock_analysis.storage import MarketStorage


ROOT = Path(__file__).resolve().parents[1]
SYMBOL = "000001.SZ"
START = date(2025, 1, 6)


def make_bars(count=160, symbol=SYMBOL):
    bars = []
    for offset in range(count):
        day = START + timedelta(days=offset // 5 * 7 + offset % 5)
        close = 23 + offset / 7 + (offset % 9) / 3 - (offset % 4) / 2
        stamp = datetime.combine(day, time(15), MARKET_TZ)
        bars.append(DailyPrice(symbol, day, stamp, "forward", close - 0.2, close + 0.6,
                               close - 0.7, close, 2000 + offset ** 2, 10000, "CNY",
                               "hithink", stamp))
    return bars


def reference_ema(values, period):
    decay = (period - 1) / (period + 1)
    return [values[0] * decay ** index + sum(
        value * (1 - decay) * decay ** age
        for age, value in enumerate(reversed(values[1:index + 1]))
    ) for index in range(len(values))]


def reference_wilder(values, period):
    steps = len(values) - period
    decay = (period - 1) / period
    return fmean(values[:period]) * decay ** steps + sum(
        value / period * decay ** age for age, value in enumerate(reversed(values[period:]))
    )


def reference_metrics(bars):
    close = [bar.close for bar in bars]
    changes = [new - old for old, new in zip(close, close[1:])]
    result = {}
    for period in (5, 12, 20, 50, 120):
        if len(bars) >= period:
            average = reference_ema(close, period)[-1]
            result[f"expma{period}"] = average
            result[f"expma{period}_deviation_pct"] = 100 * (close[-1] / average - 1)
    dif = [fast - slow for fast, slow in zip(reference_ema(close, 12), reference_ema(close, 26))]
    dea = reference_ema(dif, 9)[-1]
    result.update(macd_dif=dif[-1], macd_dea=dea, macd_histogram=2 * (dif[-1] - dea))

    k = d = 50.0
    for index in range(8, len(bars)):
        window = bars[index - 8:index + 1]
        high, low = max(bar.high for bar in window), min(bar.low for bar in window)
        rsv = 100 * (close[index] - low) / (high - low) if high != low else 50
        k = (2 * k + rsv) / 3
        d = (2 * d + k) / 3
    result.update(kdj_k=k, kdj_d=d, kdj_j=3 * k - 2 * d)

    for period in (6, 12, 24):
        gain = reference_wilder([max(change, 0) for change in changes], period)
        loss = reference_wilder([max(-change, 0) for change in changes], period)
        result[f"rsi{period}"] = 100 - 100 / (1 + gain / loss) if loss else (100 if gain else 50)

    mid, sd = fmean(close[-20:]), pstdev(close[-20:])
    result.update(boll_middle=mid, boll_upper=mid + 2 * sd, boll_lower=mid - 2 * sd)
    tr = [bars[0].high - bars[0].low] + [
        max(bar.high, previous.close) - min(bar.low, previous.close)
        for previous, bar in zip(bars, bars[1:])
    ]
    result["atr14"] = reference_wilder(tr, 14)
    for period in (5, 10, 20):
        result[f"volume_ma{period}"] = fmean(bar.volume for bar in bars[-period:])
    return result


class TechnicalIndicatorTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.storage = MarketStorage(Path(temp.name) / "test.duckdb")
        self.service = MarketService(self.storage)

    def save(self, bars):
        with self.storage.connect() as con, self.storage.transaction(con):
            self.storage.save_daily(con, bars)

    def calculate(self, bars):
        self.save(bars)
        return self.service.technical_indicators(bars[0].symbol, bars[0].trade_date, bars[-1].trade_date)

    def test_expma_uses_first_close_and_v4_recurrence(self):
        bars = make_bars(125)
        points = self.calculate(bars)["daily"]["rows"]
        for period in (5, 12, 20, 50, 120):
            with self.subTest(period=period):
                key = f"expma{period}"
                self.assertIsNone(points[period - 2]["values"][key])
                expected = bars[0].close
                for index, bar in enumerate(bars[1:], 1):
                    expected = (2 * bar.close + (period - 1) * expected) / (period + 1)
                    if index >= period - 1:
                        self.assertAlmostEqual(points[index]["values"][key], expected)

    def test_macd_12_26_9_and_double_histogram(self):
        bars = make_bars(38)
        rows = self.calculate(bars)["daily"]["rows"]
        self.assertIsNone(rows[24]["values"]["macd_dif"])
        self.assertIsNone(rows[32]["values"]["macd_dea"])
        self.assertIsNone(rows[32]["values"]["macd_histogram"])
        closes = [b.close for b in bars[:34]]
        expected_dif = [a - b for a, b in zip(reference_ema(closes, 12), reference_ema(closes, 26))]
        expected_dea = reference_ema(expected_dif, 9)[-1]
        self.assertAlmostEqual(rows[25]["values"]["macd_dif"], expected_dif[25])
        self.assertAlmostEqual(rows[33]["values"]["macd_dif"], expected_dif[-1])
        self.assertAlmostEqual(rows[33]["values"]["macd_dea"], expected_dea)
        self.assertAlmostEqual(rows[33]["values"]["macd_histogram"], 2 * (expected_dif[-1] - expected_dea))

    def test_auxiliary_parameters_and_initial_values(self):
        bars = make_bars(30)
        rows = self.calculate(bars)["daily"]["rows"]
        first_kdj = rows[8]["values"]
        window = bars[:9]
        low, high = min(bar.low for bar in window), max(bar.high for bar in window)
        rsv = (window[-1].close - low) / (high - low) * 100
        k = (100 + rsv) / 3
        d = (100 + k) / 3
        self.assertIsNone(rows[7]["values"]["kdj_k"])
        self.assertAlmostEqual(first_kdj["kdj_k"], k)
        self.assertAlmostEqual(first_kdj["kdj_d"], d)
        self.assertAlmostEqual(first_kdj["kdj_j"], 3 * k - 2 * d)
        for period in (6, 12, 24):
            key = f"rsi{period}"
            self.assertIsNone(rows[period - 1]["values"][key])
            changes = [b.close - a.close for a, b in zip(bars[:period], bars[1:period + 1])]
            expected = sum(max(delta, 0) for delta in changes) / sum(map(abs, changes)) * 100
            self.assertAlmostEqual(rows[period]["values"][key], expected)
        self.assertIsNone(rows[18]["values"]["boll_middle"])
        closes = [bar.close for bar in bars[:20]]
        self.assertAlmostEqual(rows[19]["values"]["boll_upper"], fmean(closes) + 2 * pstdev(closes))
        self.assertIsNone(rows[12]["values"]["atr14"])
        true_ranges = [bars[0].high - bars[0].low] + [
            max(bar.high, previous.close) - min(bar.low, previous.close)
            for previous, bar in zip(bars[:13], bars[1:14])
        ]
        self.assertAlmostEqual(rows[13]["values"]["atr14"], fmean(true_ranges))
        for period in (5, 10, 20):
            self.assertIsNone(rows[period - 2]["values"][f"volume_ma{period}"])
            self.assertEqual(rows[period - 1]["values"][f"volume_ma{period}"],
                             fmean(bar.volume for bar in bars[:period]))

    def test_flat_prices_and_zero_denominator(self):
        with patch.object(self.service, "daily", return_value=[
            {**vars(bar), "open": 0, "high": 0, "low": 0, "close": 0}
            for bar in make_bars(35)
        ]):
            last = self.service.technical_indicators(SYMBOL, START, START + timedelta(days=46))["daily"]["rows"][-1]
        for key in ("kdj_k", "kdj_d", "kdj_j", "rsi6", "rsi12", "rsi24"):
            self.assertEqual(last["values"][key], 50)
        self.assertEqual(last["values"]["atr14"], 0)
        self.assertEqual(last["values"]["macd_histogram"], 0)
        self.assertIsNone(last["values"]["expma5_deviation_pct"])
        self.assertIn("为零", last["na_reasons"]["expma5_deviation_pct"])

    def test_independent_reference_for_every_indicator(self):
        bars = make_bars(610)
        results = self.calculate(bars)
        weekly = []
        for index in range(0, len(bars), 5):
            group = bars[index:index + 5]
            first, last = group[0], group[-1]
            weekly.append(DailyPrice(SYMBOL, last.trade_date, last.trade_time, "forward", first.open,
                                     max(b.high for b in group), min(b.low for b in group), last.close,
                                     sum(b.volume for b in group), sum(b.turnover for b in group),
                                     last.currency, last.source, last.updated_at))
        for cycle, input_bars in (("daily", bars), ("weekly", weekly)):
            values = results[cycle]["rows"][-1]["values"]
            expected = reference_metrics(input_bars)
            self.assertEqual({name for name, value in values.items() if value is not None}, set(expected))
            for key, number in expected.items():
                with self.subTest(cycle=cycle, key=key):
                    self.assertAlmostEqual(values[key], number, places=8)
        self.assertNotEqual(results["daily"]["rows"][-1]["values"]["expma12"],
                            results["weekly"]["rows"][-1]["values"]["expma12"])
        self.assertIn("119/120", results["weekly"]["rows"][118]["na_reasons"]["expma120"])

    def test_missing_abnormal_and_read_failure_have_reasons(self):
        self.save([DailyPrice(**{**vars(make_bars(1)[0]), "adjust": "none"})])
        blank = self.service.technical_indicators(SYMBOL, START, START)
        self.assertIn("无前复权日K", blank["daily"]["reason"])
        bars = make_bars(11)
        self.save([bars[0], *bars[2:]])
        missing = self.service.technical_indicators(SYMBOL, START, bars[-1].trade_date,
                                                    expected_dates=[bar.trade_date for bar in bars])
        self.assertIn("缺少 1 根", missing["daily"]["reason"])
        self.assertEqual(missing["weekly"]["reason"], missing["daily"]["reason"])
        for bad in ({"close": float("nan")}, {"volume": -1}, {"high": 0}, {"adjust": "none"},
                    {"symbol": "000002.SZ"}, {"updated_at": datetime(2025, 1, 6)}):
            with self.subTest(bad=bad), patch.object(self.service, "daily", return_value=[{**vars(bars[0]), **bad}]):
                result = self.service.technical_indicators(SYMBOL, START, START)
                self.assertIn("日K异常", result["daily"]["reason"])
                self.assertEqual(result["daily"]["rows"], [])
                self.assertEqual(result["daily"]["reason"], result["weekly"]["reason"])
        incomplete = vars(bars[0]).copy()
        del incomplete["trade_date"]
        with patch.object(self.service, "daily", return_value=[incomplete]):
            result = self.service.technical_indicators(SYMBOL, START, START)
        self.assertIn("日期无效", result["daily"]["reason"])
        self.assertIsNone(result["daily"]["end_date"])
        with patch.object(self.service, "daily", side_effect=duckdb.IOException("内部路径")):
            failed = self.service.technical_indicators(SYMBOL, START, START)
        self.assertEqual(failed["daily"]["reason"], "读取前复权日K失败（IOException）")
        with patch("stock_analysis.indicators.IndicatorSeries.calculate", side_effect=ArithmeticError):
            failed = self.service.technical_indicators(SYMBOL, START, bars[-1].trade_date)
        self.assertIn("计算失败", failed["daily"]["reason"])

    def test_weekly_ohlcv_year_boundary_holidays_and_partial_weeks(self):
        days = [date.fromisoformat(day) for day in (
            "2024-12-27", "2024-12-30", "2024-12-31", "2025-01-02", "2025-01-03",
            "2025-01-06", "2025-01-07",
        )]
        bars = [DailyPrice(**{**vars(bar), "trade_date": day,
                              "trade_time": datetime.combine(day, time(15), MARKET_TZ)})
                for bar, day in zip(make_bars(len(days)), days)]
        result = self.calculate(bars)
        weekly, = result["weekly"]["rows"]
        group = bars[1:5]
        self.assertEqual((weekly["week_start"], weekly["trade_date"]), (days[1], days[4]))
        self.assertEqual(weekly["daily_sample_count"], 4)
        self.assertEqual((weekly["open"], weekly["high"], weekly["low"], weekly["close"]),
                         (group[0].open, max(b.high for b in group), min(b.low for b in group), group[-1].close))
        self.assertEqual(weekly["volume"], sum(b.volume for b in group))
        self.assertEqual(weekly["turnover"], sum(b.turnover for b in group))
        self.assertEqual([week["week_start"] for week in result["excluded_weeks"]],
                         [date(2024, 12, 23), date(2025, 1, 6)])
        self.assertEqual(result["daily"]["end_date"], days[-1])

    def test_verified_calendar_allows_holiday_shortened_weeks(self):
        bars = make_bars(10)
        holiday_dates = {bars[0].trade_date, bars[-1].trade_date}
        observed = [bar for bar in bars if bar.trade_date not in holiday_dates]
        self.save(observed)
        end = bars[-1].trade_date
        unverified = self.service.technical_indicators(SYMBOL, START, end)
        self.assertEqual(unverified["weekly"]["sample_count"], 0)
        result = self.service.technical_indicators(SYMBOL, START, end,
                                                   expected_dates=[bar.trade_date for bar in observed])
        self.assertTrue(result["calendar_verified"])
        self.assertEqual([week["daily_sample_count"] for week in result["weekly"]["rows"]], [4, 4])

    def test_same_calculation_across_symbols_and_single_local_read(self):
        bars = make_bars(175)
        other = make_bars(175, "600000.SH")
        self.save(bars + other)
        with patch.object(self.storage, "daily", wraps=self.storage.daily) as read:
            with patch.object(self.service, "_remote", side_effect=AssertionError("不应访问远程")):
                first = self.service.technical_indicators(SYMBOL, START, bars[-1].trade_date)
                second = self.service.technical_indicators("600000.sh", START, bars[-1].trade_date)
        self.assertEqual(read.call_count, 2)
        self.assertTrue(all(call.args[3] == "forward" for call in read.call_args_list))
        for cycle in ("daily", "weekly"):
            self.assertEqual([row["values"] for row in first[cycle]["rows"]],
                             [row["values"] for row in second[cycle]["rows"]])
        legacy = self.service.indicators(SYMBOL, START, bars[-1].trade_date, "forward")[-1]
        self.assertIn("ma60", legacy)
        self.assertIn("avg_volume_21", legacy)
        self.assertNotIn("values", legacy)

    def test_incremental_indicators_match_full_recalculation(self):
        bars = make_bars(170)
        self.save(bars[:150])
        first = self.calculate(bars[:150])
        self.save(bars[150:])
        actual = self.calculate(bars)
        rebuilt = MarketService(self.storage).technical_indicators(SYMBOL, START, bars[-1].trade_date)
        for period in ("daily", "weekly", "monthly"):
            self.assertEqual(actual[period], rebuilt[period])
        self.assertEqual(actual["daily"]["rows"][:150], first["daily"]["rows"])

    def test_real_report_tables_receive_service_values(self):
        code = "000762.SZ"
        fixture = next((ROOT / "data/reviews/000762").glob("*_数据核验.json"), None)
        archive = next((ROOT / "doc/个股").glob("SZ000762_*/2026-11-27_盘后分析.md"), None)
        if fixture is None or archive is None:
            self.skipTest("当前工作区缺少 000762 历史核验输入或原始报告")
        record = json.loads(fixture.read_text("utf-8-sig"))
        bars = [DailyPrice(**{**row, "trade_date": date.fromisoformat(row["trade_date"]),
                             "trade_time": datetime.fromisoformat(row["trade_time"]),
                             "updated_at": datetime.fromisoformat(row["updated_at"])})
                for row in record["daily"]["forward"]]
        start, end = map(date.fromisoformat, record["history_window"])
        self.save(bars)
        checked = self.service.technical_indicators(code, start, end, expected_dates=map(
            date.fromisoformat, record["trade_calendar"]))
        self.assertTrue(checked["calendar_verified"])
        self.assertEqual(checked["daily"]["sample_count"], 508)
        self.assertEqual(checked["weekly"]["sample_count"], 108)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["--db", str(self.storage.path), "technical-indicators", code,
                                   "--start", start.isoformat(), "--end", end.isoformat(), "--latest"]), 0)
        report_data = json.loads(output.getvalue())
        daily = report_data["daily"]["rows"][-1]["values"]
        weekly = report_data["weekly"]["rows"][-1]["values"]
        self.assertEqual(daily, checked["daily"]["rows"][-1]["values"])
        self.assertEqual(weekly, checked["weekly"]["rows"][-1]["values"])
        self.assertEqual(report_data["daily"]["end_date"], "2026-11-27")
        for key, number in reference_metrics(bars).items():
            self.assertAlmostEqual(daily[key], number, places=7)

        report = archive.read_text("utf-8")
        template = (ROOT / "skill/盘后研判模版 V3.0.md").read_text("utf-8")
        groups = {
            **{name: [daily[name.lower()]] for name in ("EXPMA5", "EXPMA12", "EXPMA20", "EXPMA50", "EXPMA120")},
            **{f"周线EXPMA{n}": [weekly[f"expma{n}"]] for n in (12, 50)},
            "MACD": [daily[f"macd_{key}"] for key in ("dif", "dea", "histogram")],
            "KDJ": [daily[f"kdj_{key}"] for key in ("k", "d", "j")],
            "RSI": [daily[f"rsi{n}"] for n in (6, 12, 24)],
            "BOLL": [daily[f"boll_{key}"] for key in ("upper", "middle", "lower")],
            "ATR": [daily["atr14"]],
            "成交量均线": [daily[f"volume_ma{n}"] / 10000 for n in (5, 10, 20)],
        }
        self.assertEqual([round(n, 2) for n in groups["成交量均线"]], [1012.82, 923.85, 971.82])
        before, remainder = report.split("## 第七章", 1)
        original_section, after = remainder.split("## 第八章", 1)
        lines = original_section.splitlines()
        replaced = set()
        for index, line in enumerate(lines):
            if line.startswith("|"):
                columns = [part.strip() for part in line.split("|")[1:-1]]
                label = columns[0].strip("*")
                if label in groups:
                    value_index = 1 if "EXPMA" in label else 2
                    rendered = "／".join(f"{value:,.2f}" for value in groups[label])
                    self.assertNotEqual(rendered, "N/A")
                    columns[value_index] = rendered
                    if columns[-1] == "项目模块未实现":
                        columns[-1] = "统一指标服务取值"
                    lines[index] = "| " + " | ".join(columns) + " |"
                    replaced.add(label)
        self.assertEqual(replaced, set(groups))
        verified = before + "## 第七章" + "\n".join(lines) + "\n## 第八章" + after
        headings = r"^#{2,6} .+$"
        self.assertEqual(re.findall(headings, verified, re.M), re.findall(headings, template, re.M))
        self.assertNotIn("项目模块未实现 |", "\n".join(lines))
        self.assertIsNone(weekly["expma120"])
        self.assertIn("108/120", report_data["weekly"]["rows"][-1]["na_reasons"]["expma120"])


if __name__ == "__main__":
    unittest.main()
