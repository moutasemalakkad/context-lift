# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Bring-your-own DB-API 2.0 connection adapter for contextlift's Executor protocol.

Lets teams pass their existing Snowflake, Postgres, Databricks, DuckDB, BigQuery,
or SQLite connection directly from `conftest.py` with their own driver and auth,
while still enforcing contextlift's dialect-aware read-only SQL lexer and row cap.

Security note: on a bring-your-own connection, read-only enforcement is performed
by the SQL lexer (`read_only_violation`) before `cursor.execute()`. Always connect
using a read-only database role in CI.
"""
from __future__ import annotations

import sys
import threading
from typing import Any

from context_lift.executor import (
    DEFAULT_ROW_CAP,
    ExecResult,
    apply_row_cap,
    read_only_violation,
)

DEFAULT_MAX_RESULT_BYTES = 50 * 1024 * 1024  # 50 MiB defensive ceiling


def _normalize_dialect_name(name: str) -> str:
    low = (name or "").strip().lower()
    if "duckdb" in low:
        return "duckdb"
    if "bigquery" in low:
        return "bigquery"
    if "snowflake" in low:
        return "snowflake"
    if "postgres" in low or "psycopg" in low or "pg8000" in low or "asyncpg" in low:
        return "postgres"
    if "databricks" in low:
        return "databricks"
    return "sqlite"


def infer_dialect(conn: Any) -> str:
    """Best-effort SQL dialect inference from a DB-API or SQLAlchemy connection."""
    for candidate in (
        getattr(conn, "dialect", None),
        getattr(getattr(conn, "engine", None), "dialect", None),
    ):
        if candidate is None:
            continue
        if isinstance(candidate, str) and candidate.strip():
            return _normalize_dialect_name(candidate)
        sa_name = getattr(candidate, "name", None)
        if isinstance(sa_name, str) and sa_name.strip():
            return _normalize_dialect_name(sa_name)
    mod = f"{type(conn).__module__}.{type(conn).__name__}".lower()
    return _normalize_dialect_name(mod)


def _fetch_bounded(
    cursor: Any,
    row_cap: int | None,
    max_result_bytes: int | None,
) -> list[Any]:
    """Loop `fetchmany()` until `row_cap + 1` rows or EOF, enforcing byte bounds."""
    rows: list[Any] = []
    est_bytes = 0
    target = None if row_cap is None else (row_cap + 1)
    batch_size = 1000 if target is None else min(1000, target)

    while True:
        if target is not None:
            remaining = target - len(rows)
            if remaining <= 0:
                break
            ask = min(batch_size, remaining)
        else:
            ask = batch_size

        if hasattr(cursor, "fetchmany") and callable(cursor.fetchmany):
            chunk = list(cursor.fetchmany(ask))
        else:
            chunk = list(cursor.fetchall())
            rows.extend(chunk)
            if max_result_bytes is not None:
                for row in chunk:
                    est_bytes += sum(sys.getsizeof(cell) for cell in row)
                    if est_bytes > max_result_bytes:
                        raise MemoryError(
                            f"result size exceeded max_result_bytes ({max_result_bytes:,} bytes)"
                        )
            break

        if not chunk:
            break
        if max_result_bytes is not None:
            for row in chunk:
                est_bytes += sum(sys.getsizeof(cell) for cell in row)
                if est_bytes > max_result_bytes:
                    raise MemoryError(
                        f"result size exceeded max_result_bytes ({max_result_bytes:,} bytes)"
                    )
        rows.extend(chunk)
    return rows


class DBAPIExecutor:
    """Thin read-only `context_lift.executor.Executor` wrapping any DB-API 2.0 or SQLAlchemy connection."""

    def __init__(
        self,
        conn: Any,
        *,
        dialect: str | None = None,
        row_cap: int | None = DEFAULT_ROW_CAP,
        timeout_seconds: float | None = None,
        max_result_bytes: int | None = DEFAULT_MAX_RESULT_BYTES,
    ) -> None:
        self._conn = conn
        self.dialect = _normalize_dialect_name(dialect) if dialect else infer_dialect(conn)
        self.row_cap = row_cap
        self.timeout_seconds = timeout_seconds
        self.max_result_bytes = max_result_bytes

    def execute(self, sql: str) -> ExecResult:
        violation = read_only_violation(sql or "", dialect=self.dialect)
        if violation is not None:
            return ExecResult(error=violation)

        cursor = None
        close_cursor = False
        timed_out = threading.Event()
        timer: threading.Timer | None = None

        def _cancel_query() -> None:
            timed_out.set()
            for target_obj, method_name in (
                (cursor, "cancel"),
                (self._conn, "interrupt"),
                (self._conn, "cancel"),
            ):
                fn = getattr(target_obj, method_name, None) if target_obj is not None else None
                if callable(fn):
                    try:
                        fn()
                        return
                    except Exception:  # noqa: BLE001
                        pass

        if self.timeout_seconds is not None and self.timeout_seconds > 0:
            timer = threading.Timer(self.timeout_seconds, _cancel_query)
            timer.daemon = True
            timer.start()

        try:
            if hasattr(self._conn, "cursor") and callable(self._conn.cursor):
                cursor = self._conn.cursor()
                close_cursor = True
                cursor.execute(sql)
                desc = getattr(cursor, "description", None)
                if not desc:
                    return ExecResult(rows=[], columns=(), positional_rows=())
                columns = tuple(str(col[0]) for col in desc)
                raw = _fetch_bounded(cursor, self.row_cap, self.max_result_bytes)
            elif hasattr(self._conn, "exec_driver_sql") and callable(self._conn.exec_driver_sql):
                rel = self._conn.exec_driver_sql(sql)
                cursor = rel
                close_cursor = hasattr(rel, "close")
                if not getattr(rel, "returns_rows", True):
                    return ExecResult(rows=[], columns=(), positional_rows=())
                columns = tuple(str(k) for k in rel.keys())
                raw = _fetch_bounded(rel, self.row_cap, self.max_result_bytes)
            elif hasattr(self._conn, "execute") and callable(self._conn.execute):
                rel = self._conn.execute(sql)
                cursor = rel
                desc = getattr(rel, "description", None)
                if not desc:
                    keys_fn = getattr(rel, "keys", None)
                    if callable(keys_fn) and getattr(rel, "returns_rows", False):
                        columns = tuple(str(k) for k in keys_fn())
                    else:
                        return ExecResult(rows=[], columns=(), positional_rows=())
                else:
                    columns = tuple(str(col[0]) for col in desc)
                raw = _fetch_bounded(rel, self.row_cap, self.max_result_bytes)
            else:
                return ExecResult(
                    error=f"unsupported connection object {type(self._conn).__name__}: expected DB-API .cursor(), SQLAlchemy .exec_driver_sql(), or .execute()"
                )
        except Exception as exc:  # noqa: BLE001 - surface warehouse error cleanly
            if timed_out.is_set():
                return ExecResult(error=f"timeout: query exceeded {self.timeout_seconds}s")
            return ExecResult(error=f"{type(exc).__name__}: {exc}")
        finally:
            if timer is not None:
                timer.cancel()
            if close_cursor and cursor is not None and hasattr(cursor, "close"):
                try:
                    cursor.close()
                except Exception:  # noqa: BLE001
                    pass

        if timed_out.is_set():
            return ExecResult(error=f"timeout: query exceeded {self.timeout_seconds}s")

        capped, truncated = apply_row_cap(raw, self.row_cap)
        positional = tuple(tuple(row) for row in capped)
        dict_rows = [dict(zip(columns, row)) for row in positional]
        return ExecResult(
            rows=dict_rows,
            truncated=truncated,
            columns=columns,
            positional_rows=positional,
        )
