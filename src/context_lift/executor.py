# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Database backends behind one interface.

The harness, gate, and judge only ever need "run this SQL, give me rows".
Where the rows come from (SQLite for examples/tests, DuckDB for local extracts,
BigQuery in production) is hidden behind the Executor protocol, so the core
stays pure stdlib and cloud/DuckDB backends live behind optional extras.

Safety rail shared by every backend: predicted SQL is untrusted model output,
so a statement that isn't read-only is rejected before it ever reaches the
database. The same check rejects calls that leave the engine (EXTERNAL_QUERY,
EXTERNAL_OBJECT_TRANSFORM, AI.*, ML.*, OBJ.*) and DuckDB filesystem, network,
or metadata functions. Local backends (SQLiteExecutor and DuckDBExecutor) also
lock down connections fail-closed at the engine layer, and all executors enforce
row, timeout, and result-byte ceilings.
"""
from __future__ import annotations

import contextlib
import inspect
import os
import pathlib
import random
import re
import sqlite3
import threading
import time
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Iterable, Iterator, Protocol, Sequence, runtime_checkable

from . import identity

DEFAULT_ROW_CAP = 10_000
DEFAULT_TIMEOUT_SECONDS = 60.0
DEFAULT_MAX_RESULT_BYTES = 50_000_000  # 50 MB total/per-cell result ceiling


@dataclass(frozen=True)
class ExecResult:
    """Outcome of running one SQL statement.

    `error is None` means the statement ran. An empty `rows` with no error is
    a real zero-row result (a signal the gate cares about), which is why
    "ran but empty" and "failed to run" are kept distinct rather than both
    collapsing to []. `truncated` is True when a row cap cut the result off.

    `columns` and `positional_rows` preserve exact column order and duplicate
    column names (e.g. `SELECT a, a` or `SELECT x AS id, y AS id`) across
    SQLite, DuckDB, and BigQuery without dict key overwrite loss.
    """
    rows: list[dict] = field(default_factory=list)  # legacy comparator Row shape
    error: str | None = None
    truncated: bool = False
    columns: tuple[str, ...] = ()
    positional_rows: tuple[tuple[Any, ...], ...] | None = None
    bytes_billed: int | None = None
    cost_usd: float | None = None

    @property
    def ok(self) -> bool:
        """True if the statement executed (even if it returned zero rows)."""
        return self.error is None


def apply_row_cap(rows: list, cap: int | None) -> tuple[list, bool]:
    """Trim a result to the cap and say whether it was cut.

    One helper because there are two backends and this rule was written twice,
    once for SQLite and once for BigQuery. They agreed today; nothing made them
    agree tomorrow, and a rule about truncation that drifts is how a truncated
    result gets compared as if it were whole.

    The caller fetches `cap + 1` rows. That extra row is the entire signal: at
    exactly `cap` rows there is no way to tell a complete result from one cut
    at the boundary.
    """
    if cap is None:
        return list(rows), False
    truncated = len(rows) > cap
    return list(rows[:cap]), truncated


@runtime_checkable
class Executor(Protocol):
    """Anything that can run a SQL string and return an ExecResult.

    Structural: a class satisfies this by having a matching execute method,
    with no import of or inheritance from this module — so the BigQuery
    backend in the extra and any user-supplied backend both qualify.
    """

    def execute(self, sql: str) -> ExecResult:
        ...


NOT_READ_ONLY = "rejected: statement is not read-only"

# Top-level read-only statement heads allowed across SQLite, DuckDB, BigQuery.
_ALLOWED_READ_HEADS = frozenset({
    "SELECT", "WITH", "VALUES", "FROM", "PIVOT", "UNPIVOT", "TABLE",
    "DESCRIBE", "DESC", "SHOW", "SUMMARIZE",
})

# Subquery / CTE body statement heads.
_ALLOWED_SUBQUERY_HEADS = frozenset({
    "SELECT", "WITH", "VALUES", "FROM", "PIVOT", "UNPIVOT", "TABLE",
})

# Write, DDL, DCL, transaction, and session-mutating command keywords.
_FORBIDDEN_COMMAND_KEYWORDS = frozenset({
    "INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE", "MERGE",
    "COPY", "EXPORT", "IMPORT", "INSTALL", "LOAD", "ATTACH", "DETACH",
    "CALL", "SET", "PRAGMA", "VACUUM", "GRANT", "REVOKE", "BEGIN",
    "DECLARE", "TRUNCATE", "REPLACE", "UPSERT", "EXECUTE", "PREPARE",
    "DEALLOCATE", "CHECKPOINT", "USE", "RESET",
    "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE", "REINDEX", "ANALYZE",
    "EXPLAIN", "ABORT", "ASSERT", "RAISE", "TRANSACTION", "START", "FORCE",
    "COMMENT", "RENAME", "LOCK", "UNLOCK", "CLUSTER", "REFRESH",
    "PUT", "REMOVE", "OPTIMIZE", "MSCK",
})

# Backward-compatible compiled pattern of forbidden command keywords (retained
# for repo/security-doc audits; read_only_violation uses the state-machine lexer
# and structural validator rather than regex matching).
_WRITE_KEYWORDS = re.compile(
    r"\b("
    + "|".join(sorted(_FORBIDDEN_COMMAND_KEYWORDS - {"TRUNCATE", "REPLACE"}))
    + r"|(?:TRUNCATE|REPLACE)(?!\s*\())\b",
    re.IGNORECASE,
)

# Tokens that legitimately follow a column/table identifier inside parentheses
# (e.g. `(update + 1)`, `(create IS NOT NULL)`, `(update JOIN other ON ...)`).
_EXPR_CONTINUATION_PUNCT = frozenset({
    ")", ",", ".", "=", "<", ">", "!", "+", "-", "*", "/", "%", "|", "&",
    "^", "~", ":", "[",
})
_EXPR_CONTINUATION_WORDS = frozenset({
    "AS", "IS", "IN", "NOT", "AND", "OR", "LIKE", "ILIKE", "GLOB", "REGEXP",
    "RLIKE", "BETWEEN", "THEN", "ELSE", "END", "WHEN", "ASC", "DESC", "NULLS",
    "COLLATE", "OVER", "FILTER", "ORDER", "JOIN", "INNER", "LEFT", "RIGHT",
    "FULL", "CROSS", "NATURAL", "ON", "USING", "LIMIT", "OFFSET", "GROUP",
    "HAVING", "WHERE",
})
_CONFLICT_ACTIONS = frozenset({"ABORT", "FAIL", "IGNORE", "REPLACE", "ROLLBACK"})
_SUBQUERY_LEAD_WORDS = frozenset({
    "FROM", "JOIN", "DESCRIBE", "DESC", "SUMMARIZE", "UNION", "INTERSECT",
})

# BigQuery string literal prefixes (case-insensitive) preceding quotes.
_BQ_STRING_PREFIXES_2 = frozenset({"rb", "br"})
_BQ_STRING_PREFIXES_1 = frozenset({"r", "b"})

# DuckDB / local filesystem reader function names (exact matches beyond read_* / *_scan).
_FILE_READ_EXACT = frozenset({
    "sniff_csv", "readfile", "writefile", "st_read", "xlsx_read",
    "parquet_metadata", "parquet_schema", "parquet_file_metadata",
    "parquet_kv_metadata", "parquet_bloom_probe",
})

# DuckDB / engine introspection, network, and attach functions/views.
_ENGINE_METADATA_EXACT = frozenset({
    "current_setting",
    "duckdb_secrets", "duckdb_settings", "duckdb_databases",
    "duckdb_extensions", "duckdb_functions", "duckdb_logs",
    "duckdb_memory", "duckdb_temporary_files", "duckdb_variables",
    "duckdb_tables", "duckdb_columns", "duckdb_views",
    "duckdb_schemas", "duckdb_indexes", "duckdb_constraints",
    "duckdb_types", "duckdb_keywords", "duckdb_dependencies",
    "duckdb_optimizers", "duckdb_secret_types",
    "duckdb_prepared_statements", "duckdb_external_file_cache",
    "sqlite_attach", "postgres_attach", "mysql_attach",
    "sqlite_query", "postgres_query", "mysql_query",
    "load_aws_credentials", "which_secret", "load_extension",
    # Postgres filesystem, large-object, dblink, catalog introspection, and admin controls.
    "pg_read_file", "pg_read_binary_file", "pg_ls_dir", "pg_ls_logdir",
    "pg_ls_waldir", "pg_ls_tmpdir", "pg_stat_file",
    "pg_settings", "pg_stat_activity", "pg_authid", "pg_shadow",
    "pg_user_mappings", "pg_foreign_server", "pg_file_settings",
    "pg_hba_file_rules", "pg_ident_file_mappings", "pg_config",
    "pg_current_logfile", "pg_largeobject", "pg_largeobject_metadata",
    "lo_import", "lo_export", "lo_get", "lo_put",
    "dblink", "dblink_exec", "dblink_connect", "dblink_connect_u",
    "dblink_open", "dblink_send_query", "dblink_fetch",
    "pg_terminate_backend", "pg_cancel_backend", "set_config",
    "pg_reload_conf", "pg_rotate_logfile", "pg_copy_logical_replication_slot",
    "pg_notify", "pg_promote", "pg_switch_wal", "pg_create_restore_point",
    "pg_start_backup", "pg_stop_backup", "pg_import_system_collations",
    # Databricks / cloud external AI, streaming state, and HTTP exfiltration functions.
    "ai_query", "ai_gen", "ai_generate_text", "ai_classify", "ai_extract",
    "ai_summarize", "ai_translate", "ai_similarity", "ai_analyze_sentiment",
    "ai_fix_grammar", "ai_mask", "http_request", "cloud_files_state",
})

# Blocked only when invoked as a function call `name(...)` (avoids false positives on
# benign table or column names such as a table literally named `secret` or `query`).
_BLOCKED_CALL_ONLY_EXACT = frozenset({
    "query", "query_table", "getenv", "getvariable",
    "query_to_xml", "query_to_json",
    "setval", "nextval", "pg_notify",
    "get_presigned_url", "infer_schema",
    "java_method", "reflect", "secret", "try_secret",
    "vector_search", "cloud_files_state",
})

# Safe metadata targets allowed under `SHOW` (blocked unconditionally on Postgres,
# where SHOW reads server configuration parameters such as data_directory/config_file).
_ALLOWED_SHOW_TARGETS = frozenset({
    "TABLES", "COLUMNS", "VIEWS", "SCHEMAS", "FUNCTIONS",
})

_DATABRICKS_FILE_FORMATS = frozenset({
    "csv", "json", "parquet", "delta", "orc", "avro", "text", "binaryfile", "xml",
})


class _LexError(Exception):
    """Raised internally when SQL contains an unterminated literal, comment, or identifier."""


@dataclass(frozen=True)
class SqlToken:
    """One lexical token produced by the state-machine SQL lexer."""

    kind: str    # WORD, IDENT, DQUOTE, STRING, NUMBER, PUNCT, SEMI, COMMENT
    value: str   # normalized text (unquoted for IDENT/DQUOTE)
    raw: str     # original slice from the input SQL
    start: int   # byte/char start offset in the input SQL
    end: int     # end offset in the input SQL


def _unescape_doubled(text: str, quote: str) -> str:
    return text.replace(quote + quote, quote)


def _unescape_backslash(text: str) -> str:
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "\\" and i + 1 < n:
            out.append(text[i + 1])
            i += 2
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def _scan_triple_quoted(text: str, start: int, quote: str) -> int:
    """Scan a BigQuery triple-quoted string starting at `start` (pointing at first quote).

    Returns the index immediately after the closing triple quote, or raises _LexError.
    """
    n = len(text)
    delim = quote * 3
    scan = start + 3
    while scan < n:
        if text[scan] == "\\":
            if scan + 1 >= n:
                raise _LexError("unterminated escape in triple-quoted string")
            scan += 2
        elif text.startswith(delim, scan):
            return scan + 3
        else:
            scan += 1
    raise _LexError("unterminated triple-quoted string")


def _scan_bq_single_line_string(text: str, start: int, quote: str) -> int:
    """Scan a BigQuery single-line quoted string ('...' or "..."), supporting \\ escapes."""
    n = len(text)
    scan = start + 1
    while scan < n:
        ch = text[scan]
        if ch == "\\":
            if scan + 1 >= n:
                raise _LexError("unterminated escape in string")
            scan += 2
        elif ch == quote:
            return scan + 1
        elif ch in ("\n", "\r"):
            raise _LexError("unterminated single-line string")
        else:
            scan += 1
    raise _LexError("unterminated string")


def _scan_standard_string(text: str, start: int, quote: str) -> int:
    """Scan a standard SQL string ('...' or "...") where only doubled quotes escape."""
    n = len(text)
    doubled = quote + quote
    scan = start + 1
    while scan < n:
        if text[scan] != quote:
            scan += 1
        elif text.startswith(doubled, scan):
            scan += 2
        else:
            return scan + 1
    raise _LexError("unterminated string")


def _scan_escape_string(text: str, start: int) -> int:
    """Scan a DuckDB/Postgres E'...' escape string (supports both \\ and '' escapes)."""
    n = len(text)
    scan = start + 2  # skip E'
    while scan < n:
        ch = text[scan]
        if ch == "\\":
            if scan + 1 >= n:
                raise _LexError("unterminated escape in E-string")
            scan += 2
        elif ch == "'":
            if text.startswith("''", scan):
                scan += 2
            else:
                return scan + 1
        else:
            scan += 1
    raise _LexError("unterminated E-string")


def _scan_generic_quoted(text: str, start: int, quote: str) -> tuple[int, str]:
    """Scan a quoted token in dialect-agnostic mode, honoring \\ escapes and doubled quotes."""
    n = len(text)
    doubled = quote + quote
    scan = start + 1
    chars: list[str] = []
    while scan < n:
        ch = text[scan]
        if ch == "\\" and scan + 1 < n and text[scan + 1] in (quote, "\\"):
            chars.append(text[scan + 1])
            scan += 2
        elif ch == quote:
            if text.startswith(doubled, scan):
                chars.append(quote)
                scan += 2
            else:
                return scan + 1, "".join(chars)
        else:
            chars.append(ch)
            scan += 1
    raise _LexError("unterminated quoted token")


def _match_dollar_tag(text: str, at: int) -> str | None:
    """Return the opening $$ or $tag$ delimiter at `at`, or None."""
    n = len(text)
    if at >= n or text[at] != "$":
        return None
    scan = at + 1
    if scan < n and text[scan] == "$":
        return "$$"
    if scan < n and (text[scan].isalpha() or text[scan] == "_"):
        scan += 1
        while scan < n and (text[scan].isalnum() or text[scan] == "_"):
            scan += 1
        if scan < n and text[scan] == "$":
            return text[at : scan + 1]
    return None


def _iter_sql_tokens(
    sql: str,
    dialect: str | None = None,
    include_comments: bool = False,
) -> Iterator[SqlToken]:
    """Yield SqlTokens from `sql` using a zero-dependency dialect-aware state machine.

    Raises _LexError on any unterminated string, quoted identifier, dollar-quoted
    string, bracket identifier, or block comment so security callers fail closed.
    """
    text = sql or ""
    n = len(text)
    d = (dialect or "").lower()
    at = 0
    last_non_comment: SqlToken | None = None

    while at < n:
        ch = text[at]

        # Whitespace
        if ch.isspace():
            at += 1
            continue

        # Standard SQL -- line comment
        if text.startswith("--", at):
            line_end = text.find("\n", at + 2)
            end = n if line_end < 0 else line_end
            if include_comments:
                yield SqlToken("COMMENT", text[at:end], text[at:end], at, end)
            at = end
            continue

        # BigQuery # line comment
        if ch == "#" and d in ("", "bigquery"):
            line_end = text.find("\n", at + 1)
            end = n if line_end < 0 else line_end
            if include_comments:
                yield SqlToken("COMMENT", text[at:end], text[at:end], at, end)
            at = end
            continue

        # Snowflake // line comment
        if d == "snowflake" and text.startswith("//", at):
            line_end = text.find("\n", at + 2)
            end = n if line_end < 0 else line_end
            if include_comments:
                yield SqlToken("COMMENT", text[at:end], text[at:end], at, end)
            at = end
            continue

        # Block comment: nested in DuckDB/Postgres/generic, non-nested in SQLite/BigQuery/Snowflake/Databricks
        if text.startswith("/*", at):
            if d in ("", "duckdb", "postgres"):
                depth = 1
                scan = at + 2
                while scan < n and depth > 0:
                    if text.startswith("/*", scan):
                        depth += 1
                        scan += 2
                    elif text.startswith("*/", scan):
                        depth -= 1
                        scan += 2
                    else:
                        scan += 1
                if depth != 0:
                    raise _LexError("unterminated block comment")
                end = scan
            else:
                close = text.find("*/", at + 2)
                if close < 0:
                    raise _LexError("unterminated block comment")
                end = close + 2
            if include_comments:
                yield SqlToken("COMMENT", text[at:end], text[at:end], at, end)
            at = end
            continue

        # Dollar-quoted strings: $$...$$ and $tag$...$tag$ in DuckDB/Postgres/generic,
        # and $$...$$ in Snowflake.
        if ch == "$" and d in ("", "duckdb", "postgres", "snowflake"):
            tag = _match_dollar_tag(text, at)
            if tag is not None and (d != "snowflake" or tag == "$$"):
                body_start = at + len(tag)
                close = text.find(tag, body_start)
                if close < 0:
                    raise _LexError("unterminated dollar-quoted string")
                end = close + len(tag)
                tok = SqlToken("STRING", text[body_start:close], text[at:end], at, end)
                last_non_comment = tok
                yield tok
                at = end
                continue

        # DuckDB / Postgres escape strings: E'...' / e'...'
        if ch in ("E", "e") and d in ("", "duckdb", "postgres") and at + 1 < n and text[at + 1] == "'":
            end = _scan_escape_string(text, at)
            tok = SqlToken("STRING", text[at + 2 : end - 1], text[at:end], at, end)
            last_non_comment = tok
            yield tok
            at = end
            continue

        # Databricks raw strings: r'...' / R'...' / r"..." / R"..." where backslash does NOT escape quotes
        if d == "databricks" and ch in ("r", "R") and at + 1 < n and text[at + 1] in ("'", '"'):
            quote = text[at + 1]
            close = text.find(quote, at + 2)
            if close < 0:
                raise _LexError("unterminated raw string")
            end = close + 1
            tok = SqlToken("STRING", text[at + 2 : close], text[at:end], at, end)
            last_non_comment = tok
            yield tok
            at = end
            continue

        # BigQuery raw / bytes prefixed strings: r'...', R'...', rb'...', br'...', b'...'
        if d in ("", "bigquery") and ch.isalpha():
            pref_len = 0
            if at + 2 < n and text[at : at + 2].lower() in _BQ_STRING_PREFIXES_2 and text[at + 2] in ("'", '"'):
                pref_len = 2
            elif at + 1 < n and ch.lower() in _BQ_STRING_PREFIXES_1 and text[at + 1] in ("'", '"'):
                pref_len = 1
            if pref_len:
                q_pos = at + pref_len
                quote = text[q_pos]
                if text.startswith(quote * 3, q_pos):
                    end = _scan_triple_quoted(text, q_pos, quote)
                    body = text[q_pos + 3 : end - 3]
                else:
                    end = _scan_bq_single_line_string(text, q_pos, quote)
                    body = text[q_pos + 1 : end - 1]
                tok = SqlToken("STRING", body, text[at:end], at, end)
                last_non_comment = tok
                yield tok
                at = end
                continue

        # Postgres Unicode-escaped identifiers `U&"..."` and strings `U&'...'` can smuggle
        # blocked function or catalog names past denylist checks. Fail closed on identifiers.
        if ch in ("U", "u") and at + 2 < n and text[at + 1] == "&" and text[at + 2] == '"':
            raise _LexError("Unicode-escaped identifiers (U&\"...\") are not allowed")

        # SQLite / standard SQL hex blob literal X'...' / x'...'
        if ch in ("X", "x") and d in ("", "sqlite", "duckdb", "postgres", "snowflake") and at + 1 < n and text[at + 1] == "'":
            end = _scan_standard_string(text, at + 1, "'")
            tok = SqlToken("STRING", text[at + 2 : end - 1], text[at:end], at, end)
            last_non_comment = tok
            yield tok
            at = end
            continue

        # Single-quoted strings (and BigQuery triple-quoted '''...''')
        if ch == "'":
            if d == "bigquery" and text.startswith("'''", at):
                end = _scan_triple_quoted(text, at, "'")
                body = text[at + 3 : end - 3]
            elif d == "" and text.startswith("'''", at) and not text.startswith("''''", at):
                end = _scan_triple_quoted(text, at, "'")
                body = text[at + 3 : end - 3]
            elif d in ("sqlite", "duckdb", "postgres"):
                # Standard SQL / Postgres (standard_conforming_strings=on): only '' escapes, never \'
                end = _scan_standard_string(text, at, "'")
                body = _unescape_doubled(text[at + 1 : end - 1], "'")
            elif d == "bigquery":
                end = _scan_bq_single_line_string(text, at, "'")
                body = _unescape_backslash(text[at + 1 : end - 1])
            else:
                end, body = _scan_generic_quoted(text, at, "'")
            tok = SqlToken("STRING", body, text[at:end], at, end)
            last_non_comment = tok
            yield tok
            at = end
            continue

        # Double-quoted literals (BigQuery/Databricks) or identifiers (SQLite/DuckDB/Postgres/Snowflake)
        if ch == '"':
            if d == "bigquery" and text.startswith('"""', at):
                end = _scan_triple_quoted(text, at, '"')
                tok = SqlToken("STRING", text[at + 3 : end - 3], text[at:end], at, end)
            elif d == "" and text.startswith('"""', at) and not text.startswith('""""', at):
                end = _scan_triple_quoted(text, at, '"')
                tok = SqlToken("STRING", text[at + 3 : end - 3], text[at:end], at, end)
            elif d == "bigquery":
                end = _scan_bq_single_line_string(text, at, '"')
                tok = SqlToken("STRING", _unescape_backslash(text[at + 1 : end - 1]), text[at:end], at, end)
            elif d in ("sqlite", "duckdb", "postgres", "snowflake"):
                end = _scan_standard_string(text, at, '"')
                body = _unescape_doubled(text[at + 1 : end - 1], '"')
                tok = SqlToken("DQUOTE", body, text[at:end], at, end)
            else:
                end, body = _scan_generic_quoted(text, at, '"')
                tok = SqlToken("DQUOTE", body, text[at:end], at, end)
            last_non_comment = tok
            yield tok
            at = end
            continue

        # Backtick quoted identifiers
        if ch == "`":
            if d == "bigquery":
                end = _scan_bq_single_line_string(text, at, "`")
                body = _unescape_backslash(text[at + 1 : end - 1])
            elif d in ("sqlite", "duckdb", "databricks"):
                end = _scan_standard_string(text, at, "`")
                body = _unescape_doubled(text[at + 1 : end - 1], "`")
            else:
                end, body = _scan_generic_quoted(text, at, "`")
            tok = SqlToken("IDENT", body, text[at:end], at, end)
            last_non_comment = tok
            yield tok
            at = end
            continue

        # SQLite bracket identifiers [...] vs array literals / subscripts in other dialects
        if ch == "[":
            if d == "sqlite":
                close = text.find("]", at + 1)
                if close < 0:
                    raise _LexError("unterminated bracket identifier")
                tok = SqlToken("IDENT", text[at + 1 : close], text[at : close + 1], at, close + 1)
                last_non_comment = tok
                yield tok
                at = close + 1
                continue
            if d in ("bigquery", "duckdb", "postgres", "snowflake", "databricks"):
                tok = SqlToken("PUNCT", "[", "[", at, at + 1)
                last_non_comment = tok
                yield tok
                at += 1
                continue
            # Generic mode: treat [...] as SQLite bracket identifier unless it is
            # clearly an array literal or subscript expression.
            is_subscript_or_array = (
                last_non_comment is not None
                and (
                    (last_non_comment.kind == "PUNCT" and last_non_comment.value in (")", "]"))
                    or (last_non_comment.kind == "WORD" and last_non_comment.value.upper() == "ARRAY")
                )
            )
            if not is_subscript_or_array:
                close = text.find("]", at + 1)
                if close < 0:
                    raise _LexError("unterminated bracket identifier")
                inner = text[at + 1 : close]
                if not any(c in inner for c in ("(", ")", "'", '"', "[", ",")):
                    tok = SqlToken("IDENT", inner, text[at : close + 1], at, close + 1)
                    last_non_comment = tok
                    yield tok
                    at = close + 1
                    continue
            tok = SqlToken("PUNCT", "[", "[", at, at + 1)
            last_non_comment = tok
            yield tok
            at += 1
            continue

        # Semicolon statement separator
        if ch == ";":
            tok = SqlToken("SEMI", ";", ";", at, at + 1)
            last_non_comment = tok
            yield tok
            at += 1
            continue

        # Numbers (integers, decimals, scientific notation, hex)
        if ch.isdigit() or (ch == "." and at + 1 < n and text[at + 1].isdigit()):
            scan = at
            if text[scan : scan + 2].lower() == "0x":
                scan += 2
                while scan < n and text[scan] in "0123456789abcdefABCDEF":
                    scan += 1
            else:
                while scan < n and text[scan].isdigit():
                    scan += 1
                if scan < n and text[scan] == ".":
                    scan += 1
                    while scan < n and text[scan].isdigit():
                        scan += 1
                if scan < n and text[scan] in ("e", "E"):
                    exp = scan + 1
                    if exp < n and text[exp] in ("+", "-"):
                        exp += 1
                    if exp < n and text[exp].isdigit():
                        scan = exp + 1
                        while scan < n and text[scan].isdigit():
                            scan += 1
            raw = text[at:scan]
            tok = SqlToken("NUMBER", raw, raw, at, scan)
            last_non_comment = tok
            yield tok
            at = scan
            continue

        # Unquoted keywords / identifiers
        if ch.isalpha() or ch == "_" or ch == "$":
            scan = at + 1
            while scan < n and (text[scan].isalnum() or text[scan] in ("_", "$")):
                scan += 1
            raw = text[at:scan]
            tok = SqlToken("WORD", raw, raw, at, scan)
            last_non_comment = tok
            yield tok
            at = scan
            continue

        # Any other punctuation / operator character
        tok = SqlToken("PUNCT", ch, ch, at, at + 1)
        last_non_comment = tok
        yield tok
        at += 1


