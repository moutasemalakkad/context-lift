# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""A value dictionary read from the database: which values each
low-cardinality text column actually holds.

Why: on a real run the model wrote `Status = 'Shut down'` and
`Status = 'under construction'` where the data holds `Shutdown` and
`Under Construction`. Four of seventeen failures were that one mistake, and
a hand-written rule fixed one question at a time. The exact values are a
fact about the data, question-independent by construction, and one query
per column returns them. The output is a context file for `generate
--context` (or a block to paste into rules.md); `leak` checks it like any
other context. Exports: profile_values, render_values. SQLite lists tables
through sqlite_master and PRAGMA table_info; BigQuery through
INFORMATION_SCHEMA.COLUMNS of each dataset read, with one
APPROX_COUNT_DISTINCT query per table so a wide table costs one scan, not
one per column.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from .backends_db import (
    _duckdb_matches_wanted,
    _wanted_in,
    datasets_to_read,
    executor_dialect,
    quote_bq_ident,
    quote_sqlite_ident,
    quote_sqlite_literal,
)
from .executor import Executor

_DUCKDB_TEXT_TYPES = (
    "VARCHAR", "TEXT", "STRING", "CHAR", "CHARACTER",
    "CHARACTER VARYING", "BPCHAR", "NVARCHAR",
)


def _is_duckdb_text_type(data_type: str | None) -> bool:
    """True if a DuckDB information_schema data_type represents text."""
    raw = (data_type or "").strip().upper()
    if not raw:
        return False
    base = raw.split("(", 1)[0].strip()
    return base in _DUCKDB_TEXT_TYPES or any(tok in base for tok in ("CHAR", "TEXT", "STRING"))


@dataclass(frozen=True)
class ColumnValues:
    table: str              # bare on SQLite; `dataset.table` on BigQuery
    column: str
    values: tuple[str, ...]
    distinct: int
    rows: int


def profile_values(
    executor: Executor,
    max_values: int = 20,
    min_rows: int = 1,
    report: Callable[[str], None] | None = None,
    datasets: list[str] | None = None,
    tables: list[str] | None = None,
) -> list[ColumnValues]:
    """Every text column with at most `max_values` distinct non-null values.

    Columns with more are categories no longer (names, ids, free text) and
    are skipped; the cap keeps the context short and the values exact.
    `report` gets one line per table a warehouse refused to scan (the byte
    ceiling), so a missing table is a printed fact, not a silent gap.
    `datasets` and `tables` scope a warehouse read the way `describe_tables`
    takes them; on SQLite `tables` keeps only those names.
    """
    wanted = set(tables or [])
    dialect = executor_dialect(executor)
    if dialect == "bigquery":
        return _profile_bigquery(executor, max_values, min_rows, report or (lambda line: None),
                                 datasets, wanted)
    if dialect == "duckdb":
        return _profile_duckdb(executor, max_values, min_rows, report or (lambda line: None),
                               datasets, wanted)
    if dialect != "sqlite":
        custom_hook = getattr(executor, "profile_values", None)
        if callable(custom_hook):
            return custom_hook(
                max_values=max_values, min_rows=min_rows, report=report,
                datasets=datasets, tables=tables,
            )
        raise NotImplementedError(
            f"dialect {dialect!r} is not supported by profile_values; supported built-ins "
            "are 'sqlite', 'duckdb', and 'bigquery', or implement profile_values() on the executor"
        )
    listed = executor.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")
    if not listed.ok:
        raise RuntimeError(f"could not list tables: {listed.error}")
    found: list[ColumnValues] = []
    for table_row in listed.rows:
        table = table_row["name"]
        if wanted and table not in wanted:
            continue
        # the table-valued form: executors accept SELECT only (read-only rail)
        table_lit = quote_sqlite_literal(table)
        table_ident = quote_sqlite_ident(table)
        info = executor.execute(f"SELECT name FROM pragma_table_info({table_lit})")
        if not info.ok:
            continue
        for column_row in info.rows:
            column = column_row["name"]
            col_ident = quote_sqlite_ident(column)
            stats = executor.execute(
                f"SELECT COUNT(DISTINCT {col_ident}) AS distinct_values, "
                f"COUNT({col_ident}) AS rows_with_value FROM {table_ident} "
                f"WHERE typeof({col_ident}) = 'text'")
            if not stats.ok or not stats.rows:
                continue
            distinct = stats.rows[0]["distinct_values"] or 0
            rows = stats.rows[0]["rows_with_value"] or 0
            if rows < min_rows or distinct == 0 or distinct > max_values:
                continue
            values = executor.execute(
                f"SELECT {col_ident} AS v, COUNT(*) AS n FROM {table_ident} "
                f"WHERE {col_ident} IS NOT NULL AND typeof({col_ident}) = 'text' "
                f"GROUP BY {col_ident} ORDER BY n DESC, v")
            if not values.ok:
                continue
            found.append(ColumnValues(
                table=table, column=column,
                values=tuple(str(r["v"]) for r in values.rows),
                distinct=distinct, rows=rows))
    return found


