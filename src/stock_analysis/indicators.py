from calendar import monthrange
from collections import deque
from datetime import date, datetime, timedelta
from itertools import groupby
from math import fsum, isfinite, sqrt

import pandas as pd

from .models import DailyPrice, DataError


TECHNICAL_VERSION = "1.1.0"
TECHNICAL_VERSION_DATE = "2026-11-30"
EXPMA_PERIODS = (5, 12, 20, 50, 120)
RSI_PERIODS = (6, 12, 24)
VOLUME_PERIODS = (5, 10, 20)


def calculate(rows: list[dict]) -> list[dict]:
    if not rows:
        return []
    close = pd.Series([row["close"] for row in rows], dtype="float64")
    volume = pd.Series([row["volume"] for row in rows], dtype="float64")
    previous_close = close.shift()
    prior_volume = volume.shift().rolling(21).mean()
    values = {f"ma{window}": close.rolling(window).mean() for window in (5, 10, 20, 60)}
    values.update(
        avg_volume_21=volume.rolling(21).mean(),
        volume_ratio_21=volume / prior_volume.where(prior_volume != 0),
        daily_change_pct=(close / previous_close.where(previous_close != 0) - 1) * 100,
    )
    metrics = pd.DataFrame(values)
    metrics = metrics.replace([float("inf"), float("-inf")], float("nan"))
    metrics = metrics.astype(object).where(metrics.notna(), None).to_dict("records")
    return [{**row, **metric} for row, metric in zip(rows, metrics)]


def _weekly(rows, start, end, calendar_verified):
    weeks = []
    excluded = []
    for (year, week), group in groupby(rows, lambda row: row["trade_date"].isocalendar()[:2]):
        bars = list(group)
        first, last = bars[0], bars[-1]
        monday = date.fromisocalendar(year, week, 1)
        reasons = []
        verified_first_week = calendar_verified and start <= monday
        if first is rows[0] and first["trade_date"] != monday and not verified_first_week:
            reasons.append("首周样本未从周一开始，无法确认覆盖完整")
        if end < monday + timedelta(days=4):
            reasons.append("请求截止日早于本周周五")
        elif last is rows[-1] and last["trade_date"].weekday() != 4 and not calendar_verified:
            reasons.append("末周样本未到周五，无法确认覆盖完整")
        if reasons:
            excluded.append({"week_start": monday, "reason": "；".join(reasons)})
            continue
        weeks.append({"week_start": monday, **_aggregate(bars)})
    return weeks, excluded


def _aggregate(bars):
    first, last = bars[0], bars[-1]
    return {
        "trade_date": last["trade_date"], "trade_time": last["trade_time"],
        "updated_at": max(bar["updated_at"] for bar in bars),
        "first_trade_date": first["trade_date"], "daily_sample_count": len(bars),
        "open": first["open"], "high": max(bar["high"] for bar in bars),
        "low": min(bar["low"] for bar in bars), "close": last["close"],
        "volume": sum(bar["volume"] for bar in bars),
        "turnover": sum(bar["turnover"] for bar in bars),
    }


def _monthly(rows, start, end):
    months = []
    excluded = []
    for (year, month), group in groupby(rows, lambda row: (row["trade_date"].year, row["trade_date"].month)):
        first = date(year, month, 1)
        last = date(year, month, monthrange(year, month)[1])
        while last.weekday() >= 5:
            last -= timedelta(days=1)
        if start <= first and end >= last:
            months.append({"month_start": first, **_aggregate(list(group))})
        else:
            excluded.append(first)
    return months, excluded


