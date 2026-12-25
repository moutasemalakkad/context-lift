# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Read-only, zero-LLM schema and data-fork discovery (`contextlift xray`).

Scans a database (and optional semantic layers) for concrete places where two
plausible SQL queries disagree on live data:

1. NUMBER STORED AS TEXT   numeric strings sorted or aggregated alphabetically
2. FAN-OUT JOIN            1:N join inflating a parent measure by > 5%
3. ORPHAN JOIN             unmatched FK rows dropped silently by INNER JOIN
4. CASE / DEAD ENUM        mixed-case/whitespace values or dead rule literals
5. CROSS-LAYER CONFLICT    contradictory metric/enum definitions across 2+ layers

Writes Steward-ready `xray/forks.csv` in `review.COLUMN_ORDER` (`source="xray-fork"`,
`gate_status=""`) so discovered traps flow directly through `review --html`,
`review --import-decisions`, `review --out golds.csv`, and `gate`.
"""
from __future__ import annotations

import csv
import hashlib
import io
import math
import pathlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .backends_db import (
    TableInfo,
    describe_tables,
    executor_dialect,
    quote_ident,
    quote_literal,
    quote_table_name,
    schema_text,
)
from .csv_safe import csv_safe_row
from .gate import _numeric_text_order_mismatch, _text_numeric_sorts
from .ingest import redact_pii
from .io_atomic import atomic_write_text
from .review import COLUMN_ORDER
from .steward_review import compute_sql_sha256
from .workspace import redact_uri_secrets

KIND_NUMBER_STORED_AS_TEXT = "NUMBER STORED AS TEXT"
KIND_FAN_OUT_JOIN = "FAN-OUT JOIN"
KIND_ORPHAN_JOIN = "ORPHAN JOIN"
KIND_CASE_DEAD_ENUM = "CASE / DEAD ENUM"
KIND_CROSS_LAYER_CONFLICT = "CROSS-LAYER CONFLICT"

ZERO_FORKS_MESSAGE = "0 forks found by 4 detectors. That is not a clean bill."

_ID_OR_CODE_COL_RE = re.compile(
    r"^(?:id|pk|fk|sku|ssn|zip|zipcode|zip_code|postal|postal_code|phone|tel|fax|year|yr|month|day)$"
    r"|_(?:id|pk|fk|key|code|zip|postal|phone|no|num|number|year|yr)$",
    re.IGNORECASE,
)
_COORD_COL_RE = re.compile(r"^(?:lat|lon|lng|latitude|longitude)$|_(?:lat|lon|lng)$", re.I)
_NUMERIC_TYPE_RE = re.compile(
    r"\b(?:INT|INTEGER|BIGINT|SMALLINT|TINYINT|REAL|FLOAT|DOUBLE|DECIMAL|NUMERIC|HUGEINT|NUMBER)\b",
    re.IGNORECASE,
)
_TEXT_SKIP_COL_RE = re.compile(
    r"(?:^|_)(?:id|pk|key|uuid|guid|email|mail|phone|url|uri|link|path|hash|sha|token|secret|"
    r"password|note|notes|desc|description|comment|body|text|json|xml|date|time|ts|timestamp|"
    r"created|updated|at|name|address|street)$",
    re.IGNORECASE,
)
_CREATE_TABLE_HEAD_RE = re.compile(
    r"""\bCREATE\s+(?:TEMP(?:ORARY)?\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"""
    r"""(?:(?:`([^`]+)`|"([^"]+)"|\[([^\]]+)\]|([A-Za-z_]\w*))\s*\.\s*)?"""
    r"""(?:`([^`]+)`|"([^"]+)"|\[([^\]]+)\]|([A-Za-z_]\w*))\s*\(""",
    re.IGNORECASE,
)
_TABLE_FK_RE = re.compile(
    r"""^(?:CONSTRAINT\s+(?:`[^`]+`|"[^"]+"|\[[^\]]+\]|[A-Za-z_]\w*)\s+)?"""
    r"""FOREIGN\s+KEY\s*\(([^)]+)\)\s+REFERENCES\s+"""
    r"""(?:(?:`[^`]+`|"[^"]+"|\[[^\]]+\]|[A-Za-z_]\w*)\s*\.\s*)?"""
    r"""(?:`([^`]+)`|"([^"]+)"|\[([^\]]+)\]|([A-Za-z_]\w*))"""
    r"""(?:\s*\(([^)]+)\))?""",
    re.IGNORECASE,
)
_INLINE_COL_HEAD_RE = re.compile(
    r"""^(?:`([^`]+)`|"([^"]+)"|\[([^\]]+)\]|([A-Za-z_]\w*))\b""",
)
_INLINE_REFERENCES_RE = re.compile(
    r"""\bREFERENCES\s+(?:(?:`[^`]+`|"[^"]+"|\[[^\]]+\]|[A-Za-z_]\w*)\s*\.\s*)?"""
    r"""(?:`([^`]+)`|"([^"]+)"|\[([^\]]+)\]|([A-Za-z_]\w*))"""
    r"""(?:\s*\(([^)]+)\))?""",
    re.IGNORECASE,
)
_CONSTRAINT_START_WORDS = frozenset({
    "primary", "foreign", "unique", "check", "constraint", "index", "key",
})


@dataclass(frozen=True)
class ForeignKeySpec:
    """One parsed single-column foreign key edge `child_table.child_col -> parent_table.parent_col`."""

    child_table: str
    child_col: str
    parent_table: str
    parent_col: str


