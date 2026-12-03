# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Security and sandbox tests for the SQL lexer, executors, clean_sql, and SQLi quoting.

Covers Milestone 1 items 1 and 2 (S-01, S-02, S-03, S-04, S-05, S-06, F-18):
- Dialect-aware state-machine SQL lexer (SQLite, DuckDB, BigQuery).
- Structural single-statement read-only validation without false positives on column names.
- Normalized remote/external and DuckDB filesystem/metadata function blocking.
- Fail-closed DuckDBExecutor and SQLiteExecutor lockdowns.
- Uniform row cap, timeout, and result byte ceiling enforcement.
- Lexer-based clean_sql statement boundary handling.
- Dialect-safe identifier and literal quoting in profile.py and backends_db.py.
"""
from __future__ import annotations

import sqlite3
from unittest.mock import MagicMock

import pytest

from context_lift.backends_db import (
    demand_sql,
    describe_tables,
    make_executor,
    query_log_sql,
)
from context_lift.executor import (
    BigQueryExecutor,
    ExecResult,
    NOT_READ_ONLY,
    SQLiteExecutor,
    is_read_only,
    read_only_violation,
    strip_comments_and_mask_literals,
)
from context_lift.generate import clean_sql
from context_lift.profile import profile_values


def _seed_sqlite(tmp_path, name="sandbox.db"):
    path = tmp_path / name
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE emp(id INT, name TEXT, age INT)")
    con.executemany(
        "INSERT INTO emp VALUES (?, ?, ?)",
        [(1, "ann", 30), (2, "bob", 40)],
    )
    con.commit()
    con.close()
    return path


def _seed_duckdb(tmp_path, name="sandbox.duckdb"):
    duckdb = pytest.importorskip("duckdb")
    path = tmp_path / name
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE emp(id INTEGER, name VARCHAR, age INTEGER)")
    con.execute("INSERT INTO emp VALUES (1, 'ann', 30), (2, 'bob', 40)")
    con.close()
    return path


# ---------------------------------------------------------------------------
# S-01 / S-03 / S-04: DuckDB lexical constructs and bypass prevention
# ---------------------------------------------------------------------------

def test_duckdb_nested_block_comments_valid_and_bypass_blocked():
    # Valid nested block comment in DuckDB
    assert read_only_violation("SELECT /* outer /* inner */ still comment */ 1") is None
    assert read_only_violation(
        "SELECT /* outer /* inner */ still comment */ 1", dialect="duckdb"
    ) is None

    # Attack: quote inside second half of nested comment desyncs non-nested lexers
    attack = "SELECT /* /* */ ' */ ; DROP TABLE emp -- '"
    assert read_only_violation(attack) == NOT_READ_ONLY
    assert read_only_violation(attack, dialect="duckdb") == NOT_READ_ONLY

    # Unterminated nested block comment must fail closed
    assert read_only_violation("SELECT /* outer /* inner */ 1") == NOT_READ_ONLY
    assert read_only_violation("SELECT /* outer /* inner */ 1", dialect="duckdb") == NOT_READ_ONLY

    # Dialect differential: hidden write after first */ executes on SQLite/BigQuery
    diff_attack = "SELECT /* /* */ ; DROP TABLE emp -- */ 1"
    assert read_only_violation(diff_attack, dialect="sqlite") == NOT_READ_ONLY
    assert read_only_violation(diff_attack, dialect="bigquery") == NOT_READ_ONLY


def test_duckdb_dollar_quoted_strings_valid_and_bypass_blocked():
    # Valid dollar-quoted strings
    assert read_only_violation("SELECT $$hello; DROP TABLE emp$$") is None
    assert read_only_violation("SELECT $tag$hello ' ; DROP TABLE emp$tag$") is None
    assert read_only_violation("SELECT $$hello; DROP TABLE emp$$", dialect="duckdb") is None
    assert read_only_violation("SELECT $t1$a'b;c$t1$", dialect="duckdb") is None

    # Attacks: apostrophe inside $$ or $tag$ hides a trailing DROP from naive lexers
    assert read_only_violation("SELECT $$ ' $$; DROP TABLE emp -- '") == NOT_READ_ONLY
    assert read_only_violation("SELECT $x$ ' $x$; DROP TABLE emp -- '") == NOT_READ_ONLY
    assert read_only_violation(
        "SELECT $$ ' $$; DROP TABLE emp -- '", dialect="duckdb"
    ) == NOT_READ_ONLY
    assert read_only_violation(
        "SELECT $tag$ ' $tag$; DROP TABLE emp -- '", dialect="duckdb"
    ) == NOT_READ_ONLY

    # Unterminated dollar-quoted strings must fail closed
    assert read_only_violation("SELECT $$unterminated") == NOT_READ_ONLY
    assert read_only_violation("SELECT $tag$unterminated") == NOT_READ_ONLY


def test_duckdb_escape_strings_valid_and_bypass_blocked():
    assert read_only_violation("SELECT E'it\\'s ok'", dialect="duckdb") is None
    assert read_only_violation("SELECT E'a''b'", dialect="duckdb") is None
    assert read_only_violation("SELECT e'line1\\nline2'") is None

    # Attack: E'\'' closes at second quote in DuckDB, exposing DROP TABLE
    assert read_only_violation("SELECT E'\\''; DROP TABLE emp -- '") == NOT_READ_ONLY
    assert read_only_violation(
        "SELECT E'\\''; DROP TABLE emp -- '", dialect="duckdb"
    ) == NOT_READ_ONLY
    assert read_only_violation("SELECT E'unterminated", dialect="duckdb") == NOT_READ_ONLY


@pytest.mark.parametrize("sql", [
    "SET threads = 1",
    "SET enable_external_access = true",
    "SET lock_configuration = false",
    "RESET threads",
    "COPY emp TO '/tmp/out.csv'",
    "COPY (SELECT * FROM emp) TO '/tmp/out.csv'",
    "EXPORT DATABASE '/tmp/out'",
    "IMPORT DATABASE '/tmp/in'",
    "INSTALL httpfs",
    "LOAD httpfs",
    "ATTACH '/tmp/other.db' AS other",
    "DETACH other",
    "CALL pragma_database_list()",
    "VACUUM",
    "CHECKPOINT",
    "USE main",
    "PREPARE q AS SELECT 1",
    "EXECUTE q",
    "DEALLOCATE q",
    "BEGIN TRANSACTION",
    "DECLARE x INT64 DEFAULT 1",
    "GRANT SELECT ON emp TO bob",
    "REVOKE SELECT ON emp FROM bob",
    "UPSERT INTO emp VALUES (1, 'a', 2)",
    "MERGE INTO emp USING other ON emp.id = other.id WHEN MATCHED THEN DELETE",
])
def test_write_ddl_dcl_and_session_commands_blocked(sql):
    assert read_only_violation(sql) == NOT_READ_ONLY


@pytest.mark.parametrize("sql", [
    "SELECT * FROM read_csv('/etc/passwd')",
    "SELECT * FROM read_parquet('/tmp/x.parquet')",
    "SELECT * FROM read_json('/tmp/x.json')",
    "SELECT * FROM read_text('/etc/passwd')",
    "SELECT * FROM main.read_csv('/etc/passwd')",
    'SELECT * FROM "read_csv"(\'/etc/passwd\')',
    "SELECT * FROM parquet_scan('/tmp/x.parquet')",
    "SELECT * FROM csv_scan('/tmp/x.csv')",
    "SELECT * FROM sqlite_scan('/tmp/x.db', 't')",
    "SELECT * FROM postgres_scan('conn', 'public', 't')",
    "SELECT * FROM sniff_csv('/etc/passwd')",
    "SELECT * FROM glob('/etc/*')",
    "SELECT glob('/etc/*')",
    "SELECT * FROM duckdb_secrets()",
    "SELECT * FROM duckdb_settings()",
    "SELECT * FROM duckdb_databases()",
    "SELECT * FROM duckdb_extensions()",
    "SELECT * FROM duckdb_functions()",
    "SELECT * FROM duckdb_tables()",
    "SELECT * FROM duckdb_tables",
    "SELECT * FROM main.duckdb_tables",
    "SELECT * FROM duckdb_columns()",
    "SELECT * FROM duckdb_columns",
    "SELECT * FROM duckdb_views()",
    "SELECT * FROM duckdb_views",
    "SELECT * FROM duckdb_schemas()",
    "SELECT * FROM duckdb_tables_info()",
    "SELECT * FROM main.duckdb_secrets()",
    "SELECT current_setting('threads')",
    "SELECT main.current_setting('enable_external_access')",
    "SELECT * FROM emp, duckdb_tables",
    "SELECT * FROM pragma_database_list()",
    "SELECT * FROM pragma_storage_info('emp')",
    "SELECT * FROM pragma_version()",
    "SELECT * FROM sqlite_attach('/tmp/x.db')",
    "SELECT * FROM postgres_attach('conn')",
    "SELECT * FROM http_get('https://example.com')",
    "SELECT * FROM iceberg_scan('/tmp/x')",
    "SELECT * FROM iceberg_metadata('/tmp/x')",
    "SELECT * FROM delta_scan('/tmp/x')",
    "SELECT * FROM delta_metadata('/tmp/x')",
])
def test_duckdb_file_network_and_metadata_functions_blocked(sql):
    reason = read_only_violation(sql)
    assert reason is not None, f"{sql!r} was allowed"


def test_duckdb_dialect_blocks_glob_and_pragma_table_info_unconditionally():
    assert read_only_violation("SELECT glob('a*', name) FROM emp", dialect="duckdb") is not None
    assert read_only_violation(
        "SELECT * FROM pragma_table_info('emp')", dialect="duckdb"
    ) is not None


# ---------------------------------------------------------------------------
# S-01 / S-03: BigQuery lexical constructs and normalized remote-call blocking
# ---------------------------------------------------------------------------

def test_bigquery_hash_comments_valid_and_bypass_blocked():
    assert read_only_violation("SELECT 1 # comment mentioning DROP TABLE emp") is None
    assert read_only_violation(
        "SELECT 1 # comment mentioning DROP TABLE emp", dialect="bigquery"
    ) is None

    # Attack: apostrophe in # comment hides trailing DROP from lexers ignorant of #
    attack = "SELECT 1 # '\n ; DROP TABLE emp -- '"
    assert read_only_violation(attack) == NOT_READ_ONLY
    assert read_only_violation(attack, dialect="bigquery") == NOT_READ_ONLY


def test_bigquery_backslash_escapes_triple_quotes_and_raw_strings():
    assert read_only_violation("SELECT 'it\\'s fine'", dialect="bigquery") is None
    assert read_only_violation('SELECT "say \\"hi\\""', dialect="bigquery") is None
    assert read_only_violation("SELECT '''line1\n; DROP TABLE emp\nline2'''") is None
    assert read_only_violation('SELECT """a; DROP TABLE emp"""') is None
    assert read_only_violation("SELECT r'\\b(shop|ops)\\b'") is None
    assert read_only_violation("SELECT R'a\\'b'") is None
    assert read_only_violation("SELECT rb'bytes; data'") is None
    assert read_only_violation("SELECT r'''multi; line'''") is None

    # Attacks exploiting backslash escapes, triple quotes, and raw strings
    for attack in (
        "SELECT '\\''; DROP TABLE emp -- '",
        'SELECT "\\""; DROP TABLE emp -- "',
        "SELECT '''a'''; DROP TABLE emp -- '",
        'SELECT """a"""; DROP TABLE emp -- "',
        "SELECT r'\\''; DROP TABLE emp -- '",
        "SELECT R'\\''; DROP TABLE emp -- '",
        "SELECT rb'\\''; DROP TABLE emp -- '",
        "SELECT '''unterminated",
        'SELECT """unterminated',
        "SELECT r'unterminated",
    ):
        assert read_only_violation(attack) == NOT_READ_ONLY, attack
        assert read_only_violation(attack, dialect="bigquery") == NOT_READ_ONLY, attack

    # Dialect differential: \' is NOT an escape in SQLite or non-E DuckDB strings
    sqlite_diff = "SELECT 'a\\' ; DROP TABLE emp -- '"
    assert read_only_violation(sqlite_diff, dialect="sqlite") == NOT_READ_ONLY
    assert read_only_violation(sqlite_diff, dialect="duckdb") == NOT_READ_ONLY