class IndicatorSeries:
    """按相同起点接续计算，历史输入变化时重算。"""

    def __init__(self):
        self.inputs = []
        self.results = []
        self.window = deque(maxlen=20)
        self.state = {}
        self.seeds = {}

    def _smooth(self, key, value, period, *, alpha=None, initial=None):
        if key not in self.state:
            if alpha is not None:
                self.state[key] = value if initial is None else initial
            else:
                seed = self.seeds.setdefault(key, [])
                seed.append(value)
                if len(seed) < period:
                    return None
                self.state[key] = fsum(seed) / period
                del self.seeds[key]
                return self.state[key]
        previous = self.state[key]
        factor = alpha if alpha is not None else 1 / period
        self.state[key] = previous if previous == value else (1 - factor) * previous + factor * value
        return self.state[key]

    def _append(self, row):
        count = len(self.inputs) + 1
        close, high, low = (row[field] for field in ("close", "high", "low"))
        prior = self.window[-1]["close"] if self.window else None
        self.window.append(row)
        recent = list(self.window)
        metrics = {}
        for period in (*EXPMA_PERIODS, 26):
            ema = self._smooth(period, close, period, alpha=2 / (period + 1))
            if period != 26:
                metrics[f"expma{period}"] = (ema, period)
                metrics[f"expma{period}_deviation_pct"] = ((close / ema - 1) * 100 if ema else None, period)
        dif = self.state[12] - self.state[26]
        dea = self._smooth("dea", dif, 9, alpha=2 / 10)
        metrics.update(macd_dif=(dif, 26), macd_dea=(dea, 34), macd_histogram=(2 * (dif - dea), 34))
        k = d = 50.0
        if count >= 9:
            highest = max(bar["high"] for bar in recent[-9:])
            lowest = min(bar["low"] for bar in recent[-9:])
            rsv = 100 * ((close - lowest) / (highest - lowest)) if highest != lowest else 50.0
            k = self._smooth("k", rsv, 3, alpha=1 / 3, initial=50.0)
            d = self._smooth("d", k, 3, alpha=1 / 3, initial=50.0)
        metrics.update(kdj_k=(k, 9), kdj_d=(d, 9), kdj_j=(3 * k - 2 * d, 9))
        true_range = high - low
        if prior is not None:
            true_range = max(true_range, abs(high - prior), abs(low - prior))
        for period in RSI_PERIODS:
            rsi = None
            if prior is not None:
                gain = self._smooth(("gain", period), max(close - prior, 0), period)
                loss = self._smooth(("loss", period), max(prior - close, 0), period)
                if gain is not None:
                    rsi = 100 * (gain / (gain + loss)) if gain + loss else 50.0
            metrics[f"rsi{period}"] = (rsi, period + 1)
        middle = fsum(bar["close"] for bar in recent) / len(recent)
        distance = 2 * sqrt(fsum((bar["close"] - middle) ** 2 for bar in recent) / len(recent))
        metrics.update(boll_middle=(middle, 20), boll_upper=(middle + distance, 20),
                       boll_lower=(middle - distance, 20), atr14=(self._smooth("atr", true_range, 14), 14))
        for period in VOLUME_PERIODS:
            window = recent[-period:]
            metrics[f"volume_ma{period}"] = (fsum(bar["volume"] for bar in window) / len(window), period)
        values, reasons = {}, {}
        for name, (value, minimum) in metrics.items():
            if count < minimum:
                reasons[name] = f"历史样本不足（{count}/{minimum} 根）"
            elif value is None or not isfinite(value):
                reasons[name] = "EXPMA 为零，无法计算偏离率" if (
                    name.endswith("_deviation_pct") and values[name.split("_")[0]] == 0
                ) else "计算结果不是有限数值"
            values[name] = None if name in reasons else value
        return {**row, "sample_count": count, "values": values, "na_reasons": reasons}

    def calculate(self, rows):
        count = len(self.inputs)
        if len(rows) < count or rows[:count] != self.inputs:
            self.__init__()
            count = 0
        try:
            for row in rows[count:]:
                row = row.copy()
                self.results.append(self._append(row))
                self.inputs.append(row)
        except (ArithmeticError, ValueError):
            self.__init__()
            raise
        return [{**row, "values": row["values"].copy(), "na_reasons": row["na_reasons"].copy()}
                for row in self.results]


