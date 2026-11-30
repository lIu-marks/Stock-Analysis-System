"""P2 研究数据，以供应商披露日和本地观测时点为界。"""

from collections import defaultdict
from datetime import datetime, timedelta

from .data_policy import FINANCIAL_DISPLAY_QUARTERS, FINANCIAL_HISTORY_QUARTERS, HOT_RANK_DAYS
from .models import MARKET_TZ, DataError, MarketError, stock_code
from .report_data import STATEMENTS, market_day, objects, validate_response


def _observation(record):
    return {key: record[key] for key in ("endpoint", "fetched_at")}


def _eligible_statements(records, symbol, cutoff):
    selected = {}
    for item in records:
        if item["params"].get("period") != "quarterly":
            continue
        for row in objects(item["data"]):
            if row.get("thscode") != symbol or row.get("report_date_ms") is None:
                continue
            period = market_day(row["period_end_ms"])
            disclosed = market_day(row["report_date_ms"])
            if period <= disclosed <= cutoff.date() and row["report_date_ms"] <= cutoff.timestamp() * 1000:
                selected.setdefault(period, {
                    **row, "period_end": period, "disclosed_on": disclosed, **_observation(item),
                })
    return selected


def _financial_period(report):
    return f"{report['fiscal_year']}-" + ("4" if report["fiscal_period"] == "FY" else report["fiscal_period"][-1])


def _latest_snapshot(records, symbol, cutoff, *, same_day=False):
    latest = None
    for record in records:
        stamp = record["data"].get("timestamp")
        if stamp is None or stamp > cutoff.timestamp() * 1000:
            continue
        day = market_day(stamp)
        if same_day and day != cutoff.date():
            continue
        rows = [row for row in objects(record["data"]) if row.get("thscode") == symbol]
        if not rows and not same_day:
            continue
        if latest is None or stamp > latest["market_timestamp_ms"]:
            latest = {**_observation(record), "market_date": day, "market_timestamp_ms": stamp,
                      "item": rows}
    return latest


def stock_research_data(service, symbol, *, as_of=None, refresh=False):
    symbol = stock_code(symbol)
    now = datetime.now(MARKET_TZ)
    if as_of is not None and (as_of.utcoffset() is None or as_of > now):
        raise DataError("研究截止时点须包含时区且不能晚于当前时间")
    if refresh and as_of is not None:
        raise DataError("历史时点查询只读取本地观测，请单独运行 --refresh")
    cutoff = (as_of or now).astimezone(MARKET_TZ)
    errors = {}

    def fetch(name, params):
        try:
            service.query(name, params)
        except MarketError as exc:
            errors[name] = str(exc)

    if refresh:
        for name in STATEMENTS:
            fetch(name, {"thscode": symbol, "period": "quarterly", "limit": FINANCIAL_HISTORY_QUARTERS})
        fetch("valuation", {"thscodes": symbol})
        fetch("stock-hot-rank", {"thscode": symbol, "start_date": cutoff.date() - timedelta(days=HOT_RANK_DAYS - 1),
                                 "end_date": cutoff.date()})
        fetch("stock-anomaly", {"thscodes": symbol})
        cutoff = datetime.now(MARKET_TZ)

    def load(names):
        grouped = defaultdict(list)
        with service.storage.connect() as con:
            rows = service.storage.security_query_history(con, service.source, names, symbol, cutoff)
        for row in rows:
            grouped[row["query_name"]].append(row)
        return grouped

    records = load((*STATEMENTS, "valuation", "stock-hot-rank", "stock-anomaly", "financial-indicators"))
    statements = {name: _eligible_statements(records[name], symbol, cutoff) for name in STATEMENTS}
    common = set.intersection(*(set(rows) for rows in statements.values()))
    report = _financial_period(statements[STATEMENTS[0]][max(common)]) if common else None
    if refresh and report:
        fetch("financial-indicators", {"thscode": symbol, "report": report})
        cutoff = datetime.now(MARKET_TZ)
        records["financial-indicators"] = load(("financial-indicators",))["financial-indicators"]

    indicators = None
    for record in records["financial-indicators"]:
        if record["params"].get("report") == report:
            validate_response("financial-indicators", record["data"], {"thscode": symbol, "report": report})
            indicators = {**_observation(record), **record["data"]}
            break

    hot_start = cutoff.date() - timedelta(days=HOT_RANK_DAYS - 1)
    hot = {}
    for record in records["stock-hot-rank"]:
        for row in objects(record["data"]):
            day = market_day(row["date_ms"])
            if row.get("thscode") == symbol and hot_start <= day <= cutoff.date():
                hot.setdefault(day, {**row, **_observation(record)})
    valuation = _latest_snapshot(records["valuation"], symbol, cutoff)
    anomaly = _latest_snapshot(records["stock-anomaly"], symbol, cutoff, same_day=True)
    reasons = {name: "截止时点缺少可验证披露日的财报" for name, rows in statements.items() if not rows}
    for name, available, reason in (
        ("valuation", valuation and valuation["item"], "没有可核验数据时点的估值快照"),
        ("financial-indicators", indicators, "缺少已披露的共同报告期或该期财务指标"),
        ("stock-hot-rank", hot, "热榜窗口没有可见记录"),
        ("stock-anomaly", anomaly, "目标日没有可见异动快照"),
    ):
        if not available:
            reasons[name] = reason
    return {
        "symbol": symbol, "source": service.source, "as_of": cutoff,
        "statements": {name: [rows[day] for day in sorted(rows, reverse=True)[:FINANCIAL_DISPLAY_QUARTERS]]
                       for name, rows in statements.items()},
        "statement_period_counts": {name: len(rows) for name, rows in statements.items()},
        "indicator_report": report, "financial_indicators": indicators, "valuation": valuation,
        "heat_window_start": hot_start, "hot_rank": [hot[day] for day in sorted(hot)], "anomaly": anomaly,
        "unavailable": reasons, "sync_errors": errors,
    }
