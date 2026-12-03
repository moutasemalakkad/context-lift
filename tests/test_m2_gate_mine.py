# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Targeted tests for Milestone 2 Item 2 (gate, mine, conventions, review).

Covers DE-04, DE-07, DE-08, DE-09, DE-10, DE-11, DE-14, F-06, SA-01, SA-08 prep,
and SA-09. Every test below was verified to fail before the corresponding fix
and pass after.
"""
from __future__ import annotations

import csv
import sqlite3
from decimal import Decimal

import pytest

from context_lift.conventions import (
    code_mappings,
    fiscal_columns_in,
    golds_using_a_calendar_grain,
    golds_using_half_a_formula,
    metric_formulas,
)
from context_lift.executor import DuckDBExecutor, ExecResult, SQLiteExecutor
from context_lift.gate import (
    DEGENERATE,
    MISSING_LITERAL,
    MISSING_PARAMETER,
    PLACEHOLDER_COMMENT,
    TEXT_AGGREGATE,
    filter_literals,
    gate_one,
    missing_literals,
    parameter_literals,
    selects_whole_row,
)
from context_lift.mine import (
    compares_two_copies,
    qualified_tables_named,
    table_count,
    tables_named,
)
from context_lift.review import prepare


def _seed_sqlite(tmp_path, name="test.db"):
    path = tmp_path / name
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE emp(name TEXT, status TEXT, note TEXT, age INT)")
    con.executemany(
        "INSERT INTO emp VALUES (?, ?, ?, ?)",
        [("ann", "TODO", "a -- b", 30), ("bob", "POSTED", "ok", 40)],
    )
    con.commit()
    con.close()
    return str(path)


class _StubExecutor:
    def __init__(self, rows=None, kind=None, dialect=None):
        self.rows = rows if rows is not None else [{"n": 1}]
        if kind is not None:
            self.kind = kind
        if dialect is not None:
            self.dialect = dialect
        self.seen: list[str] = []

    def execute(self, sql: str) -> ExecResult:
        self.seen.append(sql)
        return ExecResult(rows=self.rows)


# --- DE-07: selects_whole_row CTEs and DuckDB SELECT * EXCLUDE --------------


def test_selects_whole_row_exempts_shaped_ctes():
    assert not selects_whole_row(
        "WITH agg AS (SELECT dept, SUM(amount) AS total FROM gl GROUP BY dept) "
        "SELECT * FROM agg"
    )
    assert not selects_whole_row(
        "WITH base AS (SELECT id, amt FROM orders), "
        "final AS (SELECT * FROM base) SELECT * FROM final"
    )
    assert not selects_whole_row(
        "WITH agg AS (SELECT a, b FROM t) SELECT g.* FROM agg AS g"
    )


def test_selects_whole_row_still_flags_raw_table_and_unshaped_cte():
    assert selects_whole_row(
        "WITH raw AS (SELECT * FROM orders) SELECT * FROM raw"
    )
    assert selects_whole_row(
        "WITH agg AS (SELECT id FROM orders) "
        "SELECT * FROM agg JOIN orders o ON agg.id = o.id"
    )
    assert selects_whole_row(
        "WITH agg AS (SELECT id FROM orders) SELECT * FROM orders"
    )


def test_selects_whole_row_exempts_duckdb_select_star_exclude():
    assert not selects_whole_row(
        "SELECT * EXCLUDE (internal_id, updated_at) FROM orders"
    )
    assert not selects_whole_row(
        "SELECT o.* EXCLUDE (password_hash) FROM orders o"
    )
    assert not selects_whole_row(
        "SELECT * EXCLUDE secret FROM orders"
    )


# --- DE-08 / DE-09 / DE-14: strings before comments, PLACEHOLDER, quotes ----


def test_comment_markers_inside_string_literals_do_not_truncate_query(tmp_path):
    sql = "SELECT name FROM emp WHERE note = 'a -- b' AND status = 'POSTED'"
    assert filter_literals(sql) == ["a -- b", "POSTED"]

    ex = SQLiteExecutor(_seed_sqlite(tmp_path))
    finding = gate_one(
        "q1",
        "SELECT name FROM emp WHERE note = 'a -- b'",
        ex,
        question="which employee has note 'a -- b'?",
    )
    assert finding.ok is True
    assert PLACEHOLDER_COMMENT not in finding.defects


def test_apostrophe_in_comment_does_not_swallow_following_sql():
    sql = (
        "SELECT name FROM emp -- don't include draft rows\n"
        "WHERE status = 'POSTED'"
    )
    assert filter_literals(sql) == ["POSTED"]


def test_placeholder_comment_exempts_string_literals(tmp_path):
    ex = SQLiteExecutor(_seed_sqlite(tmp_path))

    literal_todo = gate_one(
        "q1", "SELECT name FROM emp WHERE status = 'TODO'", ex
    )
    assert PLACEHOLDER_COMMENT not in literal_todo.defects
    assert literal_todo.ok is True

    literal_comment_todo = gate_one(
        "q2", "SELECT name FROM emp WHERE note = 'a -- b' AND status = 'TODO'", ex
    )
    assert PLACEHOLDER_COMMENT not in literal_comment_todo.defects

    real_comment_todo = gate_one(
        "q3", "SELECT name FROM emp WHERE status = 'TODO' -- TODO add filter", ex
    )
    assert PLACEHOLDER_COMMENT in real_comment_todo.defects


def test_double_quoted_identifiers_are_not_missing_literals():
    sql = 'SELECT amount FROM gl WHERE "status" = \'POSTED\''
    assert filter_literals(sql) == ["POSTED"]
    assert missing_literals(sql, "total amount for posted rows") == []

    qualified_sql = (
        'SELECT amount FROM gl h WHERE "h"."status" = \'POSTED\' '
        'AND "h"."from" = \'US\''
    )
    assert filter_literals(qualified_sql) == ["POSTED", "US"]

    # BigQuery double-quoted string literal on RHS still works
    bq_sql = 'SELECT 1 FROM t WHERE transaction_date = "2026-06-20"'
    assert filter_literals(bq_sql) == ["2026-06-20"]


# --- DE-10 / DE-11 / DE-14: MISSING_PARAMETER -------------------------------


def test_parameter_literals_scans_all_elements_of_in_lists():
    sql = "SELECT SUM(amt) FROM orders WHERE store_id IN ('10', '20', '30')"
    assert parameter_literals(sql, ["10", "20", "30"]) == ["10", "20", "30"]
    assert parameter_literals(sql, ["20", "30"]) == ["20", "30"]

    not_in_sql = "SELECT SUM(amt) FROM orders WHERE user_id NOT IN (101, 202, 303)"
    assert parameter_literals(not_in_sql, ["202", "303"]) == ["202", "303"]

    between_sql = "SELECT SUM(amt) FROM orders WHERE order_id BETWEEN 100 AND 200"
    assert parameter_literals(between_sql, ["200"]) == ["200"]

    # Long IN list exceeding 120 chars
    ids = [str(1000 + i) for i in range(25)]
    long_sql = (
        "SELECT SUM(amt) FROM orders WHERE customer_id IN ("
        + ", ".join(f"'{i}'" for i in ids)
        + ")"
    )
    assert parameter_literals(long_sql, [ids[-1]]) == [ids[-1]]


def test_natural_language_months_quarters_and_fiscal_periods_match_dates():
    # Month range (inclusive and half-open)
    assert missing_literals(
        "SELECT SUM(amt) FROM gl WHERE posting_date BETWEEN '2025-03-01' AND '2025-03-31'",
        "What was total amount in March 2025?",
    ) == []
    assert missing_literals(
        "SELECT SUM(amt) FROM gl WHERE posting_date >= '2025-03-01' AND posting_date < '2025-04-01'",
        "What was total amount in March 2025?",
    ) == []

    # Calendar quarter
    assert missing_literals(
        "SELECT SUM(amt) FROM gl WHERE posting_date BETWEEN '2026-01-01' AND '2026-03-31'",
        "What was total revenue in Q1 2026?",
    ) == []
    assert missing_literals(
        "SELECT SUM(amt) FROM gl WHERE posting_date >= '2026-01-01' AND posting_date < '2026-04-01'",
        "What was total revenue in Q1 2026?",
    ) == []

    # Fiscal quarter (fiscal_period codes, calendar FY dates, non-calendar FY dates)
    assert missing_literals(
        "SELECT SUM(amt) FROM gl WHERE fiscal_period IN ('2026001', '2026002', '2026003')",
        "What were net expenses for FY2026 Q1?",
    ) == []
    assert missing_literals(
        "SELECT SUM(amt) FROM gl WHERE posting_date BETWEEN '2025-10-01' AND '2025-12-31'",
        "What were net expenses for FY2026 Q1?",
    ) == []

    # Wrong quarter still gets flagged
    assert missing_literals(
        "SELECT SUM(amt) FROM gl WHERE posting_date >= '2026-07-01'",
        "What was total revenue in Q1 2026?",
    ) == ["2026-07-01"]


def test_accounting_coa_and_code_columns_are_rules_not_parameters():
    sql = (
        "SELECT dept, SUM(amt) FROM gl "
        "WHERE gl_acct_no = '4000' AND rev_acct_no IN ('4100', '4200') "
        "AND company_code = '1000' GROUP BY dept"
    )
    assert parameter_literals(sql, ["4000", "4100", "4200", "1000"]) == []

    finding = gate_one(
        "g1",
        "SELECT dept, SUM(amt) FROM gl WHERE gl_acct_no = '4000' GROUP BY dept",
        _StubExecutor(kind="duckdb"),
        question="total revenue by department",
    )
    assert finding.ok is True
    assert MISSING_PARAMETER not in finding.defects
    assert MISSING_LITERAL in finding.warnings

    # Arbitrary user/customer/order IDs remain MISSING_PARAMETER
    user_sql = (
        "SELECT SUM(amt) FROM orders "
        "WHERE user_id = '42' AND customer_id IN ('11', '22')"
    )
    assert parameter_literals(user_sql, ["42", "11", "22"]) == ["42", "11", "22"]


# --- DEGENERATE check on tiny non-zero floats -------------------------------


def test_tiny_nonzero_float_is_not_degenerate():
    for cell in (0.00004, Decimal("0.00004"), 1e-7, "0.00004"):
        finding = gate_one(
            "q1", "SELECT rate FROM metrics", _StubExecutor(rows=[{"rate": cell}])
        )
        assert DEGENERATE not in finding.defects, f"falsely flagged {cell!r}"
        assert finding.ok is True

    for zero in (None, 0, 0.0, Decimal("0.00")):
        finding = gate_one(
            "q2", "SELECT rate FROM metrics", _StubExecutor(rows=[{"rate": zero}])
        )
        assert DEGENERATE in finding.defects, f"missed {zero!r}"


# --- SA-08 prep: _text_aggregates dialect/capability dispatch ---------------


def test_text_aggregates_never_runs_sqlite_sql_on_non_sqlite_executors():
    gold = "SELECT country FROM plants GROUP BY country ORDER BY SUM(name) DESC LIMIT 1"

    duck = _StubExecutor(rows=[{"country": "US"}], kind="duckdb")
    gate_one("q1", gold, duck)
    assert duck.seen == [gold]

    pg = _StubExecutor(rows=[{"country": "US"}], dialect="postgres")
    gate_one("q2", gold, pg)
    assert pg.seen == [gold]

    unknown = _StubExecutor(rows=[{"country": "US"}])
    gate_one("q3", gold, unknown)
    assert unknown.seen == [gold]


# --- DE-04: mine.tables_named excludes CTE aliases --------------------------


def test_tables_named_excludes_cte_aliases_and_extract_from():
    sql = (
        "WITH monthly AS ("
        "  SELECT EXTRACT(YEAR FROM order_date) AS yr, SUM(amt) AS total "
        "  FROM sales.orders GROUP BY 1"
        "), ranked AS ("
        "  SELECT yr, total FROM monthly"
        ") SELECT * FROM ranked"
    )
    assert qualified_tables_named(sql) == ["sales.orders"]
    assert tables_named(sql) == ["sales.orders"]
    assert table_count(sql) == 1

    recursive = (
        "WITH RECURSIVE tree(id) AS ("
        "  SELECT id FROM org.nodes "
        "  UNION ALL "
        "  SELECT n.id FROM org.nodes n JOIN tree t ON n.parent_id = t.id"
        ") SELECT * FROM tree"
    )
    assert tables_named(recursive) == ["org.nodes"]
    assert table_count(recursive) == 1

    materialized = (
        "WITH a AS MATERIALIZED (SELECT id FROM s.t1), "
        "b AS NOT MATERIALIZED (SELECT id FROM a JOIN s.t2 USING (id)) "
        "SELECT * FROM b"
    )
    assert tables_named(materialized) == ["s.t1", "s.t2"]
    assert table_count(materialized) == 2


# --- SA-01 / DE-14: tightened compares_two_copies ---------------------------


def test_compares_two_copies_keeps_erp_variance_queries_and_catches_reconciliations():
    erp_variance = (
        "SELECT h.dept_code, SUM(h.actual_amt) - SUM(b.budget_amt) AS budget_diff "
        "FROM erp_gl_hdr_v2 h JOIN erp_budget b ON h.dept_code = b.dept_code "
        "GROUP BY h.dept_code"
    )
    assert not compares_two_copies(erp_variance)

    staging_variance = (
        "SELECT dept_code, SUM(actual_amt) - SUM(budget_amt) AS budget_diff "
        "FROM stg_gl_hdr GROUP BY dept_code"
    )
    assert not compares_two_copies(staging_variance)

    paired_versions_check = (
        "SELECT a.id, CASE WHEN a.cnt = b.cnt THEN 'PASS' ELSE 'FAIL' END AS pass_fail "
        "FROM erp_gl_hdr_v1 a JOIN erp_gl_hdr_v2 b ON a.id = b.id"
    )
    assert compares_two_copies(paired_versions_check)


# --- SA-09: automatic --all-datasets on SQLite / single-schema DuckDB -------


def test_single_schema_database_and_resolve_scope(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    from context_lift.mine import is_single_schema_database, resolve_scope

    sqlite_path = _seed_sqlite(tmp_path, "local.db")
    sqlite_ex = SQLiteExecutor(sqlite_path)
    assert is_single_schema_database(sqlite_ex) is True
    assert is_single_schema_database(sqlite_path) is True
    assert resolve_scope(sqlite_ex) == (None, True)

    single_duck = tmp_path / "single.duckdb"
    con = duckdb.connect(str(single_duck))
    con.execute("CREATE TABLE orders(id INT, amt DOUBLE)")
    con.close()
    single_ex = DuckDBExecutor(str(single_duck))
    assert is_single_schema_database(single_ex) is True
    assert is_single_schema_database(str(single_duck)) is True
    assert resolve_scope(single_ex) == (None, True)

    multi_duck = tmp_path / "multi.duckdb"
    con = duckdb.connect(str(multi_duck))
    con.execute("CREATE SCHEMA sales; CREATE SCHEMA finance")
    con.execute("CREATE TABLE sales.orders(id INT)")
    con.execute("CREATE TABLE finance.gl(id INT)")
    con.close()
    multi_ex = DuckDBExecutor(str(multi_duck))
    assert is_single_schema_database(multi_ex) is False
    assert is_single_schema_database(str(multi_duck)) is False
    assert resolve_scope(multi_ex) == (None, False)

    assert is_single_schema_database("bq://billing") is False
    assert is_single_schema_database(_StubExecutor(kind="bigquery")) is False
    assert resolve_scope("bq://billing") == (None, False)
    assert resolve_scope("bq://billing", datasets=["sales"]) == ({"sales"}, False)


# --- DE-14: conventions.py parser for ANSI/DuckDB/BigQuery JOIN logs --------


def test_conventions_extracts_arithmetic_and_searched_case_and_where_from_join_logs():
    log = [
        (
            'SELECT d.dept_name, SUM(l.debit_amt - l.credit_amt) AS net_amt, '
            'COALESCE(SUM("l"."gross_amt"), 0) - COALESCE(SUM("l"."disc_amt"), 0) AS net_sales, '
            "CASE WHEN h.doc_status = 'P' THEN 'Posted' WHEN h.doc_status = 'D' THEN 'Draft' END AS st "
            "FROM gl_hdr h JOIN gl_line l ON h.hdr_id = l.hdr_id "
            "JOIN dim_dept d ON l.dept_id = d.dept_id "
            "WHERE h.ledger_code = 'ACTUAL' AND h.status != 'VOID' "
            "GROUP BY 1, 4"
        ),
        (
            "SELECT p.period_name, SUM(l.debit_amt - l.credit_amt) AS net_amt, "
            "SUM(l.gross_amt) - SUM(l.disc_amt) AS net_sales, "
            "CASE WHEN h.doc_status = 'P' THEN 'Posted' WHEN h.doc_status = 'D' THEN 'Draft' END AS st "
            "FROM gl_hdr h JOIN gl_line l ON h.hdr_id = l.hdr_id "
            "JOIN dim_period p ON h.period_id = p.period_id "
            "WHERE h.ledger_code = 'ACTUAL' AND h.status != 'VOID' "
            "GROUP BY 1, 4"
        ),
        (
            "SELECT a.acct_name, SUM(COALESCE(l.debit_amt, 0) - COALESCE(l.credit_amt, 0)) AS net_amt, "
            "SUM(`l`.`gross_amt`) - SUM(`l`.`disc_amt`) AS net_sales, "
            "CASE WHEN h.doc_status = 'P' THEN 'Posted' WHEN h.doc_status = 'D' THEN 'Draft' END AS st "
            "FROM gl_hdr h JOIN gl_line l ON h.hdr_id = l.hdr_id "
            "JOIN dim_acct a ON l.acct_id = a.acct_id "
            "WHERE h.ledger_code = 'ACTUAL' AND h.status != 'VOID' "
            "GROUP BY 1, 4"
        ),
    ]

    formulas = dict(metric_formulas(log, min_times=3))
    assert formulas.get("sum(debit_amt - credit_amt)") == 3
    assert formulas.get("sum(gross_amt) - sum(disc_amt)") == 3

    mappings = {col: (pairs, count) for col, pairs, count in code_mappings(log, min_times=3)}
    assert mappings["doc_status"] == ((("D", "Draft"), ("P", "Posted")), 3)
    assert "ledger_code" in mappings and mappings["ledger_code"][1] == 3
    assert any(code == "ACTUAL" for code, _ in mappings["ledger_code"][0])
    assert "status" in mappings and mappings["status"][1] == 3
    assert any(code == "VOID" for code, _ in mappings["status"][0])


def test_conventions_safe_divide_nullif_and_duckdb_date_trunc_and_fiscal_comments():
    ratio_log = [
        "SELECT r, SAFE_DIVIDE(SUM(a), SUM(b)) FROM t1 GROUP BY r",
        "SELECT d, SUM(a) / NULLIF(SUM(b), 0) FROM t2 GROUP BY d",
        "SELECT c, SUM(a) / SUM(b) FROM t3 GROUP BY c",
    ]
    assert metric_formulas(ratio_log, min_times=3) == [("sum(a) / sum(b)", 3)]

    assert fiscal_columns_in([
        "SELECT x FROM t -- no fiscal_quarter here",
        "SELECT 'fiscal_year' AS label FROM t",
    ]) == set()
    assert fiscal_columns_in([
        'SELECT "d"."fiscal_quarter" FROM dim_date d',
    ]) == {"fiscal_quarter"}

    golds = [
        ("g1", "by quarter", "SELECT DATE_TRUNC('quarter', order_date), COUNT(*) FROM t GROUP BY 1"),
    ]
    assert golds_using_a_calendar_grain(golds, {"fiscal_quarter"}) == [
        ("g1", "quarter", "fiscal_quarter")
    ]

    assert golds_using_half_a_formula(
        [("g1", "net", "SELECT SUM(debit_amt) FROM gl_line")],
        [("sum(debit_amt - credit_amt)", 5)],
    ) == [("g1", "debit_amt", "sum(debit_amt - credit_amt)", 5)]


# --- F-06: review --out sheet.csv writes a CSV file, not a directory --------


def test_review_prepare_with_csv_out_writes_file_not_directory(tmp_path):
    candidates = tmp_path / "candidates.csv"
    with candidates.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["id", "question", "gold_sql", "times_seen", "gate_status", "gate_detail", "table"])
        writer.writerow(["c1", "Total sales by region?", "SELECT 1", 5, "ok", "", "sales.orders"])

    sheet_out = tmp_path / "sheet.csv"
    counts = prepare(candidates, sheet_out)

    assert sheet_out.is_file() and not sheet_out.is_dir()
    doc_path = tmp_path / "REVIEW.md"
    assert doc_path.is_file()
    assert "sheet.csv" in doc_path.read_text(encoding="utf-8")
    assert counts["sheet_path"] == str(sheet_out)
    assert counts["doc_path"] == str(doc_path)
    with sheet_out.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 1 and rows[0]["id"] == "c1"


def test_adversarial_edge_cases_subquery_in_unnest_adjacent_case_and_csv_dir(tmp_path):
    # IN (SELECT ...) subquery does not misattribute inner code literal to outer id
    subquery_sql = (
        "SELECT SUM(amt) FROM orders "
        "WHERE order_id IN (SELECT id FROM hdr WHERE company_code = '1000')"
    )
    assert parameter_literals(subquery_sql, ["1000"]) == []

    # JOIN UNNEST(...) is a TVF, not a warehouse table
    assert tables_named("SELECT x FROM sales.orders CROSS JOIN UNNEST(tags) AS x") == [
        "sales.orders"
    ]

    # Adjacent SUM(CASE ... END) does not corrupt a searched CASE mapping
    adj_log = [
        (
            f"SELECT SUM(CASE WHEN side = 'D' THEN amt ELSE 0 END) AS d{i}, "
            "CASE WHEN h.status = 'P' THEN 'Posted' WHEN h.status = 'D' THEN 'Draft' END "
            "FROM gl h GROUP BY 2"
        )
        for i in range(3)
    ]
    mappings = {col: (pairs, count) for col, pairs, count in code_mappings(adj_log, min_times=3)}
    assert mappings["status"] == ((("D", "Draft"), ("P", "Posted")), 3)

    # review.prepare refuses cleanly if a directory ending in .csv already exists
    candidates = tmp_path / "c.csv"
    candidates.write_text("id,question,gold_sql,times_seen,gate_status,gate_detail,table\n")
    existing_dir = tmp_path / "already.csv"
    existing_dir.mkdir()
    with pytest.raises(SystemExit, match="existing directory"):
        prepare(candidates, existing_dir)
