import json
from contextlib import contextmanager
from dataclasses import astuple
from datetime import date, datetime, timezone
from pathlib import Path

import duckdb

from .models import DataError

SCHEMA = """
CREATE TABLE IF NOT EXISTS stock_info (
    symbol VARCHAR NOT NULL, name VARCHAR NOT NULL, source VARCHAR NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL, PRIMARY KEY (symbol, source)
);
CREATE TABLE IF NOT EXISTS daily_prices (
    symbol VARCHAR NOT NULL, trade_date DATE NOT NULL, trade_time TIMESTAMPTZ NOT NULL,
    adjust VARCHAR NOT NULL CHECK (adjust IN ('none', 'forward', 'backward')),
    open DOUBLE NOT NULL, high DOUBLE NOT NULL, low DOUBLE NOT NULL, close DOUBLE NOT NULL,
    volume DOUBLE NOT NULL CHECK (volume >= 0), turnover DOUBLE NOT NULL CHECK (turnover >= 0),
    currency VARCHAR NOT NULL, source VARCHAR NOT NULL, updated_at TIMESTAMPTZ NOT NULL,
    CHECK (high >= greatest(open, close, low) AND low <= least(open, close)),
    PRIMARY KEY (symbol, trade_date, adjust, source)
);
CREATE TABLE IF NOT EXISTS quote_snapshot (
    symbol VARCHAR NOT NULL, trade_time TIMESTAMPTZ NOT NULL, adjust VARCHAR NOT NULL,
    last DOUBLE NOT NULL, open DOUBLE NOT NULL, high DOUBLE NOT NULL, low DOUBLE NOT NULL,
    previous_close DOUBLE NOT NULL, change_pct DOUBLE NOT NULL,
    volume DOUBLE NOT NULL CHECK (volume >= 0), turnover DOUBLE NOT NULL CHECK (turnover >= 0),
    currency VARCHAR NOT NULL, source VARCHAR NOT NULL, updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (symbol, trade_time, source)
);
CREATE TABLE IF NOT EXISTS sync_records (
    run_id UUID PRIMARY KEY, symbol VARCHAR NOT NULL, source VARCHAR NOT NULL, adjust VARCHAR NOT NULL,
    start_date DATE NOT NULL, end_date DATE NOT NULL, started_at TIMESTAMPTZ NOT NULL,
    finished_at TIMESTAMPTZ NOT NULL, status VARCHAR NOT NULL,
    written_rows INTEGER NOT NULL, no_bar_dates DATE[] NOT NULL, error VARCHAR
);
CREATE TABLE IF NOT EXISTS trading_days (
    source VARCHAR NOT NULL, trade_date DATE NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL, PRIMARY KEY (source, trade_date)
);
CREATE TABLE IF NOT EXISTS market_query_results (
    query_name VARCHAR NOT NULL, source VARCHAR NOT NULL, endpoint VARCHAR NOT NULL,
    params JSON NOT NULL, fetched_at TIMESTAMPTZ NOT NULL, data JSON NOT NULL,
    PRIMARY KEY (query_name, source, params, fetched_at)
);
CREATE TABLE IF NOT EXISTS capital_flow_points (
    source VARCHAR NOT NULL, fetched_at TIMESTAMPTZ NOT NULL, symbol VARCHAR NOT NULL,
    interval VARCHAR NOT NULL CHECK (interval IN ('snapshot', '1m', '1d')),
    trade_time TIMESTAMPTZ NOT NULL, trade_date DATE NOT NULL,
    order_size VARCHAR NOT NULL CHECK (order_size IN ('super_large', 'large', 'medium', 'small')),
    inflow_amount DOUBLE, outflow_amount DOUBLE, net_amount DOUBLE,
    PRIMARY KEY (source, symbol, interval, trade_time, order_size)
);
CREATE TABLE IF NOT EXISTS schema_versions (
    version INTEGER PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS calendar_coverage (
    source VARCHAR NOT NULL, start_date DATE NOT NULL, end_date DATE NOT NULL,
    fetched_at TIMESTAMPTZ NOT NULL, PRIMARY KEY (source, start_date, end_date)
);
CREATE TABLE IF NOT EXISTS data_coverage (
    run_id UUID PRIMARY KEY, symbol VARCHAR NOT NULL, source VARCHAR NOT NULL,
    adjust VARCHAR NOT NULL, start_date DATE NOT NULL, end_date DATE NOT NULL,
    first_bar DATE, last_bar DATE, bar_count INTEGER NOT NULL,
    missing_dates DATE[] NOT NULL, calendar_verified BOOLEAN NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_verifications (
    symbol VARCHAR NOT NULL, source VARCHAR NOT NULL, adjust VARCHAR NOT NULL,
    trade_date DATE NOT NULL, checked_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (symbol, source, adjust, trade_date)
);
CREATE TABLE IF NOT EXISTS daily_publish_heads (
    symbol VARCHAR NOT NULL, source VARCHAR NOT NULL, adjust VARCHAR NOT NULL, run_id UUID NOT NULL,
    PRIMARY KEY (symbol, source, adjust)
);
CREATE TABLE IF NOT EXISTS corporate_action_versions (
    symbol VARCHAR NOT NULL, source VARCHAR NOT NULL, adjust VARCHAR NOT NULL,
    observed_at TIMESTAMPTZ NOT NULL, events JSON NOT NULL,
    PRIMARY KEY (symbol, source, adjust, observed_at)
);
CREATE TABLE IF NOT EXISTS security_lifecycle (
    symbol VARCHAR NOT NULL, source VARCHAR NOT NULL, list_date DATE,
    observed_at TIMESTAMPTZ NOT NULL, PRIMARY KEY (symbol, source)
);
"""

