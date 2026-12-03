# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""End-to-end integration tests for Milestone 2 wiring across executors,
harness, comparator, mine, review, and CLI.
"""
from __future__ import annotations

import csv
import sqlite3

import pytest

from context_lift.cli import _build_parser, main
from context_lift.executor import DuckDBExecutor, SQLiteExecutor
from context_lift.harness import evaluate


def _seed_sqlite(path):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE items (id INTEGER, a INTEGER, b INTEGER, c INTEGER)")
    con.executemany(
        "INSERT INTO items VALUES (?, ?, ?, ?)",
        [(1, 10, 20, 30), (2, 40, 50, 60)],
    )
    con.commit()
    con.close()


def _seed_duckdb(path, *, multi_schema: bool = False):
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect(str(path))
    if multi_schema:
        con.execute("CREATE SCHEMA finance")
        con.execute("CREATE SCHEMA sales")
        con.execute("CREATE TABLE finance.items (id INTEGER, a INTEGER, b INTEGER, c INTEGER)")
        con.execute("CREATE TABLE sales.users (id INTEGER, name VARCHAR)")
        con.execute("INSERT INTO finance.items VALUES (1, 10, 20, 30), (2, 40, 50, 60)")
        con.execute("INSERT INTO sales.users VALUES (1, 'ann')")
    else:
        con.execute("CREATE TABLE items (id INTEGER, a INTEGER, b INTEGER, c INTEGER)")
        con.execute("INSERT INTO items VALUES (1, 10, 20, 30), (2, 40, 50, 60)")
    con.close()


def _run_duplicate_col_harness_checks(executor, table_ref: str = "items"):
    # Duplicate alias `a` where dict overwrite would drop the first column and
    # falsely equate `SELECT a, b AS a` with `SELECT c AS a, b AS a`!
    preds = [
        ("q_match", "dup match", f"SELECT a, b AS a FROM {table_ref}", f"SELECT a, b AS a FROM {table_ref}"),
        ("q_mismatch_first", "dup mismatch", f"SELECT a, b AS a FROM {table_ref}", f"SELECT c AS a, b AS a FROM {table_ref}"),
        ("q_shape_mismatch", "col count", f"SELECT a, b AS a FROM {table_ref}", f"SELECT b AS a FROM {table_ref}"),
    ]
    report = evaluate(executor, preds)
    by_id = {r.id: r for r in report.results}

    assert by_id["q_match"].verdict == "MATCH"
    assert by_id["q_match"].execution_correct is True

    assert by_id["q_mismatch_first"].verdict == "MISMATCH"
    assert by_id["q_mismatch_first"].execution_correct is False
    assert "2 rows x 2 columns" in by_id["q_mismatch_first"].detail

    assert by_id["q_shape_mismatch"].verdict == "MISMATCH"
    assert "different column count: gold 2, prediction 1" in by_id["q_shape_mismatch"].detail

    # extra_columns="tolerate" counts positional extra columns accurately (3 - 2 = 1)
    tol = evaluate(
        executor,
        [("q_extra", "extra", f"SELECT a, b AS a FROM {table_ref}", f"SELECT a, b AS a, c FROM {table_ref}")],
        extra_columns="tolerate",
    )
    assert tol.results[0].verdict == "MATCH_EXTRA_COLUMNS"
    assert "ignoring 1 extra column(s)" in tol.results[0].detail


def test_duplicate_columns_preserved_end_to_end_sqlite(tmp_path):
    db = tmp_path / "dup.db"
    _seed_sqlite(db)
    _run_duplicate_col_harness_checks(SQLiteExecutor(str(db)))


def test_duplicate_columns_preserved_end_to_end_duckdb(tmp_path):
    db = tmp_path / "dup.duckdb"
    _seed_duckdb(db)
    _run_duplicate_col_harness_checks(DuckDBExecutor(str(db)))


def test_cli_mine_works_without_all_datasets_on_sqlite_and_single_schema_duckdb(tmp_path, capsys):
    db = tmp_path / "shop.db"
    _seed_sqlite(db)
    log = tmp_path / "log.csv"
    log.write_text(
        "sql,times_seen,ran_by,distinct_users\n"
        '"SELECT a, b FROM items ORDER BY id",5,alice,2\n',
        encoding="utf-8",
    )
    out = tmp_path / "candidates.csv"
    code = main(["mine", "--db", str(db), "--queries", str(log), "--out", str(out)])
    assert code == 0
    assert out.is_file()
    rows = list(csv.DictReader(out.open(encoding="utf-8")))
    assert len(rows) == 1
    assert "SELECT a, b FROM items" in rows[0]["gold_sql"]
    assert "will not guess it" not in capsys.readouterr().err

    # Single-schema DuckDB (.duckdb path auto-detected) also works without --all-datasets
    ddb = tmp_path / "shop.duckdb"
    _seed_duckdb(ddb, multi_schema=False)
    out_ddb = tmp_path / "candidates_ddb.csv"
    assert main(["mine", "--db", str(ddb), "--queries", str(log), "--out", str(out_ddb)]) == 0
    assert len(list(csv.DictReader(out_ddb.open(encoding="utf-8")))) == 1

    # Multi-schema DuckDB still refuses without explicit scope
    multi = tmp_path / "multi.duckdb"
    _seed_duckdb(multi, multi_schema=True)
    capsys.readouterr()
    assert main(["mine", "--db", str(multi), "--queries", str(log), "--out", str(tmp_path / "nope.csv")]) == 2
    assert "will not guess it" in capsys.readouterr().err


def test_cli_review_out_csv_writes_file_not_directory_and_roundtrips(tmp_path, capsys):
    candidates = tmp_path / "candidates.csv"
    with candidates.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["id", "question", "gold_sql", "times_seen", "gate_status", "gate_detail", "table"])
        writer.writerow(["c1", "=SUM(A1)", "SELECT 1", 5, "ok", "", "items"])

    sheet_out = tmp_path / "sheet.csv"
    code = main(["review", "--candidates", str(candidates), "--out", str(sheet_out)])
    assert code == 0
    out_text = capsys.readouterr().out
    assert str(sheet_out) in out_text
    assert sheet_out.is_file() and not sheet_out.is_dir()
    assert (tmp_path / "REVIEW.md").is_file()

    # Formula guard applied to question text while raw gold_sql stays intact
    with sheet_out.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 1
    assert rows[0]["question"] == "'=SUM(A1)"
    assert rows[0]["gold_sql"] == "SELECT 1"

    # Decide and finish into golds.csv cleanly
    rows[0]["keep"] = "yes"
    rows[0]["reason"] = "matches"
    rows[0]["wording"] = "What is the item count?"
    with sheet_out.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    golds_out = tmp_path / "golds.csv"
    assert main(["review", "--sheet", str(sheet_out), "--out", str(golds_out)]) == 0
    with golds_out.open(newline="", encoding="utf-8") as handle:
        golds = list(csv.DictReader(handle))
    assert golds[0]["question"] == "What is the item count?"
    assert golds[0]["gold_sql"] == "SELECT 1"


def test_cli_db_help_mentions_duckdb():
    help_text = _build_parser()._subparsers._group_actions[0].choices["gate"].format_help()
    assert "duckdb://" in help_text
    assert ".duckdb" in help_text