def tokenize_sql(
    sql: str,
    dialect: str | None = None,
    include_comments: bool = False,
) -> list[SqlToken] | None:
    """Tokenize `sql` with the dialect-aware lexer, returning None on lexical error."""
    try:
        return list(_iter_sql_tokens(sql, dialect=dialect, include_comments=include_comments))
    except _LexError:
        return None


def first_statement_end(sql: str, dialect: str | None = None) -> int | None:
    """Return the end offset (inclusive of `;`) of the first SQL statement, or None.

    Scans lazily so trailing prose after `;` (even prose containing semicolons
    or apostrophes) is never lexed and cannot corrupt a valid SQL statement.
    """
    try:
        for tok in _iter_sql_tokens(sql, dialect=dialect, include_comments=False):
            if tok.kind == "SEMI":
                return tok.end
    except _LexError:
        return None
    return None


def _reconstruct_sql(
    sql: str,
    tokens: list[SqlToken],
    *,
    drop_comments: bool,
    mask_literals: bool,
) -> str:
    text = sql or ""
    out: list[str] = []
    pos = 0
    for tok in tokens:
        if tok.start > pos:
            out.append(text[pos : tok.start])
        if drop_comments and tok.kind == "COMMENT":
            out.append(" ")
        elif mask_literals and tok.kind in ("STRING", "DQUOTE"):
            out.append("'?'")
        else:
            out.append(tok.raw)
        pos = tok.end
    if pos < len(text):
        out.append(text[pos:])
    return "".join(out)


def _tolerant_tokens(sql: str, dialect: str | None = None) -> list[SqlToken]:
    """Collect tokens up to any lexical error (for non-security helpers like mine/gate)."""
    collected: list[SqlToken] = []
    try:
        for tok in _iter_sql_tokens(sql, dialect=dialect, include_comments=True):
            collected.append(tok)
    except _LexError:
        pass
    return collected


def strip_comments(sql: str, dialect: str | None = None) -> str:
    """Remove line (-- and #) and block (/* */) comments outside string literals."""
    text = sql or ""
    tokens = _tolerant_tokens(text, dialect=dialect)
    return _reconstruct_sql(text, tokens, drop_comments=True, mask_literals=False)


def comment_text(sql: str, dialect: str | None = None) -> str:
    """What `strip_comments` removes, joined into one line."""
    tokens = _tolerant_tokens(sql or "", dialect=dialect)
    comments = [tok.raw for tok in tokens if tok.kind == "COMMENT"]
    return " ".join(" ".join(comments).split())


def mask_string_literals(sql: str, dialect: str | None = None) -> str:
    """Replace string literals with '?' while preserving comments and identifiers."""
    text = sql or ""
    tokens = _tolerant_tokens(text, dialect=dialect)
    return _reconstruct_sql(text, tokens, drop_comments=False, mask_literals=True)


def strip_comments_and_mask_literals(sql: str, dialect: str | None = None) -> str:
    """Comments removed and string literals masked in one state-machine pass.

    An unterminated literal, comment, or identifier returns "", which every
    caller reads as "refuse this" (fail-closed).
    """
    text = sql or ""
    tokens = tokenize_sql(text, dialect=dialect, include_comments=True)
    if tokens is None:
        return ""
    return _reconstruct_sql(text, tokens, drop_comments=True, mask_literals=True)


def _find_matching_paren(tokens: list[SqlToken], open_idx: int, end: int) -> int | None:
    depth = 0
    for i in range(open_idx, end):
        tok = tokens[i]
        if tok.kind == "PUNCT":
            if tok.value == "(":
                depth += 1
            elif tok.value == ")":
                depth -= 1
                if depth == 0:
                    return i
    return None


def _count_call_args(tokens: list[SqlToken], open_idx: int) -> int:
    """Count top-level comma-separated arguments inside the `(...)` starting at `open_idx`."""
    close_idx = _find_matching_paren(tokens, open_idx, len(tokens))
    if close_idx is None:
        return 0
    if close_idx == open_idx + 1:
        return 0
    args = 1
    depth = 0
    for i in range(open_idx + 1, close_idx):
        tok = tokens[i]
        if tok.kind == "PUNCT":
            if tok.value in ("(", "["):
                depth += 1
            elif tok.value in (")", "]"):
                depth = max(0, depth - 1)
            elif tok.value == "," and depth == 0:
                args += 1
    return args


def _check_with_clause(tokens: list[SqlToken], with_idx: int, end: int) -> str | None:
    """Validate WITH [RECURSIVE] cte_name [(cols)] AS [[NOT] MATERIALIZED] (<query>) ... <main>."""
    pos = with_idx + 1
    if pos < end and tokens[pos].kind == "WORD" and tokens[pos].value.upper() == "RECURSIVE":
        pos += 1
    saw_cte = False
    while pos < end:
        # CTE name
        if tokens[pos].kind not in ("WORD", "IDENT", "DQUOTE"):
            return NOT_READ_ONLY
        pos += 1
        # Optional column list (col1, col2, ...)
        if pos < end and tokens[pos].kind == "PUNCT" and tokens[pos].value == "(":
            close = _find_matching_paren(tokens, pos, end)
            if close is None:
                return NOT_READ_ONLY
            pos = close + 1
        # Expect AS
        if pos >= end or tokens[pos].kind != "WORD" or tokens[pos].value.upper() != "AS":
            return NOT_READ_ONLY
        pos += 1
        # Optional [NOT] MATERIALIZED
        if pos < end and tokens[pos].kind == "WORD" and tokens[pos].value.upper() == "NOT":
            pos += 1
            if pos >= end or tokens[pos].kind != "WORD" or tokens[pos].value.upper() != "MATERIALIZED":
                return NOT_READ_ONLY
            pos += 1
        elif pos < end and tokens[pos].kind == "WORD" and tokens[pos].value.upper() == "MATERIALIZED":
            pos += 1
        # Expect '(' opening CTE body
        if pos >= end or tokens[pos].kind != "PUNCT" or tokens[pos].value != "(":
            return NOT_READ_ONLY
        close = _find_matching_paren(tokens, pos, end)
        if close is None:
            return NOT_READ_ONLY
        # CTE body MUST start with an allowed read subquery head
        err = _check_statement_slice(tokens, pos + 1, close, allowed_heads=_ALLOWED_SUBQUERY_HEADS)
        if err:
            return err
        saw_cte = True
        pos = close + 1
        if pos < end and tokens[pos].kind == "PUNCT" and tokens[pos].value == ",":
            pos += 1
            continue
        break
    if not saw_cte or pos >= end:
        return NOT_READ_ONLY
    # Main statement after WITH ... must itself be a read-only statement head
    return _check_statement_slice(tokens, pos, end, allowed_heads=_ALLOWED_READ_HEADS)


