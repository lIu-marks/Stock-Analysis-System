"""采集、口径验证与正式资金流发布。"""

from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from hashlib import sha256
import json
from math import isfinite
from uuid import uuid4

from .data_policy import request_ranges
from .models import MARKET_TZ, DataError, MarketError, stock_code, validate_window
from .moneyflow_store import read_rows, require_schema, save_observations
from .storage import _query_json


GROUPS = {"main": "主力", "super_large": "超大单", "large": "大单", "medium": "中单", "small": "小单"}
FLOW_FIELDS = ("net_cny", "net_pct", "inflow_cny", "outflow_cny")
DEFINITION = "eastmoney-order-size-v1"
WINDOWS = (1, 3, 5, 10, 20, 60)


@dataclass(frozen=True)
class FlowPolicy:
    amount_abs_cny: float = 2.0
    amount_rel: float = 0.000001
    percentage_points: float = 0.02
    price_cny: float = 0.01
    change_pp: float = 0.05
    connect_timeout: float = 5.0
    read_timeout: float = 12.0
    attempts: int = 3
    recent_recheck_days: int = 5

    def __post_init__(self):
        numeric = (self.amount_abs_cny, self.amount_rel, self.percentage_points,
                   self.price_cny, self.change_pp, self.connect_timeout, self.read_timeout)
        if (any(type(v) not in (int, float) or not isfinite(v) or v < 0 for v in numeric)
                or not self.connect_timeout or not self.read_timeout
                or type(self.attempts) is not int or not 1 <= self.attempts <= 5
                or type(self.recent_recheck_days) is not int or self.recent_recheck_days < 0):
            raise DataError("资金流容限、超时或重试配置无效")


@dataclass(frozen=True)
class FlowComparison:
    upstream_source: str
    definition: str
    scope: str
    symbol: str
    interval: str
    trade_date: date
    timestamp: datetime | None
    money: dict
    reference: str


def _number(value):
    if value is None or value in ("", "-", "--"):
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise DataError("资金流数值类型异常")
    result = float(value)
    if result != result:
        return None  # AKShare 将上游缺失解析为 NaN。
    if not isfinite(result):
        raise DataError("资金流数值超出有限范围")
    return result


def _date(value):
    if type(value) is date:
        return value
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise DataError("资金流交易日无效")
    return date.fromisoformat(value)


def _normalize(raw, interval):
    if interval == "daily":
        prefix = ""
    else:
        prefix = "今日"
    money = {}
    for size, label in GROUPS.items():
        base = prefix + label + "净流入-"
        if base + "净额" not in raw or base + "净占比" not in raw:
            raise DataError("东方财富响应缺少资金流映射列")
        money[size] = {"net_cny": _number(raw[base + "净额"]), "net_pct": _number(raw[base + "净占比"]),
                       "inflow_cny": None, "outflow_cny": None}
    return {"money": money, "price": _number(raw.get("收盘价" if interval == "daily" else "最新价")),
            "change_pct": _number(raw.get(prefix + "涨跌幅")), "turnover_cny": None,
            "units": {"amount": "CNY", "price": "CNY/share", "ratio": "percentage_points"}}


def _raw_json(raw):
    return _query_json({key: (None if value != value else value) for key, value in raw.items()})


def _near(a, b, absolute, relative=0.0):
    return abs(a - b) <= max(absolute, relative * max(abs(a), abs(b))) + 1e-10