@dataclass(frozen=True)
class XrayFork:
    """One live SQL disagreement fork discovered without any LLM call."""

    id: str
    kind: str
    table: str
    column: str
    summary: str
    question: str
    sql_a: str
    sql_b: str
    answer_a: str
    answer_b: str
    severity: float = 1.0
    gold_hits: tuple[str, ...] = ()
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "table": self.table,
            "column": self.column,
            "summary": self.summary,
            "question": self.question,
            "sql_a": self.sql_a,
            "sql_b": self.sql_b,
            "answer_a": self.answer_a,
            "answer_b": self.answer_b,
            "severity": round(self.severity, 4),
            "gold_hits": list(self.gold_hits),
            "detail": self.detail,
        }


@dataclass
class XrayReport:
    """Complete read-only x-ray result across a database and optional layers."""

    db_label: str
    dialect: str
    tables_scanned: int
    columns_scanned: int
    fks_scanned: int
    forks: list[XrayFork] = field(default_factory=list)
    total_forks_found: int = 0
    truncated: bool = False
    detectors_run: int = 4
    golds_checked: int = 0
    notes: list[str] = field(default_factory=list)

    def to_dict(self, out_path: str | None = None) -> dict[str, Any]:
        return {
            "db": redact_uri_secrets(self.db_label),
            "dialect": self.dialect,
            "tables_scanned": self.tables_scanned,
            "columns_scanned": self.columns_scanned,
            "fks_scanned": self.fks_scanned,
            "detectors_run": self.detectors_run,
            "total_forks_found": self.total_forks_found,
            "returned_forks": len(self.forks),
            "truncated": self.truncated,
            "golds_checked": self.golds_checked,
            "out_path": out_path,
            "notes": list(self.notes),
            "forks": [f.to_dict() for f in self.forks],
        }