def _looks_like_paren_command(tokens: list[SqlToken], open_idx: int, end: int) -> bool:
    """True when `(<WORD> ...)` at `open_idx` is a forbidden command rather than an expression."""
    kw_idx = open_idx + 1
    if kw_idx >= end:
        return False
    tok0 = tokens[kw_idx]
    if tok0.kind != "WORD":
        return False
    kw = tok0.value.upper()
    if kw not in _FORBIDDEN_COMMAND_KEYWORDS:
        return False
    prev = tokens[open_idx - 1] if open_idx > 0 else None
    tok1 = tokens[kw_idx + 1] if kw_idx + 1 < end else None
    if tok1 is None:
        return True
    # Scalar functions REPLACE(...) and TRUNCATE(...)
    if kw in ("REPLACE", "TRUNCATE") and tok1.kind == "PUNCT" and tok1.value == "(":
        return False
    # Single-word parenthesized command vs column reference `(update)`
    if tok1.kind == "PUNCT" and tok1.value == ")":
        return (
            prev is not None
            and prev.kind == "WORD"
            and prev.value.upper() in _SUBQUERY_LEAD_WORDS
        )
    if tok1.kind == "PUNCT" and tok1.value in _EXPR_CONTINUATION_PUNCT:
        return False
    if tok1.kind == "WORD":
        t1 = tok1.value.upper()
        if kw in ("INSERT", "UPDATE") and t1 == "OR":
            tok2 = tokens[kw_idx + 2] if kw_idx + 2 < end else None
            if tok2 is not None and tok2.kind == "WORD" and tok2.value.upper() in _CONFLICT_ACTIONS:
                return True
            return False
        if kw == "DELETE" and t1 in ("FROM", "WHERE", "USING"):
            return True
        if t1 in _EXPR_CONTINUATION_WORDS:
            return False
    return True


def _check_statement_slice(
    tokens: list[SqlToken],
    start: int,
    end: int,
    *,
    allowed_heads: frozenset[str] = _ALLOWED_READ_HEADS,
    dialect: str | None = None,
) -> str | None:
    """Validate structural read-only semantics on `tokens[start:end]`."""
    d = (dialect or "").lower()
    # Skip leading '(' wrappers like `(SELECT 1) UNION (SELECT 2)`
    head_idx = start
    while head_idx < end and tokens[head_idx].kind == "PUNCT" and tokens[head_idx].value == "(":
        head_idx += 1
    if head_idx >= end:
        return NOT_READ_ONLY
    head = tokens[head_idx]
    if head.kind != "WORD":
        return NOT_READ_ONLY
    head_upper = head.value.upper()
    if head_upper not in allowed_heads:
        return NOT_READ_ONLY

    if head_upper == "WITH":
        return _check_with_clause(tokens, head_idx, end)

    if head_upper == "SHOW":
        # In PostgreSQL, SHOW always reads server configuration GUCs (data_directory,
        # config_file, hba_file, etc.) rather than listing tables; block unconditionally.
        if d == "postgres":
            return "rejected: blocked engine introspection command (SHOW)"
        sub = head_idx + 1
        if sub >= end or tokens[sub].kind != "WORD":
            return "rejected: blocked engine introspection command (SHOW)"
        sub_upper = tokens[sub].value.upper()
        if sub_upper == "FULL" and sub + 1 < end and tokens[sub + 1].kind == "WORD":
            sub += 1
            sub_upper = tokens[sub].value.upper()
        if sub_upper not in _ALLOWED_SHOW_TARGETS:
            return f"rejected: blocked engine introspection command (SHOW {sub_upper})"
    elif head_upper in ("DESCRIBE", "DESC", "SUMMARIZE"):
        sub = head_idx + 1
        while sub < end and tokens[sub].kind == "PUNCT" and tokens[sub].value == "(":
            sub += 1
        if sub < end and tokens[sub].kind == "WORD":
            sub_upper = tokens[sub].value.upper()
            if sub_upper in _FORBIDDEN_COMMAND_KEYWORDS:
                return NOT_READ_ONLY
            if sub_upper == "WITH":
                err = _check_with_clause(tokens, sub, end)
                if err:
                    return err

    # Scan nested parenthesized groups and set-operation branches inside [start, end)
    i = start
    while i < end:
        tok = tokens[i]
        if tok.kind == "PUNCT" and tok.value == "(":
            if i + 1 < end and tokens[i + 1].kind == "WORD":
                next_upper = tokens[i + 1].value.upper()
                if next_upper == "WITH":
                    close = _find_matching_paren(tokens, i, end)
                    if close is None:
                        return NOT_READ_ONLY
                    err = _check_with_clause(tokens, i + 1, close)
                    if err:
                        return err
                elif _looks_like_paren_command(tokens, i, end):
                    return NOT_READ_ONLY
        elif tok.kind == "WORD" and tok.value.upper() in ("UNION", "INTERSECT", "EXCEPT"):
            kw = tok.value.upper()
            j = i + 1
            # BigQuery / DuckDB `SELECT * EXCEPT (col1, col2)` is a column exclusion list
            if kw == "EXCEPT" and j < end and tokens[j].kind == "PUNCT" and tokens[j].value == "(":
                if not _looks_like_paren_command(tokens, j, end):
                    i += 1
                    continue
            # Skip optional ALL / DISTINCT / BY NAME
            if j < end and tokens[j].kind == "WORD" and tokens[j].value.upper() in ("ALL", "DISTINCT"):
                j += 1
            if (
                j + 1 < end
                and tokens[j].kind == "WORD"
                and tokens[j].value.upper() == "BY"
                and tokens[j + 1].kind == "WORD"
                and tokens[j + 1].value.upper() == "NAME"
            ):
                j += 2
            while j < end and tokens[j].kind == "PUNCT" and tokens[j].value == "(":
                j += 1
            if j >= end or tokens[j].kind != "WORD":
                return NOT_READ_ONLY
            rhs_upper = tokens[j].value.upper()
            if rhs_upper == "WITH":
                err = _check_with_clause(tokens, j, end)
                if err:
                    return err
            elif rhs_upper not in _ALLOWED_SUBQUERY_HEADS:
                return NOT_READ_ONLY
        elif tok.kind == "WORD" and tok.value.upper() == "INTO":
            # Block `SELECT ... INTO tbl`, while allowing DuckDB/SQL `UNPIVOT ... INTO NAME ...`
            prev_tok = tokens[i - 1] if i > start else None
            next_tok = tokens[i + 1] if i + 1 < end else None
            is_unpivot_into = (
                head_upper in ("UNPIVOT", "PIVOT")
                or (next_tok is not None and next_tok.kind == "WORD" and next_tok.value.upper() == "NAME")
            )
            if not is_unpivot_into and not (
                prev_tok is not None
                and (
                    (prev_tok.kind == "PUNCT" and prev_tok.value == ".")
                    or (prev_tok.kind == "WORD" and prev_tok.value.upper() == "AS")
                )
            ):
                return "rejected: SELECT INTO creates a table and is not read-only"
        elif tok.kind == "WORD" and tok.value.upper() == "FOR":
            # Reject row-locking clauses: FOR UPDATE, FOR NO KEY UPDATE, FOR SHARE, FOR KEY SHARE
            j = i + 1
            if j < end and tokens[j].kind == "WORD":
                w1 = tokens[j].value.upper()
                if w1 in ("UPDATE", "SHARE"):
                    return f"rejected: row-locking clause (FOR {w1}) is not read-only"
                if (
                    w1 == "KEY"
                    and j + 1 < end
                    and tokens[j + 1].kind == "WORD"
                    and tokens[j + 1].value.upper() == "SHARE"
                ):
                    return "rejected: row-locking clause (FOR KEY SHARE) is not read-only"
                if (
                    w1 == "NO"
                    and j + 2 < end
                    and tokens[j + 1].kind == "WORD"
                    and tokens[j + 1].value.upper() == "KEY"
                    and tokens[j + 2].kind == "WORD"
                    and tokens[j + 2].value.upper() == "UPDATE"
                ):
                    return "rejected: row-locking clause (FOR NO KEY UPDATE) is not read-only"
        i += 1
    return None


def _normalized_call_parts(tokens: list[SqlToken], open_paren_idx: int) -> tuple[list[str], int]:
    """Extract normalized identifier parts immediately before `(` at `open_paren_idx`.

    Returns `(parts, chain_start_idx)`. Handles quoted identifiers (`AI`.`GENERATE`,
    "AI"."GENERATE", [AI].[GENERATE]), dotted backticks (`AI.GENERATE`), whitespace,
    and schema-qualified names (main.read_csv).
    """
    idx = open_paren_idx - 1
    raw_parts: list[str] = []
    chain_start = open_paren_idx
    while idx >= 0 and tokens[idx].kind in ("WORD", "IDENT", "DQUOTE"):
        raw_parts.append(tokens[idx].value)
        chain_start = idx
        if idx >= 2 and tokens[idx - 1].kind == "PUNCT" and tokens[idx - 1].value == ".":
            idx -= 2
        else:
            break
    if not raw_parts:
        return [], open_paren_idx
    raw_parts.reverse()
    parts: list[str] = []
    for part in raw_parts:
        for piece in part.split("."):
            cleaned = piece.strip()
            if cleaned:
                parts.append(cleaned)
    return parts, chain_start


_FROM_CLAUSE_TERMINATORS = frozenset({
    "SELECT", "WHERE", "GROUP", "HAVING", "ORDER", "LIMIT", "OFFSET",
    "UNION", "INTERSECT", "EXCEPT", "QUALIFY", "WINDOW", "SET", "VALUES",
})


def _table_ref_leaf(tokens: list[SqlToken], start_idx: int) -> str | None:
    """Return the lowercased leaf identifier of a table reference at `start_idx`."""
    n = len(tokens)
    if start_idx >= n or tokens[start_idx].kind not in ("WORD", "IDENT", "DQUOTE"):
        return None
    pos = start_idx
    while (
        pos + 2 < n
        and tokens[pos + 1].kind == "PUNCT"
        and tokens[pos + 1].value == "."
        and tokens[pos + 2].kind in ("WORD", "IDENT", "DQUOTE")
    ):
        pos += 2
    leaf = tokens[pos].value.split(".")[-1].strip().lower()
    return leaf or None


def _check_blocked_function_calls(tokens: list[SqlToken], dialect: str | None) -> str | None:
    """Reject remote/external calls and DuckDB file/network/metadata functions."""
    d = (dialect or "").lower()
    n = len(tokens)
    depth = 0
    in_from_depths: set[int] = set()
    for idx, tok in enumerate(tokens):
        if tok.kind == "PUNCT" and tok.value == "(":
            parts, chain_start = _normalized_call_parts(tokens, idx)
            depth += 1
            if not parts:
                continue
            # Two-part namespace calls: AI.*, ML.*, OBJ.*
            if len(parts) >= 2:
                ns = parts[-2].upper()
                fn_upper = parts[-1].upper()
                if ns in ("AI", "ML", "OBJ"):
                    return f"rejected: reaches outside the warehouse ({ns}.{fn_upper})"
            fn_upper = parts[-1].upper()
            fn_lower = parts[-1].lower()
            if fn_upper in ("EXTERNAL_QUERY", "EXTERNAL_OBJECT_TRANSFORM"):
                return f"rejected: reaches outside the warehouse ({fn_upper})"
            if fn_lower == "glob":
                if d == "duckdb":
                    return (
                        "rejected: reads the filesystem, not the database "
                        "(glob). A query that can open a file can return its contents as an answer."
                    )
                if d != "sqlite":
                    prev_tok = tokens[chain_start - 1] if chain_start > 0 else None
                    in_table_pos = (
                        prev_tok is not None
                        and prev_tok.kind == "WORD"
                        and prev_tok.value.upper() in ("FROM", "JOIN")
                    )
                    if in_table_pos or _count_call_args(tokens, idx) <= 1:
                        return (
                            "rejected: reads the filesystem, not the database "
                            "(glob). A query that can open a file can return its contents as an answer."
                        )
                continue
            if (
                fn_lower.startswith("read_")
                or fn_lower.endswith("_scan")
                or fn_lower.startswith("iceberg_")
                or fn_lower.startswith("delta_")
                or fn_lower in _FILE_READ_EXACT
            ):
                return (
                    f"rejected: reads the filesystem, not the database "
                    f"({fn_lower}). A query that can open a file can return its contents as an answer."
                )
            if (
                fn_lower in _ENGINE_METADATA_EXACT
                or fn_lower in _BLOCKED_CALL_ONLY_EXACT
                or fn_lower.startswith("duckdb_")
                or fn_lower.startswith("system$")
                or fn_lower.endswith("_attach")
                or fn_lower.startswith("http_")
                or fn_lower.startswith("lo_")
                or fn_lower.startswith("dblink")
                or fn_lower.startswith("pg_ls_")
                or fn_lower.startswith("pg_advisory_")
                or fn_lower.startswith("pg_try_advisory_")
                or fn_lower.startswith("pg_stat_reset")
                or fn_lower.startswith("pg_backup_")
                or fn_lower.startswith("pg_logical_")
                or "_to_xml" in fn_lower
                or (fn_lower.startswith("pg_") and "replication" in fn_lower)
            ):
                return f"rejected: blocked engine or network function ({fn_lower})"
            if len(parts) >= 2 and parts[-2].lower() == "cortex":
                return f"rejected: remote model function ({'.'.join(parts)})"
            if fn_lower.startswith("pragma_"):
                if d == "duckdb" or fn_lower != "pragma_table_info":
                    return f"rejected: blocked engine or network function ({fn_lower})"
            continue

        if tok.kind == "PUNCT" and tok.value == ")":
            in_from_depths.discard(depth)
            depth = max(0, depth - 1)
            continue

        # Bare table-valued pragma_* and duckdb_* catalog tables without parentheses
        # (e.g. SELECT * FROM duckdb_tables, TABLE duckdb_secrets, SUMMARIZE duckdb_secrets,
        # DESCRIBE pg_authid, SELECT * FROM emp, duckdb_views), Snowflake `@stage` file
        # queries, DuckDB string-literal replacement scans (`FROM '/etc/passwd'`), and
        # Databricks `<fmt>.\`/path\`` refs (including after LATERAL).
        check_table_pos = False
        if tok.kind == "WORD":
            upper = tok.value.upper()
            if upper in ("FROM", "JOIN"):
                in_from_depths.add(depth)
                check_table_pos = True
            elif upper in ("TABLE", "DESCRIBE", "DESC", "SUMMARIZE", "PIVOT", "UNPIVOT"):
                check_table_pos = True
            elif upper in _FROM_CLAUSE_TERMINATORS:
                in_from_depths.discard(depth)
        elif tok.kind == "PUNCT" and tok.value == "," and depth in in_from_depths:
            check_table_pos = True

        if check_table_pos and idx + 1 < n:
            ref_idx = idx + 1
            while ref_idx < n and (
                (
                    tokens[ref_idx].kind == "WORD"
                    and tokens[ref_idx].value.upper() in ("LATERAL", "ONLY", "TABLE")
                )
                or (tokens[ref_idx].kind == "PUNCT" and tokens[ref_idx].value == "(")
            ):
                ref_idx += 1
            if ref_idx >= n:
                continue
            next_tok = tokens[ref_idx]
            # DuckDB string-literal file replacement scan (e.g. FROM '/etc/passwd', SUMMARIZE 'a.csv')
            if next_tok.kind == "STRING":
                return (
                    "rejected: reads the filesystem, not the database "
                    "(string-literal table scan)"
                )
            # Snowflake stage file reads: FROM @my_stage/file.csv, FROM @~, FROM @%tbl
            if next_tok.kind == "PUNCT" and next_tok.value == "@":
                return "rejected: reads a stage file directly (@stage)"
            # Databricks direct file format table reads: FROM <fmt>.`/path`, FROM LATERAL parquet.`/path`,
            # FROM (parquet.`/path`), FROM delta."/path"
            if (
                ref_idx + 2 < n
                and next_tok.kind in ("WORD", "IDENT", "DQUOTE")
                and tokens[ref_idx + 1].kind == "PUNCT"
                and tokens[ref_idx + 1].value == "."
            ):
                fmt_prefix = next_tok.value.lower()
                rhs_tok = tokens[ref_idx + 2]
                if fmt_prefix == "binaryfile":
                    return "rejected: reads raw files directly (binaryfile.)"
                if fmt_prefix in _DATABRICKS_FILE_FORMATS and (
                    rhs_tok.kind in ("IDENT", "STRING")
                    or (
                        rhs_tok.kind == "DQUOTE"
                        and (d == "databricks" or "/" in rhs_tok.value or "\\" in rhs_tok.value or ":" in rhs_tok.value)
                    )
                    or (d == "databricks" and fmt_prefix == "text")
                ):
                    return f"rejected: reads raw files directly ({fmt_prefix}.)"
            name = _table_ref_leaf(tokens, ref_idx)
            if name:
                if name.startswith("pragma_") and (d == "duckdb" or name != "pragma_table_info"):
                    return f"rejected: blocked engine or network function ({name})"
                if name.startswith("duckdb_") or name in _ENGINE_METADATA_EXACT:
                    return f"rejected: blocked engine or network function ({name})"
    return None


