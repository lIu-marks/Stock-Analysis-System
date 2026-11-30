"""资金流隔离表、验证审计及正式数据版本。"""

import json

from .storage import _query_json


COLUMNS = """
    validation_reference UUID PRIMARY KEY, run_id UUID NOT NULL,
    scope VARCHAR NOT NULL, symbol VARCHAR NOT NULL, name VARCHAR, exchange VARCHAR,
    interval VARCHAR NOT NULL, trade_date DATE NOT NULL, data_timestamp TIMESTAMPTZ,
    fetched_at TIMESTAMPTZ NOT NULL, validated_at TIMESTAMPTZ NOT NULL,
    data_source VARCHAR NOT NULL, upstream_source VARCHAR NOT NULL, source_endpoint VARCHAR NOT NULL,
    source_schema_version VARCHAR NOT NULL, definition VARCHAR NOT NULL,
    observation_key VARCHAR NOT NULL, fingerprint VARCHAR NOT NULL,
    payload JSON NOT NULL, raw_payload JSON NOT NULL
"""
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS moneyflow_staging (
    {COLUMNS}, validation_status VARCHAR NOT NULL CHECK (validation_status IN ('PARTIAL','UNVERIFIED'))
);
CREATE TABLE IF NOT EXISTS moneyflow_observations (
    {COLUMNS}, validation_status VARCHAR NOT NULL CHECK (validation_status = 'VERIFIED')
);
CREATE TABLE IF NOT EXISTS moneyflow_validation_log (
    validation_reference UUID PRIMARY KEY, run_id UUID NOT NULL, observation_key VARCHAR NOT NULL,
    symbol VARCHAR NOT NULL, trade_date DATE, status VARCHAR NOT NULL, checked_at TIMESTAMPTZ NOT NULL,
    evidence JSON NOT NULL, policy JSON NOT NULL
);
CREATE TABLE IF NOT EXISTS moneyflow_sync_log (
    run_id UUID PRIMARY KEY, scope VARCHAR NOT NULL, symbol VARCHAR,
    interval VARCHAR NOT NULL, upstream_source VARCHAR NOT NULL,
    start_date DATE, end_date DATE, started_at TIMESTAMPTZ NOT NULL, finished_at TIMESTAMPTZ,
    status VARCHAR NOT NULL, details JSON NOT NULL
);
CREATE INDEX IF NOT EXISTS moneyflow_observation_key ON moneyflow_observations (observation_key);
CREATE INDEX IF NOT EXISTS moneyflow_stage_key ON moneyflow_staging (observation_key);
"""


def require_schema(con):
    from .models import DataError
    if not con.execute("""
        SELECT count(*) FROM information_schema.tables WHERE table_name = 'moneyflow_sync_log'
    """).fetchone()[0]:
        raise DataError("数据库尚未安装资金流结构，请使用 migrate 并指定备份")


def save_observations(con, table, items):
    if not items:
        return 0
    con.execute(f"CREATE TEMP TABLE incoming_flow AS SELECT * FROM {table} WHERE false")
    con.executemany("INSERT INTO incoming_flow VALUES (" + ",".join("?" for _ in items[0]) + ")", items)
    con.execute(f"""
        DELETE FROM incoming_flow AS i USING (
            SELECT o.observation_key, o.fingerprint, o.validation_status
            FROM {table} o JOIN moneyflow_sync_log s USING (run_id)
            WHERE s.status='ok'
            QUALIFY row_number() OVER (PARTITION BY o.observation_key ORDER BY o.validated_at DESC,
                                      o.validation_reference DESC)=1
        ) AS previous
        WHERE i.observation_key=previous.observation_key AND i.fingerprint=previous.fingerprint
              AND i.validation_status=previous.validation_status
    """)
    count = con.execute("SELECT count(*) FROM incoming_flow").fetchone()[0]
    con.execute(f"INSERT INTO {table} SELECT * FROM incoming_flow")
    con.execute("DROP TABLE incoming_flow")
    return count


def read_rows(storage, con, symbol, scope, upstream, interval, start, end):
    rows = storage.rows(con, """
        SELECT o.* EXCLUDE (raw_payload, fingerprint)
        FROM moneyflow_observations o JOIN moneyflow_sync_log s USING (run_id)
        WHERE s.status='ok' AND o.symbol=? AND o.scope=? AND o.upstream_source=? AND o.interval=?
            AND o.trade_date BETWEEN ? AND ?
        QUALIFY row_number() OVER (PARTITION BY o.observation_key ORDER BY o.validated_at DESC,
                                  o.validation_reference DESC)=1
        ORDER BY o.trade_date, o.fetched_at
    """, (symbol, scope, upstream, interval, start, end))
    for row in rows:
        row["payload"] = json.loads(row["payload"])
    return rows
