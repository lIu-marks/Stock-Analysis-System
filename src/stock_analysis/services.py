from dataclasses import astuple
from datetime import date, datetime, time, timedelta, timezone
import json
from hashlib import sha256
from threading import Lock
from uuid import uuid4

import duckdb

from .capital_flow import capital_flow_rows
from .data_policy import (
    DAILY_ANALYSIS_BARS, DAILY_INDICATOR_BARS, EXPMA120_WARMUP_BARS, INITIAL_DAILY_YEARS,
    MONTHLY_ANALYSIS_BARS, RECENT_REVISION_DAYS, REVISION_RECHECK_HOURS, WEEKLY_ANALYSIS_BARS, WEEKLY_INDICATOR_BARS,
    request_ranges, years_before,
)
from .indicators import IndicatorSeries, calculate, calculate_technical
from .key_levels import LevelConfig, generate_trade_plan
from .moneyflow import MoneyFlowService
from .models import (
    MARKET_TZ, Adjustment, DailyPrice, DataError, MarketError, ProviderError, stock_code,
    validate_adjustment, validate_window,
)
from .providers import MarketDataProvider
from .queries import _index_code, query_defaults
from .report_data import market_day, objects, validate_response
from .storage import DAILY_FIELDS, MarketStorage, _query_json


def _request_windows(days, needed):
    first = last = None
    for day in days:
        if day in needed:
            first = first or day
            last = day
        elif first is not None:
            yield first, last
            first = None
    if first is not None:
        yield first, last