def read_only_violation(sql: str, dialect: str | None = None) -> str | None:
    """Why `sql` must not run, or None when it is one safe read-only statement.

    Lexes with a dialect-aware state machine (SQLite, DuckDB, BigQuery, Postgres,
    Snowflake, Databricks), rejects unterminated constructs and multi-statement
    semicolons, enforces read-only statement and CTE/sub-statement command heads
    structurally (so columns or aliases named `update`, `create`, or `replace`
    remain valid), and blocks normalized remote/external calls and local
    filesystem/network/metadata functions.
    """
    tokens = tokenize_sql(sql, dialect=dialect, include_comments=False)
    if not tokens:
        return NOT_READ_ONLY
    if tokens[-1].kind == "SEMI":
        tokens = tokens[:-1]
    if not tokens:
        return NOT_READ_ONLY
    if any(tok.kind == "SEMI" for tok in tokens):
        return NOT_READ_ONLY

    struct_err = _check_statement_slice(tokens, 0, len(tokens), dialect=dialect)
    if struct_err:
        return struct_err

    call_err = _check_blocked_function_calls(tokens, dialect)
    if call_err:
        return call_err

    return None


def is_read_only(sql: str, dialect: str | None = None) -> bool:
    """True if `sql` is a single read-only statement (see read_only_violation)."""
    return read_only_violation(sql, dialect=dialect) is None


def _estimate_value_bytes(value, ceiling: int | None = None) -> int:
    """Fast approximate byte size of one result cell value."""
    if value is None or isinstance(value, (bool, int, float)):
        return 8
    if isinstance(value, str):
        if value.isascii():
            return len(value)
        if ceiling is not None and len(value) > ceiling:
            return len(value)
        return len(value.encode("utf-8"))
    if isinstance(value, (bytes, bytearray, memoryview)):
        return len(value)
    if isinstance(value, dict):
        total = 16
        for k, v in value.items():
            total += _estimate_value_bytes(k, ceiling) + _estimate_value_bytes(v, ceiling)
            if ceiling is not None and total > ceiling:
                return total
        return total
    if isinstance(value, (list, tuple)):
        total = 16
        for item in value:
            total += _estimate_value_bytes(item, ceiling)
            if ceiling is not None and total > ceiling:
                return total
        return total
    return len(str(value).encode("utf-8"))


def _collect_bounded_positional_rows(
    columns: tuple[str, ...],
    raw_row_iter: Iterable[Sequence[Any]],
    row_cap: int | None,
    max_result_bytes: int | None,
) -> ExecResult:
    """Stream positional tuple rows while enforcing `row_cap` and `max_result_bytes`.

    Populates `columns`, `positional_rows`, and legacy `rows` (`list[dict]`) so
    duplicate column names are preserved identically across all backends.
    """
    rows: list[dict] = []
    pos_rows: list[tuple[Any, ...]] = []
    truncated = False
    total_bytes = 0
    col_key_bytes = (
        sum(_estimate_value_bytes(col, max_result_bytes) for col in columns)
        if max_result_bytes is not None
        else 0
    )
    for raw_row in raw_row_iter:
        if row_cap is not None and len(pos_rows) >= row_cap:
            truncated = True
            break
        tup = tuple(raw_row)
        if max_result_bytes is not None:
            row_bytes = col_key_bytes
            for val in tup:
                val_bytes = _estimate_value_bytes(val, max_result_bytes)
                if val_bytes > max_result_bytes:
                    return ExecResult(
                        error=f"rejected: result exceeded {max_result_bytes:,} byte ceiling"
                    )
                row_bytes += val_bytes
                if total_bytes + row_bytes > max_result_bytes:
                    return ExecResult(
                        error=f"rejected: result exceeded {max_result_bytes:,} byte ceiling"
                    )
            total_bytes += row_bytes
        pos_rows.append(tup)
        rows.append(dict(zip(columns, tup)))
    return ExecResult(
        rows=rows,
        truncated=truncated,
        columns=columns,
        positional_rows=tuple(pos_rows),
    )


def _collect_bounded_bq_rows(
    fetched: Any,
    row_cap: int | None,
    max_result_bytes: int | None,
) -> ExecResult:
    """Stream BigQuery RowIterator or dict-row test fakes into a bounded ExecResult."""
    schema = getattr(fetched, "schema", None)
    if schema is not None:
        columns = tuple(str(getattr(f, "name", f)) for f in schema)

        def _iter_schema_rows() -> Iterator[tuple[Any, ...]]:
            for r in fetched:
                if isinstance(r, dict):
                    yield tuple(r.get(c) for c in columns)
                elif hasattr(r, "values") and callable(r.values):
                    yield tuple(r.values())
                else:
                    yield tuple(r)

        return _collect_bounded_positional_rows(
            columns, _iter_schema_rows(), row_cap, max_result_bytes
        )

    # Fallback for dict-based fakes (no .schema attribute)
    rows: list[dict] = []
    pos_rows: list[tuple[Any, ...]] = []
    columns_tuple: tuple[str, ...] = ()
    truncated = False
    total_bytes = 0
    for r in fetched:
        if row_cap is not None and len(rows) >= row_cap:
            truncated = True
            break
        row_dict = dict(r)
        if not columns_tuple and not rows:
            columns_tuple = tuple(row_dict.keys())
        tup = tuple(row_dict.get(c) for c in columns_tuple) if columns_tuple else tuple(row_dict.values())
        if max_result_bytes is not None:
            row_bytes = 0
            for key, val in row_dict.items():
                key_bytes = _estimate_value_bytes(key, max_result_bytes)
                val_bytes = _estimate_value_bytes(val, max_result_bytes)
                if val_bytes > max_result_bytes:
                    return ExecResult(
                        error=f"rejected: result exceeded {max_result_bytes:,} byte ceiling"
                    )
                row_bytes += key_bytes + val_bytes
                if total_bytes + row_bytes > max_result_bytes:
                    return ExecResult(
                        error=f"rejected: result exceeded {max_result_bytes:,} byte ceiling"
                    )
            total_bytes += row_bytes
        rows.append(row_dict)
        pos_rows.append(tup)
    return ExecResult(
        rows=rows,
        truncated=truncated,
        columns=columns_tuple,
        positional_rows=tuple(pos_rows),
    )


def _iter_cursor_tuples(cursor, batch_size: int = 64) -> Iterator[tuple[Any, ...]]:
    """Incrementally fetch positional tuple rows from a DB-API cursor in bounded batches."""
    while True:
        batch = cursor.fetchmany(batch_size)
        if not batch:
            break
        for row in batch:
            yield tuple(row)


def _make_sqlite_authorizer():
    """Build a strict read-only SQLite authorizer callback for one connection."""
    saw_pragma_table_info = False

    def _authorizer(action, arg1, arg2, dbname, source):
        nonlocal saw_pragma_table_info
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            if (arg1 or "").lower() == "pragma_table_info":
                saw_pragma_table_info = True
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION:
            if (arg2 or "").lower() in ("load_extension", "readfile", "writefile", "edit"):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_PRAGMA:
            # Allow only the internal table-valued pragma_table_info('t') SELECT
            # used by schema/profile/drift introspection; deny direct PRAGMA and
            # all other pragma functions (database_list, query_only, etc.).
            if saw_pragma_table_info and (arg1 or "").lower() == "table_info":
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_DENY

    return _authorizer


def _validate_local_db_path(database: str, *, kind: str, enforce_read_only: bool) -> None:
    """Validate a local database path without creating missing files."""
    if database == ":memory:":
        return
    if not database or not str(database).strip():
        raise ValueError(f"invalid {kind} database path: {database!r}")
    if kind == "SQLite" and str(database).startswith("file:"):
        raise ValueError(f"URI database paths are not allowed for SQLiteExecutor: {database!r}")
    if enforce_read_only:
        path = pathlib.Path(database)
        if not path.is_file():
            raise FileNotFoundError(f"{kind} database file not found: {database!r}")


class SQLiteExecutor:
    """Executor over a stdlib sqlite3 database (the core/example/test backend).

    Connects per call (stateless, idempotent) and returns rows as dicts.
    Enforces read-only access at two layers: the SQL lexer/validator and the
    SQLite engine itself (`uri=True` with `mode=ro`, `PRAGMA query_only = ON`,
    and a strict read-only `set_authorizer`). Rejects missing database files
    fail-closed without creating empty files on disk.
    """

    kind = "sqlite"

    def __init__(
        self,
        database: str,
        row_cap: int | None = DEFAULT_ROW_CAP,
        enforce_read_only: bool = True,
        timeout_seconds: float | None = DEFAULT_TIMEOUT_SECONDS,
        max_result_bytes: int | None = DEFAULT_MAX_RESULT_BYTES,
    ):
        if max_result_bytes is not None and max_result_bytes <= 0:
            raise ValueError("max_result_bytes must be positive")
        self.database = database
        self.row_cap = row_cap
        self.enforce_read_only = enforce_read_only
        self.timeout_seconds = timeout_seconds
        self.max_result_bytes = max_result_bytes

    def _connect(self) -> sqlite3.Connection:
        _validate_local_db_path(
            self.database, kind="SQLite", enforce_read_only=self.enforce_read_only
        )
        if self.database == ":memory:":
            con = sqlite3.connect(":memory:")
        elif self.enforce_read_only:
            resolved = pathlib.Path(self.database).resolve()
            uri = resolved.as_uri() + "?mode=ro"
            con = sqlite3.connect(uri, uri=True)
        else:
            con = sqlite3.connect(self.database)
        if self.enforce_read_only:
            try:
                con.execute("PRAGMA query_only = ON")
                if (
                    self.max_result_bytes is not None
                    and hasattr(con, "setlimit")
                    and hasattr(sqlite3, "SQLITE_LIMIT_LENGTH")
                ):
                    # Cap single-value allocation in C before Python materializes it,
                    # allowing headroom for intermediate query strings while blocking
                    # multi-hundred-megabyte ZEROBLOB / REPLACE memory bombs.
                    c_limit = min(max(self.max_result_bytes * 4, 1_048_576), 1_000_000_000)
                    con.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, c_limit)
                con.set_authorizer(_make_sqlite_authorizer())
            except Exception as exc:
                try:
                    con.close()
                except Exception:
                    pass
                raise RuntimeError(
                    f"SQLite sandbox initialization failed (fail-closed): {type(exc).__name__}: {exc}"
                ) from exc
        return con

    def check(self, sql: str) -> str | None:
        """The error a run would raise, from the planner alone, or None.

        EXPLAIN QUERY PLAN parses and plans without executing: SQLite's free
        equivalent of a warehouse dry run. A draft that fails here never runs.
        """
        if self.enforce_read_only:
            reason = read_only_violation(sql, dialect="sqlite")
            if reason:
                return reason
        try:
            con = self._connect()
        except Exception as e:  # noqa: BLE001 - fail closed
            return f"{type(e).__name__}: {e}"
        try:
            con.execute(f"EXPLAIN QUERY PLAN {sql}")
        except sqlite3.Error as e:
            return str(e)
        finally:
            con.close()
        return None

    def execute(self, sql: str) -> ExecResult:
        if self.enforce_read_only:
            reason = read_only_violation(sql, dialect="sqlite")
            if reason:
                return ExecResult(error=reason)
        try:
            con = self._connect()
        except Exception as e:  # noqa: BLE001 - fail closed
            return ExecResult(error=f"{type(e).__name__}: {e}")
        deadline = None
        if self.timeout_seconds is not None:
            deadline = time.monotonic() + self.timeout_seconds
            # Fires every N SQLite VM instructions; returning non-zero aborts
            # the statement, which surfaces as OperationalError("interrupted").
            con.set_progress_handler(
                lambda: 1 if time.monotonic() > deadline else 0, 2000
            )
        try:
            cur = con.execute(sql)
            columns = tuple(col[0] for col in (cur.description or ()))
            return _collect_bounded_positional_rows(
                columns,
                _iter_cursor_tuples(cur),
                self.row_cap,
                self.max_result_bytes,
            )
        except sqlite3.Error as e:
            if deadline is not None and time.monotonic() > deadline:
                return ExecResult(
                    error=f"timeout: exceeded {self.timeout_seconds:g}s"
                )
            if (
                self.max_result_bytes is not None
                and "string or blob too big" in str(e).lower()
            ):
                return ExecResult(
                    error=f"rejected: result exceeded {self.max_result_bytes:,} byte ceiling"
                )
            # Wrap the driver error as a string so callers stay backend-agnostic
            # and a bad gold/pred query becomes EXEC_FAIL, never a crash.
            return ExecResult(error=f"{type(e).__name__}: {e}")
        finally:
            con.close()


# Process-wide refcount and per-file serialization for file-backed DuckDB
# databases whose shared DatabaseInstance was already locked down by
# DuckDBExecutor: (resolved_path, memory_limit) -> active base connection count.
# DuckDB >= 2.0 shares one DatabaseInstance per file path in-process, so
# concurrent opens/closes on the same file must serialize around sandbox setup,
# verification, and refcount updates to avoid racing on disabled_filesystems
# and lock_configuration.
_DUCKDB_SANDBOXED_LOCK = threading.RLock()
_DUCKDB_SANDBOXED_FILES: dict[tuple[str, ...], int] = {}


class _DuckDBPathLockEntry:
    __slots__ = ("lock", "users")

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.users = 0


_DUCKDB_PATH_LOCKS: dict[str, _DuckDBPathLockEntry] = {}


@contextlib.contextmanager
def _duckdb_path_guard(resolved_path: str) -> Iterator[None]:
    """Serialize open/sandbox-init/close for a single resolved DuckDB file."""
    with _DUCKDB_SANDBOXED_LOCK:
        entry = _DUCKDB_PATH_LOCKS.get(resolved_path)
        if entry is None:
            entry = _DuckDBPathLockEntry()
            _DUCKDB_PATH_LOCKS[resolved_path] = entry
        entry.users += 1
    entry.lock.acquire()
    try:
        yield
    finally:
        entry.lock.release()
        with _DUCKDB_SANDBOXED_LOCK:
            entry.users -= 1
            if entry.users <= 0 and _DUCKDB_PATH_LOCKS.get(resolved_path) is entry:
                _DUCKDB_PATH_LOCKS.pop(resolved_path, None)

_DUCKDB_EVICT_ERROR_TYPES = frozenset({
    "ConnectionException",
    "InterruptException",
    "FatalException",
    "InternalException",
    "IOException",
    "OutOfMemoryException",
    "InvalidConfigurationException",
    "PermissionException",
})


