"""盘后研判使用的板块与辅助数据校验。"""

from datetime import datetime

from .models import MARKET_TZ, DataError, number, stock_code, validate_prices
from .queries import _index_code


SECTOR_TYPES = ("industry", "cn_concept", "region", "tszs")
STATEMENTS = ("income-statement", "balance-sheet", "cash-flow-statement")
VALUATION_FIELDS = ("pe_ttm", "pe_mrq", "pb_mrq", "ps_ttm", "pcf_ttm")


def market_day(milliseconds):
    if type(milliseconds) is not int or milliseconds <= 0:
        raise DataError("市场数据缺少有效的毫秒时间戳")
    try:
        return datetime.fromtimestamp(milliseconds / 1000, MARKET_TZ).date()
    except (OSError, OverflowError, ValueError):
        raise DataError("市场数据时间戳超出范围") from None


def objects(data, key="item"):
    rows = data.get(key) if isinstance(data, dict) else None
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise DataError(f"市场数据字段 {key} 须为对象列表")
    return rows


def validate_response(name, data, params):
    if name in STATEMENTS:
        for row in objects(data):
            if (row.get("thscode") != params["thscode"] or row.get("period") != params["period"]
                    or type(row.get("fiscal_year")) is not int
                    or row.get("fiscal_period") not in ("FY", "Q1", "Q2", "Q3", "Q4")
                    or row.get("currency") != "CNY"):
                raise DataError("财报证券、报告期或币种异常")
            period_end = market_day(row.get("period_end_ms"))
            if row.get("report_date_ms") is not None and market_day(row["report_date_ms"]) < period_end:
                raise DataError("财报披露日期早于报告期")
    elif name == "financial-indicators":
        if (not isinstance(data, dict) or data.get("thscode") != params["thscode"]
                or data.get("report") != params["report"]):
            raise DataError("财务指标证券或报告期不符")
        for group in objects(data, "abilities"):
            if not group.get("ability"):
                raise DataError("财务指标缺少类别")
            for item in objects(group, "indicators"):
                if not item.get("index_id") or item.get("value") is not None and not isinstance(item["value"], str):
                    raise DataError("财务指标标识或原始值不符")
    elif name in ("valuation", "stock-anomaly", "stock-hot-rank"):
        rows = objects(data)
        if data.get("timestamp") is not None or name != "valuation":
            market_day(data.get("timestamp"))
        expected = ({params["thscode"]} if name == "stock-hot-rank" else set(params["thscodes"].split(",")))
        days = set()
        seen = set()
        for row in rows:
            code = stock_code(row.get("thscode"))
            if code not in expected:
                raise DataError("估值、热榜或异动标的与请求不符")
            if name == "valuation":
                if code in seen or any(field not in row for field in VALUATION_FIELDS):
                    raise DataError("估值响应存在重复标的或字段缺失")
                seen.add(code)
                for field in VALUATION_FIELDS:
                    if row[field] is not None:
                        number(row[field])
            elif name == "stock-hot-rank":
                day = market_day(row.get("date_ms"))
                rank = row.get("rank")
                if (not params["start_date"] <= day <= params["end_date"] or day in days
                        or row.get("date") != day.isoformat() or type(rank) is not int or rank < 1):
                    raise DataError("热榜日期或排名无效")
                days.add(day)
    elif name == "index-daily":
        if not isinstance(data, dict) or data.get("thscode", params["thscode"]) != params["thscode"]:
            raise DataError("指数行情标的与请求不一致")
        if data.get("interval", "1d") != "1d" or data.get("adjust") is not None:
            raise DataError("指数行情周期或口径不一致")
        days = set()
        for row in objects(data):
            day = market_day(row.get("date_ms"))
            if not params["start"] <= day <= params["end"] or day in days or day.weekday() >= 5:
                raise DataError("指数历史行情日期异常")
            days.add(day)
            validate_prices(*(row.get(field) for field in
                              ("open_price", "high_price", "low_price", "close_price", "volume", "turnover")))
    elif name == "stock-sectors":
        seen = set()
        for row in objects(data):
            code = stock_code(row.get("thscode"))
            if code in seen or code != params["thscode"]:
                raise DataError("个股板块关系标的与请求不一致")
            seen.add(code)
            for index in objects(row, "index_list"):
                _index_code(index.get("thscode", ""))
                if index.get("type") not in SECTOR_TYPES or not index.get("name"):
                    raise DataError("板块关系缺少类别或名称")
        if not seen:
            raise DataError("板块关系缺少目标证券分组")
    elif name in ("sectors", "sector-members", "stock-directory"):
        market_day(data.get("timestamp") if isinstance(data, dict) else None)
        for row in objects(data):
            if name == "sectors":
                _index_code(row.get("thscode", ""))
            else:
                stock_code(row.get("thscode"))
            if not isinstance(row.get("name"), str) or not row["name"].strip():
                raise DataError("目录或成分数据缺少名称")
    elif name == "stock-news":
        for row in objects(data, "items"):
            if not isinstance(row.get("id"), str) or not row.get("title"):
                raise DataError("新闻缺少标识或标题")
            if row.get("publish_time_ms") is not None:
                market_day(row["publish_time_ms"])
    elif name in ("auction", "limit-up-pool", "limit-down-pool", "limit-break-pool"):
        market_day(data.get("timestamp") if isinstance(data, dict) else None)
        rows = objects(data)
        if name == "auction":
            expected = set(params["thscodes"].split(","))
            if any(row.get("thscode") not in expected for row in rows):
                raise DataError("竞价响应标的与请求不一致")
    elif name in ("dragon-tiger", "limit-up-stats"):
        if not isinstance(data, dict):
            raise DataError("榜单响应须为对象")
        day = params.get("date")
        if day and str(data.get("trade_date")) not in (day.isoformat(), day.strftime("%Y%m%d")):
            raise DataError("榜单交易日与请求不一致")
        if name == "dragon-tiger":
            objects(data, "stock_items")
    elif name == "notice-detail":
        if not isinstance(data, dict) or str(data.get("seq")) != str(params["seq"]):
            raise DataError("公告序号与请求不一致")