DAILY_FIELDS = (
    "symbol", "trade_date", "trade_time", "adjust", "open", "high", "low", "close",
    "volume", "turnover", "currency", "source", "updated_at",
)


def _query_json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True,
                      default=_query_json_value, separators=(",", ":"))


def _query_json_value(value):
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError(f"无法序列化 {type(value).__name__}")


class MarketStorage:
    def __init__(self, path: str | Path = "data/market.duckdb"):
        self.path = Path(path)

    @contextmanager
    def connect(self, *, require_v1=False):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with duckdb.connect(str(self.path)) as connection:
            connection.execute("SET TimeZone = 'Asia/Shanghai'")
            tables = {row[0] for row in connection.execute("SHOW TABLES").fetchall()}
            if not tables:
                with self.transaction(connection):
                    self.migrate(connection)
            elif require_v1 and "schema_versions" not in tables:
                raise DataError("此数据库使用旧结构，请先备份并在副本上运行 migrate")
            yield connection

    @staticmethod
    def migrate(connection):
        legacy = connection.execute("""
            SELECT count(*) FROM duckdb_constraints()
            WHERE table_name = 'daily_prices' AND constraint_type = 'CHECK'
                AND constraint_text LIKE '%forward%' AND constraint_text NOT LIKE '%backward%'
        """).fetchone()[0]
        now = datetime.now(timezone.utc)
        if legacy:
            connection.execute("ALTER TABLE daily_prices RENAME TO daily_prices_v0")
        connection.execute(SCHEMA)
        if legacy:
            connection.execute("INSERT INTO daily_prices SELECT * FROM daily_prices_v0")
            before = connection.execute("SELECT count(*) FROM daily_prices_v0").fetchone()
            after = connection.execute("SELECT count(*) FROM daily_prices").fetchone()
            differences = connection.execute("""
                SELECT count(*) FROM (SELECT * FROM daily_prices_v0 EXCEPT SELECT * FROM daily_prices)
            """).fetchone()[0]
            if before != after or differences:
                raise RuntimeError("日K迁移校验不一致")
            connection.execute("DROP TABLE daily_prices_v0")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS daily_price_versions AS
                SELECT *, CAST(NULL AS TIMESTAMPTZ) AS visible_at FROM daily_prices WHERE false
        """)
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS daily_price_versions_key ON daily_price_versions
                (symbol, source, adjust, trade_date, visible_at)
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS staged_daily AS
                SELECT *, CAST(NULL AS UUID) AS run_id FROM daily_prices WHERE false
        """)
        connection.execute("""
            INSERT INTO daily_price_versions SELECT *, greatest(updated_at, ?) FROM daily_prices
            WHERE NOT EXISTS (SELECT 1 FROM schema_versions WHERE version = 1)
        """, (now,))
        connection.execute("INSERT INTO schema_versions VALUES (1, ?) ON CONFLICT DO NOTHING", (now,))
        from .moneyflow_store import SCHEMA as MONEYFLOW_SCHEMA
        connection.execute(MONEYFLOW_SCHEMA)
        connection.execute("INSERT INTO schema_versions VALUES (2, ?) ON CONFLICT DO NOTHING", (now,))

    @staticmethod
    @contextmanager
    def transaction(connection):
        connection.begin()
        try:
            yield
            connection.commit()
        except BaseException:
            connection.rollback()
            raise

    @staticmethod
    def rows(connection, sql, params=()):
        result = connection.execute(sql, params)
        names = [column[0] for column in result.description]
        return [dict(zip(names, row)) for row in result.fetchall()]

    @staticmethod
    def save_stocks(connection, stocks):
        if stocks:
            connection.executemany("""
                INSERT INTO stock_info VALUES (?, ?, ?, ?)
                ON CONFLICT (symbol, source) DO UPDATE SET
                    name = excluded.name, updated_at = excluded.updated_at
            """, [astuple(stock) for stock in stocks])

    @staticmethod
    def save_quote(connection, quote):
        connection.execute("""
            INSERT INTO quote_snapshot VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (symbol, trade_time, source) DO UPDATE SET
                adjust = excluded.adjust, last = excluded.last, open = excluded.open,
                high = excluded.high, low = excluded.low, previous_close = excluded.previous_close,
                change_pct = excluded.change_pct, volume = excluded.volume,
                turnover = excluded.turnover, currency = excluded.currency, updated_at = excluded.updated_at
        """, astuple(quote))

    @staticmethod
    def save_daily(connection, bars, visible_at=None):
        if not bars:
            return 0
        visible_at = visible_at or datetime.now(timezone.utc)
        connection.execute("CREATE TEMP TABLE incoming_daily AS SELECT * FROM daily_prices WHERE false")
        connection.executemany(
            "INSERT INTO incoming_daily VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [astuple(bar) for bar in bars],
        )
        connection.execute("""
            DELETE FROM incoming_daily AS i USING daily_prices AS d
            WHERE (i.symbol, i.trade_date, i.adjust, i.source) = (d.symbol, d.trade_date, d.adjust, d.source)
                AND (i.updated_at < d.updated_at OR
                    (i.trade_time, i.open, i.high, i.low, i.close, i.volume, i.turnover, i.currency) =
                    (d.trade_time, d.open, d.high, d.low, d.close, d.volume, d.turnover, d.currency))
        """)
        count = connection.execute("SELECT count(*) FROM incoming_daily").fetchone()[0]
        connection.execute("INSERT INTO daily_price_versions SELECT *, greatest(updated_at, ?) FROM incoming_daily",
                           (visible_at,))
        connection.execute("INSERT OR REPLACE INTO daily_prices SELECT * FROM incoming_daily")
        missing = connection.execute(
            "SELECT count(*) FROM (SELECT * FROM incoming_daily EXCEPT SELECT * FROM daily_prices)"
        ).fetchone()[0]
        if missing:
            raise RuntimeError("日K写入校验失败")
        connection.execute("DROP TABLE incoming_daily")
        return count

    def stage_daily(self, connection, run_id, bars):
        if bars:
            connection.executemany("""
                INSERT INTO staged_daily VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, [(*astuple(bar), run_id) for bar in bars])

    def read_staged_daily(self, connection, run_id):
        return connection.execute("""
            SELECT * EXCLUDE (run_id) FROM staged_daily WHERE run_id = ? ORDER BY trade_date
        """, (run_id,)).fetchall()

    def daily_as_of(self, connection, symbol, source, adjust, start, end, as_of):
        fields = ", ".join(f'"{field}"' for field in DAILY_FIELDS)
        return self.rows(connection, f"""
            SELECT {fields} FROM daily_price_versions
            WHERE symbol = ? AND source = ? AND adjust = ? AND trade_date BETWEEN ? AND ? AND visible_at <= ?
            QUALIFY row_number() OVER (PARTITION BY trade_date ORDER BY visible_at DESC) = 1
            ORDER BY trade_date
        """, (symbol, source, adjust, start, end, as_of))

    def calendar_gaps(self, connection, source, start, end):
        covered = start
        gaps = []
        ranges = connection.execute("""
            SELECT start_date, end_date FROM calendar_coverage
            WHERE source = ? AND start_date <= ? AND end_date >= ? ORDER BY start_date
        """, (source, end, start)).fetchall()
        for first, last in ranges:
            if first > covered:
                gaps.append((covered, date.fromordinal(first.toordinal() - 1)))
            if last >= end:
                return gaps
            if last >= covered:
                covered = date.fromordinal(last.toordinal() + 1)
        return gaps + [(covered, end)]

    @staticmethod
    def trading_days(connection, source, start, end):
        return [row[0] for row in connection.execute("""
            SELECT trade_date FROM trading_days WHERE source = ? AND trade_date BETWEEN ? AND ?
            ORDER BY trade_date
        """, (source, start, end)).fetchall()]

    @staticmethod
    def save_sync(connection, values):
        connection.execute("""
            INSERT INTO sync_records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, values)

    @staticmethod
    def save_trading_days(connection, source, days, updated_at):
        if days:
            connection.executemany("""
                INSERT INTO trading_days VALUES (?, ?, ?)
                ON CONFLICT (source, trade_date) DO UPDATE SET updated_at = excluded.updated_at
            """, [(source, day, updated_at) for day in days])

    @staticmethod
    def save_query(connection, name, result):
        connection.execute("""
            INSERT INTO market_query_results VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT DO NOTHING
        """, (name, result.source, result.endpoint, _query_json(result.params),
              result.fetched_at, _query_json(result.data)))

    @staticmethod
    def save_capital_flow(connection, rows):
        if rows:
            connection.executemany("""
                INSERT INTO capital_flow_points VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (source, symbol, interval, trade_time, order_size) DO UPDATE SET
                    fetched_at = excluded.fetched_at, inflow_amount = excluded.inflow_amount,
                    outflow_amount = excluded.outflow_amount, net_amount = excluded.net_amount
                WHERE excluded.fetched_at >= capital_flow_points.fetched_at
            """, rows)

    def query_result(self, connection, name, source, params, *, fetched_at=None, as_of=None):
        result = connection.execute("""
            SELECT source, endpoint, fetched_at, data FROM market_query_results
            WHERE query_name = ? AND source = ? AND params = ?::JSON
              AND (?::TIMESTAMPTZ IS NULL OR fetched_at = ?)
              AND (?::TIMESTAMPTZ IS NULL OR fetched_at <= ?)
            ORDER BY fetched_at DESC LIMIT 1
        """, (name, source, _query_json(params), fetched_at, fetched_at, as_of, as_of)).fetchone()
        if result is None:
            return None
        source, endpoint, fetched_at, data = result
        return {"source": source, "endpoint": endpoint, "params": params,
                "fetched_at": fetched_at, "data": json.loads(data)}

    def query_history(self, connection, name, source, params, as_of):
        rows = self.rows(connection, """
            SELECT endpoint, fetched_at, data FROM market_query_results
            WHERE query_name=? AND source=? AND params=?::JSON AND fetched_at <= ?
            ORDER BY fetched_at
        """, (name, source, _query_json(params), as_of))
        for row in rows:
            row["data"] = json.loads(row["data"])
        return rows

    def index_query_windows(self, connection, source, symbol, start, end):
        return self.rows(connection, """
            SELECT fetched_at, data FROM market_query_results
            WHERE query_name='index-daily' AND source=?
              AND json_extract_string(params, '$.thscode')=?
              AND try_cast(json_extract_string(params, '$.start') AS DATE) <= ?
              AND try_cast(json_extract_string(params, '$.end') AS DATE) >= ?
            ORDER BY fetched_at DESC
        """, (source, symbol, end, start))

    def security_query_history(self, connection, source, names, symbol, as_of):
        rows = self.rows(connection, """
            SELECT query_name, endpoint, params, fetched_at, data FROM market_query_results
            WHERE source=? AND query_name IN (SELECT unnest(?)) AND fetched_at <= ?
              AND (json_extract_string(params, '$.thscode') = ?
                   OR list_contains(string_split(json_extract_string(params, '$.thscodes'), ','), ?))
            ORDER BY fetched_at DESC, params
        """, (source, list(names), as_of, symbol, symbol))
        for row in rows:
            row["data"] = json.loads(row["data"])
            row["params"] = json.loads(row["params"])
        return rows

    def daily(self, connection, symbol, source, adjust, start, end, lookback=0):
        key = (symbol, source, adjust)
        previous = self.rows(connection, """
            SELECT * FROM daily_prices WHERE symbol = ? AND source = ? AND adjust = ?
                AND trade_date < ? ORDER BY trade_date DESC LIMIT ?
        """, (*key, start, lookback)) if lookback else []
        current = self.rows(connection, """
            SELECT * FROM daily_prices WHERE symbol = ? AND source = ? AND adjust = ?
                AND trade_date BETWEEN ? AND ? ORDER BY trade_date
        """, (*key, start, end))
        return list(reversed(previous)) + current

    def bounds(self, connection, symbol, source, adjust):
        return connection.execute("""
            SELECT min(trade_date), max(trade_date) FROM daily_prices
            WHERE symbol = ? AND source = ? AND adjust = ?
        """, (symbol, source, adjust)).fetchone()

    def status(self, connection):
        counts = connection.execute("""
            SELECT (SELECT count(*) FROM stock_info), (SELECT count(*) FROM daily_prices),
                   (SELECT count(*) FROM quote_snapshot), (SELECT count(*) FROM sync_records),
                   (SELECT count(*) FROM trading_days), (SELECT count(*) FROM market_query_results),
                   (SELECT count(*) FROM capital_flow_points)
        """).fetchone()
        result = {
            "path": str(self.path.resolve()),
            "counts": dict(zip(("stock_info", "daily_prices", "quote_snapshot", "sync_records",
                                "trading_days", "market_query_results", "capital_flow_points"), counts)),
            "coverage": self.rows(connection, """
                SELECT symbol, source, adjust, count(*) AS row_count, min(trade_date) AS start_date,
                    max(trade_date) AS end_date, max(updated_at) AS updated_at
                FROM daily_prices GROUP BY symbol, source, adjust ORDER BY symbol, source, adjust
            """),
            "recent_syncs": self.rows(connection, """
                SELECT * FROM sync_records ORDER BY finished_at DESC LIMIT 10
            """),
        }
        if connection.execute("""
            SELECT count(*) FROM information_schema.tables WHERE table_name = 'schema_versions'
        """).fetchone()[0]:
            result["schema_version"] = connection.execute("SELECT max(version) FROM schema_versions").fetchone()[0]
            result["recent_daily_coverage"] = self.rows(connection, """
                SELECT coverage.*, sync.status, sync.finished_at
                FROM data_coverage coverage JOIN sync_records sync USING (run_id)
                WHERE sync.status IN ('ok','partial') ORDER BY sync.finished_at DESC LIMIT 10
            """)
        else:
            result["schema_version"] = 0
        return result
