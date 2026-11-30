import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Literal

Adjustment = Literal["none", "forward", "backward"]
MARKET_TZ = timezone(timedelta(hours=8), "Asia/Shanghai")


class MarketError(Exception):
    """可直接返回给调用方的业务错误。"""


class ProviderError(MarketError):
    def __init__(self, message, *, code=None):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class MarketQueryResult:
    source: str
    endpoint: str
    params: dict
    fetched_at: datetime
    data: dict | list


class DataError(MarketError):
    pass


def stock_code(value: str) -> str:
    code = value.strip().upper() if isinstance(value, str) else ""
    if not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", code):
        raise DataError("股票代码须为六位数字加 .SH、.SZ 或 .BJ 后缀")
    return code


def iso_date(value: str) -> date:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise DataError("日期须为 YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise DataError("日期不存在") from None


def validate_window(start: date, end: date) -> None:
    if type(start) is not date or type(end) is not date or start > end:
        raise DataError("日期区间须有效且开始日期不晚于结束日期")


def validate_adjustment(adjust: Adjustment) -> None:
    if adjust not in ("none", "forward", "backward"):
        raise DataError("复权方式须为 none、forward 或 backward")


def number(value: object) -> float:
    if type(value) not in (int, float):
        raise DataError("行情数值须为有限数字")
    try:
        result = float(value)
    except OverflowError:
        raise DataError("行情数值超出范围") from None
    if not math.isfinite(result):
        raise DataError("行情数值须为有限数字")
    return result


def validate_prices(open_price, high, low, close, volume, turnover) -> None:
    open_price, high, low, close, volume, turnover = (
        number(value) for value in (open_price, high, low, close, volume, turnover)
    )
    if high < max(open_price, close, low) or low > min(open_price, close):
        raise DataError("行情高低价关系无效")
    if min(volume, turnover) < 0:
        raise DataError("成交量或成交额为负数")


@dataclass(frozen=True)
class StockInfo:
    symbol: str
    name: str
    source: str
    updated_at: datetime


@dataclass(frozen=True)
class DailyPrice:
    symbol: str
    trade_date: date
    trade_time: datetime
    adjust: Adjustment
    open: float
    high: float
    low: float
    close: float
    volume: float
    turnover: float
    currency: str
    source: str
    updated_at: datetime

    def __post_init__(self):
        if stock_code(self.symbol) != self.symbol:
            raise DataError("日K股票代码未规范化")
        if (self.trade_time.tzinfo is None
                or self.trade_date != self.trade_time.astimezone(MARKET_TZ).date()
                or self.trade_date.weekday() >= 5):
            raise DataError("日K交易日期与时间不一致或落在周末")
        validate_adjustment(self.adjust)
        validate_prices(self.open, self.high, self.low, self.close, self.volume, self.turnover)


@dataclass(frozen=True)
class Quote:
    symbol: str
    trade_time: datetime
    adjust: Adjustment
    last: float
    open: float
    high: float
    low: float
    previous_close: float
    change_pct: float
    volume: float
    turnover: float
    currency: str
    source: str
    updated_at: datetime

    def __post_init__(self):
        validate_prices(self.open, self.high, self.low, self.last, self.volume, self.turnover)