def validate_flow(payload, *, observation, policy, price_reference=None, comparison=None):
    scope, symbol, interval, day, stamp, upstream = observation
    money = payload["money"]
    evidence = {"checks": [], "independent_funds": False, "price_source": None}
    if payload.get("price") is not None and payload["price"] <= 0:
        return "INVALID", {**evidence, "reason": "证券价格非正"}
    if any(money[size]["net_cny"] is None or money[size]["net_pct"] is None for size in GROUPS):
        return "INVALID", {**evidence, "reason": "缺少关键净额或净占比"}
    for field, absolute, relative in (("net_cny", policy.amount_abs_cny, policy.amount_rel),
                                      ("net_pct", policy.percentage_points, 0)):
        if not _near(money["main"][field], money["super_large"][field] + money["large"][field],
                     absolute, relative):
            return "CONFLICT", {**evidence, "reason": f"主力口径与超大单加大单不一致 {field}"}
    evidence["checks"].append("主力=超大单+大单，按金额和比例容限")
    partial = False
    if price_reference:
        evidence["price_source"] = price_reference.get("source")
        for key, tolerance in (("price", policy.price_cny), ("change_pct", policy.change_pp),
                               ("turnover_cny", policy.amount_abs_cny)):
            actual, reference = payload.get(key), price_reference.get(key)
            if actual is not None and reference is not None:
                if not _near(actual, reference, tolerance, policy.amount_rel if key == "turnover_cny" else 0):
                    return "CONFLICT", {**evidence, "reason": f"独立行情核验冲突 {key}",
                                        "difference": actual - reference}
                evidence["checks"].append(key)
                partial = True
    if comparison is not None:
        evidence["comparison"] = {"upstream": comparison.upstream_source, "reference": comparison.reference}
        independent = (isinstance(comparison.upstream_source, str) and bool(comparison.upstream_source.strip())
                       and comparison.upstream_source.strip().casefold() != upstream.strip().casefold())
        evidence["comparison"]["kind"] = "independent" if independent else "same_or_unknown_upstream"
        comparable = (comparison.scope, comparison.symbol, comparison.interval, comparison.trade_date) == (
            scope, symbol, interval, day,
        ) and comparison.definition == DEFINITION and bool(comparison.reference)
        comparable = comparable and (interval == "daily" or stamp is not None and stamp == comparison.timestamp)
        if comparable:
            complete = True
            for size, group in money.items():
                for field in FLOW_FIELDS:
                    actual = group[field]
                    expected = comparison.money.get(size, {}).get(field)
                    if actual is None:
                        continue
                    if type(expected) not in (int, float) or not isfinite(expected):
                        complete = False
                        continue
                    if not _near(actual, expected,
                                 policy.percentage_points if field == "net_pct" else policy.amount_abs_cny,
                                 0 if field == "net_pct" else policy.amount_rel):
                        return "CONFLICT", {**evidence, "reason": f"资金口径数值冲突 {size}.{field}"}
                    partial = True
            if complete and independent:
                return "VERIFIED", {**evidence, "independent_funds": True}
    return ("PARTIAL" if partial else "UNVERIFIED"), {
        **evidence, "reason": "缺少口径完整且独立的资金流交叉验证",
    }