def _strip_sql_comments(sql: str) -> str:
    """Remove `--` and `/* ... */` comments outside quoted strings/identifiers."""
    out: list[str] = []
    i = 0
    n = len(sql)
    quote: str | None = None
    while i < n:
        ch = sql[i]
        if quote is not None:
            out.append(ch)
            if ch == quote:
                if i + 1 < n and sql[i + 1] == quote:
                    out.append(quote)
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            end = sql.find("\n", i + 2)
            i = n if end < 0 else end
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _find_matching_paren(text: str, open_idx: int) -> int:
    depth = 0
    quote: str | None = None
    i = open_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if quote is not None:
            if ch == quote:
                if i + 1 < n and text[i + 1] == quote:
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _split_top_level_commas(body: str) -> list[str]:
    """Split a CREATE TABLE (...) body strictly on top-level commas."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    quote: str | None = None
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                if i + 1 < n and body[i + 1] == quote:
                    buf.append(quote)
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            buf.append(ch)
        elif ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == "," and depth == 0:
            piece = "".join(buf).strip()
            if piece:
                parts.append(piece)
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _unquote_ident(raw: str) -> str:
    s = (raw or "").strip()
    if len(s) >= 2 and (
        (s[0] == '"' and s[-1] == '"')
        or (s[0] == "`" and s[-1] == "`")
        or (s[0] == "[" and s[-1] == "]")
    ):
        return s[1:-1].strip()
    return s


def parse_foreign_keys_from_ddl(ddl_text: str) -> list[ForeignKeySpec]:
    """Parse single-column foreign keys from `CREATE TABLE (...)` DDL text.

    Splits each table body on top-level commas BEFORE matching inline
    `REFERENCES` clauses so an inline regex can never cross a comma from an
    earlier column into a later column's constraint.
    """
    cleaned = _strip_sql_comments(ddl_text or "")
    found: list[ForeignKeySpec] = []
    seen: set[tuple[str, str, str, str]] = set()

    for m in _CREATE_TABLE_HEAD_RE.finditer(cleaned):
        child_table = (m.group(5) or m.group(6) or m.group(7) or m.group(8) or "").strip()
        if not child_table:
            continue
        open_idx = m.end() - 1
        close_idx = _find_matching_paren(cleaned, open_idx)
        if close_idx <= open_idx:
            continue
        body = cleaned[open_idx + 1 : close_idx]
        for clause in _split_top_level_commas(body):
            item = clause.strip()
            if not item:
                continue
            tm = _TABLE_FK_RE.match(item)
            if tm:
                child_cols = [_unquote_ident(c) for c in tm.group(1).split(",") if c.strip()]
                parent_table = (tm.group(2) or tm.group(3) or tm.group(4) or tm.group(5) or "").strip()
                parent_cols = (
                    [_unquote_ident(c) for c in tm.group(6).split(",") if c.strip()]
                    if tm.group(6)
                    else []
                )
                if len(child_cols) == 1 and parent_table:
                    pcol = parent_cols[0] if len(parent_cols) == 1 else child_cols[0]
                    key = (child_table.lower(), child_cols[0].lower(), parent_table.lower(), pcol.lower())
                    if key not in seen:
                        seen.add(key)
                        found.append(ForeignKeySpec(child_table, child_cols[0], parent_table, pcol))
                continue

            # Inline column constraint: match strictly inside this single comma clause.
            cm = _INLINE_COL_HEAD_RE.match(item)
            if not cm:
                continue
            col_name = (cm.group(1) or cm.group(2) or cm.group(3) or cm.group(4) or "").strip()
            if not col_name or col_name.lower() in _CONSTRAINT_START_WORDS:
                continue
            rest = item[cm.end():]
            rm = _INLINE_REFERENCES_RE.search(rest)
            if not rm:
                continue
            parent_table = (rm.group(1) or rm.group(2) or rm.group(3) or rm.group(4) or "").strip()
            parent_cols = (
                [_unquote_ident(c) for c in rm.group(5).split(",") if c.strip()]
                if rm.group(5)
                else []
            )
            if parent_table:
                pcol = parent_cols[0] if len(parent_cols) == 1 else col_name
                key = (child_table.lower(), col_name.lower(), parent_table.lower(), pcol.lower())
                if key not in seen:
                    seen.add(key)
                    found.append(ForeignKeySpec(child_table, col_name, parent_table, pcol))
    return found


def _duckdb_foreign_keys(executor) -> list[ForeignKeySpec]:
    """Read DuckDB foreign-key constraints when `schema_text()` omits REFERENCES."""
    introspect = getattr(executor, "introspect_foreign_keys", None)
    if callable(introspect):
        rows = introspect()
    else:
        res = executor.execute(
            "SELECT table_name, constraint_text FROM duckdb_constraints() "
            "WHERE constraint_type = 'FOREIGN KEY'"
        )
        rows = list(res.rows) if (res.ok and res.rows) else []
    if not rows:
        return []
    ddl_lines = []
    for row in rows:
        tbl = str(row["table_name"] if isinstance(row, Mapping) else row[0])
        ctext = str(row["constraint_text"] if isinstance(row, Mapping) else row[1])
        safe_tbl = tbl.replace('"', '""')
        ddl_lines.append(f'CREATE TABLE "{safe_tbl}" ({ctext});')
    return parse_foreign_keys_from_ddl("\n".join(ddl_lines))


def _quote_table(table: str, dialect: str | None = None) -> str:
    return quote_table_name(table, dialect)


def _quote_col(col: str, dialect: str | None = None) -> str:
    return quote_ident(col, dialect)


def _quote_lit(val: str, dialect: str | None = None) -> str:
    return quote_literal(val, dialect)


def _safe_alias(raw: str, prefix: str = "", dialect: str | None = None) -> str:
    slug = re.sub(r"[^A-Za-z0-9_]+", "_", str(raw or "")).strip("_") or "val"
    return _quote_col(f"{prefix}{slug}", dialect)


def _first_cell(res) -> Any:
    if not res.ok:
        return None
    rows = getattr(res, "positional_rows", None)
    if rows is None:
        rows = getattr(res, "rows", None) or ()
    if not rows:
        return None
    row = rows[0]
    if isinstance(row, Mapping):
        return next(iter(row.values()), None)
    return row[0] if row else None


def _as_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if math.isnan(num) or math.isinf(num):
        return None
    return num


def _fmt_num(val: Any) -> str:
    num = _as_float(val)
    if num is None:
        return redact_pii(str(val))
    if abs(num - round(num)) < 1e-9:
        return f"{int(round(num)):,}"
    return f"{num:,.2f}"


def _fork_id(kind: str, table: str, column: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", f"{table}_{column}".lower()).strip("_")[:28] or "item"
    digest = hashlib.sha256(f"{kind}|{table}|{column}".encode("utf-8")).hexdigest()[:6]
    return f"xray_{slug}_{digest}"


def _numeric_cast_expr(col_q: str, dialect: str) -> str:
    d = (dialect or "").lower()
    if d == "bigquery":
        return f"SAFE_CAST({col_q} AS FLOAT64)"
    if d in ("duckdb", "snowflake", "databricks"):
        return f"TRY_CAST({col_q} AS DOUBLE)"
    if d == "postgres":
        return f"CAST({col_q} AS DOUBLE PRECISION)"
    return f"CAST({col_q} AS REAL)"


def _detect_number_stored_as_text(
    executor,
    tables: Sequence[TableInfo],
    dialect: str,
    *,
    include_all: bool = False,
) -> list[XrayFork]:
    forks: list[XrayFork] = []
    for tbl in tables:
        tq = _quote_table(tbl.qualified, dialect)
        for col in tbl.columns:
            cname = col.name
            ctype = (col.data_type or "").upper()
            if dialect != "sqlite" and _NUMERIC_TYPE_RE.search(ctype):
                continue
            if not include_all and _ID_OR_CODE_COL_RE.search(cname):
                continue
            cq = _quote_col(cname, dialect)
            probe = executor.execute(
                f"SELECT {cq} FROM {tq} WHERE {cq} IS NOT NULL LIMIT 2000"
            )
            if not probe.ok:
                continue
            raw_rows = getattr(probe, "positional_rows", None)
            if raw_rows is None:
                raw_rows = getattr(probe, "rows", None) or ()
            vals = [
                (next(iter(r.values()), None) if isinstance(r, Mapping) else (r[0] if r else None))
                for r in raw_rows
            ]
            mismatch = _numeric_text_order_mismatch(vals, "ORDER_BY_DESC")
            if mismatch is None:
                continue
            kind_dir, alpha_s, num_s = mismatch
            fn = "MIN" if kind_dir == "min" else "MAX"
            word = "minimum" if fn == "MIN" else "maximum"
            superlative = "lowest" if fn == "MIN" else "highest"
            alias_ident = re.sub(r"[^A-Za-z0-9_]+", "_", cname).strip("_") or f"{word}_val"
            sql_a = (
                f"SELECT {fn}({cq}) AS {_quote_col(alias_ident, dialect)} FROM {tq} "
                f"WHERE {cq} IS NOT NULL AND TRIM({cq}) != ''"
            )
            sql_b = (
                f"SELECT {fn}({_numeric_cast_expr(cq, dialect)}) AS {_quote_col(alias_ident, dialect)} FROM {tq} "
                f"WHERE {cq} IS NOT NULL AND TRIM({cq}) != ''"
            )
            res_a = executor.execute(sql_a)
            res_b = executor.execute(sql_b)
            ans_a = _first_cell(res_a) if res_a.ok else alpha_s
            ans_b = _first_cell(res_b) if res_b.ok else num_s
            fa = _as_float(ans_a)
            fb = _as_float(ans_b)
            if fa is not None and fb is not None and abs(fa - fb) < 1e-9:
                continue
            ans_a_str = redact_pii(str(ans_a if ans_a is not None else alpha_s))
            ans_b_str = _fmt_num(ans_b if ans_b is not None else num_s)

            # Rank true measures above lat/lon coordinates and IDs.
            is_coord = bool(_COORD_COL_RE.search(cname))
            is_id = bool(_ID_OR_CODE_COL_RE.search(cname))
            ratio = (abs(fb) / max(abs(fa), 1.0)) if (fa is not None and fb is not None) else 1.5
            severity = 100.0 + min(ratio * 10.0, 50.0)
            if is_coord:
                severity -= 60.0
            if is_id:
                severity -= 80.0

            summary = (
                f"{tbl.name}.{cname} is stored as text: {fn}({cname}) returns "
                f"'{ans_a_str}' alphabetically vs {ans_b_str} numerically"
            )
            question = f"What is the {superlative} numeric {cname} in {tbl.name}?"
            forks.append(XrayFork(
                id=_fork_id(KIND_NUMBER_STORED_AS_TEXT, tbl.name, cname),
                kind=KIND_NUMBER_STORED_AS_TEXT,
                table=tbl.name,
                column=cname,
                summary=summary,
                question=question,
                sql_a=sql_a,
                sql_b=sql_b,
                answer_a=f"'{ans_a_str}'",
                answer_b=ans_b_str,
                severity=severity,
                detail=f"text {word} '{ans_a_str}' vs numeric {word} '{num_s}'",
            ))
    return forks


def _is_numeric_measure_column(
    executor, tbl: TableInfo, col_name: str, col_type: str, dialect: str | None = None
) -> bool:
    if _ID_OR_CODE_COL_RE.search(col_name) or _COORD_COL_RE.search(col_name):
        return False
    if _NUMERIC_TYPE_RE.search(col_type or ""):
        return True
    if not (col_type or "").strip():
        probe = executor.execute(
            f"SELECT {_quote_col(col_name, dialect)} FROM {_quote_table(tbl.qualified, dialect)} "
            f"WHERE {_quote_col(col_name, dialect)} IS NOT NULL LIMIT 20"
        )
        if probe.ok and probe.rows:
            vals = [
                (next(iter(r.values()), None) if isinstance(r, Mapping) else r[0])
                for r in probe.rows
            ]
            nums = sum(1 for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool))
            return nums > 0 and nums * 2 >= len(vals)
    return False


def _detect_fan_out_joins(
    executor,
    tables_by_lower: dict[str, TableInfo],
    fks: Sequence[ForeignKeySpec],
    dialect: str | None = None,
) -> list[XrayFork]:
    # Group FK edges by (parent_lower, child_lower) so multiple FKs/measures fold cleanly.
    by_pair: dict[tuple[str, str], list[tuple[ForeignKeySpec, str, float, float, float]]] = {}

    for fk in fks:
        parent_info = tables_by_lower.get(fk.parent_table.lower())
        child_info = tables_by_lower.get(fk.child_table.lower())
        if parent_info is None or child_info is None:
            continue
        p_cols = {c.name.lower(): c for c in parent_info.columns}
        c_cols = {c.name.lower(): c for c in child_info.columns}
        pcol = p_cols.get(fk.parent_col.lower())
        ccol = c_cols.get(fk.child_col.lower())
        if pcol is None or ccol is None:
            continue

        pq = _quote_table(parent_info.qualified, dialect)
        cq = _quote_table(child_info.qualified, dialect)
        pcol_q = _quote_col(pcol.name, dialect)
        ccol_q = _quote_col(ccol.name, dialect)

        fan_probe = executor.execute(
            f"SELECT COUNT(*) AS joined_rows, COUNT(DISTINCT p.{pcol_q}) AS distinct_parents "
            f"FROM {pq} AS p INNER JOIN {cq} AS c ON p.{pcol_q} = c.{ccol_q}"
        )
        if not fan_probe.ok or not fan_probe.rows:
            continue
        first = fan_probe.rows[0]
        if isinstance(first, Mapping):
            joined_rows = int(first.get("joined_rows") or 0)
            distinct_parents = int(first.get("distinct_parents") or 0)
        else:
            joined_rows = int(first[0] or 0)
            distinct_parents = int(first[1] or 0)
        if joined_rows <= distinct_parents or distinct_parents == 0:
            continue

        for col in parent_info.columns:
            if col.name.lower() == pcol.name.lower():
                continue
            if not _is_numeric_measure_column(executor, parent_info, col.name, col.data_type, dialect):
                continue
            mq = _quote_col(col.name, dialect)
            r_true = executor.execute(f"SELECT SUM(p.{mq}) AS total_val FROM {pq} AS p")
            r_fan = executor.execute(
                f"SELECT SUM(p.{mq}) AS total_val "
                f"FROM {pq} AS p INNER JOIN {cq} AS c ON p.{pcol_q} = c.{ccol_q}"
            )
            num_a = _as_float(_first_cell(r_true))
            num_b = _as_float(_first_cell(r_fan))
            if num_a is None or num_b is None or abs(num_a) == 0.0:
                continue
            # Require strict > 5% inflation (never inner-join shrinkage).
            if abs(num_b) > abs(num_a) * 1.05:
                ratio = abs(num_b) / abs(num_a)
                pair_key = (parent_info.name.lower(), child_info.name.lower())
                by_pair.setdefault(pair_key, []).append(
                    (
                        ForeignKeySpec(child_info.name, ccol.name, parent_info.name, pcol.name),
                        col.name,
                        num_a,
                        num_b,
                        ratio,
                    )
                )

    forks: list[XrayFork] = []
    for (_pl, _cl), hits in sorted(by_pair.items()):
        # Fold multiple inflated measures per (parent, child) pair into one fork.
        hits_sorted = sorted(hits, key=lambda h: (-h[4], h[1].lower()))
        fk, primary_col, num_a, num_b, ratio = hits_sorted[0]
        other_cols = list(dict.fromkeys(h[1] for h in hits_sorted[1:] if h[1] != primary_col))
        parent_info = tables_by_lower[fk.parent_table.lower()]
        child_info = tables_by_lower[fk.child_table.lower()]
        pq = _quote_table(parent_info.qualified, dialect)
        cq = _quote_table(child_info.qualified, dialect)
        pcol_q = _quote_col(fk.parent_col, dialect)
        ccol_q = _quote_col(fk.child_col, dialect)
        mq = _quote_col(primary_col, dialect)
        total_alias = _safe_alias(primary_col, prefix="total_", dialect=dialect)

        sql_a = (
            f"SELECT SUM(p.{mq}) AS {total_alias} "
            f"FROM {pq} AS p INNER JOIN {cq} AS c ON p.{pcol_q} = c.{ccol_q}"
        )
        sql_b = f"SELECT SUM(p.{mq}) AS {total_alias} FROM {pq} AS p"
        folded_note = f" (also inflates: {', '.join(other_cols)})" if other_cols else ""
        summary = (
            f"joining {fk.parent_table} to {fk.child_table} inflates SUM({primary_col}) "
            f"from {_fmt_num(num_a)} to {_fmt_num(num_b)} ({ratio:.2f}x){folded_note}"
        )
        question = (
            f"What is the total {primary_col} in {fk.parent_table} "
            f"(without double-counting rows when joined to {fk.child_table})?"
        )
        forks.append(XrayFork(
            id=_fork_id(KIND_FAN_OUT_JOIN, f"{fk.parent_table}__{fk.child_table}", primary_col),
            kind=KIND_FAN_OUT_JOIN,
            table=f"{fk.parent_table} -> {fk.child_table}",
            column=primary_col,
            summary=summary,
            question=question,
            sql_a=sql_a,
            sql_b=sql_b,
            answer_a=_fmt_num(num_b),
            answer_b=_fmt_num(num_a),
            severity=90.0 + min(ratio * 5.0, 40.0),
            detail=(
                f"{ratio:.2f}x inflation via {fk.child_table}.{fk.child_col} = "
                f"{fk.parent_table}.{fk.parent_col}{folded_note}"
            ),
        ))
    return forks


def _detect_orphan_joins(
    executor,
    tables_by_lower: dict[str, TableInfo],
    fks: Sequence[ForeignKeySpec],
    dialect: str | None = None,
) -> list[XrayFork]:
    forks: list[XrayFork] = []
    seen_edges: set[tuple[str, str, str, str]] = set()

    for fk in fks:
        parent_info = tables_by_lower.get(fk.parent_table.lower())
        child_info = tables_by_lower.get(fk.child_table.lower())
        if parent_info is None or child_info is None:
            continue
        p_cols = {c.name.lower(): c for c in parent_info.columns}
        c_cols = {c.name.lower(): c for c in child_info.columns}
        pcol = p_cols.get(fk.parent_col.lower())
        ccol = c_cols.get(fk.child_col.lower())
        if pcol is None or ccol is None:
            continue

        edge_key = (child_info.name.lower(), ccol.name.lower(), parent_info.name.lower(), pcol.name.lower())
        if edge_key in seen_edges:
            continue
        seen_edges.add(edge_key)

        pq = _quote_table(parent_info.qualified, dialect)
        cq = _quote_table(child_info.qualified, dialect)
        pcol_q = _quote_col(pcol.name, dialect)
        ccol_q = _quote_col(ccol.name, dialect)

        probe = executor.execute(
            f"SELECT COUNT(*) AS total_rows, "
            f"SUM(CASE WHEN p.{pcol_q} IS NULL THEN 1 ELSE 0 END) AS orphan_rows "
            f"FROM {cq} AS c LEFT JOIN {pq} AS p ON c.{ccol_q} = p.{pcol_q}"
        )
        if not probe.ok or not probe.rows:
            continue
        first = probe.rows[0]
        if isinstance(first, Mapping):
            total_rows = int(first.get("total_rows") or 0)
            orphan_rows = int(first.get("orphan_rows") or 0)
        else:
            total_rows = int(first[0] or 0)
            orphan_rows = int(first[1] or 0)
        if orphan_rows <= 0 or total_rows <= orphan_rows:
            continue
        matched_rows = total_rows - orphan_rows
        pct = (orphan_rows / total_rows) * 100.0

        sql_a = (
            f"SELECT COUNT(*) AS row_count FROM {cq} AS c "
            f"INNER JOIN {pq} AS p ON c.{ccol_q} = p.{pcol_q}"
        )
        sql_b = (
            f"SELECT COUNT(*) AS row_count FROM {cq} AS c "
            f"LEFT JOIN {pq} AS p ON c.{ccol_q} = p.{pcol_q}"
        )
        summary = (
            f"{child_info.name}.{ccol.name} -> {parent_info.name}.{pcol.name} has "
            f"{orphan_rows:,} unmatched row(s) ({pct:.1f}%): INNER JOIN returns "
            f"{matched_rows:,} vs LEFT JOIN {total_rows:,}"
        )
        question = (
            f"How many total {child_info.name} rows exist, including rows without "
            f"a matching {parent_info.name} record?"
        )
        forks.append(XrayFork(
            id=_fork_id(KIND_ORPHAN_JOIN, f"{child_info.name}__{parent_info.name}", ccol.name),
            kind=KIND_ORPHAN_JOIN,
            table=f"{child_info.name} -> {parent_info.name}",
            column=ccol.name,
            summary=summary,
            question=question,
            sql_a=sql_a,
            sql_b=sql_b,
            answer_a=f"{matched_rows:,}",
            answer_b=f"{total_rows:,}",
            severity=75.0 + min(pct, 30.0),
            detail=f"{orphan_rows:,} of {total_rows:,} child rows unmatched ({pct:.1f}%)",
        ))
    return forks


def _detect_case_and_dead_enums(
    executor,
    tables: Sequence[TableInfo],
    dialect: str,
    *,
    spec=None,
    layers: Sequence[tuple[str, object]] = (),
) -> tuple[list[XrayFork], list[XrayFork]]:
    """Detect mixed-case/whitespace live enum variants, dead rule literals, and
    optional cross-layer conflicts (when 2+ semantic layers are supplied)."""
    enum_forks: list[XrayFork] = []
    conflict_forks: list[XrayFork] = []

    # 1. Live mixed-case or trailing/leading whitespace variants in low-cardinality text columns.
    for tbl in tables:
        tq = _quote_table(tbl.qualified, dialect)
        for col in tbl.columns:
            cname = col.name
            ctype = (col.data_type or "").upper()
            if _NUMERIC_TYPE_RE.search(ctype) or _TEXT_SKIP_COL_RE.search(cname):
                continue
            cq = _quote_col(cname, dialect)
            probe = executor.execute(
                f"SELECT {cq} AS val, COUNT(*) AS cnt FROM {tq} "
                f"WHERE {cq} IS NOT NULL AND TRIM({cq}) != '' "
                f"GROUP BY {cq} ORDER BY cnt DESC LIMIT 61"
            )
            if not probe.ok or not probe.rows:
                continue
            if len(probe.rows) < 2 or len(probe.rows) > 55:
                continue
            groups: dict[str, list[tuple[str, int]]] = {}
            all_str = True
            for r in probe.rows:
                raw_v = r["val"] if isinstance(r, Mapping) else r[0]
                cnt = int((r["cnt"] if isinstance(r, Mapping) else r[1]) or 0)
                if not isinstance(raw_v, str):
                    all_str = False
                    break
                norm = raw_v.strip().lower()
                if not norm:
                    continue
                groups.setdefault(norm, []).append((raw_v, cnt))
            if not all_str:
                continue

            variants = [
                (norm, sorted(entries, key=lambda e: (-e[1], e[0])))
                for norm, entries in groups.items()
                if len(entries) >= 2
            ]
            if not variants:
                continue
            variants.sort(key=lambda item: -sum(c for _, c in item[1]))
            norm_key, entries = variants[0]
            dom_raw, dom_cnt = entries[0]
            total_cnt = sum(c for _, c in entries)
            shown_variants = ", ".join(
                f"{redact_pii(repr(raw))} ({cnt})" for raw, cnt in entries[:4]
            )
            sql_a = f"SELECT COUNT(*) AS row_count FROM {tq} WHERE {cq} = {_quote_lit(dom_raw, dialect)}"
            sql_b = (
                f"SELECT COUNT(*) AS row_count FROM {tq} "
                f"WHERE LOWER(TRIM({cq})) = {_quote_lit(norm_key, dialect)}"
            )
            summary = (
                f"{tbl.name}.{cname} mixes casing or whitespace ({shown_variants}): "
                f"exact match returns {dom_cnt:,} vs normalized {total_cnt:,}"
            )
            question = (
                f"How many {tbl.name} rows have {cname} equal to '{redact_pii(norm_key)}' "
                f"(case-insensitive and trimmed)?"
            )
            enum_forks.append(XrayFork(
                id=_fork_id(KIND_CASE_DEAD_ENUM, tbl.name, cname),
                kind=KIND_CASE_DEAD_ENUM,
                table=tbl.name,
                column=cname,
                summary=summary,
                question=question,
                sql_a=sql_a,
                sql_b=sql_b,
                answer_a=f"{dom_cnt:,}",
                answer_b=f"{total_cnt:,}",
                severity=82.0 + min((total_cnt - dom_cnt) / max(total_cnt, 1) * 20.0, 20.0),
                detail=shown_variants,
            ))

    # 2. Dead enum literals and cross-layer conflicts from supplied spec / semantic layers.
    total_layers = (1 if spec is not None else 0) + len(layers)
    if total_layers > 0:
        from .lint import lint_cross_layer, lint_with_db

        if layers:
            lint_rep = lint_cross_layer(list(layers), spec=spec, executor=executor)
        else:
            lint_rep = lint_with_db(spec, executor=executor)

        tables_by_lower = {t.name.lower(): t for t in tables}
        for finding in lint_rep.findings:
            if finding.check == "invalid enum literal":
                m_lit = re.search(r"literal\s+'([^']+)'\s+for\s+(?:column\s+)?[`'\"]?([\w.]+)[`'\"]?", finding.detail, re.I)
                m_live = re.search(r"(?:live\s+values?\s*(?:include|:)\s*|did\s+you\s+mean\s+)'([^']+)'", finding.detail, re.I)
                col_ref = m_lit.group(2) if m_lit else finding.where
                bad_lit = m_lit.group(1) if m_lit else ""
                live_lit = m_live.group(1) if m_live else ""
                tbl_part, col_part = (col_ref.rsplit(".", 1) if "." in col_ref else ("", col_ref))
                tinfo = tables_by_lower.get(tbl_part.lower()) if tbl_part else None
                if tinfo is None and col_part:
                    for t in tables:
                        if any(c.name.lower() == col_part.lower() for c in t.columns):
                            tinfo = t
                            break
                if tinfo is not None and bad_lit:
                    actual_col = next(
                        (c.name for c in tinfo.columns if c.name.lower() == col_part.lower()),
                        col_part,
                    )
                    tq = _quote_table(tinfo.qualified, dialect)
                    cq = _quote_col(actual_col, dialect)
                    if not live_lit:
                        top_live = executor.execute(
                            f"SELECT {cq} AS v, COUNT(*) AS cnt FROM {tq} "
                            f"WHERE LOWER(TRIM({cq})) = LOWER({_quote_lit(bad_lit, dialect)}) "
                            f"GROUP BY {cq} ORDER BY cnt DESC LIMIT 1"
                        )
                        if top_live.ok and top_live.rows:
                            live_lit = str(
                                top_live.rows[0]["v"]
                                if isinstance(top_live.rows[0], Mapping)
                                else top_live.rows[0][0]
                            )
                        else:
                            any_live = executor.execute(
                                f"SELECT {cq} AS v, COUNT(*) AS cnt FROM {tq} "
                                f"WHERE {cq} IS NOT NULL AND TRIM({cq}) != '' "
                                f"GROUP BY {cq} ORDER BY cnt DESC LIMIT 1"
                            )
                            if any_live.ok and any_live.rows:
                                live_lit = str(
                                    any_live.rows[0]["v"]
                                    if isinstance(any_live.rows[0], Mapping)
                                    else any_live.rows[0][0]
                                )
                    sql_a = f"SELECT COUNT(*) AS row_count FROM {tq} WHERE {cq} = {_quote_lit(bad_lit, dialect)}"
                    sql_b = (
                        f"SELECT COUNT(*) AS row_count FROM {tq} WHERE {cq} = {_quote_lit(live_lit, dialect)}"
                        if live_lit
                        else f"SELECT COUNT(*) AS row_count FROM {tq} WHERE {cq} IS NOT NULL"
                    )
                    ans_a = _fmt_num(_first_cell(executor.execute(sql_a)) or 0)
                    ans_b = _fmt_num(_first_cell(executor.execute(sql_b)) or 0)
                    enum_forks.append(XrayFork(
                        id=_fork_id(KIND_CASE_DEAD_ENUM, tinfo.name, f"{actual_col}_{bad_lit}"),
                        kind=KIND_CASE_DEAD_ENUM,
                        table=tinfo.name,
                        column=actual_col,
                        summary=(
                            f"rule literal '{redact_pii(bad_lit)}' on {tinfo.name}.{actual_col} "
                            f"matches {ans_a} rows; live value '{redact_pii(live_lit)}' matches {ans_b}"
                        ),
                        question=(
                            f"How many {tinfo.name} rows match live {actual_col} = "
                            f"'{redact_pii(live_lit or bad_lit)}'?"
                        ),
                        sql_a=sql_a,
                        sql_b=sql_b,
                        answer_a=ans_a,
                        answer_b=ans_b,
                        severity=95.0,
                        detail=redact_pii(finding.detail),
                    ))
            elif total_layers >= 2 and finding.check in (
                "cross-layer metric conflict",
                "cross-layer enum conflict",
            ):
                # Keep a deterministic read-only placeholder SQL only if no executable SQL exists.
                fallback_sql = (
                    f"SELECT COUNT(*) AS row_count FROM {_quote_table(tables[0].qualified, dialect)}"
                    if tables
                    else "SELECT 1 AS check_val"
                )
                conflict_forks.append(XrayFork(
                    id=_fork_id(KIND_CROSS_LAYER_CONFLICT, finding.where, finding.check),
                    kind=KIND_CROSS_LAYER_CONFLICT,
                    table=finding.where,
                    column=finding.check,
                    summary=redact_pii(finding.detail),
                    question=f"Which semantic layer definition is authoritative for {finding.where}?",
                    sql_a=fallback_sql,
                    sql_b=fallback_sql,
                    answer_a="layer A",
                    answer_b="layer B",
                    severity=98.0,
                    detail=redact_pii(finding.detail),
                ))

    return enum_forks, conflict_forks


def _load_golds_for_audit(path: str | pathlib.Path) -> list[tuple[str, str, str]]:
    p = pathlib.Path(path)
    if p.suffix.lower() == ".json":
        import json

        raw = json.loads(p.read_text(encoding="utf-8"))
        out: list[tuple[str, str, str]] = []
        if isinstance(raw, list):
            for idx, item in enumerate(raw):
                if isinstance(item, dict):
                    gid = str(item.get("id") or f"q{idx}")
                    q = str(item.get("question") or "")
                    sql = str(item.get("gold_sql") or item.get("query") or "")
                    if sql:
                        out.append((gid, q, sql))
        return out
    with p.open(newline="", encoding="utf-8") as handle:
        return [
            (
                str(row.get("id") or f"row_{idx}"),
                str(row.get("question") or ""),
                str(row.get("gold_sql") or row.get("sql") or ""),
            )
            for idx, row in enumerate(csv.DictReader(handle))
            if (row.get("gold_sql") or row.get("sql") or "").strip()
        ]


def _match_gold_hits(
    forks: list[XrayFork],
    golds: Sequence[tuple[str, str, str]],
    executor,
) -> list[XrayFork]:
    if not golds:
        return forks
    text_sort_hits_by_col: dict[str, list[str]] = {}
    for gid, _q, sql in golds:
        for hit_text in _text_numeric_sorts(sql, executor):
            col_head = hit_text.split("(", 1)[0].strip().lower()
            text_sort_hits_by_col.setdefault(col_head, []).append(gid)

    updated: list[XrayFork] = []
    for fork in forks:
        hits: list[str] = []
        if fork.kind == KIND_NUMBER_STORED_AS_TEXT:
            hits = list(text_sort_hits_by_col.get(fork.column.lower(), []))
        elif fork.kind in (KIND_FAN_OUT_JOIN, KIND_ORPHAN_JOIN) and " -> " in fork.table:
            left_t, right_t = [p.strip().lower() for p in fork.table.split(" -> ", 1)]
            p_left = re.compile(rf"\b{re.escape(left_t)}\b", re.I)
            p_right = re.compile(rf"\b{re.escape(right_t)}\b", re.I)
            for gid, _q, sql in golds:
                if p_left.search(sql) and p_right.search(sql):
                    hits.append(gid)
        elif fork.kind == KIND_CASE_DEAD_ENUM:
            p_tbl = re.compile(rf"\b{re.escape(fork.table)}\b", re.I)
            p_col = re.compile(rf"\b{re.escape(fork.column)}\b", re.I)
            for gid, _q, sql in golds:
                if p_tbl.search(sql) and p_col.search(sql):
                    hits.append(gid)
        elif fork.kind == KIND_CROSS_LAYER_CONFLICT:
            term = fork.table.split("(", 1)[0].strip().lower()
            for gid, q, sql in golds:
                if term and (term in q.lower() or term in sql.lower()):
                    hits.append(gid)

        deduped = tuple(dict.fromkeys(hits))
        updated.append(
            XrayFork(
                id=fork.id,
                kind=fork.kind,
                table=fork.table,
                column=fork.column,
                summary=fork.summary,
                question=fork.question,
                sql_a=fork.sql_a,
                sql_b=fork.sql_b,
                answer_a=fork.answer_a,
                answer_b=fork.answer_b,
                severity=fork.severity,
                gold_hits=deduped,
                detail=fork.detail,
            )
        )
    return updated


def run_xray(
    executor,
    *,
    db_label: str = "",
    spec=None,
    layers: Sequence[tuple[str, object]] = (),
    golds_path: str | pathlib.Path | None = None,
    include_all: bool = False,
    limit: int = 10,
) -> XrayReport:
    """Run all read-only, zero-LLM fork detectors over `executor`."""
    dialect = executor_dialect(executor)
    tables = describe_tables(executor)
    tables_by_lower = {t.name.lower(): t for t in tables}
    columns_scanned = sum(len(t.columns) for t in tables)

    ddl = ""
    try:
        ddl = schema_text(executor)
    except (NotImplementedError, RuntimeError):
        ddl = ""
    fks = parse_foreign_keys_from_ddl(ddl)
    if not fks and dialect == "duckdb":
        fks = _duckdb_foreign_keys(executor)

    total_layers = (1 if spec is not None else 0) + len(layers)
    detectors_run = 5 if total_layers >= 2 else 4

    all_forks: list[XrayFork] = []
    all_forks.extend(
        _detect_number_stored_as_text(executor, tables, dialect, include_all=include_all)
    )
    all_forks.extend(_detect_fan_out_joins(executor, tables_by_lower, fks, dialect=dialect))
    all_forks.extend(_detect_orphan_joins(executor, tables_by_lower, fks, dialect=dialect))
    enum_forks, conflict_forks = _detect_case_and_dead_enums(
        executor, tables, dialect, spec=spec, layers=layers
    )
    all_forks.extend(enum_forks)
    all_forks.extend(conflict_forks)

    golds_checked = 0
    if golds_path is not None:
        golds = _load_golds_for_audit(golds_path)
        golds_checked = len(golds)
        all_forks = _match_gold_hits(all_forks, golds, executor)

    all_forks.sort(key=lambda f: (-len(f.gold_hits), -f.severity, f.kind, f.table, f.column))
    total_found = len(all_forks)
    if include_all or limit <= 0:
        kept = all_forks
        truncated = False
    else:
        kept = all_forks[:limit]
        truncated = total_found > limit

    return XrayReport(
        db_label=redact_uri_secrets(db_label),
        dialect=dialect,
        tables_scanned=len(tables),
        columns_scanned=columns_scanned,
        fks_scanned=len(fks),
        forks=kept,
        total_forks_found=total_found,
        truncated=truncated,
        detectors_run=detectors_run,
        golds_checked=golds_checked,
    )


def write_forks_csv(forks: Sequence[XrayFork], out_path: str | pathlib.Path) -> pathlib.Path:
    """Write discovered forks in exact `review.COLUMN_ORDER` so they flow straight
    through `review --html`, `--import-decisions`, `review --out golds.csv`, and `gate`."""
    target = pathlib.Path(out_path)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(COLUMN_ORDER), lineterminator="\n")
    writer.writeheader()
    for fork in forks:
        row = {col: "" for col in COLUMN_ORDER}
        row["id"] = fork.id
        row["question"] = fork.question
        row["gold_sql"] = fork.sql_b
        row["gate_status"] = ""
        row["gate_detail"] = f"{fork.kind}: {fork.summary}"
        row["table"] = fork.table
        row["times_seen"] = str(len(fork.gold_hits)) if fork.gold_hits else ""
        row["source"] = "xray-fork"
        row["sql_sha256"] = compute_sql_sha256(fork.sql_b)
        writer.writerow(csv_safe_row(row, skip_columns=("gold_sql",)))
    atomic_write_text(target, buf.getvalue(), encoding="utf-8")
    return target


def format_xray_report(report: XrayReport, *, out_path: str | None = None) -> str:
    """Render a crisp, read-only terminal summary of discovered SQL forks."""
    safe_db = redact_uri_secrets(report.db_label)
    lines = [
        f"xray: {safe_db} ({report.dialect}; {report.tables_scanned} table(s), "
        f"{report.columns_scanned} column(s), {report.fks_scanned} FK(s); 0 LLM calls)"
    ]
    if not report.forks:
        lines.append(f"  {ZERO_FORKS_MESSAGE}")
        return "\n".join(lines)

    for idx, fork in enumerate(report.forks, start=1):
        hit_note = (
            f"  [hits {len(fork.gold_hits)} gold(s): {', '.join(fork.gold_hits[:5])}]"
            if fork.gold_hits
            else ""
        )
        lines.append(f"  {idx}. [{fork.kind}] {fork.table} ({fork.column}){hit_note}")
        lines.append(f"     {fork.summary}")
        lines.append(f"     trap answer: {fork.answer_a}  |  clean answer: {fork.answer_b}")
    if report.truncated:
        lines.append(
            f"  showing {len(report.forks)} of {report.total_forks_found} fork(s); "
            "pass --all to inspect every fork"
        )
    if out_path:
        lines.append(f"\nwrote {out_path} ({len(report.forks)} fork(s), source=xray-fork)")
        lines.append(
            f"next: contextlift review --sheet {out_path} --html --db {safe_db}"
        )
    return "\n".join(lines)