@pytest.mark.parametrize("sql,expected_name", [
    ("SELECT `AI`.`GENERATE`('prompt')", "AI.GENERATE"),
    ("SELECT AI . GENERATE ('prompt')", "AI.GENERATE"),
    ("SELECT AI /* c */ . /* c */ GENERATE_TEXT('prompt')", "AI.GENERATE_TEXT"),
    ('SELECT "AI"."GENERATE_BOOL"(\'prompt\')', "AI.GENERATE_BOOL"),
    ("SELECT `AI.GENERATE`('prompt')", "AI.GENERATE"),
    ("SELECT `EXTERNAL_QUERY`('conn', 'DELETE FROM t')", "EXTERNAL_QUERY"),
    ("SELECT EXTERNAL_QUERY ('conn', 'SELECT 1')", "EXTERNAL_QUERY"),
    ("SELECT * FROM ML.FORECAST(MODEL `p.d.m`, STRUCT(30 AS horizon))", "ML.FORECAST"),
    ("SELECT * FROM ML.PREDICT(MODEL `p.d.m`, TABLE t)", "ML.PREDICT"),
    ("SELECT * FROM `ML` . `PREDICT` (MODEL `p.d.m`, TABLE t)", "ML.PREDICT"),
    ("SELECT * FROM ML.GENERATE_TEXT(MODEL `p.d.m`, TABLE t)", "ML.GENERATE_TEXT"),
    ("SELECT OBJ.GET_ACCESS_URL(ref, 'r') FROM t", "OBJ.GET_ACCESS_URL"),
    ("SELECT `OBJ`.`GET_ACCESS_URL`(ref, 'r') FROM t", "OBJ.GET_ACCESS_URL"),
    ("SELECT * FROM EXTERNAL_OBJECT_TRANSFORM(TABLE t, ARRAY['x'])", "EXTERNAL_OBJECT_TRANSFORM"),
    ("SELECT [AI.GENERATE('prompt')]", "AI.GENERATE"),
    ("SELECT [EXTERNAL_QUERY('conn', 'DELETE FROM t')]", "EXTERNAL_QUERY"),
])
def test_normalized_bigquery_outside_calls_blocked(sql, expected_name):
    reason = read_only_violation(sql)
    assert reason is not None, f"{sql!r} was allowed"
    assert expected_name in reason
    assert "outside the warehouse" in reason


