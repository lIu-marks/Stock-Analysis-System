"""固定版本的同花顺官方 SDK 适配器。"""

import json
import os
import sys
from datetime import date, datetime, time, timezone
from functools import cache
from importlib.metadata import version
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

from ..models import (
    MARKET_TZ, Adjustment, DailyPrice, DataError, ProviderError, Quote, StockInfo,
    MarketQueryResult, number, stock_code, validate_adjustment, validate_window,
)
from ..queries import QUERIES

SDK_COMMIT = "130b1e6b983864d8fea358ceb1a9019280937ad7"
SDK_ROOT = Path(__file__).resolve().parents[3] / ".sdk-source" / f"Financial-API-{SDK_COMMIT}"


@cache
def _load_sdk():
    # 官方安装包只打包 marketdb，远程 client 从同一提交的源码载入。
    path = SDK_ROOT / "python/toolkit/fuyao/scripts/fuyao_client.py"
    name = "_stock_analysis_official_fuyao"
    try:
        sdk_version = version("marketdb")
        spec = spec_from_file_location(name, path)
        module = module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module, sdk_version
    except (ImportError, OSError):
        sys.modules.pop(name, None)
        raise ProviderError("无法载入固定版本的同花顺 SDK，请按 README 安装") from None


def _timestamp(value: object) -> datetime:
    if type(value) is not int or value <= 0:
        raise DataError("同花顺返回的毫秒时间戳无效")
    return datetime.fromtimestamp(value / 1000, tz=MARKET_TZ)


def _milliseconds(day: date, end_of_day: bool = False) -> int:
    clock = time(23, 59, 59, 999000) if end_of_day else time.min
    return int(datetime.combine(day, clock, MARKET_TZ).timestamp() * 1000)


def _rows(items: object) -> list[dict]:
    if not isinstance(items, list) or any(not isinstance(row, dict) for row in items):
        raise DataError("同花顺响应的 item 须为对象列表")
    return items


