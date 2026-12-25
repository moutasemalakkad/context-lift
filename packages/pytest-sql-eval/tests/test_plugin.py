# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Comprehensive unit and pytester integration tests for pytest-sql-eval."""
from __future__ import annotations

import csv
import importlib.metadata
import pathlib
import sqlite3

import pytest

from context_lift.executor import Executor
from pytest_sql_eval import DBAPIExecutor, infer_dialect
from pytest_sql_eval.reporting import (
    RecordedCase,
    build_paired_summary,
    format_paired_summary,
    load_baseline,
    save_baseline,
)

pytest_plugins = ["pytester"]

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]


# ---------------------------------------------------------------------------
# 1. DBAPIExecutor unit tests (protocol, read-only guard, precision, DuckDB)
# ---------------------------------------------------------------------------


def test_dbapi_executor_satisfies_protocol_and_enforces_read_only(tmp_path):
    db = tmp_path / "app.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE items (id INTEGER, name TEXT, val REAL, big INTEGER)")
    con.executemany(
        "INSERT INTO items VALUES (?, ?, ?, ?)",
        [
            (1, "alpha", 10.00001, 9007199254740993),  # 2^53 + 1
            (2, "beta", 20.0, 9007199254740992),       # 2^53
        ],
    )
    con.commit()

    ex = DBAPIExecutor(con)
    assert isinstance(ex, Executor)
    assert ex.dialect == "sqlite"

    # Read-only guard rejects writes, DDL, and stacked statements before execution
    for bad_sql in (
        "DROP TABLE items",
        "DELETE FROM items WHERE id = 1",
        "INSERT INTO items VALUES (3, 'c', 1.0, 1)",
        "SELECT 1; DELETE FROM items",
    ):
        res = ex.execute(bad_sql)
        assert not res.ok, f"expected refusal on {bad_sql!r}"

    # Verify table untouched and duplicate columns / INT64 preserved
    ok_res = ex.execute("SELECT big, big FROM items ORDER BY id")
    assert ok_res.ok
    assert ok_res.columns == ("big", "big")
    assert ok_res.positional_rows == (
        (9007199254740993, 9007199254740993),
        (9007199254740992, 9007199254740992),
    )

    # Row cap detects truncation cleanly
    capped_ex = DBAPIExecutor(con, row_cap=1)
    cap_res = capped_ex.execute("SELECT id FROM items ORDER BY id")
    assert cap_res.ok and cap_res.truncated is True and len(cap_res.rows) == 1
    con.close()