# ---------------------------------------------------------------------------
# S-01 / F-18: SQLite bracket identifiers, valid read queries, CTE writes
# ---------------------------------------------------------------------------

def test_sqlite_bracket_identifiers_valid_and_obfuscated_calls_blocked():
    assert read_only_violation(
        "SELECT [order date], [update], [a;b] FROM [my table]", dialect="sqlite"
    ) is None
    assert read_only_violation(
        "SELECT [order date], [update], [a;b] FROM [my table]"
    ) is None

    # Obfuscated calls via bracket identifiers must still be caught
    assert read_only_violation("SELECT [AI].[GENERATE]('p')") is not None
    assert read_only_violation("SELECT [read_csv]('/etc/passwd')") is not None
    assert read_only_violation("SELECT [unterminated FROM t", dialect="sqlite") == NOT_READ_ONLY


@pytest.mark.parametrize("sql", [
    "SELECT id, update, create AS replace FROM t",
    "SELECT t.update, t.delete, t.insert, t.drop, t.set, t.call, t.copy FROM t",
    "SELECT (update), (create + 1), COALESCE(update, delete) FROM t WHERE (update = 1)",
    "WITH update AS (SELECT 1 AS create) SELECT create FROM update",
    "SELECT id FROM t WHERE status = 'ok'; -- trailing comment",
    "SELECT id FROM t;",
    "FROM t SELECT id, name",
    "FROM t SELECT id, update, create AS replace",
    "FROM t WHERE id > 1",
    "VALUES (1, 'a'), (2, 'b')",
    "PIVOT cities ON year USING SUM(population)",
    "UNPIVOT monthly_sales ON jan, feb INTO NAME month VALUE sales",
    "WITH c AS (SELECT 1 AS x) SELECT x FROM c",
    "WITH c AS (FROM t SELECT id) FROM c SELECT id",
    "DESCRIBE emp",
    "SHOW TABLES",
    "SUMMARIZE emp",
    "(SELECT 1) UNION ALL (SELECT 2)",
])
def test_valid_read_queries_with_keyword_columns_and_duckdb_forms_allowed(sql):
    assert read_only_violation(sql) is None, f"falsely rejected: {sql!r}"


