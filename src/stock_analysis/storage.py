from contextlib import contextmanager
from dataclasses import astuple
from pathlib import Path

import duckdb

SCHEMA = """
CREATE TABLE IF NOT EXISTS stock_info (
    symbol VARCHAR NOT NULL, name VARCHAR NOT NULL, source VARCHAR NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL, PRIMARY KEY (symbol, source)
);
CREATE TABLE IF NOT EXISTS daily_prices (
    symbol VARCHAR NOT NULL, trade_date DATE NOT NULL, trade_time TIMESTAMPTZ NOT NULL,
    adjust VARCHAR NOT NULL CHECK (adjust IN ('none', 'forward')),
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
"""


class MarketStorage:
    def __init__(self, path: str | Path = "data/market.duckdb"):
        self.path = Path(path)

    @contextmanager
    def connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with duckdb.connect(str(self.path)) as connection:
            with self.transaction(connection):
                connection.execute("SET TimeZone = 'UTC'")
                connection.execute(SCHEMA)
            yield connection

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
    def save_daily(connection, bars):
        if bars:
            connection.executemany("""
                INSERT INTO daily_prices VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (symbol, trade_date, adjust, source) DO UPDATE SET
                    trade_time = excluded.trade_time, open = excluded.open, high = excluded.high,
                    low = excluded.low, close = excluded.close, volume = excluded.volume,
                    turnover = excluded.turnover, currency = excluded.currency, updated_at = excluded.updated_at
            """, [astuple(bar) for bar in bars])

    @staticmethod
    def save_sync(connection, values):
        connection.execute("""
            INSERT INTO sync_records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, values)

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

    def coverage(self, connection, symbol, source, adjust, start, end, recheck_after):
        available = self.rows(connection, """
            SELECT trade_date FROM daily_prices WHERE symbol = ? AND source = ?
                AND adjust = ? AND trade_date BETWEEN ? AND ?
        """, (symbol, source, adjust, start, end))
        checked = self.rows(connection, """
            SELECT DISTINCT day AS trade_date FROM sync_records,
                UNNEST(no_bar_dates) AS dates(day)
            WHERE symbol = ? AND source = ? AND adjust = ? AND status = 'ok'
                AND finished_at >= ? AND day BETWEEN ? AND ?
        """, (symbol, source, adjust, recheck_after, start, end))
        return {row["trade_date"] for row in available}, {row["trade_date"] for row in checked}

    def bounds(self, connection, symbol, source, adjust):
        return connection.execute("""
            SELECT min(trade_date), max(trade_date) FROM daily_prices
            WHERE symbol = ? AND source = ? AND adjust = ?
        """, (symbol, source, adjust)).fetchone()

    def status(self, connection):
        counts = connection.execute("""
            SELECT (SELECT count(*) FROM stock_info), (SELECT count(*) FROM daily_prices),
                   (SELECT count(*) FROM quote_snapshot), (SELECT count(*) FROM sync_records)
        """).fetchone()
        return {
            "path": str(self.path.resolve()),
            "counts": dict(zip(("stock_info", "daily_prices", "quote_snapshot", "sync_records"), counts)),
            "coverage": self.rows(connection, """
                SELECT symbol, source, adjust, count(*) AS row_count, min(trade_date) AS start_date,
                    max(trade_date) AS end_date, max(updated_at) AS updated_at
                FROM daily_prices GROUP BY symbol, source, adjust ORDER BY symbol, source, adjust
            """),
            "recent_syncs": self.rows(connection, """
                SELECT * FROM sync_records ORDER BY finished_at DESC LIMIT 10
            """),
        }