def test_dbapi_executor_works_with_duckdb_connection(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE sales (region VARCHAR, amt DOUBLE)")
    con.execute("INSERT INTO sales VALUES ('US', 100.0), ('EU', 50.0)")

    ex = DBAPIExecutor(con)
    assert infer_dialect(con) == "duckdb"
    assert ex.dialect == "duckdb"
    res = ex.execute("SELECT region, SUM(amt) FROM sales GROUP BY 1 ORDER BY 1")
    assert res.ok and len(res.rows) == 2
    bad = ex.execute("DROP TABLE sales")
    assert not bad.ok
    con.close()


# ---------------------------------------------------------------------------
# 2. Paired statistics unit test (exact McNemar + Tango CI + power resolution)
# ---------------------------------------------------------------------------


def test_paired_summary_exact_mcnemar_and_tango_ci():
    # 30 questions: baseline 16/30 (53.3%), current 23/30 (76.7%)
    # 15 right both times, 6 wrong both times, 8 fixed (c=8), 1 broke (b=1)
    base: list[RecordedCase] = []
    curr: list[RecordedCase] = []
    for i in range(15):
        base.append(RecordedCase(f"test_file.py::test_both_ok_{i}", "MATCH", True))
        curr.append(RecordedCase(f"test_file.py::test_both_ok_{i}", "MATCH", True))
    for i in range(6):
        base.append(RecordedCase(f"test_file.py::test_both_bad_{i}", "MISMATCH", False))
        curr.append(RecordedCase(f"test_file.py::test_both_bad_{i}", "MISMATCH", False))
    for i in range(8):
        base.append(RecordedCase(f"test_file.py::test_fixed_{i}", "EMPTY_ONE", False))
        curr.append(RecordedCase(f"test_file.py::test_fixed_{i}", "MATCH", True))
    base.append(RecordedCase("test_file.py::test_top_accounts", "MATCH", True))
    curr.append(RecordedCase("test_file.py::test_top_accounts", "MISMATCH", False))

    summary = build_paired_summary(
        base, curr, baseline_path=".sql-base.json", max_regressions=0
    )
    assert summary.n_paired == 30
    assert summary.base_correct == 16 and summary.curr_correct == 23
    assert len(summary.fixed) == 8 and len(summary.regressions) == 1
    assert summary.lift_pp == pytest.approx(23.33, abs=0.1)
    assert summary.ci_low_pp == pytest.approx(0.5, abs=0.1)
    assert summary.ci_high_pp == pytest.approx(45.6, abs=0.1)
    assert summary.p_value == pytest.approx(0.0391, abs=0.0005)
    assert summary.ruling == "REAL GAIN"
    assert summary.safety == "MIXED"
    assert summary.resolution_pp == pytest.approx(29.0, abs=1.0)
    assert summary.policy_failed is True

    text = "\n".join(format_paired_summary(summary))
    assert "regressions : 1" in text
    assert "test_top_accounts" in text
    assert "[+0.5, +45.6]" in text
    assert "McNemar p = 0.0391" in text
    assert "REAL GAIN" in text and "MIXED" in text
    assert "policy      : FAIL" in text


def test_baseline_roundtrip(tmp_path):
    p = save_baseline(
        tmp_path / "base.json",
        [RecordedCase("t.py::test_a", "MATCH", True, "", ("ZERO_ROWS",))],
    )
    loaded = load_baseline(p)
    assert len(loaded) == 1
    assert loaded[0].nodeid == "t.py::test_a"
    assert loaded[0].gold_defects == ("ZERO_ROWS",)


# ---------------------------------------------------------------------------
# 3. Full pytester end-to-end plugin tests
# ---------------------------------------------------------------------------


def _plugin_autoloaded() -> bool:
    eps = importlib.metadata.entry_points(group="pytest11")
    return any(ep.name == "sql_eval" for ep in eps)


def _run_plugin(pytester: pytest.Pytester, *args: str) -> pytest.RunResult:
    """Run pytester without double-registering when pytest11 entry point is installed."""
    if _plugin_autoloaded():
        return pytester.runpytest(*args)
    return pytester.runpytest("-p", "pytest_sql_eval.plugin", *args)


def _make_shop_sqlite(path: pathlib.Path) -> pathlib.Path:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE subs (id INTEGER, region TEXT, status TEXT, mrr REAL, big_id INTEGER)")
    con.executemany(
        "INSERT INTO subs VALUES (?, ?, ?, ?, ?)",
        [
            (1, "US", "active", 100.0, 9007199254740993),
            (2, "US", "active", 200.0, 9007199254740992),
            (3, "EU", "active", 50.0, 9007199254740994),
            (4, "EU", "trial", 75.0, 9007199254740995),
        ],
    )
    con.commit()
    con.close()
    return path


def test_pytester_comparator_behaviors_and_byo_connection(pytester):
    db = _make_shop_sqlite(pytester.path / "shop.sqlite")
    pytester.makeconftest(
        f"""
        import sqlite3, pytest

        @pytest.fixture(scope="session")
        def sql_eval_connection():
            con = sqlite3.connect({str(db)!r})
            yield con
            con.close()
        """
    )
    pytester.makepyfile(
        test_agent="""
        def test_reordered_and_renamed_columns_match(sql_eval):
            sql_eval.assert_match(
                "SELECT SUM(mrr) * 12 AS arr, region AS geo FROM subs WHERE status = 'active' GROUP BY region",
                gold_sql="SELECT region, SUM(mrr) * 12 FROM subs WHERE status = 'active' GROUP BY 1",
            )

        def test_extra_columns_tolerate(sql_eval):
            res = sql_eval.assert_match(
                "SELECT region, SUM(mrr) AS m, COUNT(*) AS n FROM subs WHERE status = 'active' GROUP BY 1",
                gold_sql="SELECT region, SUM(mrr) FROM subs WHERE status = 'active' GROUP BY 1",
                extra_columns="tolerate",
            )
            assert res.verdict == "MATCH_EXTRA_COLUMNS"

        def test_int64_off_by_one_fails(sql_eval):
            res = sql_eval.match(
                "SELECT 9007199254740992",
                gold_sql="SELECT big_id FROM subs WHERE id = 1",
            )
            assert res.verdict == "MISMATCH" and res.ok is False

        def test_case_mismatch_is_empty_one(sql_eval):
            res = sql_eval.match(
                "SELECT region FROM subs WHERE status = 'ACTIVE'",
                gold_sql="SELECT region FROM subs WHERE status = 'active'",
            )
            assert res.verdict == "EMPTY_ONE" and res.ok is False

        def test_drop_statement_refused_read_only(sql_eval):
            res = sql_eval.match(
                "DROP TABLE subs",
                gold_sql="SELECT COUNT(*) FROM subs",
            )
            assert res.verdict == "PRED_ERROR" and res.ok is False
            assert "rejected" in res.detail.lower()
        """
    )
    result = _run_plugin(pytester, "-q")
    result.assert_outcomes(passed=5)


def test_pytester_sql_golds_marker_audit_and_baseline_regression_gate(pytester, monkeypatch):
    db = _make_shop_sqlite(pytester.path / "shop.sqlite")
    golds_csv = pytester.path / "golds.csv"
    with golds_csv.open("w", newline="", encoding="utf-8") as handle:
        w = csv.writer(handle)
        w.writerow(["id", "question", "gold_sql"])
        w.writerow(["q_us", "US active MRR", "SELECT SUM(mrr) FROM subs WHERE region = 'US' AND status = 'active'"])
        w.writerow(["q_eu", "EU active MRR", "SELECT SUM(mrr) FROM subs WHERE region = 'EU' AND status = 'active'"])
        w.writerow(["q_top", "Top region", "SELECT region FROM subs LIMIT 1"])  # triggers LIMIT_NO_ORDER!

    pytester.makepyfile(
        test_golds="""
        import os, pytest

        MODE = os.environ.get("AGENT_MODE", "base")

        @pytest.mark.sql_golds("golds.csv")
        def test_gold_suite(sql_eval, gold):
            if MODE == "base":
                pred = gold.sql if gold.id in ("q_us", "q_top") else "SELECT 0"
            else:
                # Regress q_us while fixing q_eu
                pred = gold.sql if gold.id in ("q_eu", "q_top") else "SELECT 0"
            # Use soft .match() so we can verify --sql-max-regressions turns an exit-0 suite into exit-1!
            sql_eval.match(pred, gold_sql=gold.sql, question=gold.question)
        """
    )

    base_file = pytester.path / ".sql-base.json"
    r1 = _run_plugin(
        pytester,
        "--sql-db", str(db),
        "--sql-save-baseline", str(base_file),
    )
    r1.assert_outcomes(passed=3)
    assert base_file.is_file()

    # Now switch AGENT_MODE=cand -> 1 regression (q_us), 1 fixed (q_eu), 1 flagged gold (LIMIT_NO_ORDER)
    monkeypatch.setenv("AGENT_MODE", "cand")
    r2 = _run_plugin(
        pytester,
        "--sql-db", str(db),
        "--sql-compare", str(base_file),
        "--sql-max-regressions", "0",
        "--sql-audit-golds",
    )
    assert r2.ret == pytest.ExitCode.TESTS_FAILED
    out = r2.stdout.str()
    assert "regressions : 1" in out
    assert "q_us" in out
    assert "fixed       : 1" in out
    assert "LIMIT_NO_ORDER" in out
    assert "policy      : FAIL" in out


def test_pytester_audit_golds_catches_kaggledbqa_text_numeric_sort(pytester):
    geo_db = REPO_ROOT / "examples" / "kaggledbqa" / "GeoNuclearData.sqlite"
    if not geo_db.is_file():
        pytest.skip("GeoNuclearData.sqlite not present")
    pytester.makepyfile(
        test_geo="""
        def test_max_capacity(sql_eval):
            sql_eval.assert_match(
                "SELECT Name FROM nuclear_power_plants ORDER BY Capacity DESC LIMIT 1",
                gold_sql="SELECT Name FROM nuclear_power_plants ORDER BY Capacity DESC LIMIT 1",
            )
        """
    )
    res = _run_plugin(
        pytester,
        f"--sql-db={geo_db}",
        "--sql-audit-golds",
    )
    res.assert_outcomes(passed=1)
    assert "TEXT_NUMERIC_SORT" in res.stdout.str()


def test_pytester_assert_match_failure_formatting(pytester):
    db = _make_shop_sqlite(pytester.path / "shop.sqlite")
    pytester.makepyfile(
        test_fail="""
        def test_wrong_case(sql_eval):
            sql_eval.assert_match(
                "SELECT region FROM subs WHERE status = 'ACTIVE'",
                gold_sql="SELECT region FROM subs WHERE status = 'active'",
            )
        """
    )
    res = _run_plugin(
        pytester,
        "--sql-db", str(db),
        "--sql-audit-golds",
    )
    res.assert_outcomes(failed=1)
    out = res.stdout.str()
    assert "sql-eval: EMPTY_ONE" in out
    assert "gold        3 rows    prediction  0 rows" in out
    assert "gold audit  clean" in out


def test_pytester_help_registers_five_cli_options(pytester):
    res = _run_plugin(pytester, "--help")
    assert res.ret == pytest.ExitCode.OK
    out = res.stdout.str()
    for flag in (
        "--sql-db",
        "--sql-save-baseline",
        "--sql-compare",
        "--sql-max-regressions",
        "--sql-audit-golds",
    ):
        assert flag in out


def test_pytester_duckdb_file_and_missing_db_usage_error(pytester):
    duckdb = pytest.importorskip("duckdb")
    db_file = pytester.path / "analytics.duckdb"
    con = duckdb.connect(str(db_file))
    con.execute("CREATE TABLE rev (region VARCHAR, amt DOUBLE)")
    con.execute("INSERT INTO rev VALUES ('US', 10.0), ('EU', 25.0)")
    con.close()

    pytester.makepyfile(
        test_duck="""
        def test_duckdb_file(sql_eval):
            sql_eval.assert_match(
                "SELECT region, SUM(amt) AS total FROM rev GROUP BY 1",
                gold_sql="SELECT SUM(amt), region FROM rev GROUP BY region",
            )
        """
    )
    ok = _run_plugin(pytester, "--sql-db", str(db_file), "-q")
    ok.assert_outcomes(passed=1)

    missing = _run_plugin(pytester, "-q")
    missing.assert_outcomes(errors=1)
    assert "--sql-db" in missing.stdout.str()


def test_pytester_byo_direct_contextlift_executor(pytester):
    db = _make_shop_sqlite(pytester.path / "shop.sqlite")
    pytester.makeconftest(
        f"""
        import pytest
        from context_lift.executor import SQLiteExecutor

        @pytest.fixture(scope="session")
        def sql_eval_connection():
            return SQLiteExecutor({str(db)!r})
        """
    )
    pytester.makepyfile(
        test_exec="""
        def test_direct_executor(sql_eval):
            sql_eval.assert_match(
                "SELECT COUNT(*) FROM subs WHERE status = 'active'",
                gold_sql="SELECT 3",
            )
        """
    )
    res = _run_plugin(pytester, "-q")
    res.assert_outcomes(passed=1)


# ---------------------------------------------------------------------------
# 4. Enterprise hardening & scientific regression tests
# ---------------------------------------------------------------------------


def test_dbapi_executor_loops_fetchmany_and_enforces_max_result_bytes():
    class _ChunkedCursor:
        description = [("x",)]

        def __init__(self, rows):
            self._rows = list(rows)
            self._i = 0

        def execute(self, sql):
            return self

        def fetchmany(self, n):
            # Return at most 2 rows per call (like network drivers)
            take = min(2, n)
            chunk = self._rows[self._i:self._i + take]
            self._i += len(chunk)
            return chunk

        def close(self):
            pass

    class _ChunkedConn:
        def __init__(self, rows):
            self._rows = rows

        def cursor(self):
            return _ChunkedCursor(self._rows)

    rows = [(f"row_{i}",) for i in range(10)]
    ex = DBAPIExecutor(_ChunkedConn(rows), dialect="sqlite", row_cap=7)
    res = ex.execute("SELECT x FROM t")
    assert res.ok and res.truncated is True and len(res.rows) == 7

    # Exact fit (not truncated)
    ex_full = DBAPIExecutor(_ChunkedConn(rows), dialect="sqlite", row_cap=10)
    res_full = ex_full.execute("SELECT x FROM t")
    assert res_full.ok and res_full.truncated is False and len(res_full.rows) == 10

    # Byte ceiling rejects oversized result sets cleanly
    big_rows = [("x" * 1000,) for _ in range(5)]
    ex_small = DBAPIExecutor(_ChunkedConn(big_rows), dialect="sqlite", max_result_bytes=1500)
    res_small = ex_small.execute("SELECT x FROM t")
    assert not res_small.ok and "max_result_bytes" in (res_small.error or "")


def test_dbapi_executor_supports_sqlalchemy_connection_without_string_parsing():
    class _FakeDialect:
        name = "postgresql"

    class _FakeEngine:
        dialect = _FakeDialect()

    class _FakeSAResult:
        def __init__(self):
            self._done = False

        def keys(self):
            return ["n"]

        def fetchmany(self, n):
            if self._done:
                return []
            self._done = True
            return [(42,)]

        def close(self):
            pass

    class _FakeSAConn:
        engine = _FakeEngine()

        def exec_driver_sql(self, sql):
            return _FakeSAResult()

    sa = _FakeSAConn()
    assert infer_dialect(sa) == "postgres"
    ex = DBAPIExecutor(sa)
    assert ex.dialect == "postgres"
    res = ex.execute("SELECT 42 AS n")
    assert res.ok and res.positional_rows == ((42,),)


def test_paired_summary_fails_closed_when_zero_paired_and_max_regressions_set():
    base = [RecordedCase("t.py::test_a", "MATCH", True)]
    curr = [RecordedCase("t.py::test_b", "MATCH", True)]
    summary = build_paired_summary(base, curr, baseline_path=".base.json", max_regressions=0)
    assert summary.n_paired == 0
    assert summary.policy_failed is True


def test_pytester_gold_empty_is_excluded_and_invalid_flags_fail_early(pytester):
    db = _make_shop_sqlite(pytester.path / "shop.sqlite")
    pytester.makepyfile(
        test_empty="""
        def test_zero_row_gold_excluded(sql_eval):
            res = sql_eval.match(
                "SELECT region FROM subs WHERE status = 'active'",
                gold_sql="SELECT region FROM subs WHERE status = 'nonexistent'",
            )
            assert res.verdict == "GOLD_EMPTY" and res.ok is None
        """
    )
    ok = _run_plugin(pytester, "--sql-db", str(db), "-q")
    ok.assert_outcomes(passed=1)

    # --sql-max-regressions without --sql-compare must fail with usage error
    bad_combo = _run_plugin(pytester, "--sql-db", str(db), "--sql-max-regressions", "0")
    assert bad_combo.ret == pytest.ExitCode.USAGE_ERROR

    # --sql-compare with missing file must fail with usage error
    missing_base = _run_plugin(
        pytester, "--sql-db", str(db), "--sql-compare", str(pytester.path / "missing.json")
    )
    assert missing_base.ret == pytest.ExitCode.USAGE_ERROR