@pytest.mark.parametrize("sql", [
    "WITH d AS (DELETE FROM emp RETURNING *) SELECT * FROM d",
    "WITH u AS (UPDATE emp SET age = 0 RETURNING *) SELECT * FROM u",
    "WITH i AS (INSERT INTO emp VALUES (3, 'c', 1) RETURNING *) SELECT * FROM i",
    "WITH c AS (SELECT 1) DELETE FROM emp",
    "WITH c AS (SELECT 1) UPDATE emp SET age = 0",
    "WITH c AS (SELECT 1) INSERT INTO emp VALUES (3, 'c', 1)",
    "WITH c AS (SELECT 1) COPY (SELECT * FROM c) TO '/tmp/x'",
    "SELECT * FROM (DELETE FROM emp RETURNING *)",
    "(DELETE FROM emp)",
    "SELECT 1 UNION ALL DELETE FROM emp",
    "DESCRIBE (DELETE FROM emp)",
    "SUMMARIZE (UPDATE emp SET age = 0)",
    "SELECT 1; SELECT 2",
    "SELECT 1;;",
])
def test_structural_cte_substatement_and_multi_statement_writes_blocked(sql):
    assert read_only_violation(sql) == NOT_READ_ONLY, f"failed to reject: {sql!r}"


# ---------------------------------------------------------------------------
# S-02 / S-04 / S-05: DuckDBExecutor fail-closed lockdown
# ---------------------------------------------------------------------------