class HiThinkProvider:
    source = "hithink"

    def query(self, name: str, params: dict) -> MarketQueryResult:
        if name not in QUERIES:
            raise DataError("未知数据查询")
        label, endpoint, _ = QUERIES[name]
        request = params.copy()
        if "start" in request:
            start, end = request["start"], request["end"]
            validate_window(start, end)
            if end > datetime.now(MARKET_TZ).date():
                raise DataError("结束日期不能晚于北京时间今天")
            request["start"] = _milliseconds(start)
            request["end"] = _milliseconds(end, end_of_day=True)
        for key, value in request.items():
            if type(value) is date:
                request[key] = _milliseconds(value) if key == "date_ms" else value.isoformat()
        if request.get("standard_start_time", "") > request.get("standard_end_time", "9999"):
            raise DataError("事件检索开始日期不能晚于结束日期")
        data = self._request(label, "_get", endpoint, request)
        if not isinstance(data, (dict, list)):
            raise DataError(f"同花顺{label}返回无效的数据结构")
        try:
            json.dumps(data, allow_nan=False)
        except (ValueError, TypeError):
            raise DataError(f"同花顺{label}返回非标准 JSON 数据") from None
        return MarketQueryResult(self.source, endpoint, params, datetime.now(timezone.utc), data)

    def sdk_status(self) -> dict:
        _, sdk_version = _load_sdk()
        return {"version": sdk_version, "commit": SDK_COMMIT}

    def _request(self, operation: str, function: str, *args, **kwargs):
        if not os.getenv("HITHINK_FINANCE_API_KEY", "").strip():
            raise ProviderError("未设置环境变量 HITHINK_FINANCE_API_KEY")
        sdk, _ = _load_sdk()
        try:
            return getattr(sdk, function)(*args, **kwargs)
        except sdk.FuyaoApiError as exc:
            code = exc.code if type(exc.code) is int else "未知"
            raise ProviderError(f"同花顺{operation}失败（业务码 {code}）") from None
        except Exception as exc:
            # SDK / HTTP 异常可能携带上游原文，统一返回脱敏信息。
            raise ProviderError(f"同花顺{operation}失败（{type(exc).__name__}）") from None

    def search_symbol(self, query: str, limit: int = 10) -> list[StockInfo]:
        query = query.strip()
        if not query or not 1 <= limit <= 50:
            raise DataError("搜索词不能为空，结果上限为 1 至 50")
        rows = _rows(self._request(
            "股票检索", "tickers_search", query, limit=limit,
            asset_type="a-share", use_cache=False, remote=True,
        ))
        updated_at = datetime.now(timezone.utc)
        try:
            result = {}
            for row in rows:
                symbol = stock_code(row["thscode"])
                name = row["name"]
                if not isinstance(name, str) or not name.strip():
                    raise DataError("同花顺返回的股票名称无效")
                result[symbol] = StockInfo(symbol, name, self.source, updated_at)
            return list(result.values())
        except (KeyError, AttributeError, TypeError):
            raise DataError("同花顺股票检索字段无效") from None

    def get_quote(self, symbol: str) -> Quote:
        symbol = stock_code(symbol)
        # 公共包装器会丢弃 data.timestamp，使用 SDK 的鉴权传输层保留它。
        data = self._request(
            "行情快照", "_get", "/api/a-share/prices/snapshot", {"thscodes": symbol}
        )
        try:
            rows = _rows(data["item"])
            if len(rows) != 1 or rows[0]["thscode"] != symbol:
                raise DataError(f"同花顺没有返回 {symbol} 的有效行情快照")
            row = rows[0]
            return Quote(
                symbol, _timestamp(data["timestamp"]), "none",
                number(row["last_price"]), number(row["open_price"]),
                number(row["high_price"]), number(row["low_price"]),
                number(row["prev_price"]), number(row["price_change_ratio_pct"]),
                number(row["volume"]), number(row["turnover"]),
                "CNY", self.source, datetime.now(timezone.utc),
            )
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            raise DataError("同花顺行情快照字段无效") from None

    def get_daily(
        self, symbol: str, start: date, end: date, adjust: Adjustment
    ) -> list[DailyPrice]:
        symbol = stock_code(symbol)
        validate_window(start, end)
        validate_adjustment(adjust)
        # 单标的批量接口校验响应结构，并区分合法空组与缺少目标标的。
        data = self._request(
            "历史日K", "prices_historical_batch", [symbol],
            _milliseconds(start), _milliseconds(end, end_of_day=True),
            interval="1d", adjust=adjust,
        )
        updated_at = datetime.now(timezone.utc)
        try:
            groups = _rows(data["item"])
            if (data["interval"] != "1d" or data["adjust"] != adjust
                    or len(groups) != 1 or groups[0]["thscode"] != symbol):
                raise DataError("同花顺历史日K的标的、周期或复权口径不符")
            result = {}
            for row in _rows(groups[0]["item"]):
                trade_time = _timestamp(row["date_ms"])
                day = trade_time.date()
                if not start <= day <= end:
                    raise DataError("同花顺返回了请求区间外的日K")
                bar = DailyPrice(
                    symbol, day, trade_time, adjust, number(row["open_price"]),
                    number(row["high_price"]), number(row["low_price"]),
                    number(row["close_price"]), number(row["volume"]),
                    number(row["turnover"]), "CNY", self.source, updated_at,
                )
                if day in result and result[day] != bar:
                    raise DataError("同一交易日存在互相冲突的日K")
                result[day] = bar
            return [result[day] for day in sorted(result)]
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            raise DataError("同花顺历史日K字段无效") from None

    def get_trade_calendar(self, start: date, end: date) -> list[date]:
        validate_window(start, end)
        # 此 SDK 提交的公共 calendar_trading_days() 不接受日期参数。
        data = self._request(
            "交易日历", "_get", "/api/a-share/calendar/trading-days",
            {"start_date": start.strftime("%Y%m%d"), "end_date": end.strftime("%Y%m%d")},
        )
        try:
            days = set()
            for row in _rows(data["item"]):
                day = _timestamp(row["date_ms"]).date()
                if (row["date"] != day.strftime("%Y%m%d")
                        or not start <= day <= end or day.weekday() >= 5):
                    raise DataError("同花顺交易日历返回了不一致或超范围的日期")
                days.add(day)
            return sorted(days)
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            raise DataError("同花顺交易日历字段无效") from None