def _profile_duckdb(
    executor: Executor,
    max_values: int,
    min_rows: int,
    report: Callable[[str], None],
    datasets: list[str] | None,
    wanted: set[str],
) -> list[ColumnValues]:
    """Profile low-cardinality VARCHAR/TEXT/STRING/CHAR columns across DuckDB schemas."""
    schema_filter = ""
    if datasets:
        schema_names = [d.split(".")[-1].strip() for d in datasets if d and d.strip()]
        if schema_names:
            quoted_schemas = ", ".join(quote_sqlite_literal(s) for s in dict.fromkeys(schema_names))
            schema_filter = f" AND c.table_schema IN ({quoted_schemas})"
    listed = executor.execute(
        "SELECT c.table_schema, c.table_name, c.column_name, c.data_type "
        "FROM information_schema.columns AS c "
        "JOIN information_schema.tables AS t "
        "  ON c.table_catalog = t.table_catalog "
        " AND c.table_schema = t.table_schema "
        " AND c.table_name = t.table_name "
        "WHERE c.table_schema NOT IN ('information_schema', 'pg_catalog') "
        "  AND t.table_type = 'BASE TABLE'"
        + schema_filter
        + " ORDER BY c.table_schema, c.table_name, c.ordinal_position"
    )
    if not listed.ok:
        raise RuntimeError(f"could not list DuckDB columns: {listed.error}")

    schemas_seen = {str(r["table_schema"]) for r in listed.rows}
    multi_schema = len(schemas_seen) > 1
    found: list[ColumnValues] = []
    for row in listed.rows:
        if not _is_duckdb_text_type(row.get("data_type")):
            continue
        schema = str(row["table_schema"])
        table = str(row["table_name"])
        if not _duckdb_matches_wanted(wanted, schema, table):
            continue
        column = str(row["column_name"])
        use_prefix = multi_schema or schema != "main"
        shown = f"{schema}.{table}" if use_prefix else table
        full_ref = f"{quote_sqlite_ident(schema)}.{quote_sqlite_ident(table)}"
        col_ident = quote_sqlite_ident(column)
        stats = executor.execute(
            f"SELECT COUNT(DISTINCT {col_ident}) AS distinct_values, "
            f"COUNT({col_ident}) AS rows_with_value FROM {full_ref} "
            f"WHERE {col_ident} IS NOT NULL"
        )
        if not stats.ok or not stats.rows:
            if not stats.ok:
                report(f"  {shown}.{column}: skipped ({stats.error})")
            continue
        distinct = stats.rows[0]["distinct_values"] or 0
        rows = stats.rows[0]["rows_with_value"] or 0
        if rows < min_rows or distinct == 0 or distinct > max_values:
            continue
        values = executor.execute(
            f"SELECT {col_ident} AS v, COUNT(*) AS n FROM {full_ref} "
            f"WHERE {col_ident} IS NOT NULL "
            f"GROUP BY {col_ident} ORDER BY n DESC, v"
        )
        if not values.ok:
            report(f"  {shown}.{column}: skipped ({values.error})")
            continue
        found.append(ColumnValues(
            table=shown,
            column=column,
            values=tuple(str(r["v"]) for r in values.rows),
            distinct=distinct,
            rows=rows,
        ))
    return found