class DuckDBExecutor:
    """Executor over DuckDB with fail-closed sandboxing and resource ceilings.

    Locks down connections with read_only=True (for file-backed databases),
    enable_external_access=false, disabled extension auto-install/autoload/community,
    memory_limit, disabled_filesystems='LocalFileSystem', and lock_configuration=true.
    Any failure while applying sandbox settings closes the connection and fails closed.

    Reuses one thread-local read-only cursor per worker thread against a single
    lazily initialized locked primary connection, evicting and closing a thread's
    cursor immediately on timeout interrupt or connection errors.
    """

    kind = "duckdb"

    def __init__(
        self,
        database: str,
        row_cap: int | None = DEFAULT_ROW_CAP,
        enforce_read_only: bool = True,
        timeout_seconds: float | None = DEFAULT_TIMEOUT_SECONDS,
        memory_limit: str = "2GB",
        max_result_bytes: int | None = DEFAULT_MAX_RESULT_BYTES,
        threads: int | None = None,
    ):
        if max_result_bytes is not None and max_result_bytes <= 0:
            raise ValueError("max_result_bytes must be positive")
        if threads is not None and (isinstance(threads, bool) or not isinstance(threads, int) or threads <= 0):
            raise ValueError("threads must be a positive integer")
        self.database = database
        self.row_cap = row_cap
        self.enforce_read_only = enforce_read_only
        self.timeout_seconds = timeout_seconds
        self.memory_limit = memory_limit
        self.max_result_bytes = max_result_bytes
        self.threads = threads
        self._lock = threading.Lock()
        self._local = threading.local()
        self._base_con: Any = None
        self._sandbox_key: tuple[str, ...] | None = None
        self._thread_conns: set[Any] = set()

    def __enter__(self) -> "DuckDBExecutor":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:  # noqa: BLE001 - interpreter shutdown safety
            pass

    def close(self) -> None:
        """Close all cached thread-local cursors and the primary connection."""
        with self._lock:
            conns = list(self._thread_conns)
            self._thread_conns.clear()
            base = self._base_con
            self._base_con = None
            sandbox_key = self._sandbox_key
            self._sandbox_key = None
        try:
            self._local.con = None
            self._local.base = None
        except Exception:  # noqa: BLE001
            pass

        def _close_handles() -> None:
            for con in conns:
                try:
                    con.close()
                except Exception:  # noqa: BLE001
                    pass
            if base is not None:
                try:
                    base.close()
                except Exception:  # noqa: BLE001
                    pass

        if sandbox_key is not None:
            with _duckdb_path_guard(sandbox_key[0]):
                _close_handles()
                with _DUCKDB_SANDBOXED_LOCK:
                    remaining = _DUCKDB_SANDBOXED_FILES.get(sandbox_key, 0) - 1
                    if remaining <= 0:
                        _DUCKDB_SANDBOXED_FILES.pop(sandbox_key, None)
                    else:
                        _DUCKDB_SANDBOXED_FILES[sandbox_key] = remaining
        else:
            _close_handles()

    def _sandbox_file_key(self) -> tuple[str, ...] | None:
        if not self.enforce_read_only or str(self.database) == ":memory:":
            return None
        resolved = str(pathlib.Path(self.database).resolve())
        if self.threads is not None:
            return (resolved, self.memory_limit, str(self.threads))
        return (resolved, self.memory_limit)

    @staticmethod
    def _verify_sandbox_state(con: Any, *, require_read_only: bool) -> bool:
        """Verify live DuckDB engine settings prove the sandbox is locked down."""
        try:
            row = con.execute(
                "SELECT current_setting('lock_configuration'), "
                "current_setting('enable_external_access'), "
                "current_setting('autoinstall_known_extensions'), "
                "current_setting('autoload_known_extensions'), "
                "current_setting('allow_community_extensions'), "
                "current_setting('access_mode'), "
                "current_setting('disabled_filesystems')"
            ).fetchone()
        except Exception:  # noqa: BLE001 - fail closed
            return False
        if not row or len(row) != 7:
            return False
        (
            locked,
            external,
            autoinstall,
            autoload,
            community,
            access_mode,
            disabled_fs,
        ) = row

        def _is_true(v: Any) -> bool:
            return v is True or str(v).lower() == "true"

        def _is_false(v: Any) -> bool:
            return v is False or str(v).lower() == "false"

        if not (
            _is_true(locked)
            and _is_false(external)
            and _is_false(autoinstall)
            and _is_false(autoload)
            and _is_false(community)
        ):
            return False
        if require_read_only and str(access_mode).lower() != "read_only":
            return False
        if "localfilesystem" in str(disabled_fs or "").lower():
            return True
        # DuckDB >= 2.0 treats disabled_filesystems as a write-only setting and
        # returns '' from current_setting('disabled_filesystems'). Probe with a
        # harmless nonexistent glob pattern; DuckDB rejects it immediately with
        # PermissionException naming LocalFileSystem before touching disk.
        try:
            con.execute("SELECT * FROM glob('__contextlift_sandbox_probe__')").fetchall()
            return False
        except Exception as probe_exc:  # noqa: BLE001
            probe_msg = str(probe_exc).lower()
            return "localfilesystem" in probe_msg and "disabled" in probe_msg

    @staticmethod
    def _verify_existing_sandbox(
        con: Any, exc: Exception, key: tuple[str, ...] | None
    ) -> bool:
        """Return True only when this process already locked this exact file DB."""
        if key is None:
            return False
        msg = str(exc).lower()
        is_locked_err = "configuration has been locked" in msg or (
            "localfilesystem" in msg and "disabled" in msg
        )
        if not is_locked_err:
            return False
        with _DUCKDB_SANDBOXED_LOCK:
            if _DUCKDB_SANDBOXED_FILES.get(key, 0) <= 0:
                return False
        return DuckDBExecutor._verify_sandbox_state(con, require_read_only=True)

    def _open_raw_connection(self) -> tuple[Any, tuple[str, ...] | None]:
        try:
            import duckdb
        except ImportError as missing:  # pragma: no cover - import guard
            raise SystemExit(
                "DuckDB is not installed. `pip install contextlift[duckdb]`, or "
                '`pip install "contextlift[duckdb]"`. It is an optional extra so the core '
                "stays dependency-free") from missing
        db_str = str(self.database)
        _validate_local_db_path(
            db_str, kind="DuckDB", enforce_read_only=self.enforce_read_only
        )
        mem_limit = str(self.memory_limit or "")
        if not re.fullmatch(r"[0-9A-Za-z._ ]+", mem_limit):
            raise ValueError(f"invalid DuckDB memory_limit: {self.memory_limit!r}")
        is_memory = db_str == ":memory:"
        if self.enforce_read_only:
            key = self._sandbox_file_key()
            # DuckDB cannot open a fresh :memory: database with read_only=True;
            # file-backed paths ALWAYS pass read_only=True.
            # On file-backed databases, DuckDB >= 2.0 rejects a second concurrent
            # `duckdb.connect(path, read_only=True)` (such as schema inspection
            # helpers in the same process) if the first handle supplied a custom
            # boot `config` dict. Opening read-only and immediately applying all
            # sandbox SET statements under a per-file guard keeps fail-closed
            # lockdown airtight while serializing concurrent opens and closes on
            # the same file.
            if is_memory:
                config = {
                    "enable_external_access": "false",
                    "autoinstall_known_extensions": "false",
                    "autoload_known_extensions": "false",
                    "allow_community_extensions": "false",
                    "memory_limit": mem_limit,
                }
                if self.threads is not None:
                    config["threads"] = str(self.threads)
                con = duckdb.connect(db_str, read_only=False, config=config)
                sandbox_stmts = (
                    "SET disabled_filesystems = 'LocalFileSystem'",
                    "SET lock_configuration = true",
                )
                try:
                    for stmt in sandbox_stmts:
                        con.execute(stmt)
                    if not self._verify_sandbox_state(con, require_read_only=False):
                        raise RuntimeError("sandbox verification failed")
                except Exception as exc:
                    try:
                        con.close()
                    except Exception:  # noqa: BLE001
                        pass
                    raise RuntimeError(
                        f"DuckDB sandbox initialization failed (fail-closed): "
                        f"{type(exc).__name__}: {exc}"
                    ) from exc
                return con, None

            assert key is not None
            sandbox_stmts_list = [f"SET memory_limit = '{mem_limit}'"]
            if self.threads is not None:
                sandbox_stmts_list.append(f"SET threads = {self.threads}")
            sandbox_stmts_list.extend(
                [
                    "SET autoinstall_known_extensions = false",
                    "SET autoload_known_extensions = false",
                    "SET allow_community_extensions = false",
                    "SET enable_external_access = false",
                    "SET disabled_filesystems = 'LocalFileSystem'",
                    "SET lock_configuration = true",
                ]
            )
            sandbox_stmts = tuple(sandbox_stmts_list)
            with _duckdb_path_guard(key[0]):
                with _DUCKDB_SANDBOXED_LOCK:
                    already_registered = _DUCKDB_SANDBOXED_FILES.get(key, 0) > 0
                con = duckdb.connect(db_str, read_only=True)
                if already_registered and self._verify_sandbox_state(
                    con, require_read_only=True
                ):
                    with _DUCKDB_SANDBOXED_LOCK:
                        _DUCKDB_SANDBOXED_FILES[key] = (
                            _DUCKDB_SANDBOXED_FILES.get(key, 0) + 1
                        )
                    return con, key
                try:
                    for stmt in sandbox_stmts:
                        con.execute(stmt)
                    if not self._verify_sandbox_state(con, require_read_only=True):
                        raise RuntimeError("sandbox verification failed")
                except Exception as exc:
                    if already_registered and self._verify_existing_sandbox(
                        con, exc, key
                    ):
                        with _DUCKDB_SANDBOXED_LOCK:
                            _DUCKDB_SANDBOXED_FILES[key] = (
                                _DUCKDB_SANDBOXED_FILES.get(key, 0) + 1
                            )
                        return con, key
                    try:
                        con.close()
                    except Exception:  # noqa: BLE001
                        pass
                    raise RuntimeError(
                        f"DuckDB sandbox initialization failed (fail-closed): "
                        f"{type(exc).__name__}: {exc}"
                    ) from exc
                with _DUCKDB_SANDBOXED_LOCK:
                    _DUCKDB_SANDBOXED_FILES[key] = (
                        _DUCKDB_SANDBOXED_FILES.get(key, 0) + 1
                    )
                return con, key
        con = duckdb.connect(
            db_str,
            read_only=False,
            config={"memory_limit": mem_limit},
        )
        return con, None

    def _ensure_base_connection(self) -> Any:
        with self._lock:
            if self._base_con is not None:
                return self._base_con
            con, key = self._open_raw_connection()
            self._base_con = con
            self._sandbox_key = key
            return con

    def _connect(self):
        """Return an independent sandboxed DuckDB connection (caller owns close)."""
        base = self._ensure_base_connection()
        cursor_fn = getattr(base, "cursor", None)
        if callable(cursor_fn):
            try:
                return cursor_fn()
            except Exception:  # noqa: BLE001 - base died; reopen cleanly
                self.close()
                base = self._ensure_base_connection()
                cursor_fn = getattr(base, "cursor", None)
                if callable(cursor_fn):
                    return cursor_fn()
        return base

    def _get_thread_connection(self) -> Any:
        """Return this thread's reusable sandboxed DuckDB cursor, opening on first use."""
        for _ in range(2):
            base = self._ensure_base_connection()
            con = getattr(self._local, "con", None)
            if con is not None and getattr(self._local, "base", None) is base:
                return con
            cursor_fn = getattr(base, "cursor", None)
            if callable(cursor_fn):
                try:
                    con = cursor_fn()
                except Exception:  # noqa: BLE001 - primary connection broken; rebuild
                    self.close()
                    base = self._ensure_base_connection()
                    cursor_fn = getattr(base, "cursor", None)
                    con = cursor_fn() if callable(cursor_fn) else base
            else:
                con = base
            orphan = False
            with self._lock:
                if con is not base:
                    if self._base_con is base:
                        self._thread_conns.add(con)
                    else:
                        orphan = True
            if orphan:
                try:
                    con.close()
                except Exception:  # noqa: BLE001
                    pass
                continue
            self._local.con = con
            self._local.base = base
            return con
        raise RuntimeError("DuckDBExecutor closed while acquiring thread connection")

    def _evict_thread_connection(self, con: Any) -> None:
        """Close and drop a thread-local connection after timeout or connection error."""
        if getattr(self._local, "con", None) is con:
            self._local.con = None
            self._local.base = None
        is_base = False
        with self._lock:
            self._thread_conns.discard(con)
            if con is self._base_con:
                is_base = True
        if is_base:
            self.close()
            return
        try:
            con.close()
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _should_evict_on_error(error: Exception) -> bool:
        if type(error).__name__ in _DUCKDB_EVICT_ERROR_TYPES:
            return True
        if isinstance(error, (OSError, RuntimeError)):
            return True
        msg = str(error).lower()
        return (
            "connection" in msg
            or "interrupt" in msg
            or "closed" in msg
        )

    def introspect_foreign_keys(self) -> list[dict[str, Any]]:
        """Internal read-only helper for schema/xray foreign-key discovery.

        Runs a fixed, unparameterized catalog query directly on the locked
        sandboxed connection without exposing `duckdb_constraints()` to
        untrusted user or model SQL.
        """
        try:
            connection = self._get_thread_connection()
            cur = connection.execute(
                "SELECT table_name, constraint_text FROM duckdb_constraints() "
                "WHERE constraint_type = 'FOREIGN KEY'"
            )
            columns = tuple(column[0] for column in (cur.description or ()))
            bounded = _collect_bounded_positional_rows(
                columns,
                _iter_cursor_tuples(cur),
                self.row_cap,
                self.max_result_bytes,
            )
            return list(bounded.rows) if bounded.ok else []
        except Exception:  # noqa: BLE001 - best-effort introspection
            return []

    def check(self, sql: str) -> str | None:
        """The error a run would raise, from the planner alone, or None.

        `EXPLAIN` parses and plans without executing, which is DuckDB's free
        equivalent of a warehouse dry run.
        """
        if self.enforce_read_only:
            reason = read_only_violation(sql, dialect="duckdb")
            if reason:
                return reason
        try:
            connection = self._get_thread_connection()
        except Exception as error:  # noqa: BLE001 - fail closed
            return f"{type(error).__name__}: {error}"
        cancel_lock = threading.Lock()
        finished = False
        timed_out = False
        watchdog = None
        if self.timeout_seconds is not None:
            def interrupt():
                nonlocal timed_out
                with cancel_lock:
                    if finished:
                        return
                    timed_out = True
                    try:
                        connection.interrupt()
                    except Exception:  # noqa: BLE001
                        pass

            watchdog = threading.Timer(self.timeout_seconds, interrupt)
            watchdog.start()
        try:
            connection.execute(f"EXPLAIN {sql}")
        except Exception as error:  # noqa: BLE001 - any driver error is the answer
            with cancel_lock:
                was_timed_out = timed_out
                finished = True
            if was_timed_out or self._should_evict_on_error(error):
                self._evict_thread_connection(connection)
            if was_timed_out:
                return f"timeout: exceeded {self.timeout_seconds:g}s"
            return f"{type(error).__name__}: {error}"
        finally:
            with cancel_lock:
                finished = True
                evict_after = timed_out
            if watchdog is not None:
                watchdog.cancel()
            if evict_after:
                self._evict_thread_connection(connection)
        return None

    def execute(self, sql: str) -> ExecResult:
        if self.enforce_read_only:
            reason = read_only_violation(sql, dialect="duckdb")
            if reason:
                return ExecResult(error=reason)
        try:
            connection = self._get_thread_connection()
        except Exception as error:  # noqa: BLE001 - fail closed
            return ExecResult(error=f"{type(error).__name__}: {error}")

        cancel_lock = threading.Lock()
        finished = False
        timed_out = False
        watchdog = None

        if self.timeout_seconds is not None:
            def interrupt():
                nonlocal timed_out
                with cancel_lock:
                    if finished:
                        return
                    timed_out = True
                    try:
                        connection.interrupt()
                    except Exception:  # noqa: BLE001
                        pass

            watchdog = threading.Timer(self.timeout_seconds, interrupt)
            watchdog.start()
        try:
            cursor = connection.execute(sql)
            columns = tuple(column[0] for column in (cursor.description or ()))
            return _collect_bounded_positional_rows(
                columns,
                _iter_cursor_tuples(cursor),
                self.row_cap,
                self.max_result_bytes,
            )
        except Exception as error:  # noqa: BLE001 - a bad query is a result, not a crash
            with cancel_lock:
                was_timed_out = timed_out
                finished = True
            if was_timed_out or self._should_evict_on_error(error):
                self._evict_thread_connection(connection)
            if was_timed_out:
                return ExecResult(
                    error=f"timeout: exceeded {self.timeout_seconds:g}s")
            return ExecResult(error=f"{type(error).__name__}: {error}")
        finally:
            # Always, even on the happy path: a timer still pending would fire
            # into the NEXT query on this reused connection.
            with cancel_lock:
                finished = True
                evict_after = timed_out
            if watchdog is not None:
                watchdog.cancel()
            if evict_after:
                self._evict_thread_connection(connection)


# BigQuery on-demand price. Source: https://cloud.google.com/bigquery/pricing,
# read on the date below: $6.25 per TiB scanned, the first 1 TiB each month
# free, and a 10 MB minimum billed per query. The estimate ignores the free
# tier on purpose: it is the ceiling a run can cost, not a forecast of the
# invoice. When the page changes, change the two constants and the date.
BIGQUERY_USD_PER_TIB = 6.25
BIGQUERY_PRICE_AS_OF = "2026-09-03"
BIGQUERY_MIN_BYTES_PER_QUERY = 10 * 1024 * 1024
_TIB = 1 << 40


def bigquery_usd(n_bytes: int) -> float:
    """On-demand price of scanning `n_bytes`, at the dated rate above."""
    return n_bytes / _TIB * BIGQUERY_USD_PER_TIB


