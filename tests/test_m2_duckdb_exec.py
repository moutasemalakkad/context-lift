# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Milestone 2 tests: DuckDB first-class support, positional duplicate columns,
URI parsing, TABLE_GONE classification, and dialect-capability dispatch.

Covers DE-02 (executor side), DE-04, SA-01, SA-08 (dialect dispatch), SA-09.
"""
from __future__ import annotations

import sqlite3

import pytest

from context_lift.backends_db import (
    describe_tables,
    executor_dialect,
    make_executor,
    parse_db_spec,
    schema_text,
)
from context_lift.executor import (
    BigQueryExecutor,
    ExecResult,
    SQLiteExecutor,
    table_missing,
)
from context_lift.gate import TABLE_GONE, gate_one
from context_lift.profile import profile_values


def _seed_sqlite_dup(tmp_path):
    path = tmp_path / "dup.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE items(a INT, b INT)")
    con.execute("INSERT INTO items VALUES (10, 20), (30, 40)")
    con.commit()
    con.close()
    return path


def _seed_duckdb_multischema(tmp_path, name="warehouse.duckdb"):
    duckdb = pytest.importorskip("duckdb")
    path = tmp_path / name
    con = duckdb.connect(str(path))
    con.execute("CREATE SCHEMA finance")
    con.execute("CREATE SCHEMA sales")
    con.execute("CREATE TABLE orders(id INTEGER, status VARCHAR)")
    con.execute("INSERT INTO orders VALUES (1, 'Open'), (2, 'Closed'), (3, 'Open')")
    con.execute("CREATE TABLE finance.ledger(entry_id BIGINT, acct_code VARCHAR, amount DOUBLE)")
    con.execute(
        "INSERT INTO finance.ledger VALUES "
        "(10, 'REV', 100.0), (11, 'COGS', 40.0), (12, 'REV', 50.0)"
    )
    con.execute("CREATE TABLE sales.leads(lead_id INT, stage CHAR(10), source TEXT)")
    con.execute("INSERT INTO sales.leads VALUES (1, 'MQL', 'web'), (2, 'SQL', 'referral')")
    con.execute(
        "CREATE VIEW finance.rev_only AS "
        "SELECT entry_id, amount FROM finance.ledger WHERE acct_code = 'REV'"
    )
    con.close()
    return path


# ---------------------------------------------------------------------------
# DE-02 (executor side): Positional duplicate-column preservation
# ---------------------------------------------------------------------------

def test_duplicate_columns_preserved_identically_across_sqlite_and_duckdb(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    from context_lift.executor import DuckDBExecutor

    sq_path = _seed_sqlite_dup(tmp_path)
    du_path = tmp_path / "dup.duckdb"
    con = duckdb.connect(str(du_path))
    con.execute("CREATE TABLE items(a INTEGER, b INTEGER)")
    con.execute("INSERT INTO items VALUES (10, 20), (30, 40)")
    con.close()

    sq_ex = SQLiteExecutor(str(sq_path))
    du_ex = DuckDBExecutor(str(du_path))

    for sql, expected_cols, expected_pos in (
        ("SELECT a AS id, b AS id FROM items ORDER BY a", ("id", "id"), ((10, 20), (30, 40))),
        ("SELECT a, a FROM items ORDER BY a", ("a", "a"), ((10, 10), (30, 30))),
        ("SELECT a AS id, b AS id FROM items WHERE a < 0", ("id", "id"), ()),
    ):
        sq_res = sq_ex.execute(sql)
        du_res = du_ex.execute(sql)
        assert sq_res.ok and du_res.ok
        assert sq_res.columns == expected_cols
        assert du_res.columns == expected_cols
        assert sq_res.positional_rows == expected_pos
        assert du_res.positional_rows == expected_pos
        # Legacy list[dict] rows remain populated and aligned across engines
        assert sq_res.rows == du_res.rows


def test_bigquery_executor_populates_columns_and_positional_rows(monkeypatch):
    class FakeField:
        def __init__(self, name):
            self.name = name

    class FakeBQRow:
        def __init__(self, vals):
            self._vals = tuple(vals)

        def values(self):
            return self._vals

    class FakeRowIter:
        schema = [FakeField("id"), FakeField("id")]

        def __iter__(self):
            yield FakeBQRow((10, 20))
            yield FakeBQRow((30, 40))

    class FakeJob:
        total_bytes_processed = 100
        total_bytes_billed = 10_485_760

        def result(self, timeout=None, max_results=None):
            return FakeRowIter()

    class FakeClient:
        def __init__(self, **kw):
            pass

        def query(self, sql, job_config=None, location=None):
            return FakeJob()

    class FakeConfig:
        def __init__(self, **kw):
            self.settings = kw

    class FakeBQ:
        Client = FakeClient
        QueryJobConfig = FakeConfig

    monkeypatch.setattr("context_lift.executor._load_bigquery", lambda: FakeBQ)
    ex = BigQueryExecutor(project="billing")
    res = ex.execute("SELECT 10 AS id, 20 AS id")
    assert res.ok
    assert res.columns == ("id", "id")
    assert res.positional_rows == ((10, 20), (30, 40))
    assert res.rows == [{"id": 20}, {"id": 40}]


def test_exec_result_error_leaves_positional_rows_none():
    err = ExecResult(error="boom")
    assert err.ok is False
    assert err.columns == ()
    assert err.positional_rows is None


# ---------------------------------------------------------------------------
# DE-04: DuckDB missing table/view/schema classified as TABLE_GONE
# ---------------------------------------------------------------------------

def test_duckdb_missing_table_view_schema_classified_as_table_gone(tmp_path):
    pytest.importorskip("duckdb")
    from context_lift.executor import DuckDBExecutor

    db_path = _seed_duckdb_multischema(tmp_path)
    ex = DuckDBExecutor(str(db_path))

    # Missing table in default schema
    finding_tbl = gate_one("q1", "SELECT id FROM no_such_table", ex)
    assert finding_tbl.defects == (TABLE_GONE,)

    # Missing table in missing schema
    finding_schema = gate_one("q2", "SELECT id FROM ghost_schema.orders", ex)
    assert finding_schema.defects == (TABLE_GONE,)

    # Direct unit checks for DuckDB Catalog/Binder error variants
    for msg in (
        'CatalogException: Catalog Error: Table with name foo does not exist!',
        'CatalogException: Catalog Error: Table with name "s.foo" does not exist because schema "s" does not exist.',
        'CatalogException: Catalog Error: View with name v_old does not exist!',
        'CatalogException: Catalog Error: Schema with name missing_s does not exist!',
        'BinderException: Binder Error: Catalog "ghost_cat" does not exist!',
    ):
        assert table_missing(msg) is True, msg

    # Column errors remain EXEC_FAIL, NOT TABLE_GONE
    assert table_missing("BinderException: Binder Error: Referenced column 'nope' not found") is False
    assert table_missing("OperationalError: no such column: nope") is False


# ---------------------------------------------------------------------------
# SA-01 / SA-09: URI parsing (sqlite:///relative vs sqlite:////abs, bare .duckdb/.ddb)
# ---------------------------------------------------------------------------

def test_uri_parsing_for_sqlite_and_duckdb(tmp_path, monkeypatch):
    # SQLAlchemy convention: 3 slashes = relative, 4 slashes = absolute
    rel = parse_db_spec("sqlite:///relative.db")
    assert (rel.kind, rel.spec) == ("sqlite", "relative.db")

    rel_sub = parse_db_spec("sqlite:///sub/relative.db")
    assert (rel_sub.kind, rel_sub.spec) == ("sqlite", "sub/relative.db")

    abs_p = parse_db_spec("sqlite:////abs.db")
    assert (abs_p.kind, abs_p.spec) == ("sqlite", "/abs.db")

    abs_nested = parse_db_spec("sqlite:////tmp/dir/abs.db")
    assert (abs_nested.kind, abs_nested.spec) == ("sqlite", "/tmp/dir/abs.db")

    two_slash = parse_db_spec("sqlite://rel.db")
    assert (two_slash.kind, two_slash.spec) == ("sqlite", "rel.db")

    mem_sq = parse_db_spec("sqlite:///:memory:")
    assert (mem_sq.kind, mem_sq.spec) == ("sqlite", ":memory:")

    # Bare .duckdb and .ddb paths automatically route to DuckDB
    for raw in ("/tmp/warehouse.duckdb", "local.duckdb", "/data/analytics.ddb", "MIXED.DDB"):
        parsed = parse_db_spec(raw)
        assert parsed.kind == "duckdb", raw
        assert parsed.spec == raw

    # Explicit duckdb:// prefix still works for any filename
    prefixed = parse_db_spec("duckdb:///tmp/custom.db")
    assert prefixed.kind == "duckdb"
    assert prefixed.spec == "duckdb:///tmp/custom.db"

    # End-to-end make_executor works on sqlite:///relative.db, sqlite:////abs.db, and bare .duckdb
    sq_file = _seed_sqlite_dup(tmp_path)
    ex_abs = make_executor(f"sqlite:///{sq_file}")  # 4 slashes because sq_file starts with /
    assert isinstance(ex_abs, SQLiteExecutor)
    assert ex_abs.database == str(sq_file)
    assert ex_abs.execute("SELECT COUNT(*) AS n FROM items").rows == [{"n": 2}]

    monkeypatch.chdir(tmp_path)
    ex_rel = make_executor("sqlite:///dup.db")
    assert isinstance(ex_rel, SQLiteExecutor)
    assert ex_rel.database == "dup.db"
    assert ex_rel.execute("SELECT COUNT(*) AS n FROM items").rows == [{"n": 2}]

    pytest.importorskip("duckdb")
    from context_lift.executor import DuckDBExecutor

    du_file = _seed_duckdb_multischema(tmp_path, name="bare_auto.duckdb")
    ex_du = make_executor(str(du_file))
    assert isinstance(ex_du, DuckDBExecutor)
    assert ex_du.execute("SELECT COUNT(*) AS n FROM finance.ledger").rows == [{"n": 3}]

    ddb_file = _seed_duckdb_multischema(tmp_path, name="bare_auto.ddb")
    ex_ddb = make_executor(str(ddb_file))
    assert isinstance(ex_ddb, DuckDBExecutor)
    assert ex_ddb.execute("SELECT COUNT(*) AS n FROM sales.leads").rows == [{"n": 2}]


# ---------------------------------------------------------------------------
# DE-04 / SA-09: Multi-schema DuckDB describe_tables, schema_text (no ;;), profile
# ---------------------------------------------------------------------------

def test_multischema_duckdb_describe_tables_schema_text_and_profile(tmp_path):
    pytest.importorskip("duckdb")
    db_path = _seed_duckdb_multischema(tmp_path)
    ex = make_executor(str(db_path))

    # describe_tables reads all base tables across main, finance, sales without CatalogException
    tables = describe_tables(ex)
    by_qualified = {t.qualified: t for t in tables}
    assert set(by_qualified) == {"finance.ledger", "main.orders", "sales.leads"}
    assert [c.name for c in by_qualified["finance.ledger"].columns] == [
        "entry_id", "acct_code", "amount",
    ]
    assert by_qualified["finance.ledger"].dataset == "finance"
    assert by_qualified["sales.leads"].dataset == "sales"

    # Filtering by schema.table works
    filtered = describe_tables(ex, tables=["finance.ledger"])
    assert [t.qualified for t in filtered] == ["finance.ledger"]

    # Filtering by datasets (schemas) works
    sales_only = describe_tables(ex, datasets=["sales"])
    assert [t.qualified for t in sales_only] == ["sales.leads"]

    # draft_documents works end-to-end across all schemas without CatalogException
    from context_lift.draft import draft_documents
    docs = draft_documents(tables)
    assert set(docs) == {"finance.ledger.md", "main.orders.md", "sales.leads.md"}
    assert "# finance.ledger" in docs["finance.ledger.md"]
    assert "| acct_code | VARCHAR |" in docs["finance.ledger.md"]

    # schema_text emits valid CREATE TABLE DDL with NO double semicolons (;;)
    ddl = schema_text(ex)
    assert ";;" not in ddl
    assert "CREATE TABLE finance.ledger (" in ddl
    assert "CREATE TABLE main.orders (" in ddl
    assert "CREATE TABLE sales.leads (" in ddl
    assert "acct_code VARCHAR" in ddl

    # profile_values returns real non-zero VARCHAR/TEXT/CHAR column profiles across schemas
    profiled = profile_values(ex, max_values=20)
    by_col = {(c.table, c.column): c for c in profiled}
    assert ("finance.ledger", "acct_code") in by_col
    assert by_col[("finance.ledger", "acct_code")].values == ("REV", "COGS")
    assert by_col[("finance.ledger", "acct_code")].rows == 3
    assert ("main.orders", "status") in by_col
    assert by_col[("main.orders", "status")].values == ("Open", "Closed")
    assert ("sales.leads", "stage") in by_col
    assert set(by_col[("sales.leads", "stage")].values) == {"MQL", "SQL"}
    assert ("sales.leads", "source") in by_col
    assert set(by_col[("sales.leads", "source")].values) == {"web", "referral"}


def test_schema_text_strips_trailing_semicolon_to_avoid_double_semicolons():
    class FakeSQLiteWithTrailingSemi:
        kind = "sqlite"

        def execute(self, sql: str) -> ExecResult:
            return ExecResult(rows=[
                {"name": "emp", "sql": "CREATE TABLE emp(id INT);  "},
                {"name": "dept", "sql": "CREATE TABLE dept(id INT)"},
            ])

    ddl = schema_text(FakeSQLiteWithTrailingSemi())
    assert ";;" not in ddl
    assert ddl == "CREATE TABLE emp(id INT);\nCREATE TABLE dept(id INT);\n"


# ---------------------------------------------------------------------------
# SA-08: Explicit dialect capability dispatch (no SQLite-only SQL on custom executors)
# ---------------------------------------------------------------------------

def test_custom_executor_dialect_dispatch_never_runs_sqlite_only_sql():
    class CustomUnsupportedExecutor:
        kind = "oracle"

        def __init__(self):
            self.queries: list[str] = []

        def execute(self, sql: str) -> ExecResult:
            self.queries.append(sql)
            return ExecResult(rows=[])

    class CustomPostgresExecutor:
        kind = "postgres"

        def __init__(self):
            self.queries: list[str] = []

        def execute(self, sql: str) -> ExecResult:
            self.queries.append(sql)
            return ExecResult(rows=[])

    class UntaggedProtocolExecutor:
        def __init__(self):
            self.queries: list[str] = []

        def execute(self, sql: str) -> ExecResult:
            self.queries.append(sql)
            return ExecResult(rows=[])

    unsupported = CustomUnsupportedExecutor()
    assert executor_dialect(unsupported) == "oracle"
    for fn in (describe_tables, schema_text, profile_values):
        with pytest.raises(NotImplementedError):
            fn(unsupported)
    assert unsupported.queries == []

    # First-class Postgres executor uses information_schema, never sqlite_master
    pg = CustomPostgresExecutor()
    assert executor_dialect(pg) == "postgres"
    describe_tables(pg)
    assert pg.queries
    assert all("sqlite_master" not in q.lower() for q in pg.queries)

    untagged = UntaggedProtocolExecutor()
    assert executor_dialect(untagged) == "unknown"
    for fn in (describe_tables, schema_text, profile_values):
        with pytest.raises(NotImplementedError):
            fn(untagged)
    assert untagged.queries == []


def test_single_schema_duckdb_uses_bare_names_and_profiles_varchar(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    path = tmp_path / "single.duckdb"
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE users(id INT, tier VARCHAR)")
    con.execute("INSERT INTO users VALUES (1, 'free'), (2, 'pro')")
    con.close()

    ex = make_executor(str(path))
    tables = describe_tables(ex)
    assert [(t.name, t.qualified, t.dataset) for t in tables] == [("users", "users", None)]
    assert schema_text(ex) == "CREATE TABLE users (\n  id INTEGER,\n  tier VARCHAR\n);\n"
    profiled = profile_values(ex)
    assert [(c.table, c.column, c.values) for c in profiled] == [
        ("users", "tier", ("free", "pro")),
    ]