def _profile_bigquery(executor, max_values: int, min_rows: int,
                      report: Callable[[str], None], datasets: list[str] | None,
                      wanted: set[str]) -> list[ColumnValues]:
    """Same result over BigQuery, one dataset after another. String columns
    come from INFORMATION_SCHEMA.COLUMNS; the distinct counts are approximate
    (APPROX_COUNT_DISTINCT, one query per table), so a column near the cap
    is confirmed by the exact GROUP BY before it is kept. The table is named
    `dataset.table`: one file now covers several datasets, and a bare name
    would say nothing about which one holds the values."""
    found: list[ColumnValues] = []
    for dataset in datasets_to_read(executor, sorted(wanted), datasets, command="profile"):
        found += _profile_dataset(executor, dataset, _wanted_in(wanted, dataset),
                                  max_values, min_rows, report)
    return found


def _profile_dataset(executor, dataset: str, wanted: set[str], max_values: int,
                     min_rows: int, report: Callable[[str], None]) -> list[ColumnValues]:
    dataset_id = dataset.rpartition(".")[2]
    cols_view = quote_bq_ident(f"{dataset}.INFORMATION_SCHEMA.COLUMNS")
    columns = executor.execute(
        f"SELECT table_name, column_name FROM {cols_view} "
        f"WHERE data_type = 'STRING' ORDER BY table_name, ordinal_position")
    if not columns.ok:
        raise RuntimeError(f"could not list columns: {columns.error}")
    by_table: dict[str, list[str]] = {}
    for row in columns.rows:
        if wanted and row["table_name"] not in wanted:
            continue
        by_table.setdefault(row["table_name"], []).append(row["column_name"])
    found: list[ColumnValues] = []
    for table, names in by_table.items():
        full = quote_bq_ident(f"{dataset}.{table}")
        shown = f"{dataset_id}.{table}"
        counts = ", ".join(
            f"APPROX_COUNT_DISTINCT({quote_bq_ident(c)}) AS d_{i}, "
            f"COUNT({quote_bq_ident(c)}) AS r_{i}"
            for i, c in enumerate(names))
        stats = executor.execute(f"SELECT {counts} FROM {full}")
        if not stats.ok or not stats.rows:
            report(f"  {shown}: skipped ({stats.error or 'no rows'})")
            continue
        for i, column in enumerate(names):
            distinct = stats.rows[0].get(f"d_{i}") or 0
            rows = stats.rows[0].get(f"r_{i}") or 0
            if rows < min_rows or distinct == 0 or distinct > max_values:
                continue
            col_ident = quote_bq_ident(column)
            values = executor.execute(
                f"SELECT {col_ident} AS v, COUNT(*) AS n FROM {full} "
                f"WHERE {col_ident} IS NOT NULL GROUP BY v ORDER BY n DESC, v")
            if not values.ok:
                report(f"  {shown}.{column}: skipped ({values.error})")
                continue
            if len(values.rows) > max_values:
                continue
            found.append(ColumnValues(
                table=shown, column=column,
                values=tuple(str(r["v"]) for r in values.rows),
                distinct=len(values.rows), rows=rows))
    return found


def render_values(columns: list[ColumnValues]) -> str:
    """The dictionary as context lines the model can use verbatim."""
    lines = ["# Values the data holds (exact spelling and case)", ""]
    for c in columns:
        joined = ", ".join(f'"{v}"' for v in c.values)
        lines.append(f"- {c.table}.{c.column} is one of: {joined}")
    lines.append("")
    lines.append("Use these exact values in WHERE clauses; do not guess spellings or case.")
    return "\n".join(lines) + "\n"