def not_found_in(error: str | None, project: str | None) -> bool:
    """True when `error` is BigQuery's "Not found: Table PROJECT:dataset.table
    was not found in location US" (or Dataset) for this project.

    A 2-part `dataset.table` resolves in the project the job runs in, the
    billing project, whatever `default_dataset` says; when the data lives in
    another project every such name fails this way, and the fix is a 3-part
    name, not a fix to the SQL."""
    if not error or not project:
        return False
    return re.search(r"Not found: (?:Table|Dataset) " + re.escape(project) + r":", error) is not None


# The warehouse refused the CALL, not the SQL. A 403 from VPC Service
# Controls stopped one statement of a 45-statement gate run while the other
# 41 went through, and it printed as "1 rejected at dry-run" -- the same
# words as a query that does not parse. Only this kind is answered by the
# team that owns the org policy.
_PLATFORM_REFUSAL = re.compile(
    r"VPC Service Controls|\bForbidden\b|\b403\b|Permission denied|Access Denied|"
    r"prohibited by (?:the )?organization|accessNotConfigured|does not have bigquery\.",
    re.IGNORECASE)


# One sentence for a refused call, wherever a command reports one. gate, the
# pre-pass every warehouse command runs, and log each used to say it their own
# way, and two of the three read as if the query were wrong.
PLATFORM_REFUSAL_ADVICE = ("ask whoever owns the org policy (VPC Service Controls answers "
                           "403); the query's author cannot fix this one")


def platform_refused(error: str | None) -> bool:
    """True when `error` is the platform turning the call away (a 403, an
    org policy, a missing permission), not the engine rejecting the SQL.

    The two need different people: a query that does not parse is the
    query's author's, a refusal is the security team's."""
    return bool(error) and _PLATFORM_REFUSAL.search(error) is not None


# A THIRD kind, and it cost an afternoon to see. The call never left: no
# credential could be minted for it. Nobody's SQL is wrong and the warehouse
# returned no 403, so both of the classes above send the reader somewhere
# useless.
#
# Measured 2026-09-12. A Google corp account is refused by two Google APIs
# with `access_denied: Account restricted`, raised while fetching the token.
# The BigQuery Python client surfaces it as `RefreshError`; `_PLATFORM_REFUSAL`
# does not match it, because that pattern has "Access Denied" with a space and
# this is `access_denied` with an underscore. So 285 of 286 statements in one
# `attribute` dry run printed as "the SQL does not parse", on SQL that had run
# correctly two days earlier.
#
# It is its own class because the fix is its own: not the query's author, not
# the security team, but whoever set up the caller -- or an account policy
# that no amount of project permission will move.
_CREDENTIAL_REFUSAL = re.compile(
    r"access_denied|Account restricted|RefreshError|invalid_grant|"
    r"invalid_token|Reauthentication is needed|"
    r"could not automatically determine credentials|"
    r"DefaultCredentialsError|Getting metadata from plugin failed",
    re.IGNORECASE)

CREDENTIAL_REFUSAL_ADVICE = (
    "the call never left: no credential could be minted for it. Nothing is "
    "wrong with the SQL and the warehouse returned no 403. Check which "
    "identity this process is using, and whether an account policy blocks "
    "the API for it")


def credential_refused(error: str | None) -> bool:
    """True when the caller could not authenticate at all.

    Checked BEFORE `platform_refused`, because a credential error can carry
    the word "denied" and reading it as a 403 sends the reader to a security
    team that has nothing to fix.
    """
    return bool(error) and _CREDENTIAL_REFUSAL.search(error) is not None


# The byte ceiling turning a query away, from `_over_budget_message` below.
# Matched on the text because the refusal travels as an ExecResult.error
# string through gate, score and the miner, and rebuilding a typed error at
# each of those would be three more places to keep in step.
_OVER_BUDGET = re.compile(r"^rejected: the query would scan more than ")

# Missing table, view, schema, or dataset errors across BigQuery and DuckDB.
# Distinct from not_found_in, which is the 2-part-name mistake in ONE named
# project: this one fires when the table, view, or schema itself is gone.
_TABLE_GONE = re.compile(
    r"Not found: (?:Table|Dataset) "
    r"|Catalog Error: (?:Table|View|Schema) (?:with name )?[^\n]+ does not exist"
    r"|Binder Error: Catalog [^\n]+ does not exist"
    r"|Schema [^\n]+ does not exist",
    re.IGNORECASE,
)


_BYTE_UNITS = {"": 1, "B": 1, "KB": 10**3, "MB": 10**6, "GB": 10**9, "TB": 10**12,
               "KIB": 2**10, "MIB": 2**20, "GIB": 2**30, "TIB": 2**40}

# BigQuery bills a 10 MB minimum per query, so a ceiling below that refuses
# every query there is. Any plain number under it is a units mistake, not a
# budget.
SMALLEST_USEFUL_CEILING = 10 * 10**6


def parse_bytes(text: str) -> int:
    """A byte ceiling written the way a person says it: 50GB, 500MB, 2TiB, or
    plain bytes.

    `--max-bytes 50` reads as fifty bytes, and every query on the estate is
    then refused before it runs. That happened, and the refusal printed the
    ceiling as "5e-08 GB", which reads like a real setting rather than a typo.
    Nobody has ever wanted a fifty-byte ceiling, so a plain number below
    BigQuery's own 10 MB billing minimum is refused with the number the
    author probably meant.
    """
    raw = str(text).strip().replace("_", "")
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([A-Za-z]*)", raw)
    if not match:
        raise ValueError(f"{text!r} is not a byte size: write 50GB, 500MB, 2TiB, or a "
                         "plain number of bytes")
    number, unit = float(match.group(1)), match.group(2).upper()
    if unit not in _BYTE_UNITS:
        raise ValueError(f"{text!r}: unknown unit {match.group(2)!r}. Use "
                         "B, KB, MB, GB, TB, KiB, MiB, GiB or TiB")
    value = int(number * _BYTE_UNITS[unit])
    if not unit and value < SMALLEST_USEFUL_CEILING:
        raise ValueError(
            f"--max-bytes {raw} is {value:,} bytes, and BigQuery bills a 10 MB minimum "
            f"per query, so every query would be refused before it ran. This flag takes "
            f"BYTES: write {raw}GB if you meant {raw} gigabytes, or {raw}MB for megabytes")
    return value


def over_budget(error: str | None) -> bool:
    """True when the byte ceiling turned the query away before it ran.

    Nothing is wrong with the SQL. Somebody raises --max-bytes, or narrows
    the question, and it runs. 112 of 446 mined candidates on one estate
    came back this way and read as broken SQL."""
    return bool(error) and _OVER_BUDGET.search(error) is not None


def table_missing(error: str | None) -> bool:
    """True when the query names a table or dataset that does not exist.

    The SQL was right when it was written. A table dropped or renamed since
    then is nobody's SQL bug and no ceiling will bring it back: the gold goes."""
    return bool(error) and _TABLE_GONE.search(error) is not None


def _load_bigquery():
    """The google.cloud.bigquery module, imported here and nowhere else so
    the core install stays stdlib-only. Tests replace this one function with
    a fake module (Client, QueryJobConfig) and the executor never knows."""
    from google.cloud import bigquery

    return bigquery


_MAX_DRY_RUN_CACHE = 4096
_TRANSIENT_BQ_ERROR_RE = re.compile(
    r"\b(?:429|500|503)\b|rateLimitExceeded|backendError|internalError|"
    r"ServiceUnavailable|TooManyRequests|temporarily unavailable",
    re.IGNORECASE,
)