class MoneyFlowService:
    def __init__(self, market, provider=None, *, policy=None, comparison=None):
        self.market = market
        self.storage = market.storage
        self.provider = provider
        self.policy = policy or FlowPolicy()
        self.comparison = comparison

    def _calendar(self, start, end):
        with self.storage.connect() as con:
            require_schema(con)
            available = set(self.storage.trading_days(con, self.market.source, start, end))
            gaps = self.storage.calendar_gaps(con, self.market.source, start, end)
        for lower, upper in gaps:
            for first, last in request_ranges(lower, upper):
                found = self.market._remote().get_trade_calendar(first, last)
                if any(not first <= day <= last or day.weekday() >= 5 for day in found):
                    raise DataError("交易日历返回不合法日期")
                if (last - first).days >= 14 and (
                    not found or (min(found) - first).days >= 14 or (last - max(found)).days >= 14
                ):
                    raise DataError("资金流所需交易日历覆盖不足")
                available.update(found)
                with self.storage.connect() as con, self.storage.transaction(con):
                    checked = datetime.now(MARKET_TZ)
                    self.storage.save_trading_days(con, self.market.source, found, checked)
                    con.execute("INSERT OR REPLACE INTO calendar_coverage VALUES (?,?,?,?)",
                                (self.market.source, first, last, checked))
        return available

    def _context(self, start, end):
        with self.storage.connect() as con:
            identities = self.storage.rows(con, "SELECT symbol, name FROM stock_info WHERE source=?",
                                           (self.market.source,))
            quotes = self.storage.rows(con, """
                SELECT symbol, trade_date, close, turnover, previous
                FROM (SELECT *, lag(close) OVER (PARTITION BY symbol ORDER BY trade_date) AS previous
                      FROM daily_prices WHERE adjust='none' AND source=? AND trade_date <= ?)
                WHERE trade_date >= ?
            """, (self.market.source, end, start))
        identity = {r["symbol"]: r["name"] for r in identities}
        prices = {(q["symbol"], q["trade_date"]): {
            "source": self.market.source, "price": q["close"], "turnover_cny": q["turnover"],
            "change_pct": (q["close"] / q["previous"] - 1) * 100 if q["previous"] else None,
        } for q in quotes}
        return identity, prices

    def _requested_dates(self, scope, symbol, start, end, refresh, now):
        dates = self._calendar(start, end)
        if refresh:
            return dates
        with self.storage.connect() as con:
            past = con.execute("""
                SELECT v.trade_date, max(v.checked_at) FROM moneyflow_validation_log v
                JOIN moneyflow_sync_log s USING (run_id) WHERE s.scope=? AND s.symbol=?
                  AND s.upstream_source=? AND s.interval='daily' AND s.status='ok'
                  AND v.status IN ('VERIFIED','PARTIAL','UNVERIFIED')
                GROUP BY v.trade_date
            """, (scope, symbol, self.provider.upstream_source)).fetchall()
        checked = dict(past)
        return {day for day in dates if day not in checked or (
            day >= now.date() - timedelta(days=self.policy.recent_recheck_days)
            and checked[day].astimezone(MARKET_TZ).date() < now.date()
        )}

    def sync(self, scope, symbol, interval, start=None, end=None, *, refresh=False):
        if self.provider is None or scope not in ("stock", "industry", "concept") or interval not in ("daily", "snapshot"):
            raise DataError("资金流数据源、资产类别或粒度无效")
        if symbol:
            symbol = stock_code(symbol) if scope == "stock" else symbol.strip()
            if not symbol:
                raise DataError("板块名称为空")
        now = datetime.now(MARKET_TZ)
        if interval == "snapshot":
            if start is not None or end is not None:
                raise DataError("实时快照不接受历史日期")
            start = end = now.date()
        else:
            if not symbol:
                raise DataError("历史资金流需要证券代码或东方财富板块名称")
            end = end or (now.date() if now.time() >= time(15) else now.date() - timedelta(days=1))
            start = start or end - timedelta(days=365)
        validate_window(start, end)
        if end > now.date() or (interval == "daily" and end == now.date() and now.time() < time(15)):
            raise DataError("日级资金流仅接收已结束的目标交易日")
        run = uuid4()
        with self.storage.connect() as con:
            require_schema(con)
            con.execute("INSERT INTO moneyflow_sync_log VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (run, scope, symbol, interval, self.provider.upstream_source, start, end, now, None, "running", "{}"))
        try:
            needed = (self._requested_dates(scope, symbol, start, end, refresh, now) if interval == "daily"
                      else self._calendar(start, end))
            details = self._collect(run, scope, symbol, interval, start, end, needed) if needed else {
                "requested_days": 0, "formal_written": 0, "staged_written": 0,
                "reason": "无交易日或本地检查记录仍有效",
            }
            self._finish(run, "ok", details)
        except Exception as exc:
            try:
                self._finish(run, "failed", {"reason": str(exc) if isinstance(exc, MarketError) else type(exc).__name__})
            except Exception:
                exc.add_note("资金流失败日志未能写入")
            raise
        return {"run_id": run, "symbol": symbol, "scope": scope, "interval": interval, **details}

    def _finish(self, run, status, details):
        with self.storage.connect() as con, self.storage.transaction(con):
            if status == "failed":
                con.execute("DELETE FROM moneyflow_observations WHERE run_id=?", (run,))
                con.execute("DELETE FROM moneyflow_staging WHERE run_id=?", (run,))
            con.execute("UPDATE moneyflow_sync_log SET status=?, finished_at=?, details=? WHERE run_id=?",
                        (status, datetime.now(MARKET_TZ), _query_json(details), run))

    def _collect(self, run, scope, symbol, interval, start, end, needed):
        identity, prices = self._context(start, end)
        with self.storage.connect() as con:
            calendar = set(self.storage.trading_days(con, self.market.source, start, end))
        if scope == "stock" and symbol and symbol not in identity:
            hits = self.market.search(symbol)
            identity.update({row["symbol"]: row["name"] for row in hits})
            if symbol not in identity:
                raise DataError("同花顺无法消歧目标股票")
        if scope == "stock" and symbol is None:
            params = {"asset_type": "a-share", "offset": 0, "limit": 10000}
            try:
                directory = self.market.local_query("stock-directory", params)
            except DataError:
                directory = self.market.query("stock-directory", params)
            identity.update({row["thscode"]: row["name"] for row in directory["data"]["item"]})
        endpoint, version, raw_rows = self.provider.fetch(scope, interval, symbol, self.policy)
        fetched = datetime.now(MARKET_TZ)
        if interval == "snapshot" and fetched.date() != end:
            raise DataError("快照请求横跨北京时间交易日边界")
        by_code = {}
        for code in identity:
            by_code.setdefault(code.split(".")[0], []).append(code)
        logs, formal, pending = [], [], []
        candidates = {}
        counts = {}
        seen_days = set()
        bounds = []
        for raw in raw_rows:
            code, name, day = symbol, None, None
            try:
                if interval == "daily":
                    day = _date(raw.get("日期"))
                    bounds.append(day)
                    if day < start or day > end:
                        continue
                    if day not in needed:
                        # 已验证且无需刷新日期直接复用。窗口内非交易日单独记录异常。
                        if day in calendar:
                            continue
                        raise DataError("东方财富日级记录落在非交易日")
                    name = identity.get(symbol) if scope == "stock" else symbol
                else:
                    day = fetched.date()
                    name = raw.get("名称")
                    if scope == "stock":
                        raw_code = str(raw.get("代码", ""))
                        if symbol and raw_code != symbol.split(".")[0]:
                            continue
                        matched = by_code.get(raw_code, [])
                        code = symbol or (matched[0] if len(matched) == 1 else raw_code)
                        if code not in identity or name != identity[code]:
                            raise DataError("快照代码、市场或名称未获证券目录核验")
                    else:
                        if symbol and symbol != name:
                            continue
                        code = name
                if not isinstance(name, str) or not name.strip() or not isinstance(code, str) or not code.strip():
                    raise DataError("资金流证券或板块标识缺失")
                payload = _normalize(raw, interval)
                payload["trade_date_basis"] = "upstream_daily_date" if interval == "daily" else "observation_date"
                key = [scope, code, self.provider.upstream_source, DEFINITION, interval, day]
                if interval == "snapshot":
                    key.append(fetched)
                key = _query_json(key)
                raw_json = _raw_json(raw)
                if key in candidates:
                    if candidates[key][3] != raw_json:
                        candidates[key] = (code, name, day, None, None)
                    continue
                candidates[key] = (code, name, day, raw_json, payload)
            except (TypeError, ValueError, DataError) as exc:
                reason = str(exc) if isinstance(exc, DataError) else "日期、字段或数值格式异常"
                logs.append((uuid4(), run, "", code or "", day, "INVALID", fetched, _query_json({"reason": reason})))
                counts["INVALID"] = counts.get("INVALID", 0) + 1
        for key, (code, name, day, raw_json, payload) in candidates.items():
            seen_days.add(day)
            stamp = None  # 该版本 DataFrame 只提供日历日或获取时点。
            observation = (scope, code, interval, day, stamp, self.provider.upstream_source)
            if payload is None:
                status, evidence = "CONFLICT", {"reason": "重复业务键返回不同数据"}
            else:
                comparison = self.comparison(observation) if self.comparison else None
                price = prices.get((code, day)) if scope == "stock" and interval == "daily" else None
                status, evidence = validate_flow(payload, observation=observation, policy=self.policy,
                                                 price_reference=price, comparison=comparison)
                if interval == "daily" and day == fetched.date() and scope == "stock" and not price and status == "VERIFIED":
                    status, evidence = "PARTIAL", {**evidence, "reason": "未回读独立的当日确认收盘日K"}
            ref = uuid4()
            counts[status] = counts.get(status, 0) + 1
            logs.append((ref, run, key, code, day, status, fetched, _query_json(evidence)))
            if status in ("VERIFIED", "PARTIAL", "UNVERIFIED"):
                normalized = _query_json(payload)
                record = (ref, run, scope, code, name, code.split(".")[-1] if scope == "stock" else None,
                          interval, day, stamp, fetched, fetched, self.provider.data_source,
                          self.provider.upstream_source, endpoint, f"akshare-{version}/1", DEFINITION, key,
                          sha256(_query_json([version, normalized, raw_json]).encode()).hexdigest(),
                          normalized, raw_json, status)
                (formal if status == "VERIFIED" else pending).append(record)
        if not raw_rows and interval == "daily":
            raise DataError("历史资金流返回空响应，未证明有效覆盖")
        with self.storage.connect() as con, self.storage.transaction(con):
            if logs:
                con.executemany("INSERT INTO moneyflow_validation_log VALUES (?,?,?,?,?,?,?,?,?)",
                                [(*row, _query_json(asdict(self.policy))) for row in logs])
            written = save_observations(con, "moneyflow_observations", formal)
            staged = save_observations(con, "moneyflow_staging", pending)
        with self.storage.connect() as con:
            actual = [con.execute(f"SELECT count(*) FROM {table} WHERE run_id=?", (run,)).fetchone()[0]
                      for table in ("moneyflow_observations", "moneyflow_staging")]
            if actual != [written, staged]:
                raise DataError("资金流提交后回读条数不一致")
            mismatch = con.execute("""
                SELECT count(*) FROM (
                    SELECT * FROM moneyflow_observations WHERE run_id=?
                    UNION ALL SELECT * FROM moneyflow_staging WHERE run_id=?
                ) o LEFT JOIN moneyflow_validation_log v USING (validation_reference)
                WHERE v.status IS NULL OR o.validation_status <> v.status
            """, (run, run)).fetchone()[0]
            if mismatch:
                raise DataError("资金流提交后回读验证引用不一致")
            for table, records in (("moneyflow_observations", formal), ("moneyflow_staging", pending)):
                requested = {row[0]: row[18] for row in records}
                stored = con.execute(f"SELECT validation_reference, payload FROM {table} WHERE run_id=?", (run,)).fetchall()
                if any(payload != requested.get(reference) for reference, payload in stored):
                    raise DataError("资金流回读的标准化内容不一致")
        return {"endpoint": endpoint, "returned_rows": len(raw_rows), "requested_days": len(needed),
                "returned_start": min(bounds, default=None), "returned_end": max(bounds, default=None),
                "unconfirmed_missing_days": sorted(needed - seen_days) if interval == "daily" else [],
                "non_trading_days": (end - start).days + 1 - len(calendar),
                "validation": counts, "formal_written": written, "staged_written": staged}

    def query(self, scope, symbol, upstream, interval, start, end):
        validate_window(start, end)
        if scope not in ("stock", "industry", "concept") or interval not in ("daily", "snapshot"):
            raise DataError("查询资金流的资产类别或粒度无效")
        symbol = stock_code(symbol) if scope == "stock" else symbol.strip()
        with self.storage.connect() as con:
            require_schema(con)
            rows = read_rows(self.storage, con, symbol, scope, upstream, interval, start, end)
            sync = self.storage.rows(con, """
                SELECT s.run_id, s.finished_at, s.status, s.details
                FROM moneyflow_sync_log s WHERE scope=? AND (symbol=? OR symbol IS NULL)
                  AND upstream_source=? AND interval=? AND start_date <= ? AND end_date >= ?
                ORDER BY started_at DESC LIMIT 1
            """, (scope, symbol, upstream, interval, end, start))
            coverage = self.storage.rows(con, """
                SELECT validation_status, count(*) AS row_count FROM moneyflow_staging st
                JOIN moneyflow_sync_log s USING (run_id)
                WHERE s.status='ok' AND st.scope=? AND st.symbol=? AND st.upstream_source=? AND st.interval=?
                  AND st.trade_date BETWEEN ? AND ? GROUP BY validation_status
            """, (scope, symbol, upstream, interval, start, end))
            validation = self.storage.rows(con, """
                SELECT v.status, count(*) AS checked, max(v.checked_at) AS last_checked_at
                FROM moneyflow_validation_log v JOIN moneyflow_sync_log s USING (run_id)
                WHERE s.scope=? AND v.symbol=? AND s.upstream_source=? AND s.interval=?
                  AND v.trade_date BETWEEN ? AND ? GROUP BY v.status
            """, (scope, symbol, upstream, interval, start, end))
            calendar = self.storage.trading_days(con, self.market.source, start, end)
            calendar_complete = not self.storage.calendar_gaps(con, self.market.source, start, end)
        cumulative = {}
        by_day = {r["trade_date"]: r for r in rows}
        for window in WINDOWS if interval == "daily" else ():
            dates = calendar[-window:]
            selected = [by_day[day] for day in dates if day in by_day]
            credible = calendar_complete and len(dates) == len(selected) == window and len({
                r["definition"] for r in selected
            }) == 1
            cumulative[str(window)] = {
                "sample_count": len(selected), "start": dates[0] if dates else None, "end": dates[-1] if dates else None,
                "net_cny": {size: sum(r["payload"]["money"][size]["net_cny"] for r in selected)
                            for size in GROUPS} if credible else None,
            }
        last_sync = sync[0] if sync else None
        if last_sync:
            last_sync["details"] = json.loads(last_sync["details"])
        return {"symbol": symbol, "upstream_source": upstream, "interval": interval, "rows": rows,
                "covered_start": rows[0]["trade_date"] if rows else None,
                "covered_end": rows[-1]["trade_date"] if rows else None,
                "staging_counts": coverage, "validations": validation, "last_sync": last_sync, "windows": cumulative}
