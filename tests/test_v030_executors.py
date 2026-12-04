# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Offline unit tests for Phase 1.1 multi-warehouse fail-closed executors
(PostgresExecutor, SnowflakeExecutor, DatabricksExecutor) and RLS role honoring."""
from __future__ import annotations

import pytest

from context_lift.backends_db import describe_tables, make_executor, parse_db_spec
from context_lift.executor import (
    DatabricksExecutor,
    Executor,
    PostgresExecutor,
    SnowflakeExecutor,
    parse_databricks_uri,
    parse_snowflake_uri,
    read_only_violation,
)


class _FakeCursor:
    def __init__(self, rows=None, columns=None, *, fail_on=None, bytes_scanned=None, cost_usd=None):
        self._rows = list(rows or [])
        self._idx = 0
        self.description = [(c,) for c in (columns or [])]
        self._fail_on = fail_on
        self.executed: list[str] = []
        self.bytes_scanned = bytes_scanned
        self.cost_usd = cost_usd
        self.closed = False

    def execute(self, sql: str):
        self.executed.append(sql)
        if self._fail_on and self._fail_on(sql):
            raise RuntimeError("canceling statement due to statement timeout")

    def fetchmany(self, size: int):
        if self._idx >= len(self._rows):
            return []
        chunk = self._rows[self._idx : self._idx + size]
        self._idx += len(chunk)
        return chunk

    def close(self):
        self.closed = True


class _FakeConn:
    def __init__(self, cursor_factory):
        self._factory = cursor_factory
        self.cursors: list[_FakeCursor] = []
        self.closed = False

    def cursor(self):
        cur = self._factory()
        self.cursors.append(cur)
        return cur

    def close(self):
        self.closed = True


def test_parse_db_spec_routes_all_six_warehouses():
    assert parse_db_spec("demo.sqlite").kind == "sqlite"
    assert parse_db_spec("duckdb://local.duckdb").kind == "duckdb"
    assert parse_db_spec("bq://my-proj/ds").kind == "bigquery"

    pg = parse_db_spec("postgresql://user:pw@db.internal:5432/analytics?role=finance_ro")
    assert pg.kind == "postgres"
    assert pg.role == "finance_ro"

    pg2 = parse_db_spec("postgres://localhost/mydb")
    assert pg2.kind == "postgres"

    sf = parse_db_spec("snowflake://alice@xy12345.us-east-1/PROD_DB/FINANCE?warehouse=WH_XS&role=FINANCE_ANALYST")
    assert sf.kind == "snowflake"
    assert sf.project == "PROD_DB"
    assert sf.dataset == "FINANCE"
    assert sf.role == "FINANCE_ANALYST"

    dbx = parse_db_spec("databricks://adb-123.azuredatabricks.net/sql/1.0/warehouses/abc?catalog=main&schema=finance&role=analyst")
    assert dbx.kind == "databricks"
    assert dbx.project == "main"
    assert dbx.dataset == "finance"
    assert dbx.role == "analyst"


def test_postgres_executor_enforces_read_only_session_timeout_and_rls_role():
    captured_dsns: list[str] = []
    conns: list[_FakeConn] = []

    def fake_connect(dsn: str):
        captured_dsns.append(dsn)
        call_n = {"n": 0}

        def make_cur():
            call_n["n"] += 1
            if call_n["n"] == 1:
                return _FakeCursor()
            return _FakeCursor(rows=[(1, "NA", 1200.0)], columns=["id", "region", "rev"])

        conn = _FakeConn(make_cur)
        conns.append(conn)
        return conn

    ex = PostgresExecutor(
        "postgresql://svc@pg.local:5432/prod?role=uri_role",
        timeout_seconds=15.0,
        db_role="finance_reader",
        connect_fn=fake_connect,
    )
    assert isinstance(ex, Executor)
    res = ex.execute("SELECT id, region, rev FROM fin_orders")
    assert res.ok
    assert res.columns == ("id", "region", "rev")
    assert res.rows == [{"id": 1, "region": "NA", "rev": 1200.0}]
    assert "role=" not in captured_dsns[0]

    setup_sqls = conns[0].cursors[0].executed
    assert "SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY" in setup_sqls
    assert "SET statement_timeout = 15000" in setup_sqls
    assert 'SET ROLE "finance_reader"' in setup_sqls
    assert conns[0].closed


def test_postgres_executor_blocks_writes_multistmt_and_pg_exfiltration():
    called = {"count": 0}

    def fail_if_called(_dsn: str):
        called["count"] += 1
        raise AssertionError("driver must not be contacted for forbidden SQL")

    ex = PostgresExecutor("postgresql://localhost/db", connect_fn=fail_if_called)
    for bad_sql in (
        "DELETE FROM fin_orders",
        "WITH x AS (UPDATE fin_orders SET rev = 0 RETURNING *) SELECT * FROM x",
        "SELECT 1; DROP TABLE fin_orders",
        "SELECT pg_read_file('/etc/passwd')",
        "SELECT * FROM dblink('host=evil', 'SELECT 1') AS t(a int)",
        "SELECT set_config('transaction_read_only', 'off', false)",
        "COPY fin_orders TO '/tmp/dump.csv'",
    ):
        res = ex.execute(bad_sql)
        assert not res.ok, f"expected refusal for: {bad_sql}"
        assert "rejected" in (res.error or "").lower()
    assert called["count"] == 0


def test_role_validation_rejects_sql_injection():
    with pytest.raises(ValueError, match="invalid --db-role"):
        PostgresExecutor("postgresql://localhost/db", db_role='reader"; DROP TABLE x; --', connect_fn=lambda _: None)
    with pytest.raises(ValueError, match="invalid --db-role"):
        SnowflakeExecutor("snowflake://acct/db/sch", db_role="ROLE; DROP TABLE x", connect_fn=lambda **_: None)
    with pytest.raises(ValueError, match="invalid --db-role"):
        DatabricksExecutor("databricks://host/sql/1.0/wh", db_role="a b", connect_fn=lambda **_: None)


def test_snowflake_executor_role_timeout_row_cap_and_metadata():
    connect_kwargs: list[dict] = []
    conns: list[_FakeConn] = []

    def fake_connect(**kwargs):
        connect_kwargs.append(kwargs)
        conn = _FakeConn(
            lambda: _FakeCursor(
                rows=[(1,), (2,), (3,)],
                columns=["n"],
                bytes_scanned=2_048_000,
                cost_usd=0.0025,
            )
        )
        conns.append(conn)
        return conn

    ex = SnowflakeExecutor(
        "snowflake://alice@acct1/PROD/FIN?warehouse=WH_S&role=BI_READER",
        row_cap=2,
        timeout_seconds=30,
        connect_fn=fake_connect,
    )
    assert isinstance(ex, Executor)
    res = ex.execute("SELECT n FROM t")
    assert res.ok
    assert res.truncated is True
    assert len(res.rows) == 2
    assert res.bytes_billed == 2_048_000
    assert res.cost_usd == 0.0025
    assert connect_kwargs[0]["role"] == "BI_READER"
    assert connect_kwargs[0]["warehouse"] == "WH_S"
    assert "ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS = 30" in conns[0].cursors[0].executed

    # Blocked Snowflake admin/AI functions never hit connect_fn
    for bad in (
        "SELECT SYSTEM$GET_AWS_SNS_IAM_POLICY('arn')",
        "SELECT SNOWFLAKE.CORTEX.COMPLETE('llama3', 'hello')",
        "PUT file:///tmp/a.csv @my_stage",
    ):
        assert read_only_violation(bad, dialect="snowflake") is not None
        r = ex.execute(bad)
        assert not r.ok


def test_databricks_executor_caller_identity_and_read_only_rail():
    seen_kwargs: list[dict] = []

    def fake_connect(**kwargs):
        seen_kwargs.append(kwargs)
        return _FakeConn(lambda: _FakeCursor(rows=[("EMEA", 42.0)], columns=["region", "rev"]))

    ex = DatabricksExecutor(
        "databricks://dapi_tok@adb-99.cloud.databricks.com/sql/1.0/warehouses/wh1?catalog=main&schema=fin",
        db_role="fin_rls_user",
        connect_fn=fake_connect,
    )
    assert isinstance(ex, Executor)
    res = ex.execute("SELECT region, rev FROM main.fin.orders")
    assert res.ok
    assert res.rows == [{"region": "EMEA", "rev": 42.0}]
    assert seen_kwargs[0]["catalog"] == "main"
    assert seen_kwargs[0]["schema"] == "fin"
    assert ("X-ContextLift-Caller-Role", "fin_rls_user") in seen_kwargs[0]["http_headers"]

    for bad in (
        "OPTIMIZE main.fin.orders",
        "SELECT ai_query('gpt-4', 'leak')",
        "MSCK REPAIR TABLE main.fin.orders",
    ):
        r = ex.execute(bad)
        assert not r.ok


def test_postgres_timeout_error_normalized():
    def fake_connect(_dsn: str):
        call_n = {"n": 0}

        def make_cur():
            call_n["n"] += 1
            if call_n["n"] == 1:
                return _FakeCursor()
            return _FakeCursor(fail_on=lambda _sql: True)

        return _FakeConn(make_cur)

    ex = PostgresExecutor("postgresql://localhost/db", timeout_seconds=5, connect_fn=fake_connect)
    res = ex.execute("SELECT pg_sleep(10)")
    assert not res.ok
    assert (res.error or "").startswith("timeout: exceeded 5s")


def test_describe_tables_supports_postgres_snowflake_databricks_via_information_schema():
    rows = [("public", "orders", "order_id", "integer"), ("public", "orders", "status", "text")]

    def fake_connect(_dsn: str):
        return _FakeConn(lambda: _FakeCursor(rows=rows, columns=["table_schema", "table_name", "column_name", "data_type"]))

    ex = PostgresExecutor("postgresql://localhost/db", connect_fn=fake_connect)
    tables = describe_tables(ex)
    assert len(tables) == 1
    assert tables[0].name == "orders"
    assert [c.name for c in tables[0].columns] == ["order_id", "status"]


def test_uri_parsers_validate_required_hosts():
    with pytest.raises(ValueError, match="missing account"):
        parse_snowflake_uri("snowflake:///db/schema")
    with pytest.raises(ValueError, match="missing server hostname"):
        parse_databricks_uri("databricks:///sql/1.0/wh")


def test_missing_optional_driver_raises_import_error_cleanly(monkeypatch):
    import context_lift.executor as ex_mod

    monkeypatch.setattr(ex_mod, "_load_psycopg", lambda: (_ for _ in ()).throw(ImportError("No module named 'psycopg'")))
    with pytest.raises(ImportError, match="psycopg"):
        make_executor("postgresql://localhost/db")