def _period(rows, reason, series=None):
    first_date = rows[0].get("first_trade_date", rows[0].get("trade_date")) if rows else None
    last_date = rows[-1].get("trade_date") if rows else None
    result = {
        "sample_count": len(rows),
        "start_date": first_date if type(first_date) is date else None,
        "end_date": last_date if type(last_date) is date else None,
        "reason": reason,
        "rows": [],
    }
    if reason is None:
        try:
            result["rows"] = (series or IndicatorSeries()).calculate(rows)
        except (ArithmeticError, ValueError) as exc:
            result["reason"] = f"指标计算失败（{type(exc).__name__}）"
    return result


def calculate_technical(rows, *, symbol, source, start, end, expected_dates=None, load_error=None,
                        series=None):
    """以同一窗口的前复权日K生成独立日线、周线指标。

    expected_dates 仅接收已经剔除停牌等无日K日期的预期证券日K日期。
    每根K的 values 中，None 对应报告 N/A，原因见该行 na_reasons；
    整个周期无法计算时，原因见该周期 reason。
    """
    result = {
        "symbol": symbol, "source": source, "adjust": "forward",
        "calculation_version": TECHNICAL_VERSION, "calculation_version_date": TECHNICAL_VERSION_DATE,
        "requested_start": start, "requested_end": end, "input_daily_count": len(rows),
        "calendar_verified": False,
        "excluded_weeks": [],
    }
    error = load_error
    if error is None and not rows:
        error = "所请求区间无前复权日K"
    if error is None:
        previous = None
        currency = rows[0].get("currency")
        for row in rows:
            day = row.get("trade_date")
            try:
                if type(day) is not date or not start <= day <= end:
                    raise DataError("交易日超出请求范围或日期无效")
                if previous is not None and day <= previous:
                    raise DataError("交易日重复或未按升序排列")
                bar = DailyPrice(**row)
                if (bar.symbol, bar.source, bar.adjust) != (symbol, source, "forward"):
                    raise DataError("证券、来源或前复权口径不一致")
                if not currency or bar.currency != currency:
                    raise DataError("币种缺失或不一致")
                if not isinstance(bar.updated_at, datetime) or bar.updated_at.utcoffset() is None:
                    raise DataError("日K入库时间无时区或无效")
            except (DataError, TypeError, AttributeError) as exc:
                detail = str(exc) if isinstance(exc, DataError) else "日K字段缺失或类型无效"
                error = f"日K异常（{day}）：{detail}"
                break
            previous = day
    if error is None and expected_dates is not None:
        expected = {day for day in expected_dates if start <= day <= end}
        observed = {row["trade_date"] for row in rows}
        if expected == observed:
            result["calendar_verified"] = True
        else:
            missing, unexpected = sorted(expected - observed), sorted(observed - expected)
            differences = [f"{label} {len(days)} 根（首日 {days[0]}）"
                           for label, days in (("缺少", missing), ("额外", unexpected)) if days]
            error = "日K与预期证券交易日不符：" + "，".join(differences)

    weekly, monthly = [], []
    result["excluded_months"] = []
    if error is None:
        weekly, result["excluded_weeks"] = _weekly(rows, start, end, result["calendar_verified"])
        monthly, result["excluded_months"] = _monthly(rows, start, end)
    series = series or {}
    result["daily"] = _period(rows, error, series.get("daily"))
    weekly_error = error or (None if weekly else "无可用于计算的完整窗口周线")
    if any(not isfinite(bar["volume"]) or not isfinite(bar["turnover"]) for bar in weekly):
        weekly_error = "周线聚合失败：成交量或成交额超出数值范围"
    result["weekly"] = _period(weekly, weekly_error, series.get("weekly"))
    monthly_error = error or (None if monthly else "无可用于计算的完整窗口月线")
    if any(not isfinite(bar["volume"]) or not isfinite(bar["turnover"]) for bar in monthly):
        monthly_error = "月线聚合失败：成交量或成交额超出数值范围"
    result["monthly"] = _period(monthly, monthly_error, series.get("monthly"))
    return result