def _fn_accepts_kwarg(fn: Any, kwarg: str) -> bool:
    """Return True if callable `fn` accepts keyword argument `kwarg` or `**kwargs`."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == kwarg and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _redact_uri_for_error(uri: str) -> str:
    """Strip credentials and query secrets from a URI before raising ValueError."""
    raw = str(uri or "")
    try:
        parsed = urllib.parse.urlparse(raw)
        if not parsed.scheme:
            return "<redacted-uri>"
        host = parsed.hostname or ""
        port = f":{parsed.port}" if parsed.port else ""
        netloc = f"{host}{port}" if host else ""
        return urllib.parse.urlunparse((parsed.scheme, netloc, parsed.path, "", "", ""))
    except Exception:  # noqa: BLE001
        return "<redacted-uri>"


class BigQueryExecutor:
    """Executor over BigQuery — optional, behind the [bigquery] extra.

    `project` is the billing project: every job runs and is billed there.
    `dataset` ("data_project.dataset") resolves unqualified table names, so
    a public dataset can be read while another project pays
    (QueryJobConfig.default_dataset; the data project may differ from the
    billing one). Every query is dry-run first to enforce a byte ceiling,
    unless `refuse_on_dry_run` is off: then only BigQuery enforces it, on
    the real bytes, and the job fails free above it. `log` turns it off
    because the job-history view's dry run overstates: one estate measured
    266 GB at dry run for a job that billed 29 GB.

    Time, measured on one estate: a round trip is about 3 s through a
    corporate proxy for 0.2 s of server time, so the executor works on
    making fewer calls. A dry-run is remembered per SQL text, so `estimate`
    followed by `execute` dry-runs each statement once, not twice. One
    client per thread keeps a TLS connection open between calls.
    `use_query_cache` is on by default: a fixed SQL text over fixed data
    gives the same rows either way, and a job served from the cache bills
    nothing; `gate --check-stability` turns it off because it wants two
    real runs.

    Job settings, checked against the library source (google-cloud-bigquery
    3.44.0, job/query.py and job/base.py) and
    https://docs.cloud.google.com/python/docs/reference/bigquery/latest/google.cloud.bigquery.job.QueryJobConfig:
    dry_run, maximum_bytes_billed, use_query_cache, default_dataset (accepts
    a "project.dataset" string), job_timeout_ms. `job.result(timeout=,
    max_results=)` bounds the wait and the rows fetched;
    `total_bytes_processed` / `total_bytes_billed` are read from the job.
    """

    kind = "bigquery"

    def __init__(
        self,
        project: str | None = None,
        dataset: str | None = None,
        location: str | None = None,
        maximum_bytes_billed: int = 1_000_000_000,  # 1 GB ceiling by default
        row_cap: int | None = DEFAULT_ROW_CAP,
        timeout_seconds: float | None = DEFAULT_TIMEOUT_SECONDS,
        use_query_cache: bool = True,
        refuse_on_dry_run: bool = True,
        max_result_bytes: int | None = DEFAULT_MAX_RESULT_BYTES,
        db_role: str | None = None,
    ):
        if max_result_bytes is not None and max_result_bytes <= 0:
            raise ValueError("max_result_bytes must be positive")
        if isinstance(db_role, str) and db_role.strip():
            raise ValueError(
                "--db-role is not supported on BigQuery because BigQuery does not enforce "
                "SQL-session role switching; authenticate with a least-privilege service account "
                "or IAM impersonation instead."
            )
        self._bq = _load_bigquery()
        self.project = project
        self.dataset = dataset
        self.location = location
        self.maximum_bytes_billed = maximum_bytes_billed
        self.refuse_on_dry_run = refuse_on_dry_run
        self.row_cap = row_cap
        self.timeout_seconds = timeout_seconds
        self.use_query_cache = use_query_cache
        self.max_result_bytes = max_result_bytes
        self.db_role = None
        self.db_role_enforced = False
        # what the executed jobs reported; the CLI writes this into the run
        # manifest as telemetry. elapsed_seconds is wall-clock time from the
        # first call to the end of the last one, dry-runs included: the time
        # a person waited, whatever the worker count.
        # ceiling_kills counts the jobs BigQuery stopped at
        # maximum_bytes_billed after the dry run had passed them: free, but
        # they are statements the run expected to have and does not.
        self.usage = {"queries": 0, "bytes_processed": 0, "bytes_billed": 0,
                      "ceiling_kills": 0, "elapsed_seconds": 0.0}
        self._lock = threading.Lock()
        self._local = threading.local()
        self._clients: list[Any] = []
        # sql text -> bytes scanned, or the exception the dry-run raised
        self._dry_runs: dict[str, int | Exception] = {}
        self._first_call: float | None = None

    def __enter__(self) -> "BigQueryExecutor":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        """Close all per-thread BigQuery clients created by this executor."""
        with self._lock:
            clients = list(self._clients)
            self._clients.clear()
        try:
            self._local.client = None
        except Exception:  # noqa: BLE001
            pass
        for client in clients:
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:  # noqa: BLE001
                    pass

    def _client(self):
        """One client per thread, made on first use. On a corporate mTLS
        network a client's SSL context can be used for exactly one
        connection, so one client shared by threads fails on its second
        connection with "Context has already been used to create a
        Connection". A client per thread opens one connection each and
        keeps it, which saves a TLS handshake per call."""
        client = getattr(self._local, "client", None)
        if client is None:
            # client_info carries the framework's own user agent, so this
            # project shows up in Google's records as running contextlift
            # rather than as an unnamed script. See identity.py for why the
            # user agent and the job labels answer different questions.
            client = self._bq.Client(project=self.project, location=self.location,
                                     client_info=identity.client_info())
            self._local.client = client
            with self._lock:
                self._clients.append(client)
        return client

    @staticmethod
    def _is_transient_error(exc: Exception) -> bool:
        code = getattr(exc, "code", None)
        if code in (429, 500, 503):
            return True
        msg = str(exc)
        if credential_refused(msg) or platform_refused(msg):
            return False
        return _TRANSIENT_BQ_ERROR_RE.search(msg) is not None

    def _invoke_query(self, client: Any, sql: str, config: Any):
        kwargs: dict[str, Any] = {"job_config": config, "location": self.location}
        if self.timeout_seconds is not None and _fn_accepts_kwarg(client.query, "timeout"):
            kwargs["timeout"] = self.timeout_seconds
        return client.query(sql, **kwargs)

    def _query(self, sql: str, config):
        """Start a job with mTLS reset and bounded retry on transient 429/500/503."""
        started = time.monotonic()
        max_attempts = 3
        try:
            for attempt in range(max_attempts):
                try:
                    return self._invoke_query(self._client(), sql, config)
                except Exception as e:  # noqa: BLE001 - the message is the signal
                    if "already been used to create a Connection" in str(e):
                        self._local.client = None
                        if attempt + 1 < max_attempts:
                            continue
                        return self._invoke_query(self._client(), sql, config)
                    if attempt + 1 < max_attempts and self._is_transient_error(e):
                        delay = 0.25 * (2 ** attempt) + random.uniform(0.0, 0.1)
                        time.sleep(delay)
                        continue
                    raise
        finally:
            self._note_time(started)

    def _note_time(self, started: float) -> None:
        with self._lock:
            if self._first_call is None:
                self._first_call = started
            self.usage["elapsed_seconds"] = round(time.monotonic() - self._first_call, 3)

    def _config(self, **settings):
        config = self._bq.QueryJobConfig(use_query_cache=self.use_query_cache, **settings)
        if self.dataset:
            config.default_dataset = self.dataset
        # Every job, dry runs included, so a customer reading their own bill
        # can tell this framework's spend from dbt's and from a person
        # querying by hand. One place, because a label set on some jobs and
        # not others gives a number that is wrong invisibly.
        config.labels = identity.job_labels()
        return config

    def _ceiling_error(self, scanned: int | None, measured_by: str = "dry-run") -> str:
        """The one refusal text for the byte ceiling, whoever caught it.

        `measured_by` says where the figure came from: the free dry run
        before the job, or the job BigQuery killed at the cap (a killed job
        still reports total_bytes_processed). The kill used to carry no
        figure at all while the dry-run reject carried 10.87 to 1042.51 GB,
        so the same defect read as two, and the killed one gave nobody a
        number to raise --max-bytes to."""
        limit_gb = self.maximum_bytes_billed / 1e9
        seen = f" ({measured_by}: {scanned / 1e9:.2f} GB)" if scanned else ""
        return (f"rejected: the query would scan more than the {limit_gb:g} GB "
                f"ceiling{seen}; narrow it or raise --max-bytes")

    def dry_run_bytes(self, sql: str) -> int:
        """Bytes the query would scan, from a dry run (free). Raises on an
        invalid query; callers decide whether that is a verdict or a skip.

        Remembered per SQL text, failures included: the estimate dry-runs
        every statement before a run, and execute used to dry-run each one
        again, a whole extra round trip per query on a slow network."""
        with self._lock:
            known = self._dry_runs.get(sql)
        if known is None:
            try:
                job = self._query(sql, self._config(dry_run=True))
                known = int(job.total_bytes_processed or 0)
            except Exception as e:  # noqa: BLE001 - it will fail the same way when run
                known = e
            with self._lock:
                if len(self._dry_runs) >= _MAX_DRY_RUN_CACHE and sql not in self._dry_runs:
                    oldest = next(iter(self._dry_runs))
                    self._dry_runs.pop(oldest, None)
                self._dry_runs[sql] = known
        if isinstance(known, Exception):
            raise known
        return known

    def estimate(self, sqls, workers: int = 1) -> dict:
        """Dry-run every distinct read-only statement and price what will
        run, without executing anything.

        `bytes` is what the dry-runs measured. `billable_bytes` and `usd`
        cover only the statements the run will execute: one over
        `maximum_bytes_billed` is rejected without running and costs
        nothing (on one estate 14 of 25 golds were over the 1 GB default;
        the total priced them all and said nothing), and so does one the
        engine rejects at dry-run (`failed`). `billable_bytes` applies
        BigQuery's 10 MB minimum per query. `over_ceiling` counts the
        statements the ceiling turns away and their bytes. `not_found` is
        how many of the failed ones named a table or dataset the billing
        project does not have (see `not_found_in`), and `refused` how many
        the platform turned away rather than the engine (see
        `platform_refused`), and `no_credential` how many never left
        because no token could be minted (see `credential_refused`). All
        three used to print the same words, which sent a reader to the
        wrong person twice. `statements` is one
        record per distinct statement in input order, so a caller can name
        them; a statement that is not read-only is in it as failed but is
        neither dry-run nor counted in `queries`. `workers` dry-runs that
        many statements at once; each distinct statement is still dry-run
        exactly once.
        """
        distinct = list(dict.fromkeys(sqls))
        to_dry_run = [sql for sql in distinct if is_read_only(sql, dialect="bigquery")]

        def scanned_or_error(sql: str) -> int | Exception:
            try:
                return self.dry_run_bytes(sql)
            except Exception as e:  # noqa: BLE001
                return e

        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(scanned_or_error, to_dry_run))
        else:
            results = [scanned_or_error(sql) for sql in to_dry_run]
        measured = dict(zip(to_dry_run, results))
        ceiling = self.maximum_bytes_billed
        statements = []
        over = {"count": 0, "largest_bytes": 0, "bytes": 0}
        total = billable = failed = not_found = refused = 0
        no_credential = 0
        for sql in distinct:
            scanned = measured.get(sql)            # None: not read-only, never dry-run
            broken = scanned is None or isinstance(scanned, Exception)
            record = {"bytes": None if broken else scanned, "over_ceiling": False,
                      "failed": broken, "refused": False,
                      "no_credential": False}
            statements.append(record)
            if isinstance(scanned, Exception):
                failed += 1
                not_found += not_found_in(str(scanned), self.project)
                # Credential first: an auth error can carry "denied" and
                # would otherwise read as a 403 the security team must fix.
                record["no_credential"] = credential_refused(str(scanned))
                record["refused"] = (not record["no_credential"]
                                     and platform_refused(str(scanned)))
                refused += record["refused"]
                no_credential += record["no_credential"]
                continue
            if scanned is None:
                continue
            total += scanned
            if scanned > ceiling:
                record["over_ceiling"] = True
                over["count"] += 1
                over["bytes"] += scanned
                over["largest_bytes"] = max(over["largest_bytes"], scanned)
                continue
            billable += max(scanned, BIGQUERY_MIN_BYTES_PER_QUERY)
        return {
            "queries": len(to_dry_run), "failed": failed, "not_found": not_found,
            "refused": refused, "no_credential": no_credential,
            "bytes": total, "billable_bytes": billable,
            "usd": round(bigquery_usd(billable), 6),
            "usd_per_tib": BIGQUERY_USD_PER_TIB, "price_as_of": BIGQUERY_PRICE_AS_OF,
            "ceiling_bytes": ceiling, "over_ceiling": over, "statements": statements,
        }

    def check(self, sql: str) -> str | None:
        """The error a run would raise, from a dry run (free), or None. The
        byte ceiling counts as an error, as it does in execute. On one estate
        7 of 8 drafts that did not run were caught here for zero bytes."""
        reason = read_only_violation(sql, dialect="bigquery")
        if reason:
            return reason
        try:
            scanned = self.dry_run_bytes(sql)
        except Exception as e:  # google client raises many exc types; flatten
            return f"{type(e).__name__}: {e}"
        if scanned > self.maximum_bytes_billed:
            return self._ceiling_error(scanned)
        return None

    def execute(self, sql: str) -> ExecResult:
        reason = read_only_violation(sql, dialect="bigquery")
        if reason:
            return ExecResult(error=reason)
        try:
            scanned = self.dry_run_bytes(sql)
        except Exception as e:  # google client raises many exc types; flatten
            return ExecResult(error=f"{type(e).__name__}: {e}")
        if self.refuse_on_dry_run and scanned > self.maximum_bytes_billed:
            return ExecResult(error=self._ceiling_error(scanned))
        settings = {"maximum_bytes_billed": self.maximum_bytes_billed}
        if self.timeout_seconds is not None:
            # server-side too, so a query the client stops waiting for does
            # not keep running (and billing) behind the run
            settings["job_timeout_ms"] = int(self.timeout_seconds * 1000)
        job = None
        started = time.monotonic()
        try:
            job = self._query(sql, self._config(**settings))
            fetched = job.result(
                timeout=self.timeout_seconds,
                max_results=None if self.row_cap is None else self.row_cap + 1,
            )
            bounded = _collect_bounded_bq_rows(
                fetched,
                self.row_cap,
                self.max_result_bytes,
            )
        except Exception as e:  # noqa: BLE001
            message = str(e)
            if "already been used to create a Connection" in message:
                # the connection died while waiting for the rows; the next
                # call on this thread gets a fresh client
                self._local.client = None
            if isinstance(e, TimeoutError) or "timed out" in message.lower() \
                    or "deadline" in message.lower():
                if job is not None:
                    try:
                        job.cancel()
                    except Exception:  # noqa: BLE001 - best effort
                        pass
                # same prefix as SQLite, so gate and triage file it as TIMEOUT
                bound = f"{self.timeout_seconds:g}s" if self.timeout_seconds is not None else "limit"
                return ExecResult(error=f"timeout: exceeded {bound}")
            if "bytes billed" in message:
                # the killed job reports what it read; without it the reject
                # named the ceiling and nothing else
                with self._lock:
                    self.usage["ceiling_kills"] += 1
                read = None
                if job is not None:
                    try:
                        read = int(job.total_bytes_processed or 0)
                    except Exception:  # noqa: BLE001 - a figure is a bonus, not the error
                        read = None
                return ExecResult(error=self._ceiling_error(read, "the killed job read"))
            return ExecResult(error=f"{type(e).__name__}: {e}")
        finally:
            self._note_time(started)
        with self._lock:
            self.usage["queries"] += 1
            self.usage["bytes_processed"] += int(job.total_bytes_processed or 0)
            billed = int(job.total_bytes_billed or 0)
            self.usage["bytes_billed"] += billed
        if billed:
            return ExecResult(
                rows=bounded.rows,
                error=bounded.error,
                truncated=bounded.truncated,
                columns=bounded.columns,
                positional_rows=bounded.positional_rows,
                bytes_billed=billed,
                cost_usd=round(bigquery_usd(billed), 8),
            )
        return bounded


# ---------------------------------------------------------------------------
# Enterprise warehouse executors: Postgres, Snowflake, Databricks
# All three are lazy-imported behind optional extras so the core stays stdlib.
# ---------------------------------------------------------------------------

_SAFE_ROLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$.@-]{0,127}$")


def _validate_sql_role(role: str) -> str:
    """Validate an explicit caller role / identity identifier before SQL/session use."""
    cleaned = str(role or "").strip()
    if not cleaned or not _SAFE_ROLE_RE.match(cleaned):
        raise ValueError(
            f"invalid --db-role {role!r}: role must match [A-Za-z_][A-Za-z0-9_$.@-]*"
        )
    return cleaned


def _iter_dbapi_cursor(cursor: Any, batch_size: int = 512) -> Iterator[tuple[Any, ...]]:
    """Stream tuple rows from any DB-API 2.0 cursor without loading unbounded memory."""
    fetchmany = getattr(cursor, "fetchmany", None)
    if callable(fetchmany):
        while True:
            batch = fetchmany(batch_size)
            if not batch:
                break
            for row in batch:
                yield tuple(row)
        return
    fetchall = getattr(cursor, "fetchall", None)
    if callable(fetchall):
        for row in fetchall():
            yield tuple(row)
        return
    for row in cursor:
        yield tuple(row)


def _cursor_bytes_metadata(cursor: Any) -> tuple[int | None, float | None]:
    """Read optional bytes_billed / cost_usd telemetry when exposed by a warehouse cursor."""
    bytes_val: int | None = None
    cost_val: float | None = None
    for attr in ("bytes_scanned", "bytes_billed", "total_bytes_billed"):
        raw = getattr(cursor, attr, None)
        if raw is not None and not isinstance(raw, bool):
            try:
                parsed = int(raw)
                if parsed >= 0:
                    bytes_val = parsed
                    break
            except (TypeError, ValueError):
                pass
    raw_cost = getattr(cursor, "cost_usd", None)
    if raw_cost is not None and not isinstance(raw_cost, bool):
        try:
            parsed_cost = float(raw_cost)
            if parsed_cost >= 0.0:
                cost_val = parsed_cost
        except (TypeError, ValueError):
            pass
    return bytes_val, cost_val


def _with_usage_metadata(
    result: ExecResult,
    bytes_billed: int | None,
    cost_usd: float | None,
) -> ExecResult:
    if bytes_billed is None and cost_usd is None:
        return result
    return ExecResult(
        rows=result.rows,
        error=result.error,
        truncated=result.truncated,
        columns=result.columns,
        positional_rows=result.positional_rows,
        bytes_billed=bytes_billed,
        cost_usd=cost_usd,
    )


def _load_psycopg():
    """Import psycopg only when PostgresExecutor is instantiated."""
    import psycopg

    return psycopg


class PostgresExecutor:
    """Fail-closed read-only executor over PostgreSQL (behind `[postgres]`).

    Enforces three layers of protection on untrusted model SQL:
    1. Structural SQL read-only lexer (`read_only_violation(..., dialect="postgres")`),
       blocking writes, DDL/DCL, multi-statements, SHOW GUCs, and pg_read_file/dblink/admin calls.
    2. Engine-level read-only session and transaction lockdown (`SET SESSION
       CHARACTERISTICS AS TRANSACTION READ ONLY`, explicit `BEGIN TRANSACTION
       READ ONLY`, `SET LOCAL statement_timeout`, and server-side named cursor
       streaming on real psycopg connections so large queries do not exhaust RAM).
    3. Explicit caller-identity / RLS role via `SET ROLE "<role>"` (plus `SET LOCAL
       ROLE` inside the read-only transaction for PgBouncer compatibility) when
       `--db-role` or URI `?role=...` is supplied.
    """

    kind = "postgres"
    dialect = "postgres"

    def __init__(
        self,
        dsn: str,
        *,
        row_cap: int | None = DEFAULT_ROW_CAP,
        timeout_seconds: float | None = DEFAULT_TIMEOUT_SECONDS,
        max_result_bytes: int | None = DEFAULT_MAX_RESULT_BYTES,
        db_role: str | None = None,
        connect_fn: Any = None,
    ):
        if max_result_bytes is not None and max_result_bytes <= 0:
            raise ValueError("max_result_bytes must be positive")
        parsed = urllib.parse.urlparse(dsn)
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
        uri_role = (query.get("role") or [None])[0]
        raw_role = db_role if db_role is not None else uri_role
        self.db_role = _validate_sql_role(raw_role) if raw_role else None
        self.db_role_enforced = bool(self.db_role)
        # Strip non-libpq `role` query parameter before passing DSN to psycopg.
        if "role" in query:
            clean_query = {k: v for k, v in query.items() if k != "role"}
            dsn = urllib.parse.urlunparse(
                parsed._replace(query=urllib.parse.urlencode(clean_query, doseq=True))
            )
        self.dsn = dsn
        self.row_cap = row_cap
        self.timeout_seconds = timeout_seconds
        self.max_result_bytes = max_result_bytes
        self._connect_fn = connect_fn
        if self._connect_fn is None:
            self._driver = _load_psycopg()
        else:
            self._driver = None
        self._lock = threading.Lock()
        self.usage: dict[str, Any] = {
            "queries": 0,
            "bytes_billed": 0,
            "elapsed_seconds": 0.0,
        }

    def _open_connection(self):
        if self._connect_fn is not None:
            return self._connect_fn(self.dsn)
        # Avoid passing startup `options="-c ..."` because PgBouncer rejects
        # unwhitelisted startup parameters and it clobbers caller-supplied DSN
        # options. Read-only mode is enforced immediately on the connection and
        # inside every explicit READ ONLY transaction.
        connect_kwargs: dict[str, Any] = {}
        if "connect_timeout=" not in self.dsn and self.timeout_seconds is not None:
            connect_kwargs["connect_timeout"] = max(5, min(30, int(self.timeout_seconds)))
        return self._driver.connect(self.dsn, **connect_kwargs)

    def _configure_session(self, conn: Any) -> None:
        # Enforce connection-level read-only BEFORE opening any transaction so
        # `SET SESSION CHARACTERISTICS` takes immediate effect for the very first query.
        if hasattr(conn, "autocommit"):
            try:
                conn.autocommit = True
            except Exception:  # noqa: BLE001
                pass
        if hasattr(conn, "read_only"):
            try:
                conn.read_only = True
            except Exception:  # noqa: BLE001
                pass
        cur = conn.cursor()
        try:
            cur.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
            cur.execute("SET default_transaction_read_only = on")
            if self.timeout_seconds is not None and self.timeout_seconds > 0:
                ms = max(1, int(self.timeout_seconds * 1000))
                cur.execute(f"SET statement_timeout = {ms}")
            if self.db_role:
                quoted = '"' + self.db_role.replace('"', '""') + '"'
                cur.execute(f"SET ROLE {quoted}")
        finally:
            try:
                cur.close()
            except Exception:  # noqa: BLE001
                pass

    def _begin_read_only_tx(self, conn: Any) -> bool:
        """Start an explicit READ ONLY transaction on real psycopg connections."""
        if not (hasattr(conn, "rollback") and hasattr(conn, "autocommit")):
            return False
        conn.autocommit = False
        tx_cur = conn.cursor()
        try:
            tx_cur.execute("BEGIN TRANSACTION READ ONLY")
            if self.timeout_seconds is not None and self.timeout_seconds > 0:
                ms = max(1, int(self.timeout_seconds * 1000))
                tx_cur.execute(f"SET LOCAL statement_timeout = {ms}")
            if self.db_role:
                quoted = '"' + self.db_role.replace('"', '""') + '"'
                tx_cur.execute(f"SET LOCAL ROLE {quoted}")
        finally:
            try:
                tx_cur.close()
            except Exception:  # noqa: BLE001
                pass
        return True

    def check(self, sql: str) -> str | None:
        """Validate `sql` using PostgreSQL EXPLAIN without executing it."""
        reason = read_only_violation(sql, dialect="postgres")
        if reason:
            return reason
        conn = None
        cur = None
        in_tx = False
        try:
            conn = self._open_connection()
            self._configure_session(conn)
            in_tx = self._begin_read_only_tx(conn)
            cur = conn.cursor()
            cur.execute(f"EXPLAIN (FORMAT TEXT) {sql}")
            return None
        except Exception as exc:  # noqa: BLE001
            return f"{type(exc).__name__}: {exc}"
        finally:
            if cur is not None:
                try:
                    cur.close()
                except Exception:  # noqa: BLE001
                    pass
            if in_tx and conn is not None:
                try:
                    conn.rollback()
                except Exception:  # noqa: BLE001
                    pass
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass

    def execute(self, sql: str) -> ExecResult:
        reason = read_only_violation(sql, dialect="postgres")
        if reason:
            return ExecResult(error=reason)
        started = time.monotonic()
        conn = None
        cur = None
        in_tx = False
        try:
            conn = self._open_connection()
            self._configure_session(conn)
            in_tx = self._begin_read_only_tx(conn)
            # Use a server-side named cursor inside the read-only transaction when
            # supported so large tables stream incrementally instead of buffering
            # the entire result set into client RAM.
            use_named = (
                in_tx
                and self.row_cap is not None
                and _fn_accepts_kwarg(conn.cursor, "name")
            )
            if use_named:
                cur = conn.cursor(name=f"cl_{uuid.uuid4().hex[:12]}")
                if hasattr(cur, "itersize"):
                    cur.itersize = min(512, max(1, self.row_cap + 1))
            else:
                cur = conn.cursor()
            cur.execute(sql)
            columns = tuple(col[0] for col in (cur.description or ()))
            bounded = _collect_bounded_positional_rows(
                columns,
                _iter_dbapi_cursor(cur),
                self.row_cap,
                self.max_result_bytes,
            )
            bytes_billed, cost_usd = _cursor_bytes_metadata(cur)
            result = _with_usage_metadata(bounded, bytes_billed, cost_usd)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            if "statement timeout" in msg.lower() or isinstance(exc, TimeoutError):
                bound = f"{self.timeout_seconds:g}s" if self.timeout_seconds is not None else "limit"
                return ExecResult(error=f"timeout: exceeded {bound}")
            return ExecResult(error=f"{type(exc).__name__}: {exc}")
        finally:
            if cur is not None:
                try:
                    cur.close()
                except Exception:  # noqa: BLE001
                    pass
            if in_tx and conn is not None:
                try:
                    conn.rollback()
                except Exception:  # noqa: BLE001
                    pass
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
            with self._lock:
                self.usage["elapsed_seconds"] = round(
                    self.usage["elapsed_seconds"] + (time.monotonic() - started), 3
                )
        with self._lock:
            self.usage["queries"] += 1
            if result.bytes_billed:
                self.usage["bytes_billed"] += result.bytes_billed
        return result


def _load_snowflake():
    """Import snowflake.connector only when SnowflakeExecutor is instantiated."""
    import snowflake.connector

    return snowflake.connector


def parse_snowflake_uri(uri: str) -> dict[str, Any]:
    """Parse `snowflake://[user[:pass]@]account[/database[/schema]][?warehouse=...&role=...]`."""
    parsed = urllib.parse.urlparse(uri)
    if parsed.scheme.lower() != "snowflake":
        raise ValueError(f"expected snowflake:// URI, got {_redact_uri_for_error(uri)!r}")
    account = (parsed.hostname or "").strip()
    if not account:
        raise ValueError(f"bad Snowflake URI {_redact_uri_for_error(uri)!r}: missing account host")
    parts = [urllib.parse.unquote(p) for p in parsed.path.strip("/").split("/") if p]
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
    params: dict[str, Any] = {"account": account}
    if parsed.username:
        params["user"] = urllib.parse.unquote(parsed.username)
    if parsed.password:
        params["password"] = urllib.parse.unquote(parsed.password)
    if len(parts) >= 1:
        params["database"] = parts[0]
    if len(parts) >= 2:
        params["schema"] = parts[1]
    for key in ("warehouse", "role", "authenticator", "private_key_file", "token"):
        if key in query and query[key]:
            params[key] = query[key][0]
    return params


class SnowflakeExecutor:
    """Fail-closed read-only executor over Snowflake (behind `[snowflake]`).

    Enforces structural read-only SQL checks (including blocking `SYSTEM$*`,
    `SNOWFLAKE.CORTEX.*`, `PUT`/`REMOVE`, `@stage` reads, and multi-statement
    queries), `num_statements=1` driver-level multi-statement rejection, session
    statement timeout, explicit RLS/masking role (`role=` URI param, `SNOWFLAKE_ROLE`,
    or `--db-role`), key-pair/OAuth/password auth, row caps, and byte limits.
    """

    kind = "snowflake"
    dialect = "snowflake"

    def __init__(
        self,
        uri: str,
        *,
        row_cap: int | None = DEFAULT_ROW_CAP,
        timeout_seconds: float | None = DEFAULT_TIMEOUT_SECONDS,
        max_result_bytes: int | None = DEFAULT_MAX_RESULT_BYTES,
        db_role: str | None = None,
        connect_fn: Any = None,
    ):
        if max_result_bytes is not None and max_result_bytes <= 0:
            raise ValueError("max_result_bytes must be positive")
        self.uri = uri
        self.params = parse_snowflake_uri(uri)
        env_role = os.environ.get("SNOWFLAKE_ROLE")
        raw_role = db_role if db_role is not None else (self.params.get("role") or env_role)
        if raw_role:
            self.db_role: str | None = _validate_sql_role(raw_role)
            self.params["role"] = self.db_role
            self.db_role_enforced = True
        else:
            self.db_role = None
            self.db_role_enforced = False
        self.row_cap = row_cap
        self.timeout_seconds = timeout_seconds
        self.max_result_bytes = max_result_bytes
        self._connect_fn = connect_fn
        if self._connect_fn is None:
            self._driver = _load_snowflake()
        else:
            self._driver = None
        self._lock = threading.Lock()
        self.usage: dict[str, Any] = {
            "queries": 0,
            "bytes_billed": 0,
            "elapsed_seconds": 0.0,
        }

    def _open_connection(self):
        kwargs = dict(self.params)
        if "user" not in kwargs and os.environ.get("SNOWFLAKE_USER"):
            kwargs["user"] = os.environ["SNOWFLAKE_USER"]
        if "password" not in kwargs and os.environ.get("SNOWFLAKE_PASSWORD"):
            kwargs["password"] = os.environ["SNOWFLAKE_PASSWORD"]
        if "warehouse" not in kwargs and os.environ.get("SNOWFLAKE_WAREHOUSE"):
            kwargs["warehouse"] = os.environ["SNOWFLAKE_WAREHOUSE"]
        if "authenticator" not in kwargs and os.environ.get("SNOWFLAKE_AUTHENTICATOR"):
            kwargs["authenticator"] = os.environ["SNOWFLAKE_AUTHENTICATOR"]
        if "token" not in kwargs and os.environ.get("SNOWFLAKE_TOKEN"):
            kwargs["token"] = os.environ["SNOWFLAKE_TOKEN"]
        if "private_key_file" not in kwargs and os.environ.get("SNOWFLAKE_PRIVATE_KEY_PATH"):
            kwargs["private_key_file"] = os.environ["SNOWFLAKE_PRIVATE_KEY_PATH"]
        if (
            "private_key_file" in kwargs
            and "private_key_file_pwd" not in kwargs
            and os.environ.get("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE")
        ):
            kwargs["private_key_file_pwd"] = os.environ["SNOWFLAKE_PRIVATE_KEY_PASSPHRASE"]
        if self._connect_fn is not None:
            return self._connect_fn(**kwargs)
        kwargs.setdefault("application", "contextlift")
        if self.timeout_seconds is not None and self.timeout_seconds > 0:
            secs = max(5, int(self.timeout_seconds))
            kwargs.setdefault("login_timeout", min(60, secs))
            kwargs.setdefault("network_timeout", secs)
        return self._driver.connect(**kwargs)

    def _execute_single(self, cur: Any, sql: str) -> None:
        if self._connect_fn is None or _fn_accepts_kwarg(cur.execute, "num_statements"):
            cur.execute(sql, num_statements=1)
        else:
            cur.execute(sql)

    def check(self, sql: str) -> str | None:
        """Validate `sql` using Snowflake EXPLAIN without executing it."""
        reason = read_only_violation(sql, dialect="snowflake")
        if reason:
            return reason
        conn = None
        cur = None
        try:
            conn = self._open_connection()
            cur = conn.cursor()
            self._execute_single(cur, f"EXPLAIN USING TEXT {sql}")
            return None
        except Exception as exc:  # noqa: BLE001
            return f"{type(exc).__name__}: {exc}"
        finally:
            for obj in (cur, conn):
                if obj is not None:
                    try:
                        obj.close()
                    except Exception:  # noqa: BLE001
                        pass

    def execute(self, sql: str) -> ExecResult:
        reason = read_only_violation(sql, dialect="snowflake")
        if reason:
            return ExecResult(error=reason)
        started = time.monotonic()
        conn = None
        cur = None
        try:
            conn = self._open_connection()
            cur = conn.cursor()
            if self.timeout_seconds is not None and self.timeout_seconds > 0:
                secs = max(1, int(self.timeout_seconds))
                cur.execute(f"ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS = {secs}")
            self._execute_single(cur, sql)
            columns = tuple(col[0] for col in (cur.description or ()))
            bounded = _collect_bounded_positional_rows(
                columns,
                _iter_dbapi_cursor(cur),
                self.row_cap,
                self.max_result_bytes,
            )
            bytes_billed, cost_usd = _cursor_bytes_metadata(cur)
            result = _with_usage_metadata(bounded, bytes_billed, cost_usd)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            if "timeout" in msg.lower() or "canceled" in msg.lower() or isinstance(exc, TimeoutError):
                bound = f"{self.timeout_seconds:g}s" if self.timeout_seconds is not None else "limit"
                return ExecResult(error=f"timeout: exceeded {bound}")
            return ExecResult(error=f"{type(exc).__name__}: {exc}")
        finally:
            for obj in (cur, conn):
                if obj is not None:
                    try:
                        obj.close()
                    except Exception:  # noqa: BLE001
                        pass
            with self._lock:
                self.usage["elapsed_seconds"] = round(
                    self.usage["elapsed_seconds"] + (time.monotonic() - started), 3
                )
        with self._lock:
            self.usage["queries"] += 1
            if result.bytes_billed:
                self.usage["bytes_billed"] += result.bytes_billed
        return result


def _load_databricks():
    """Import databricks.sql only when DatabricksExecutor is instantiated."""
    from databricks import sql as databricks_sql

    return databricks_sql


def parse_databricks_uri(uri: str) -> dict[str, Any]:
    """Parse `databricks://[token@]host[/http_path][?http_path=...&catalog=...&schema=...&auth_type=...]`."""
    parsed = urllib.parse.urlparse(uri)
    if parsed.scheme.lower() != "databricks":
        raise ValueError(f"expected databricks:// URI, got {_redact_uri_for_error(uri)!r}")
    host = (parsed.hostname or "").strip()
    if not host:
        raise ValueError(
            f"bad Databricks URI {_redact_uri_for_error(uri)!r}: missing server hostname"
        )
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
    http_path = (query.get("http_path") or [None])[0]
    if not http_path and parsed.path and parsed.path != "/":
        http_path = parsed.path
    params: dict[str, Any] = {"server_hostname": host}
    if http_path:
        params["http_path"] = http_path
    token = parsed.password or parsed.username
    if token:
        params["access_token"] = urllib.parse.unquote(token)
    for key in ("catalog", "schema", "role", "auth_type"):
        if key in query and query[key]:
            params[key] = query[key][0]
    return params


class DatabricksExecutor:
    """Fail-closed read-only executor over Databricks SQL (behind `[databricks]`).

    Supports personal access token (`DATABRICKS_TOKEN` or URI) and OAuth
    (`auth_type=databricks-oauth` or `DATABRICKS_CLIENT_ID`/`DATABRICKS_CLIENT_SECRET`),
    optional `catalog` and `schema` parameters, enforced `STATEMENT_TIMEOUT` and
    watchdog `cursor.cancel()`, shared structural read-only SQL checks, row caps,
    and result-byte bounds. Session-level `--db-role` switching is refused; use a
    least-privilege token or service principal instead.
    """

    kind = "databricks"
    dialect = "databricks"

    def __init__(
        self,
        uri: str,
        *,
        row_cap: int | None = DEFAULT_ROW_CAP,
        timeout_seconds: float | None = DEFAULT_TIMEOUT_SECONDS,
        max_result_bytes: int | None = DEFAULT_MAX_RESULT_BYTES,
        db_role: str | None = None,
        connect_fn: Any = None,
    ):
        if max_result_bytes is not None and max_result_bytes <= 0:
            raise ValueError("max_result_bytes must be positive")
        self.uri = uri
        self.params = parse_databricks_uri(uri)
        raw_role = db_role if db_role is not None else self.params.pop("role", None)
        if isinstance(raw_role, str) and raw_role.strip():
            raise ValueError(
                "--db-role is not supported on Databricks SQL because session-level role switching "
                "is not enforced by the driver; authenticate with a least-privilege Databricks token "
                "or service principal instead."
            )
        self.db_role = None
        self.db_role_enforced = False
        self.row_cap = row_cap
        self.timeout_seconds = timeout_seconds
        self.max_result_bytes = max_result_bytes
        self._connect_fn = connect_fn
        if self._connect_fn is None:
            self._driver = _load_databricks()
        else:
            self._driver = None
        self._lock = threading.Lock()
        self.usage: dict[str, Any] = {
            "queries": 0,
            "bytes_billed": 0,
            "elapsed_seconds": 0.0,
        }

    def _open_connection(self):
        kwargs = dict(self.params)
        if "http_path" not in kwargs and os.environ.get("DATABRICKS_HTTP_PATH"):
            kwargs["http_path"] = os.environ["DATABRICKS_HTTP_PATH"]
        if "access_token" not in kwargs and os.environ.get("DATABRICKS_TOKEN"):
            kwargs["access_token"] = os.environ["DATABRICKS_TOKEN"]
        if (
            "access_token" not in kwargs
            and "auth_type" not in kwargs
            and os.environ.get("DATABRICKS_CLIENT_ID")
            and os.environ.get("DATABRICKS_CLIENT_SECRET")
        ):
            kwargs["auth_type"] = "databricks-oauth"
        if self.timeout_seconds is not None and self.timeout_seconds > 0:
            secs = max(1, int(self.timeout_seconds))
            if self._connect_fn is None:
                kwargs.setdefault("_socket_timeout", float(self.timeout_seconds))
                session_cfg = dict(kwargs.get("session_configuration") or {})
                session_cfg.setdefault("STATEMENT_TIMEOUT", str(secs))
                kwargs["session_configuration"] = session_cfg
        if self._connect_fn is not None:
            return self._connect_fn(**kwargs)
        return self._driver.connect(**kwargs)

    def check(self, sql: str) -> str | None:
        """Validate `sql` using Databricks EXPLAIN without executing it."""
        reason = read_only_violation(sql, dialect="databricks")
        if reason:
            return reason
        conn = None
        cur = None
        try:
            conn = self._open_connection()
            cur = conn.cursor()
            cur.execute(f"EXPLAIN {sql}")
            return None
        except Exception as exc:  # noqa: BLE001
            return f"{type(exc).__name__}: {exc}"
        finally:
            for obj in (cur, conn):
                if obj is not None:
                    try:
                        obj.close()
                    except Exception:  # noqa: BLE001
                        pass

    def execute(self, sql: str) -> ExecResult:
        reason = read_only_violation(sql, dialect="databricks")
        if reason:
            return ExecResult(error=reason)
        started = time.monotonic()
        conn = None
        cur = None
        cancel_lock = threading.Lock()
        finished = False
        timed_out = False
        watchdog = None
        try:
            conn = self._open_connection()
            cur = conn.cursor()
            if self.timeout_seconds is not None and self.timeout_seconds > 0:
                def _cancel_cursor():
                    nonlocal timed_out
                    with cancel_lock:
                        if finished:
                            return
                        timed_out = True
                        cancel_fn = getattr(cur, "cancel", None)
                        if callable(cancel_fn):
                            try:
                                cancel_fn()
                            except Exception:  # noqa: BLE001
                                pass

                watchdog = threading.Timer(self.timeout_seconds, _cancel_cursor)
                watchdog.start()
            cur.execute(sql)
            columns = tuple(col[0] for col in (cur.description or ()))
            bounded = _collect_bounded_positional_rows(
                columns,
                _iter_dbapi_cursor(cur),
                self.row_cap,
                self.max_result_bytes,
            )
            bytes_billed, cost_usd = _cursor_bytes_metadata(cur)
            result = _with_usage_metadata(bounded, bytes_billed, cost_usd)
        except Exception as exc:  # noqa: BLE001
            with cancel_lock:
                was_timed_out = timed_out
                finished = True
            msg = str(exc)
            if was_timed_out or "timeout" in msg.lower() or "canceled" in msg.lower() or isinstance(exc, TimeoutError):
                bound = f"{self.timeout_seconds:g}s" if self.timeout_seconds is not None else "limit"
                return ExecResult(error=f"timeout: exceeded {bound}")
            return ExecResult(error=f"{type(exc).__name__}: {exc}")
        finally:
            with cancel_lock:
                finished = True
            if watchdog is not None:
                watchdog.cancel()
            for obj in (cur, conn):
                if obj is not None:
                    try:
                        obj.close()
                    except Exception:  # noqa: BLE001
                        pass
            with self._lock:
                self.usage["elapsed_seconds"] = round(
                    self.usage["elapsed_seconds"] + (time.monotonic() - started), 3
                )
        with self._lock:
            self.usage["queries"] += 1
            if result.bytes_billed:
                self.usage["bytes_billed"] += result.bytes_billed
        return result
