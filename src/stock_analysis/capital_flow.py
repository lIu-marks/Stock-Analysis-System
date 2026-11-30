from datetime import datetime

from .models import MARKET_TZ, DataError, MarketQueryResult, number, stock_code, validate_window

ORDER_SIZES = ("super_large", "large", "medium", "small")


def capital_flow_rows(name: str, result: MarketQueryResult) -> list[tuple]:
    data = result.data
    params = result.params
    symbol = stock_code(params["thscode"])
    history = name == "capital-flow-history"
    try:
        if history:
            start, end = params["start"], params["end"]
            validate_window(start, end)
            interval = params["interval"]
            if interval not in ("1d", "1m") or data["thscode"] != symbol or data["interval"] != interval:
                raise DataError("同花顺资金流的股票代码或周期不符")
            points = data["item"]
            if not isinstance(points, list):
                raise DataError("同花顺历史资金流须为对象列表")
        else:
            interval = "snapshot"
            points = [data] if data["timestamp"] is not None else []

        rows = {}
        for point in points:
            time_ms = point["date_ms" if history else "timestamp"]
            if type(time_ms) is not int or time_ms <= 0:
                raise DataError("同花顺资金流时间戳无效")
            trade_time = datetime.fromtimestamp(time_ms / 1000, tz=MARKET_TZ)
            trade_date = trade_time.date()
            if history and not start <= trade_date <= end:
                raise DataError("同花顺资金流日期超出查询区间")
            for size in ORDER_SIZES:
                amounts = point[size]
                inflow = _amount(amounts["inflow_amount"])
                outflow = _amount(amounts["outflow_amount"])
                if history:
                    net = None if inflow is None or outflow is None else number(inflow - outflow)
                else:
                    net = _amount(amounts["net_amount"])
                row = (result.source, result.fetched_at, symbol, interval, trade_time, trade_date,
                       size, inflow, outflow, net)
                key = (trade_time, size)
                if key in rows and rows[key] != row:
                    raise DataError("同一时点存在互相冲突的资金流记录")
                rows[key] = row
        return list(rows.values())
    except (KeyError, TypeError, OverflowError, OSError, ValueError):
        raise DataError("同花顺资金流响应字段无效") from None


def _amount(value):
    return None if value is None else number(value)