class MarketService:
    def __init__(self, storage: MarketStorage, provider: MarketDataProvider | None = None,
                 source: str = "hithink"):
        self.storage = storage
        self.provider = provider
        self.source = provider.source if provider is not None else source
        self._indicator_key = None
        self._indicator_series = {}
        self._indicator_lock = Lock()

    def _remote(self) -> MarketDataProvider:
        if self.provider is None:
            raise MarketError("当前服务没有配置远程数据源")
        return self.provider

    def search(self, query: str, limit: int = 10):
        stocks = self._remote().search_symbol(query, limit)
        with self.storage.connect() as con, self.storage.transaction(con):
            self.storage.save_stocks(con, stocks)
        if not stocks:
            return []
        with self.storage.connect() as con:
            rows = self.storage.rows(con, """
                SELECT * FROM stock_info WHERE source=? AND symbol IN (SELECT unnest(?))
            """, (self.source, [stock.symbol for stock in stocks]))
        by_symbol = {row["symbol"]: row for row in rows}
        if any(stock.symbol not in by_symbol for stock in stocks):
            raise DataError("证券资料提交后回读不完整")
        return [by_symbol[stock.symbol] for stock in stocks]

    def quote(self, symbol: str):
        quote = self._remote().get_quote(stock_code(symbol))
        with self.storage.connect() as con, self.storage.transaction(con):
            self.storage.save_quote(con, quote)
        with self.storage.connect() as con:
            rows = self.storage.rows(con, """
                SELECT * FROM quote_snapshot WHERE symbol=? AND trade_time=? AND source=?
            """, (quote.symbol, quote.trade_time, quote.source))
        if len(rows) != 1:
            raise DataError("行情快照提交后回读不完整")
        return rows[0]

    def query(self, name: str, params: dict):
        params = query_defaults(name, params)
        result = self._remote().query(name, params)
        if result.source != self.source or result.params != params:
            raise DataError("查询响应的来源或请求参数不一致")
        validate_response(name, result.data, params)
        rows = capital_flow_rows(name, result) if name in ("capital-flow", "capital-flow-history") else []
        with self.storage.connect() as con, self.storage.transaction(con):
            self.storage.save_query(con, name, result)
            self.storage.save_capital_flow(con, rows)
        with self.storage.connect() as con:
            stored = self.storage.query_result(con, name, self.source, params, fetched_at=result.fetched_at)
        if stored is None:
            raise DataError("接口响应提交后回读失败")
        return stored

    def local_query(self, name: str, params: dict, *, as_of=None):
        with self.storage.connect() as con:
            result = self.storage.query_result(con, name, self.source, query_defaults(name, params), as_of=as_of)
        if result is None:
            raise DataError("本地没有相同参数的接口查询记录")
        return result

    def sector_member_history(self, sector, as_of):
        sector = _index_code(sector)
        if as_of.utcoffset() is None:
            raise DataError("成分历史截止时点须包含时区")
        with self.storage.connect() as con:
            snapshots = self.storage.query_history(con, "sector-members", self.source,
                                                   {"thscode": sector}, as_of)
        history = []
        previous = None
        for snapshot in snapshots:
            codes = {row["thscode"] for row in objects(snapshot["data"])}
            history.append({
                "fetched_at": snapshot["fetched_at"], "endpoint": snapshot["endpoint"],
                "market_timestamp_ms": snapshot["data"]["timestamp"], "member_count": len(codes),
                "added_since_previous": sorted(codes - previous) if previous is not None else None,
                "removed_since_previous": sorted(previous - codes) if previous is not None else None,
            })
            previous = codes
        return {"sector": sector, "source": self.source, "observations": history}

    def _sector_prices(self, code, start, end, required, refresh):
        with self.storage.connect() as con:
            windows = self.storage.index_query_windows(con, self.source, code, start, end)
        prices = {}
        for window in windows:
            for row in objects(json.loads(window["data"])):
                day = market_day(row["date_ms"])
                if start <= day <= end:
                    prices.setdefault(day, (row["close_price"], window["fetched_at"]))
        if refresh and (missing := required - prices.keys()):
            for lower, upper in _request_windows(sorted(required), missing):
                record = self.query("index-daily", {"thscode": code, "start": lower, "end": upper})
                for row in objects(record["data"]):
                    prices[market_day(row["date_ms"])] = (row["close_price"], record["fetched_at"])
        return prices

    def stock_sector_performance(self, symbol, start, end, sectors=(), *, refresh=False):
        """按共同交易日计算个股及板块收益，保留关系的实测日期。"""
        symbol = stock_code(symbol)
        validate_window(start, end)
        cutoff = datetime.combine(end, time.max, MARKET_TZ)
        requested = list(dict.fromkeys(_index_code(code) for code in sectors))
        relation_params = {"thscode": symbol}
        try:
            relation = self.local_query("stock-sectors", relation_params, as_of=cutoff)
        except DataError:
            if not refresh or end != datetime.now(MARKET_TZ).date():
                raise
            relation = self.query("stock-sectors", relation_params)
        if (refresh and end == datetime.now(MARKET_TZ).date()
                and relation["fetched_at"].astimezone(MARKET_TZ).date() < end):
            relation = self.query("stock-sectors", relation_params)
        validate_response("stock-sectors", relation["data"], relation_params)
        mapping = {row["thscode"]: row for row in objects(objects(relation["data"])[0], "index_list")}
        selected = requested or [code for code, row in mapping.items() if row["type"] == "industry"]
        if any(code not in mapping for code in selected):
            raise DataError("所选板块缺少该股的关系证据")
        stock = {row["trade_date"]: row["close"] for row in self.daily(symbol, start, end, "forward")}
        outputs = []
        for code in selected:
            try:
                index = self._sector_prices(code, start, end, set(stock), refresh)
                dates = sorted(stock.keys() & index.keys())
                if len(dates) < 2 or dates[-1] != end or dates[0] != min(stock, default=None):
                    raise DataError("个股与板块缺少共同区间端点或目标日行情")
                first, last = dates[0], dates[-1]
                first_close, first_fetch = index[first]
                last_close, last_fetch = index[last]
                if min(stock[first], first_close, last_close) <= 0:
                    raise DataError("区间基准价格无效")
                stock_pct = (stock[last] / stock[first] - 1) * 100
                sector_pct = (last_close / first_close - 1) * 100
                outputs.append({**mapping[code], "start_trade_date": first, "end_trade_date": last,
                                "stock_return_pct": stock_pct, "sector_return_pct": sector_pct,
                                "relative_pp": stock_pct - sector_pct, "common_bars": len(dates),
                                "missing_common_dates": sorted(stock.keys() - index.keys()),
                                "index_endpoint_fetched_at": [first_fetch, last_fetch], "reason": None})
            except MarketError as exc:
                outputs.append({**mapping[code], "reason": str(exc)})
        return {"symbol": symbol, "source": self.source, "stock_adjust": "forward",
                "membership_fetched_at": relation["fetched_at"],
                "membership_observed_on_target_day": relation["fetched_at"].astimezone(MARKET_TZ).date() == end,
                "membership_is_snapshot": True, "relationships": list(mapping.values()), "performance": outputs}

    def stock_report_data(self, symbol, start, end, *, sectors=(), notice_seqs=(), refresh=False, plan_as_of=None):
        """获取盘后报告的已落库数据与缺项原因。"""
        symbol = stock_code(symbol)
        validate_window(start, end)
        today = datetime.now(MARKET_TZ).date()
        if end > today:
            raise DataError("盘后取数日期不能晚于北京时间今天")
        daily = self._daily(symbol, start, end, "none", lookback=1)
        window = [row for row in daily if row["trade_date"] >= start]
        with self.storage.connect() as con:
            identity = self.storage.rows(con, "SELECT * FROM stock_info WHERE symbol=? AND source=?",
                                         (symbol, self.source))
        if not identity or not window or window[-1]["trade_date"] != end:
            return {"symbol": symbol, "date": end, "source": self.source, "data_quality": "D",
                    "reason": "证券资料或目标交易日日K缺失"}
        technical = self.technical_indicators(symbol, start, end, warmup=True)
        for series in ("daily", "weekly", "monthly"):
            technical[series]["rows"] = technical[series]["rows"][-2:]
        try:
            board = self.stock_sector_performance(symbol, start, end, sectors, refresh=refresh)
        except MarketError as exc:
            board = {"reason": str(exc)}

        jobs = {
            "auction": {"thscodes": symbol, "stage": "final"},
            "dragon-tiger": {"date": end, "board_type": "all"},
            "limit-up-stats": {"date": end},
            "limit-up-pool": {"date_ms": end, "page": 1, "size": 200},
            "limit-down-pool": {"date_ms": end, "page": 1, "size": 200},
            "limit-break-pool": {"date_ms": end, "page": 1, "size": 200},
            "stock-news": {"thscode": symbol, "offset": "first"},
        }
        modules = {}
        for name, params in jobs.items():
            try:
                fetch = refresh and (name not in ("auction", "stock-news") or end == today)
                as_of = datetime.combine(end, time.max, MARKET_TZ) if name == "auction" else None
                record = self.query(name, params) if fetch else self.local_query(name, params, as_of=as_of)
                data = record["data"]
                if name == "auction" and (market_day(data["timestamp"]) != end or data["data_status"] != "final"):
                    raise DataError("竞价数据的日期或发布状态不符")
                if name == "dragon-tiger":
                    record["data"] = {**data, "stock_items": [
                        row for row in objects(data, "stock_items") if row.get("thscode") == symbol
                    ]}
                if name in ("limit-up-pool", "limit-down-pool", "limit-break-pool"):
                    record["data"] = {**data, "item": [
                        row for row in objects(data) if row.get("thscode") == symbol
                    ]}
                if name == "stock-news":
                    record["data"] = {**data, "items": [
                        row for row in objects(data, "items")
                        if row.get("publish_time_ms") and start <= market_day(row["publish_time_ms"]) <= end
                    ]}
                modules[name] = record
            except MarketError as exc:
                modules[name] = {"reason": str(exc)}
        notices = []
        for seq in dict.fromkeys(notice_seqs):
            try:
                params = {"seq": seq}
                record = self.query("notice-detail", params) if refresh else self.local_query("notice-detail", params)
                notices.append({"seq": seq, "record": record})
            except MarketError as exc:
                notices.append({"seq": seq, "reason": str(exc)})
        previous = daily[-2] if len(daily) >= 2 else None
        technical_rows = technical["daily"]["rows"]
        technical_ready = technical_rows and technical_rows[-1]["trade_date"] == end
        try:
            moneyflow = MoneyFlowService(self).query("stock", symbol, "eastmoney", "daily",
                                                    min(start, end - timedelta(days=120)), end)
        except DataError as exc:
            moneyflow = {"reason": str(exc)}
        if not moneyflow.get("rows"):
            moneyflow["reason"] = moneyflow.get("reason", "缺少通过独立资金流验证的正式数据")
        try:
            key_levels = self.trade_plan(symbol,end,as_of=plan_as_of)
        except DataError as exc:
            key_levels = {"data_quality":"D","reason":str(exc)}
        return {"symbol": symbol, "date": end, "source": self.source,
                "data_quality": "B" if previous and technical_ready else "C",
                "identity": identity[0], "daily_sample_count": len(window), "first_trade_date": window[0]["trade_date"],
                "current": window[-1], "previous": previous, "technical": technical, "sectors": board,
                "modules": modules, "notices": notices, "moneyflow": moneyflow, "key_levels": key_levels,
                "notice_scope": "已指定序号的结构化解读" if notices else "缺少已知公告序号",
                "coverage_notes": ["涨跌停股票池与新闻仅采集首屏", "资金流仅回读通过独立验证的指定来源数据"],
                }

    def capital_flow(self, symbol: str, start: date, end: date, interval: str = "1d"):
        symbol = stock_code(symbol)
        validate_window(start, end)
        if interval not in ("1d", "1m", "snapshot"):
            raise DataError("资金流周期须为 1d、1m 或 snapshot")
        with self.storage.connect() as con:
            return self.storage.rows(con, """
                SELECT * FROM capital_flow_points WHERE source = ? AND symbol = ? AND interval = ?
                    AND trade_date BETWEEN ? AND ? ORDER BY trade_time, order_size
            """, (self.source, symbol, interval, start, end))

    def sync(self, symbol: str, start: date, end: date, adjust: Adjustment = "none",
             refresh: bool = False):
        symbol = stock_code(symbol)
        validate_window(start, end)
        validate_adjustment(adjust)
        with self.storage.connect(require_v1=True):
            pass
        market_now = datetime.now(MARKET_TZ)
        today = market_now.date()
        if end > today:
            raise DataError("同步结束日期不能晚于北京时间今天")
        started = datetime.now(timezone.utc)
        run_id = uuid4()
        base = (run_id, symbol, self.source, adjust, start, end, started)
        latest_eligible = today if market_now.time() >= time(15) else today - timedelta(days=1)
        effective_end = min(end, latest_eligible)

        windows, no_bars, written, count = [], set(), 0, 0
        expected, available, bars, calendar_updates, zero_days, unpublished = set(), {}, {}, [], set(), set()
        effective_start = start
        events = previous_event = None
        committed = False
        stage = "planning"
        try:
            if start <= effective_end:
                with self.storage.connect() as con:
                    latest_run = self._latest_run(con, symbol, adjust)
                    lifecycle = con.execute("""
                        SELECT list_date FROM security_lifecycle WHERE symbol=? AND source=?
                    """, (symbol, self.source)).fetchone()
                    if lifecycle and lifecycle[0]:
                        effective_start = max(start, lifecycle[0])
                    earliest, latest = self.storage.bounds(con, symbol, self.source, adjust)
                    previous_event = con.execute("""
                        SELECT events, observed_at FROM corporate_action_versions WHERE symbol=? AND source=? AND adjust=?
                        ORDER BY observed_at DESC LIMIT 1
                    """, (symbol, self.source, adjust)).fetchone()
                    raw_revision = adjust != "none" and earliest is not None and con.execute("""
                        SELECT EXISTS (
                            SELECT trade_date FROM daily_price_versions
                            WHERE symbol=? AND source=? AND adjust='none'
                                AND trade_date BETWEEN ? AND ?
                            GROUP BY trade_date HAVING count(*) > 1 AND max(visible_at) > coalesce(
                                (SELECT max(finished_at) FROM sync_records
                                 WHERE symbol=? AND source=? AND adjust=? AND status IN ('ok','partial')),
                                TIMESTAMPTZ '1970-01-01 00:00:00+00'
                            )
                        )
                    """, (symbol, self.source, earliest, latest, symbol, self.source, adjust)).fetchone()[0]
                actions = getattr(type(self.provider), "get_corporate_actions", None)
                if adjust != "none" and actions and (
                    refresh or previous_event is None or
                    (effective_end >= today - timedelta(days=RECENT_REVISION_DAYS)
                     and previous_event[1].astimezone(MARKET_TZ).date() < today)
                ):
                    stage = "corporate_actions"
                    events = _query_json(actions(self.provider, symbol))
                changed_actions = events is not None and (previous_event is None or events != previous_event[0])
                if previous_event and previous_event[0] != "[]" and events == "[]":
                    raise DataError("公司行动全量响应意外为空")
                first, last = effective_start, effective_end
                refresh_window = refresh or changed_actions or raw_revision
                if adjust != "none" and earliest is not None and refresh_window:
                    first, last = min(first, earliest), min(max(last, latest), latest_eligible)
                if first <= last:
                    stage = "calendar"
                    with self.storage.connect() as con:
                        days = self.storage.trading_days(con, self.source, first, last)
                        gaps = self.storage.calendar_gaps(con, self.source, first, last)
                        available = {row["trade_date"]: row for row in
                                     self.storage.daily(con, symbol, self.source, adjust, first, last)}
                        checked = dict(con.execute("""
                            SELECT trade_date, checked_at FROM daily_verifications
                            WHERE symbol=? AND source=? AND adjust=? AND trade_date BETWEEN ? AND ?
                        """, (symbol, self.source, adjust, first, last)).fetchall())
                    for gap_start, gap_end in gaps:
                        for lower, upper in request_ranges(gap_start, gap_end):
                            found = sorted(set(self._remote().get_trade_calendar(lower, upper)))
                            if any(not lower <= day <= upper or day.weekday() >= 5 for day in found):
                                raise DataError("数据源交易日历含有无效日期")
                            if (upper - lower).days >= 14 and (
                                not found or (found[0] - lower).days >= 14 or (upper - found[-1]).days >= 14
                            ):
                                raise DataError("交易日历边界覆盖不足")
                            days.extend(found)
                            calendar_updates.append((lower, upper, found))
                    expected = set(days)
                    days = sorted(expected)
                    if set(available) - expected:
                        raise DataError("交易日历遗漏了已有日K")
                    needed = expected if refresh_window else expected - available.keys()
                    age_limit = market_now - timedelta(days=RECENT_REVISION_DAYS)
                    recheck_before = market_now - timedelta(hours=REVISION_RECHECK_HOURS)
                    if not refresh_window:
                        needed |= {day for day, row in available.items()
                                   if day >= age_limit.date() and
                                   checked.get(day, row["updated_at"]) < recheck_before}
                    windows = [interval for lower, upper in _request_windows(days, needed)
                               for interval in request_ranges(lower, upper)]
                    stage = "daily_request"
                    for lower, upper in windows:
                        try:
                            returned = self._remote().get_daily(symbol, lower, upper, adjust)
                        except ProviderError as exc:
                            if exc.code != 3002 or lower != today or upper != today:
                                raise
                            unpublished.add(today)
                            continue
                        for bar in returned:
                            day = bar.trade_date
                            if ((bar.symbol, bar.source, bar.adjust, bar.currency) !=
                                (symbol, self.source, adjust, "CNY")
                                or not lower <= day <= upper or day not in needed):
                                raise DataError("日K标的、来源、复权、单位或日期不符")
                            if bar.updated_at.utcoffset() is None:
                                raise DataError("日K获取时点缺少时区")
                            if day in available and bar.updated_at < available[day]["updated_at"]:
                                raise DataError("日K响应早于本地已确认版本")
                            if bar.volume == 0 and bar.turnover == 0:
                                zero_days.add(day)
                                continue
                            if day in bars and bars[day] != bar:
                                raise DataError("同一交易日存在互相冲突的日K")
                            bars[day] = bar
                    if (needed - bars.keys()).intersection(available):
                        raise DataError("刷新结果遗漏已有日K")
                    no_bars = expected - (available.keys() | bars.keys())
                stage = "stage_write"
                ordered = [bars[day] for day in sorted(bars)]
                if ordered:
                    with self.storage.connect() as con, self.storage.transaction(con):
                        self.storage.stage_daily(con, run_id, ordered)
                    stage = "stage_readback"
                    with self.storage.connect() as con:
                        staged = self.storage.read_staged_daily(con, run_id)
                    if staged != [astuple(bar) for bar in ordered]:
                        raise DataError("暂存日K提交后回读不一致")
                stage = "write"
                published_at = datetime.now(timezone.utc)
                with self.storage.connect() as con, self.storage.transaction(con):
                    if self._latest_run(con, symbol, adjust) != latest_run:
                        raise DataError("同步基准已改变，请重新读取后重试")
                    con.execute("INSERT OR REPLACE INTO daily_publish_heads VALUES (?,?,?,?)",
                                (symbol, self.source, adjust, run_id))
                    for lower, upper, found in calendar_updates:
                        self.storage.save_trading_days(con, self.source, found, published_at)
                        con.execute("INSERT OR REPLACE INTO calendar_coverage VALUES (?,?,?,?)",
                                    (self.source, lower, upper, published_at))
                    written = self.storage.save_daily(con, ordered, published_at)
                    if bars:
                        con.executemany("INSERT OR REPLACE INTO daily_verifications VALUES (?,?,?,?,?)",
                                        [(symbol, self.source, adjust, day, published_at) for day in bars])
                    if events is not None:
                        con.execute("INSERT INTO corporate_action_versions VALUES (?,?,?,?,?)",
                                    (symbol, self.source, adjust, published_at, events))
                    target = sorted(day for day in expected - no_bars if start <= day <= effective_end)
                    count = len(target)
                    con.execute("INSERT INTO data_coverage VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                                (run_id, symbol, self.source, adjust, start, effective_end,
                                 target[0] if target else None, target[-1] if target else None,
                                 count, sorted(day for day in no_bars if start <= day <= effective_end), True))
                    self.storage.save_sync(con, (*base, published_at, "committed", written, sorted(no_bars), None))
                    con.execute("DELETE FROM staged_daily WHERE run_id=?", (run_id,))
                committed = True
                stage = "readback"
                with self.storage.connect() as con:
                    observed = self.storage.daily(con, symbol, self.source, adjust, start, effective_end)
                    if [row["trade_date"] for row in observed] != target:
                        raise DataError("日K提交后日期回读不一致")
                    if bars:
                        readback = self.storage.daily_as_of(
                            con, symbol, self.source, adjust, min(bars), max(bars), published_at,
                        )
                        by_date = {row["trade_date"]: tuple(row[field] for field in DAILY_FIELDS[:-1])
                                   for row in readback}
                        if any(by_date.get(day) != astuple(bar)[:-1] for day, bar in bars.items()):
                            raise DataError("日K提交后内容回读不一致")
                with self.storage.connect() as con:
                    con.execute("UPDATE sync_records SET status=?, finished_at=? WHERE run_id=?",
                                ("partial" if no_bars else "ok", datetime.now(timezone.utc), run_id))
            else:
                with self.storage.connect() as con:
                    self.storage.save_sync(con, (*base, datetime.now(timezone.utc), "pending", 0, [], None))
        except Exception as exc:
            message = f"{stage}: " + (str(exc) if isinstance(exc, MarketError) else type(exc).__name__)
            try:
                with self.storage.connect() as con:
                    con.execute("DELETE FROM staged_daily WHERE run_id=?", (run_id,))
                    if committed:
                        con.execute("UPDATE sync_records SET status='verify_failed', error=? WHERE run_id=?",
                                    (message, run_id))
                    else:
                        self.storage.save_sync(con, (*base, datetime.now(timezone.utc), "failed", 0, [], message))
            except (duckdb.Error, OSError):
                exc.add_note("同步失败记录无法写入")
            raise
        return {
            "run_id": run_id, "symbol": symbol, "source": self.source, "adjust": adjust,
            "start_date": start, "end_date": end, "effective_end_date": effective_end,
            "requested_windows": windows, "written_rows": written, "verified_rows": count,
            "no_bar_dates": sorted(no_bars),
            "zero_volume_dates": sorted(zero_days),
            "unpublished_dates": sorted(unpublished),
            "unconfirmed_missing_dates": sorted(no_bars - zero_days - unpublished),
            "before_listing_until": (
                min(effective_end, effective_start - timedelta(days=1)) if effective_start > start else None
            ),
        }

    def _latest_run(self, con, symbol, adjust):
        return con.execute("""
            SELECT run_id FROM sync_records WHERE symbol=? AND source=? AND adjust=?
                AND status IN ('ok','partial','committed','verify_failed')
            ORDER BY started_at DESC, run_id DESC LIMIT 1
        """, (symbol, self.source, adjust)).fetchone()

    def initialize_daily(self, symbol: str, end: date):
        symbol = stock_code(symbol)
        if end > datetime.now(MARKET_TZ).date():
            raise DataError("同步结束日期不能晚于北京时间今天")
        provider = self._remote()
        get_security = getattr(type(provider), "get_security", None)
        with self.storage.connect(require_v1=True) as con:
            lifecycle = con.execute("""
                SELECT list_date FROM security_lifecycle WHERE symbol=? AND source=?
            """, (symbol, self.source)).fetchone()
        list_date = lifecycle[0] if lifecycle else None
        if get_security and not lifecycle:
            stock, list_date = get_security(provider, symbol)
            with self.storage.connect(require_v1=True) as con, self.storage.transaction(con):
                self.storage.save_stocks(con, [stock])
                con.execute("INSERT OR REPLACE INTO security_lifecycle VALUES (?,?,?,?)",
                            (symbol, self.source, list_date, stock.updated_at))
        start = years_before(end, INITIAL_DAILY_YEARS)
        results = {adjust: self.sync(symbol, start, end, adjust) for adjust in ("none", "forward")}
        count = results["forward"]["verified_rows"]
        if 0 < count < DAILY_INDICATOR_BARS and list_date is not None and list_date < start:
            extra = (DAILY_INDICATOR_BARS - count) * 2
            older_start = max(list_date, start - timedelta(days=extra))
            try:
                results["forward"]["extra_warmup"] = self.sync(
                    symbol, older_start, start - timedelta(days=1), "forward",
                )
            except (MarketError, duckdb.Error, OSError) as exc:
                results["forward"]["extra_warmup_error"] = str(exc) if isinstance(exc, MarketError) else type(exc).__name__
        return results

    def daily(self, symbol: str, start: date, end: date, adjust: Adjustment = "none"):
        return self._daily(symbol, start, end, adjust)

    def daily_as_of(self, symbol: str, start: date, end: date, adjust: Adjustment, as_of: datetime):
        symbol = stock_code(symbol)
        validate_window(start, end)
        validate_adjustment(adjust)
        if as_of.utcoffset() is None:
            raise DataError("历史时点须包含时区")
        end = min(end, as_of.astimezone(MARKET_TZ).date())
        if start > end:
            return []
        with self.storage.connect(require_v1=True) as con:
            return self.storage.daily_as_of(con, symbol, self.source, adjust, start, end, as_of)

    def key_level_context(self, symbol, start, end, as_of):
        with self.storage.connect(require_v1=True) as con, self.storage.transaction(con):
            calendar = {r[0] for r in con.execute("""
                SELECT trade_date FROM trading_days
                WHERE source=? AND trade_date BETWEEN ? AND ? AND updated_at<=?
            """, (self.source, start, end, as_of)).fetchall()}
            known_ranges = con.execute("""
                SELECT start_date, end_date FROM calendar_coverage
                WHERE source=? AND start_date<=? AND end_date>=? AND fetched_at<=? ORDER BY start_date
            """, (self.source, end, start, as_of)).fetchall()
            event = con.execute("""
                SELECT events, observed_at FROM corporate_action_versions
                WHERE symbol=? AND source=? AND adjust='forward' AND observed_at<=?
                ORDER BY observed_at DESC LIMIT 1
            """, (symbol, self.source, as_of)).fetchone()
        covered_through = start - timedelta(days=1)
        for lower, upper in known_ranges:
            if lower > covered_through + timedelta(days=1):
                break
            covered_through = max(covered_through, upper)
        actions = {market_day(r["ex_date_ms"]) for r in json.loads(event[0])} if event else None
        return calendar if covered_through >= end else None, actions, event[1] if event else None

    def trade_plan(self, symbol, end, *, as_of=None, config=None, entry=None):
        symbol = stock_code(symbol)
        now = datetime.now(MARKET_TZ)
        if type(end) is not date:
            raise DataError("关键价位基准日须为有效日期")
        if as_of is None and end < now.date():
            raise DataError("历史计算须指定原生成时点 --as-of")
        cutoff = as_of or now
        if cutoff.utcoffset() is None or cutoff > now or cutoff.astimezone(MARKET_TZ).date() != end:
            raise DataError("截止时间须使用含时区的基准日原观测时点")
        if cutoff.astimezone(MARKET_TZ).time() < time(15):
            raise DataError("收盘后才能生成当日关键价位")
        p = config or LevelConfig()
        start = end-timedelta(days=max(365*6, p.bars*2))
        actual = self.daily_as_of(symbol,start,end,"none",cutoff)
        adjusted = self.daily_as_of(symbol,start,end,"forward",cutoff)
        near_end = actual[-p.bars:]
        first = near_end[0]["trade_date"] if near_end else end
        calendar, actions, action_version = self.key_level_context(symbol,first,end,cutoff)
        calendar_missing = calendar - {r["trade_date"] for r in near_end} if calendar is not None else None
        technical_start = adjusted[0]["trade_date"] if adjusted else start
        technical = calculate_technical(adjusted,symbol=symbol,source=self.source,start=technical_start,end=end)
        plan = generate_trade_plan(symbol,end,near_end,adjusted,technical,config=p,action_dates=actions,
                                   calendar_missing=calendar_missing,entry=entry)
        plan.update(as_of=cutoff, generated_at=datetime.now(MARKET_TZ), source=self.source,
                    indicator_version=technical["calculation_version"],
                    corporate_actions_observed_at=action_version,
                    input_first_date=first if near_end else None,
                    indicator_sample_count=len(adjusted),
                    input_sha256=sha256(_query_json({
                        "actual":near_end,"forward":adjusted,"actions":sorted(actions) if actions is not None else None,
                        "calendar":sorted(calendar) if calendar is not None else None,
                    }).encode()).hexdigest(),
                    input_latest_updated_at=max((r["updated_at"] for r in actual+adjusted),default=None))
        return plan

    def indicators(self, symbol: str, start: date, end: date, adjust: Adjustment = "none"):
        return [
            row for row in calculate(self._daily(symbol, start, end, adjust, lookback=59))
            if row["trade_date"] >= start
        ]

    def technical_indicators(self, symbol: str, start: date, end: date, *, expected_dates=None, warmup=False):
        """读取一次本地前复权行情，返回研判使用的日线和周线指标。"""
        symbol = stock_code(symbol)
        validate_window(start, end)
        load_error = None
        try:
            rows = (self._daily(symbol, start, end, "forward", lookback=DAILY_INDICATOR_BARS)
                    if warmup else self.daily(symbol, start, end, "forward"))
        except (duckdb.Error, OSError) as exc:
            rows = []
            load_error = f"读取前复权日K失败（{type(exc).__name__}）"
        first = rows[0].get("trade_date") if rows else None
        compute_start = min(start, first) if type(first) is date else start
        key = (symbol, compute_start)
        with self._indicator_lock:
            if self._indicator_key != key:
                self._indicator_series = {period: IndicatorSeries() for period in ("daily", "weekly", "monthly")}
                self._indicator_key = key
            result = calculate_technical(rows, symbol=symbol, source=self.source, start=compute_start, end=end,
                                         expected_dates=expected_dates, load_error=load_error,
                                         series=self._indicator_series)
        result["requested_start"] = start
        result["sample_targets"] = {"daily": DAILY_INDICATOR_BARS, "weekly": WEEKLY_INDICATOR_BARS,
                                    "monthly": MONTHLY_ANALYSIS_BARS, "expma120": EXPMA120_WARMUP_BARS}
        result["analysis_windows"] = {"daily": DAILY_ANALYSIS_BARS, "weekly": WEEKLY_ANALYSIS_BARS,
                                      "monthly": MONTHLY_ANALYSIS_BARS}
        result["compute_start"] = compute_start
        result["input_latest_updated_at"] = max(
            (row["updated_at"] for row in rows if row.get("updated_at") is not None), default=None,
        ) if result["daily"]["reason"] is None else None
        result["sample_shortfall"] = {
            period: max(0, result["sample_targets"][period] - result[period]["sample_count"])
            for period in ("daily", "weekly", "monthly")
        }
        if warmup:
            for period in ("daily", "weekly", "monthly"):
                result[period]["rows"] = [row for row in result[period]["rows"] if row["trade_date"] >= start]
        return result

    def _daily(self, symbol, start, end, adjust, lookback=0):
        symbol = stock_code(symbol)
        validate_window(start, end)
        validate_adjustment(adjust)
        with self.storage.connect() as con, self.storage.transaction(con):
            return self.storage.daily(con, symbol, self.source, adjust, start, end, lookback)

    def status(self):
        with self.storage.connect() as con, self.storage.transaction(con):
            return self.storage.status(con)