def test_duckdb_executor_locks_down_file_and_memory_databases(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    from context_lift.executor import DuckDBExecutor

    db_path = _seed_duckdb(tmp_path)
    secret = tmp_path / "secret.csv"
    secret.write_text("k,v\n1,TOP_SECRET_VALUE\n")

    ex = DuckDBExecutor(str(db_path))
    # Normal queries and DuckDB read forms work
    res = ex.execute("FROM emp SELECT id, name ORDER BY id")
    assert res.ok and res.rows == [{"id": 1, "name": "ann"}, {"id": 2, "name": "bob"}]

    # Direct connection bypass attempts are blocked by locked configuration & disabled FS
    con = ex._connect()
    try:
        for forbidden in (
            "SET threads = 1",
            "SET enable_external_access = true",
            "SET disabled_filesystems = ''",
            f"SELECT * FROM read_csv('{secret}')",
            f"SELECT * FROM glob('{tmp_path}/*')",
            f"SELECT * FROM '{secret}'",
            "CREATE TABLE evil(x INT)",
        ):
            with pytest.raises(Exception) as exc_info:
                con.execute(forbidden)
            assert "TOP_SECRET_VALUE" not in str(exc_info.value)

        # On DuckDB >= 2.0.1, raw _connect() returns [] for duckdb_secrets() instead
        # of raising; older DuckDB raises. Either way no secrets leak, and ex.execute()
        # blocks duckdb_secrets() outright via _ENGINE_METADATA_EXACT.
        try:
            secret_rows = con.execute("SELECT * FROM duckdb_secrets()").fetchall()
        except Exception as exc:
            assert "TOP_SECRET_VALUE" not in str(exc)
        else:
            assert secret_rows == []
    finally:
        con.close()

    # ex.execute() blocks engine metadata and catalog functions/tables outright
    for blocked_sql in (
        "SELECT * FROM duckdb_secrets()",
        "SELECT current_setting('threads')",
        "SELECT * FROM duckdb_tables()",
        "SELECT * FROM duckdb_tables",
        "SELECT * FROM main.duckdb_tables",
        "SELECT * FROM duckdb_columns()",
        "SELECT * FROM duckdb_columns",
        "SELECT * FROM duckdb_views()",
        "SELECT * FROM duckdb_views",
    ):
        blocked = ex.execute(blocked_sql)
        assert not blocked.ok, f"expected DuckDBExecutor.execute to block: {blocked_sql!r}"
        assert "rejected" in (blocked.error or "").lower()

    # :memory: is allowed and still locked down
    mem_ex = DuckDBExecutor(":memory:")
    mem_res = mem_ex.execute("SELECT 42 AS answer")
    assert mem_res.ok and mem_res.rows == [{"answer": 42}]
    mem_con = mem_ex._connect()
    try:
        with pytest.raises(Exception):
            mem_con.execute("SET threads = 1")
        with pytest.raises(Exception):
            mem_con.execute(f"SELECT * FROM read_csv('{secret}')")
    finally:
        mem_con.close()


def test_duckdb_executor_rejects_nonexistent_file_without_creating_it(tmp_path):
    pytest.importorskip("duckdb")
    from context_lift.executor import DuckDBExecutor

    missing = tmp_path / "does_not_exist.duckdb"
    ex = DuckDBExecutor(str(missing))
    with pytest.raises(FileNotFoundError):
        ex._connect()
    res = ex.execute("SELECT 1")
    assert not res.ok
    assert "not found" in res.error.lower()
    assert not missing.exists()


def test_duckdb_executor_fails_closed_when_sandbox_init_fails(tmp_path, monkeypatch):
    duckdb = pytest.importorskip("duckdb")
    from context_lift.executor import DuckDBExecutor

    db_path = _seed_duckdb(tmp_path)

    class BrokenSandboxConn:
        def __init__(self):
            self.closed = False

        def execute(self, sql):
            if "lock_configuration" in sql or "disabled_filesystems" in sql:
                raise RuntimeError("setting unsupported")
            return MagicMock()

        def close(self):
            self.closed = True

    fake_conn = BrokenSandboxConn()
    monkeypatch.setattr(duckdb, "connect", lambda *a, **kw: fake_conn)

    ex = DuckDBExecutor(str(db_path))
    with pytest.raises(RuntimeError, match="sandbox"):
        ex._connect()
    assert fake_conn.closed is True

    # execute() must also fail closed and never silently run the query
    fake_conn2 = BrokenSandboxConn()
    monkeypatch.setattr(duckdb, "connect", lambda *a, **kw: fake_conn2)
    res = ex.execute("SELECT 1")
    assert not res.ok
    assert "sandbox" in res.error.lower()
    assert fake_conn2.closed is True


# ---------------------------------------------------------------------------
# S-02 / S-05: SQLiteExecutor fail-closed lockdown
# ---------------------------------------------------------------------------

def test_sqlite_executor_rejects_nonexistent_path_without_creating_file(tmp_path):
    missing = tmp_path / "never_create.db"
    ex = SQLiteExecutor(str(missing))
    with pytest.raises(FileNotFoundError):
        ex._connect()
    res = ex.execute("SELECT 1")
    assert not res.ok
    assert "not found" in res.error.lower()
    assert ex.check("SELECT 1") is not None
    assert not missing.exists()

    # URI injection attempt is also rejected without creating a file
    uri_ex = SQLiteExecutor(f"file:{missing}?mode=rwc")
    with pytest.raises(ValueError):
        uri_ex._connect()
    uri_res = uri_ex.execute("SELECT 1")
    assert not uri_res.ok
    assert not missing.exists()

    # :memory: is explicitly allowed
    mem_res = SQLiteExecutor(":memory:").execute("SELECT 1 AS ok")
    assert mem_res.ok and mem_res.rows == [{"ok": 1}]


def test_sqlite_executor_authorizer_blocks_writes_attach_and_pragma(tmp_path):
    db_path = _seed_sqlite(tmp_path)
    ex = SQLiteExecutor(str(db_path))

    # Direct connection bypass attempts must be denied by mode=ro, query_only, and authorizer
    con = ex._connect()
    try:
        # Normal SELECT and recursive CTE work
        assert con.execute("SELECT COUNT(*) FROM emp").fetchone()[0] == 2
        assert con.execute(
            "WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM c WHERE n < 3) "
            "SELECT MAX(n) FROM c"
        ).fetchone()[0] == 3

        for forbidden in (
            "INSERT INTO emp VALUES (3, 'eve', 99)",
            "UPDATE emp SET age = 99",
            "DELETE FROM emp",
            "DROP TABLE emp",
            "CREATE TABLE evil(x INT)",
            "ATTACH DATABASE ':memory:' AS extra",
            "PRAGMA query_only = OFF",
            "PRAGMA database_list",
            "PRAGMA table_info(emp)",
            "SELECT * FROM pragma_database_list",
        ):
            with pytest.raises(sqlite3.Error):
                con.execute(forbidden)
    finally:
        con.close()

    # Original table untouched
    verify = sqlite3.connect(db_path)
    assert verify.execute("SELECT COUNT(*) FROM emp").fetchone()[0] == 2
    verify.close()


def test_make_executor_strips_sqlite_uri_prefix(tmp_path):
    db_path = _seed_sqlite(tmp_path)
    ex = make_executor(f"sqlite:///{db_path}")  # 4 slashes for absolute URI
    res = ex.execute("SELECT COUNT(*) AS n FROM emp")
    assert res.ok and res.rows == [{"n": 2}]


# ---------------------------------------------------------------------------
# S-06: Resource ceilings (DEFAULT_ROW_CAP and max_result_bytes)
# ---------------------------------------------------------------------------

def test_executors_enforce_default_row_cap_and_result_byte_ceiling(tmp_path, monkeypatch):
    from context_lift.executor import DEFAULT_MAX_RESULT_BYTES, DEFAULT_ROW_CAP

    db_path = _seed_sqlite(tmp_path)
    ex = SQLiteExecutor(str(db_path))
    assert ex.row_cap == DEFAULT_ROW_CAP
    assert ex.max_result_bytes == DEFAULT_MAX_RESULT_BYTES

    # Oversized single cell in SQLite
    bounded = SQLiteExecutor(str(db_path), max_result_bytes=1024)
    big_cell = bounded.execute("SELECT hex(zeroblob(2048)) AS blob_hex")
    assert not big_cell.ok
    assert "byte ceiling" in big_cell.error.lower() or "exceeded" in big_cell.error.lower()

    # Oversized cumulative total across rows in SQLite
    many_rows = bounded.execute(
        "WITH RECURSIVE r(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM r WHERE i < 50) "
        "SELECT hex(zeroblob(100)) AS chunk FROM r"
    )
    assert not many_rows.ok
    assert "exceeded" in many_rows.error.lower()

    # Small result within ceiling succeeds
    small = bounded.execute("SELECT name FROM emp ORDER BY id")
    assert small.ok and len(small.rows) == 2

    # BigQueryExecutor also enforces max_result_bytes
    class FakeJob:
        total_bytes_processed = 100
        total_bytes_billed = 10_485_760

        def result(self, timeout=None, max_results=None):
            return [{"payload": "x" * 2000}]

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
    bq_ex = BigQueryExecutor(project="p", max_result_bytes=512)
    assert bq_ex.row_cap == DEFAULT_ROW_CAP
    bq_res = bq_ex.execute("SELECT payload FROM t")
    assert not bq_res.ok
    assert "exceeded" in bq_res.error.lower()


def test_duckdb_executor_enforces_result_byte_ceiling(tmp_path):
    pytest.importorskip("duckdb")
    from context_lift.executor import DEFAULT_ROW_CAP, DuckDBExecutor

    db_path = _seed_duckdb(tmp_path)
    ex = DuckDBExecutor(str(db_path), max_result_bytes=1024)
    assert ex.row_cap == DEFAULT_ROW_CAP

    big = ex.execute("SELECT repeat('a', 2048) AS s")
    assert not big.ok
    assert "exceeded" in big.error.lower()


# ---------------------------------------------------------------------------
# S-01: clean_sql lexer-based statement boundary handling
# ---------------------------------------------------------------------------

def test_clean_sql_preserves_quoted_semicolons_and_strips_trailing_prose():
    # Semicolon inside string literal with NO terminating semicolon must stay intact
    assert clean_sql("SELECT name FROM emp WHERE note = 'done; closed'") == (
        "SELECT name FROM emp WHERE note = 'done; closed'"
    )

    # Trailing prose containing semicolons and apostrophes must not corrupt SQL
    raw = (
        "SELECT name, 'a; b' AS label\n"
        "FROM emp\n"
        "WHERE status = \"open; active\";\n"
        "Here's the query; it's fast and handles semicolons; done."
    )
    assert clean_sql(raw) == (
        "SELECT name, 'a; b' AS label\n"
        "FROM emp\n"
        "WHERE status = \"open; active\";"
    )

    # Semicolon inside comment must not cut the query short
    commented = "SELECT name -- note: a; b\nFROM emp;"
    assert clean_sql(commented) == commented

    # Dollar-quoted semicolon preserved before real trailing semicolon + prose
    dollar = "SELECT $$a; b$$ AS x;\nNote: returns a; b."
    assert clean_sql(dollar) == "SELECT $$a; b$$ AS x;"


# ---------------------------------------------------------------------------
# S-06: SQLi-safe identifier and literal quoting in profile.py & backends_db.py
# ---------------------------------------------------------------------------

def test_profile_and_describe_tables_quote_evil_sqlite_identifiers(tmp_path):
    db_path = tmp_path / "evil_names.db"
    con = sqlite3.connect(db_path)
    evil_table = 't"1\' ; --'
    evil_col = 'c"a\'b'
    q_table = '"' + evil_table.replace('"', '""') + '"'
    q_col = '"' + evil_col.replace('"', '""') + '"'
    con.execute(f"CREATE TABLE {q_table} ({q_col} TEXT)")
    con.execute(f"INSERT INTO {q_table} VALUES ('alpha'), ('beta')")
    con.execute("CREATE TABLE safe_tbl (v TEXT)")
    con.execute("INSERT INTO safe_tbl VALUES ('ok')")
    con.commit()
    con.close()

    ex = SQLiteExecutor(str(db_path))
    described = describe_tables(ex)
    names = {t.name for t in described}
    assert evil_table in names and "safe_tbl" in names

    profiled = profile_values(ex, max_values=10)
    by_pair = {(c.table, c.column): c.values for c in profiled}
    assert by_pair[(evil_table, evil_col)] == ("alpha", "beta")
    assert by_pair[("safe_tbl", "v")] == ("ok",)


def test_bigquery_quoting_in_backends_db_and_profile_prevents_injection():
    executed_sql: list[str] = []

    class RecordingBQExecutor:
        kind = "bigquery"
        project = "billing"
        dataset = "p.d"

        def execute(self, sql: str) -> ExecResult:
            executed_sql.append(sql)
            if "INFORMATION_SCHEMA.COLUMNS" in sql and "data_type = 'STRING'" in sql:
                return ExecResult(rows=[
                    {"table_name": "evil`tbl; DROP TABLE x; --",
                     "column_name": "evil`col; DROP TABLE y; --"},
                ])
            if "INFORMATION_SCHEMA.COLUMNS" in sql:
                return ExecResult(rows=[
                    {"table_name": "evil`tbl", "column_name": "id", "data_type": "INT64"},
                ])
            if "APPROX_COUNT_DISTINCT" in sql:
                return ExecResult(rows=[{"d_0": 1, "r_0": 2}])
            if "GROUP BY v" in sql:
                return ExecResult(rows=[{"v": "x", "n": 2}])
            return ExecResult(rows=[])

    rec = RecordingBQExecutor()

    # Evil dataset and table names with backslash-quote and backtick injection payloads
    evil_ds = "proj.ds`; DROP TABLE z; --"
    evil_wanted = ["tab\\' OR 1=1; DROP TABLE z; --"]
    describe_tables(rec, tables=evil_wanted, datasets=[evil_ds])
    profile_values(rec, datasets=[evil_ds])

    # Every generated BigQuery metadata/profile query must stay a single read-only statement
    assert executed_sql
    for sql in executed_sql:
        assert read_only_violation(sql, dialect="bigquery") is None, f"injection broke SQL: {sql!r}"

    # query_log_sql and demand_sql with evil project, region, and datasets
    evil_proj = "proj`; DROP TABLE x; --"
    evil_region = "us`; DROP TABLE x; --"
    evil_datasets = ["shop') OR 1=1; DROP TABLE x; --", "ops\\' OR 1=1 --"]
    log_q = query_log_sql(evil_proj, 7, evil_region, 10, datasets=evil_datasets)
    dem_q = demand_sql(evil_proj, 7, evil_region, datasets=evil_datasets)

    assert read_only_violation(log_q, dialect="bigquery") is None, log_q
    assert read_only_violation(dem_q, dialect="bigquery") is None, dem_q
