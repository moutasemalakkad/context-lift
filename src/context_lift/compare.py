# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Execution / denotation comparison between two SQL result sets.

This is the Spider/BIRD "execution accuracy" metric: rather than comparing
SQL text, run both the predicted and the gold query and compare the rows
they return. Two queries are equivalent if they denote the same answer,
however differently they are written.

Algorithm adapted from `taoyds/test-suite-sql-eval` (Zhong, Yu, Klein,
"Semantic Evaluation for Text-to-SQL with Distilled Test Suites", EMNLP 2020,
https://aclanthology.org/2020.emnlp-main.29/), hardened for production
SQLite, DuckDB, and BigQuery evaluation:

- Full result-set compare, never a first-N-rows sample.
- Type-preserving canonicalization: strings never coerce to numbers or
  booleans, arbitrary-precision integers (INT64 > 2^53, HUGEINT) compare
  exactly without IEEE-754 float loss, floats and decimals use configurable
  relative/absolute tolerance without collapsing small non-zero numbers to 0,
  BLOB bytes preserve exact byte values, TIMESTAMPTZ normalizes to UTC
  ISO-8601, and nested STRUCT/ARRAY values canonicalize recursively.
- Positional row support alongside legacy list[dict] rows so duplicate column
  names (`SELECT a, a` or `SELECT x AS id, y AS id`) are never silently
  dropped by dict key overwrites.
- Outermost-only SQL clause scanning for `ORDER BY` and `LIMIT`: clauses
  inside comments, string literals, CTEs, subqueries, `OVER (...)`,
  `STRING_AGG(... ORDER BY ...)`, `ARRAY_AGG(... ORDER BY ...)`, and
  `QUALIFY` window specs do not force positional row comparison.
- Tie-aware `ORDER BY` comparison: rows sharing identical projected sort-key
  values compare as multisets within each tie group while genuinely
  out-of-order rows are rejected.
- Fast symmetry-breaking column matching: an O(rows * cols) identity-order
  fast path runs first, and column-vector equivalence classes with bipartite
  matching and incremental row-signature pruning eliminate combinatorial
  explosion on wide tables with identical or all-NULL columns.
"""
from __future__ import annotations

import bisect
import json
import math
from collections import Counter, defaultdict, deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta, timezone
from decimal import Decimal, localcontext
from typing import Any

# Sentinels so NULL / NaN can sort and hash alongside canonical cell strings.
# Type-tagged prefixes (\x00...) guarantee disjoint domains across SQL types.
_NULL_SENTINEL = "\x00NULL"
_NAN_SENTINEL = "\x00NaN"

# Default numeric tolerance for approximate IEEE-754 floating-point cells.
# Exact int-to-int, Decimal-to-Decimal, and int-to-Decimal comparisons stay
# exact so distinct integer IDs (>100,000) and currency cent differences
# (e.g. Decimal("250000.01") vs Decimal("250000.02")) never falsely match.
# Tolerance applies only when an IEEE-754 float operand is involved, so
# 4-decimal aggregate jitter (3.333341 vs 3.333344) matches while wider
# differences (3.33331 vs 3.33339) mismatch and tiny non-zero values
# (e.g. 0.00004) never collapse to 0.
DEFAULT_REL_TOL = 1e-5
DEFAULT_ABS_TOL = 1e-12

# Largest exact consecutive integer representable in IEEE-754 float64.
_FLOAT_EXACT_INT_LIMIT = 1 << 53


@dataclass(frozen=True)
class ResultSet:
    """Positional query result preserving duplicate column names and order.

    Callers may pass a ResultSet (or any object exposing `.positional_rows`
    and optional `.columns`), a sequence of positional row tuples/lists, or a
    legacy sequence of row dicts directly to `compare()`.
    """

    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]

    @property
    def positional_rows(self) -> tuple[tuple[Any, ...], ...]:
        return self.rows


# ---------------------------------------------------------------------------
# Type-preserving canonical normalization (DE-03, DE-12, DE-13)
# ---------------------------------------------------------------------------

def _is_exact_integer_decimal(d: Decimal) -> bool:
    """True if finite Decimal `d` has no non-zero fractional digits and fits
    comfortably inside Python's integer string conversion ceiling.

    Inspects `d.as_tuple()` directly so precision is never truncated by the
    thread's default 28-digit Decimal context (important for 39-digit HUGEINT
    and 76-digit BigQuery BIGNUMERIC). Extreme scientific exponents (e.g.
    `Decimal('1E+5000')`) remain `DEC` so we never allocate giant zero strings
    or exceed Python's `int` string-digit limit.
    """
    if d.is_nan() or d.is_infinite():
        return False
    _, digits, exp = d.as_tuple()
    if not digits or all(dig == 0 for dig in digits):
        return True
    if not isinstance(exp, int):
        return False
    if exp >= 0:
        return len(digits) + exp <= 1000
    need = -exp
    if need > len(digits):
        return False
    return all(dig == 0 for dig in digits[len(digits) - need:])


def _decimal_to_int(d: Decimal) -> int:
    """Exact integer value of an integral Decimal, without context rounding."""
    sign, digits, exp = d.as_tuple()
    if not digits or all(dig == 0 for dig in digits):
        return 0
    assert isinstance(exp, int)
    if exp >= 0:
        text = "".join(str(dig) for dig in digits) + ("0" * exp)
    else:
        text = "".join(str(dig) for dig in digits[:len(digits) + exp]) or "0"
    val = int(text)
    return -val if sign else val


def _format_decimal(d: Decimal) -> str:
    """Canonical string for a Decimal, independent of decimal context prec."""
    if d.is_nan():
        return _NAN_SENTINEL
    if d.is_infinite():
        return "-inf" if d.is_signed() else "inf"
    sign, digits, exp = d.as_tuple()
    if not digits or all(dig == 0 for dig in digits):
        return "0"
    assert isinstance(exp, int)
    end = len(digits)
    while end > 1 and digits[end - 1] == 0:
        end -= 1
        exp += 1
    start = 0
    while start < end - 1 and digits[start] == 0:
        start += 1
    sig = "".join(str(dig) for dig in digits[start:end])
    prefix = "-" if sign else ""
    if exp >= 0:
        if len(sig) + exp <= 100:
            return prefix + sig + ("0" * exp)
        adj = len(sig) - 1 + exp
        mant = sig if len(sig) == 1 else f"{sig[0]}.{sig[1:]}"
        return f"{prefix}{mant}e+{adj}"
    adj = len(sig) - 1 + exp
    if -6 <= adj <= 15:
        if adj >= 0:
            split = len(sig) + exp
            return f"{prefix}{sig[:split]}.{sig[split:]}"
        zeros = -adj - 1
        return f"{prefix}0.{'0' * zeros}{sig}"
    mant = sig if len(sig) == 1 else f"{sig[0]}.{sig[1:]}"
    exp_sign = "+" if adj >= 0 else ""
    return f"{prefix}{mant}e{exp_sign}{adj}"


def _format_fractional_us(us: int) -> str:
    if not us:
        return ""
    return "." + f"{us:06d}".rstrip("0")


def _format_utc_datetime(dt: datetime) -> str:
    utc = dt.astimezone(timezone.utc)
    return (
        f"{utc.year:04d}-{utc.month:02d}-{utc.day:02d}"
        f"T{utc.hour:02d}:{utc.minute:02d}:{utc.second:02d}"
        f"{_format_fractional_us(utc.microsecond)}Z"
    )


def _format_naive_datetime(dt: datetime) -> str:
    return (
        f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}"
        f"T{dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}"
        f"{_format_fractional_us(dt.microsecond)}"
    )


def _format_time(t: dt_time) -> str:
    base = f"{t.hour:02d}:{t.minute:02d}:{t.second:02d}{_format_fractional_us(t.microsecond)}"
    if t.tzinfo is not None and t.utcoffset() is not None:
        offset = t.utcoffset()
        assert offset is not None
        total_sec = int(offset.total_seconds())
        if total_sec == 0:
            return base + "Z"
        sign = "+" if total_sec >= 0 else "-"
        total_sec = abs(total_sec)
        hh, rem = divmod(total_sec, 3600)
        mm, ss = divmod(rem, 60)
        if ss:
            return f"{base}{sign}{hh:02d}:{mm:02d}:{ss:02d}"
        return f"{base}{sign}{hh:02d}:{mm:02d}"
    return base


def normalize_value(v: Any) -> str:
    """Canonicalize one cell into a hashable, sortable, type-preserving string.

    Every SQL type maps into a disjoint domain so distinct types never
    collide:
    - None -> "\\x00NULL"
    - bool -> "true" / "false" (distinct from 1 / 0 and from "TRUE" / "FALSE")
    - int / Decimal / float -> exact numeric string (or "\\x00NaN", "inf",
      "-inf"); integers keep full arbitrary precision, tiny non-zero floats
      like 0.00004 never collapse to "0", and 1 == 1.0 == Decimal("1.00")
    - str -> "\\x00STR:" + stripped lowercase text (never coerced via float())
    - bytes / bytearray / memoryview -> "\\x00BYTES:" + exact lowercase hex
    - aware datetime (TIMESTAMPTZ) -> "\\x00TSZ:" + UTC ISO-8601
    - naive datetime / date / time / timedelta -> distinct temporal prefixes
    - dict (STRUCT) / list, tuple (ARRAY) -> recursively canonicalized JSON
    """
    if v is None:
        return _NULL_SENTINEL
    # bool is an int subclass in Python, so check it before int.
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, Decimal):
        return _format_decimal(v)
    if isinstance(v, float):
        if math.isnan(v):
            return _NAN_SENTINEL
        if math.isinf(v):
            return "inf" if v > 0 else "-inf"
        if v == 0.0:
            return "0"
        if v.is_integer():
            return str(int(v))
        # 14 significant digits removes IEEE-754 binary dust (0.1 + 0.2 -> 0.3)
        # while keeping small non-zero values (0.00004, 1e-100) intact.
        return _format_decimal(Decimal(format(v, ".14g")))
    if isinstance(v, str):
        return "\x00STR:" + v.strip().lower()
    if isinstance(v, (bytes, bytearray)):
        return "\x00BYTES:" + bytes(v).hex()
    if isinstance(v, memoryview):
        return "\x00BYTES:" + v.tobytes().hex()
    # datetime is a date subclass, so check datetime before date.
    if isinstance(v, datetime):
        if v.tzinfo is not None and v.utcoffset() is not None:
            return "\x00TSZ:" + _format_utc_datetime(v)
        return "\x00DT:" + _format_naive_datetime(v)
    if isinstance(v, date):
        return "\x00DATE:" + v.isoformat()
    if isinstance(v, dt_time):
        return "\x00TIME:" + _format_time(v)
    if isinstance(v, timedelta):
        total_us = (v.days * 86400 + v.seconds) * 1_000_000 + v.microseconds
        return f"\x00TD:{total_us}"
    if isinstance(v, Mapping):
        items = [
            [str(k), normalize_value(val)]
            for k, val in sorted(v.items(), key=lambda kv: str(kv[0]))
        ]
        return "\x00STRUCT:" + json.dumps(items, ensure_ascii=False, separators=(",", ":"))
    if isinstance(v, (list, tuple)):
        elems = [normalize_value(x) for x in v]
        return "\x00ARRAY:" + json.dumps(elems, ensure_ascii=False, separators=(",", ":"))
    if isinstance(v, (set, frozenset)):
        elems = sorted(normalize_value(x) for x in v)
        return "\x00SET:" + json.dumps(elems, ensure_ascii=False, separators=(",", ":"))
    return f"\x00OBJ:{type(v).__qualname__}:{v}"


# Typed internal cells used by compare() to support both O(1) exact hashing
# and configurable relative/absolute tolerance for IEEE-754 float cells
# (including recursively inside STRUCT and ARRAY values). Exact int and
# fixed-point Decimal values are never treated as approximate against each other.
_APPROX_TAGS = frozenset({"FLT"})
_NUMERIC_TAGS = frozenset({"INT", "DEC", "FLT"})


def _to_cell(v: Any) -> tuple[Any, ...]:
    """Convert one raw cell value to a typed canonical tuple."""
    if v is None:
        return ("NULL", None)
    if isinstance(v, bool):
        return ("BOOL", v)
    if isinstance(v, int):
        return ("INT", v)
    if isinstance(v, Decimal):
        if v.is_nan():
            return ("NAN", None)
        if v.is_infinite():
            return ("INF", -1 if v.is_signed() else 1)
        if _is_exact_integer_decimal(v):
            return ("INT", _decimal_to_int(v))
        return ("DEC", v)
    if isinstance(v, float):
        if math.isnan(v):
            return ("NAN", None)
        if math.isinf(v):
            return ("INF", 1 if v > 0 else -1)
        if v == 0.0:
            return ("FLT", Decimal(0), True)
        if v.is_integer() and abs(v) <= _FLOAT_EXACT_INT_LIMIT:
            return ("FLT", Decimal(int(v)), True)
        return ("FLT", Decimal(str(v)), v.is_integer())
    if isinstance(v, str):
        return ("STR", v.strip().lower())
    if isinstance(v, (bytes, bytearray)):
        return ("BYTES", bytes(v))
    if isinstance(v, memoryview):
        return ("BYTES", v.tobytes())
    if isinstance(v, datetime):
        if v.tzinfo is not None and v.utcoffset() is not None:
            return ("TSZ", _format_utc_datetime(v))
        return ("DT", _format_naive_datetime(v))
    if isinstance(v, date):
        return ("DATE", v.isoformat())
    if isinstance(v, dt_time):
        return ("TIME", _format_time(v))
    if isinstance(v, timedelta):
        total_us = (v.days * 86400 + v.seconds) * 1_000_000 + v.microseconds
        return ("TD", total_us)
    if isinstance(v, Mapping):
        items = tuple(
            (str(k), _to_cell(val))
            for k, val in sorted(v.items(), key=lambda kv: str(kv[0]))
        )
        return ("STRUCT", items)
    if isinstance(v, (list, tuple)):
        return ("ARRAY", tuple(_to_cell(x) for x in v))
    if isinstance(v, (set, frozenset)):
        return ("SET", tuple(sorted(normalize_value(x) for x in v)))
    return ("OBJ", type(v).__qualname__, str(v))


def _cell_has_approx(cell: tuple[Any, ...]) -> bool:
    """True if this cell (or a nested element) can match via tolerance."""
    tag = cell[0]
    if tag in _APPROX_TAGS:
        return True
    if tag == "STRUCT":
        return any(_cell_has_approx(val) for _, val in cell[1])
    if tag == "ARRAY":
        return any(_cell_has_approx(elem) for elem in cell[1])
    return False


def _cell_exact_key(cell: tuple[Any, ...]) -> Any:
    """Hashable canonical key for exact comparison and fast-path hashing."""
    tag = cell[0]
    if tag == "DEC":
        if _is_exact_integer_decimal(cell[1]):
            return ("INT", _decimal_to_int(cell[1]))
        return ("NUM", _format_decimal(cell[1]))
    if tag == "FLT":
        if cell[2] and _is_exact_integer_decimal(cell[1]):
            return ("INT", _decimal_to_int(cell[1]))
        return ("NUM", _format_decimal(cell[1]))
    if tag == "STRUCT":
        return ("STRUCT", tuple((k, _cell_exact_key(v)) for k, v in cell[1]))
    if tag == "ARRAY":
        return ("ARRAY", tuple(_cell_exact_key(x) for x in cell[1]))
    return cell


def _cell_exact_parts(cell: tuple[Any, ...]) -> Any:
    """Signature keeping all non-numeric/exact parts and collapsing numbers to a tag.

    Two rows can match under numeric tolerance only if their exact-parts
    signatures are identical.
    """
    tag = cell[0]
    if tag in _NUMERIC_TAGS:
        return ("NUM",)
    if tag == "STRUCT":
        return ("STRUCT", tuple((k, _cell_exact_parts(v)) for k, v in cell[1]))
    if tag == "ARRAY":
        return ("ARRAY", tuple(_cell_exact_parts(x) for x in cell[1]))
    return cell


def _cell_numeric_decimal(cell: tuple[Any, ...]) -> Decimal | None:
    tag = cell[0]
    if tag == "INT":
        return Decimal(cell[1])
    if tag in ("DEC", "FLT"):
        return cell[1]
    return None


def _numeric_cells_equal(
    a: tuple[Any, ...],
    b: tuple[Any, ...],
    rel_tol: Decimal,
    abs_tol: Decimal,
) -> bool:
    """Compare two numeric typed cells (INT, DEC, FLT).

    Exact numeric operands (int vs int, Decimal vs Decimal, int vs Decimal)
    always compare strictly so distinct integer IDs and fixed-point currency
    cent amounts never falsely match via relative tolerance. Tolerance applies
    only when IEEE-754 floating-point drift (`FLT`) is involved (excluding
    exact int vs integral float above 2^53).
    """
    ta, tb = a[0], b[0]
    # Two exact integers (int or exact-integer Decimal or integral float <= 2^53)
    # must ALWAYS compare exactly: 9007199254740992 != 9007199254740993.
    if ta == "INT" and tb == "INT":
        return a[1] == b[1]
    # Exact int vs an integral float above 2^53 (e.g. int(10**20 + 1) vs 1e20):
    # do not let float tolerance blur a distinct exact integer.
    if ta == "INT" and tb == "FLT" and b[2]:
        return Decimal(a[1]) == b[1]
    if tb == "INT" and ta == "FLT" and a[2]:
        return Decimal(b[1]) == a[1]

    da = Decimal(a[1]) if ta == "INT" else a[1]
    db = Decimal(b[1]) if tb == "INT" else b[1]
    if da == db:
        return True
    # Exact Decimal-to-Decimal and int-to-Decimal comparisons have no IEEE-754
    # binary drift, so never blur fixed-point values like currency cents.
    if ta != "FLT" and tb != "FLT":
        return False
    if rel_tol == 0 and abs_tol == 0:
        return False

    # Fast path using default C-accelerated Decimal context when operands fit
    # comfortably inside 28-digit precision; expand context only for huge Decimals.
    if len(da.as_tuple().digits) <= 20 and len(db.as_tuple().digits) <= 20:
        diff = abs(da - db)
        scale = abs(da) if abs(da) >= abs(db) else abs(db)
        bound = rel_tol * scale
        if abs_tol > bound:
            bound = abs_tol
        return diff <= bound

    prec = max(60, len(da.as_tuple().digits) + len(db.as_tuple().digits) + 16)
    with localcontext() as ctx:
        ctx.prec = prec
        diff = abs(da - db)
        scale = max(abs(da), abs(db))
        bound = max(rel_tol * scale, abs_tol)
        return diff <= bound


def _cells_equal(
    a: tuple[Any, ...],
    b: tuple[Any, ...],
    rel_tol: Decimal,
    abs_tol: Decimal,
) -> bool:
    """True if two typed cells are equal under type-preserving rules + tolerance."""
    if a == b:
        return True
    ta, tb = a[0], b[0]
    if ta in _NUMERIC_TAGS and tb in _NUMERIC_TAGS:
        return _numeric_cells_equal(a, b, rel_tol, abs_tol)
    if ta != tb:
        return False
    if ta == "STRUCT":
        ia, ib = a[1], b[1]
        if len(ia) != len(ib):
            return False
        for (ka, va), (kb, vb) in zip(ia, ib):
            if ka != kb or not _cells_equal(va, vb, rel_tol, abs_tol):
                return False
        return True
    if ta == "ARRAY":
        ea, eb = a[1], b[1]
        if len(ea) != len(eb):
            return False
        return all(_cells_equal(xa, xb, rel_tol, abs_tol) for xa, xb in zip(ea, eb))
    return False


# ---------------------------------------------------------------------------
# Row extraction helpers (DE-02 backward-compatible + positional support)
# ---------------------------------------------------------------------------

def _row_values(row: Mapping[str, Any] | Sequence[Any]) -> tuple[Any, ...]:
    """Extract cell values in SELECT order from a dict or positional sequence."""
    if isinstance(row, Mapping):
        return tuple(row.values())
    if isinstance(row, (str, bytes, bytearray, memoryview)):
        raise TypeError(
            f"expected a row mapping or positional sequence, got {type(row).__name__}"
        )
    return tuple(row)


def _extract_rows_and_columns(
    data: Any,
    explicit_columns: Sequence[str] | None = None,
) -> tuple[list[tuple[Any, ...]], tuple[str, ...] | None]:
    """Normalize dict rows, positional rows, or ExecResult/ResultSet wrappers."""
    columns: tuple[str, ...] | None = (
        tuple(str(c) for c in explicit_columns) if explicit_columns is not None else None
    )
    raw_rows: Any = data
    if not isinstance(data, Sequence) and not isinstance(data, Mapping):
        pos = getattr(data, "positional_rows", None)
        if pos is not None:
            raw_rows = pos
            if columns is None:
                cols = getattr(data, "columns", None)
                if cols:
                    columns = tuple(str(c) for c in cols)
        elif hasattr(data, "rows"):
            raw_rows = data.rows
            if columns is None:
                cols = getattr(data, "columns", None)
                if cols:
                    columns = tuple(str(c) for c in cols)

    rows_list = list(raw_rows)
    if not rows_list:
        return [], columns

    if columns is None and isinstance(rows_list[0], Mapping):
        columns = tuple(str(k) for k in rows_list[0].keys())
    extracted = [_row_values(r) for r in rows_list]
    return extracted, columns


def row_to_tuple(
    row: Mapping[str, Any] | Sequence[Any],
    unorder_columns: bool = True,
) -> tuple[str, ...]:
    """Convert a row dict or positional sequence to a canonical tuple of strings.

    With unorder_columns=True the values are sorted before tupling for cheap
    O(c log c) column-order-independent hashing.
    """
    vals = [normalize_value(v) for v in _row_values(row)]
    if unorder_columns:
        vals = sorted(vals)
    return tuple(vals)


def row_to_positional_tuple(row: Mapping[str, Any] | Sequence[Any]) -> tuple[str, ...]:
    """Row as a canonical tuple in column order, normalized and NOT sorted."""
    return tuple(normalize_value(v) for v in _row_values(row))


# ---------------------------------------------------------------------------
# Zero-dependency SQL lexer & outermost clause scanner (DE-05, DE-06)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _Token:
    kind: str   # WORD, IDENT, NUMBER, STRING, OP, LPAREN, RPAREN, COMMA, SEMI
    value: str  # lowercase for WORD/IDENT, raw text for NUMBER/OP
    raw: str


@dataclass(frozen=True)
class SelectItem:
    """One projection entry in the outermost SELECT list."""

    index: int
    expr_tokens: tuple[str, ...]
    alias: str | None
    is_star: bool = False


@dataclass(frozen=True)
class OrderByItem:
    """One sort-key entry in the outermost ORDER BY clause."""

    expr_tokens: tuple[str, ...]
    direction: str = "ASC"          # "ASC" or "DESC"
    nulls: str | None = None        # "FIRST", "LAST", or None
    position: int | None = None     # 1-based ordinal if `ORDER BY 2`


@dataclass(frozen=True)
class OuterQueryClauses:
    """Outermost SELECT, ORDER BY, and LIMIT clause metadata."""

    has_order_by: bool = False
    has_limit: bool = False
    limit: int | None = None
    order_by_items: tuple[OrderByItem, ...] = ()
    select_items: tuple[SelectItem, ...] = ()


_STRING_PREFIXES = frozenset({"r", "b", "rb", "br", "e", "x", "n"})


def _scan_quoted(
    text: str,
    start: int,
    quote: str,
    allow_backslash: bool,
) -> int:
    """Return index immediately after closing `quote`, or -1 if unterminated."""
    n = len(text)
    i = start + 1
    while i < n:
        ch = text[i]
        if allow_backslash and ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == quote:
            if i + 1 < n and text[i + 1] == quote:
                i += 2
                continue
            return i + 1
        i += 1
    return -1


def _scan_triple_quoted(text: str, start: int, quote: str) -> int:
    """Return index after closing triple quote (''' or \"\"\"), or -1."""
    delim = quote * 3
    n = len(text)
    i = start + 3
    while i < n:
        if text[i] == "\\" and i + 1 < n:
            i += 2
            continue
        if text.startswith(delim, i):
            return i + 3
        i += 1
    return -1


def _match_dollar_tag(text: str, start: int) -> str | None:
    """Match Postgres/DuckDB dollar-quote opening tag `$$` or `$tag$`."""
    n = len(text)
    if start >= n or text[start] != "$":
        return None
    i = start + 1
    if i < n and text[i] == "$":
        return "$$"
    if i < n and (text[i].isalpha() or text[i] == "_"):
        i += 1
        while i < n and (text[i].isalnum() or text[i] == "_"):
            i += 1
        if i < n and text[i] == "$":
            return text[start:i + 1]
    return None


def _tokenize_sql(sql: str) -> list[_Token]:
    """Zero-dependency SQL lexer covering SQLite, DuckDB, and BigQuery.

    Skips `--`, `#`, and nested `/* /* */ */` comments, distinguishes quoted
    identifiers (`"..."`, `` `...` ``, `[...]`) from keywords, and handles
    single/triple/dollar/escape/raw string literals.
    """
    text = sql or ""
    n = len(text)
    tokens: list[_Token] = []
    i = 0

    while i < n:
        ch = text[i]

        # Whitespace
        if ch.isspace():
            i += 1
            continue

        # -- line comment
        if ch == "-" and i + 1 < n and text[i + 1] == "-":
            nl = text.find("\n", i + 2)
            i = n if nl < 0 else nl + 1
            continue

        # BigQuery # line comment (avoid swallowing Postgres JSONB/geometric
        # operators such as #>, #>>, #-, #=, ##)
        if ch == "#" and not (i + 1 < n and text[i + 1] in (">", "-", "=", "#")):
            nl = text.find("\n", i + 1)
            i = n if nl < 0 else nl + 1
            continue

        # /* ... */ block comment (supports DuckDB nesting)
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            depth = 1
            i += 2
            while i < n and depth > 0:
                if text[i] == "/" and i + 1 < n and text[i + 1] == "*":
                    depth += 1
                    i += 2
                elif text[i] == "*" and i + 1 < n and text[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            continue

        # Dollar-quoted string $$...$$ or $tag$...$tag$
        if ch == "$":
            tag = _match_dollar_tag(text, i)
            if tag is not None:
                close = text.find(tag, i + len(tag))
                end = n if close < 0 else close + len(tag)
                tokens.append(_Token("STRING", "?", text[i:end]))
                i = end
                continue

        # Prefixed string literal: r'...', b'...', rb'...', br'...', E'...', etc.
        if ch.isalpha():
            pref_end = i + 1
            if pref_end < n and text[pref_end].isalpha():
                two = text[i:i + 2].lower()
                if two in _STRING_PREFIXES and i + 2 < n and text[i + 2] in ("'", '"'):
                    q = text[i + 2]
                    if text.startswith(q * 3, i + 2):
                        end = _scan_triple_quoted(text, i + 2, q)
                    else:
                        end = _scan_quoted(text, i + 2, q, allow_backslash=True)
                        if end < 0:
                            end = _scan_quoted(text, i + 2, q, allow_backslash=False)
                    end = n if end < 0 else end
                    tokens.append(_Token("STRING", "?", text[i:end]))
                    i = end
                    continue
            one = ch.lower()
            if one in _STRING_PREFIXES and i + 1 < n and text[i + 1] in ("'", '"'):
                q = text[i + 1]
                if text.startswith(q * 3, i + 1):
                    end = _scan_triple_quoted(text, i + 1, q)
                else:
                    end = _scan_quoted(text, i + 1, q, allow_backslash=True)
                    if end < 0:
                        end = _scan_quoted(text, i + 1, q, allow_backslash=False)
                end = n if end < 0 else end
                tokens.append(_Token("STRING", "?", text[i:end]))
                i = end
                continue

        # Single-quoted string literal ('''...''' or '...')
        if ch == "'":
            is_quad_literal = (
                text.startswith("''''", i)
                and (i + 4 >= n or text[i + 4] in " \t\r\n,);|+=-/*<>!")
            )
            if text.startswith("'''", i) and not is_quad_literal:
                end = _scan_triple_quoted(text, i, "'")
                if end < 0:
                    end = _scan_quoted(text, i, "'", allow_backslash=False)
            else:
                # Try SQL-standard '' escape first; if a BigQuery \' escape was
                # used and the next token would break, detect cleanly.
                end = _scan_quoted(text, i, "'", allow_backslash=True)
                if end < 0:
                    end = _scan_quoted(text, i, "'", allow_backslash=False)
            end = n if end < 0 else end
            tokens.append(_Token("STRING", "?", text[i:end]))
            i = end
            continue

        # Triple double-quoted BigQuery string literal """..."""
        if text.startswith('"""', i):
            end = _scan_triple_quoted(text, i, '"')
            end = n if end < 0 else end
            tokens.append(_Token("STRING", "?", text[i:end]))
            i = end
            continue

        # Double-quoted identifier (or SQLite/BigQuery string): never a keyword
        if ch == '"':
            end = _scan_quoted(text, i, '"', allow_backslash=True)
            if end < 0:
                end = _scan_quoted(text, i, '"', allow_backslash=False)
            if end < 0:
                end = n
                inner = text[i + 1:]
            else:
                inner = text[i + 1:end - 1].replace('""', '"')
            tokens.append(_Token("IDENT", inner.lower(), text[i:end]))
            i = end
            continue

        # Backtick-quoted identifier (BigQuery / MySQL)
        if ch == "`":
            end = _scan_quoted(text, i, "`", allow_backslash=True)
            if end < 0:
                end = _scan_quoted(text, i, "`", allow_backslash=False)
            if end < 0:
                end = n
                inner = text[i + 1:]
            else:
                inner = text[i + 1:end - 1].replace("``", "`")
            tokens.append(_Token("IDENT", inner.lower(), text[i:end]))
            i = end
            continue

        # Bracket-quoted identifier [col name] (SQLite / T-SQL).
        # Avoid swallowing Postgres/BigQuery/DuckDB/Snowflake array subscripts
        # (`arr[0]`, `arr[OFFSET(0)]`) or array literals (`ARRAY[1, 2]`, `[1, 2]`).
        if ch == "[":
            prev_is_subscript_base = (
                i > 0 and (text[i - 1].isalnum() or text[i - 1] in "_)`\"']")
            )
            prev_is_array_kw = bool(
                tokens and tokens[-1].kind == "WORD" and tokens[-1].value == "array"
            )
            close = text.find("]", i + 1)
            inner = text[i + 1:close] if close >= 0 else ""
            looks_like_array_expr = (
                close < 0
                or not inner.strip()
                or inner.strip().isdigit()
                or any(bad in inner for bad in (",", "(", ")", "[", "'", '"', "\n"))
            )
            if prev_is_subscript_base or prev_is_array_kw or looks_like_array_expr:
                tokens.append(_Token("OP", "[", "["))
                i += 1
            else:
                tokens.append(_Token("IDENT", inner.lower(), text[i:close + 1]))
                i = close + 1
            continue

        # Structural punctuation
        if ch == "(":
            tokens.append(_Token("LPAREN", "(", "("))
            i += 1
            continue
        if ch == ")":
            tokens.append(_Token("RPAREN", ")", ")"))
            i += 1
            continue
        if ch == ",":
            tokens.append(_Token("COMMA", ",", ","))
            i += 1
            continue
        if ch == ";":
            tokens.append(_Token("SEMI", ";", ";"))
            i += 1
            continue

        # Numbers
        if ch.isdigit():
            j = i + 1
            while j < n and (text[j].isdigit() or text[j] == "_"):
                j += 1
            if j < n and text[j] == "." and j + 1 < n and text[j + 1].isdigit():
                j += 1
                while j < n and text[j].isdigit():
                    j += 1
            if j < n and text[j] in ("e", "E"):
                k = j + 1
                if k < n and text[k] in ("+", "-"):
                    k += 1
                if k < n and text[k].isdigit():
                    j = k + 1
                    while j < n and text[j].isdigit():
                        j += 1
            raw = text[i:j]
            tokens.append(_Token("NUMBER", raw.lower(), raw))
            i = j
            continue

        # Unquoted identifier or keyword
        if ch.isalpha() or ch == "_":
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] in ("_", "$")):
                j += 1
            raw = text[i:j]
            tokens.append(_Token("WORD", raw.lower(), raw))
            i = j
            continue

        # Multi-character operators
        two_op = text[i:i + 2]
        if two_op in ("::", "||", "<=", ">=", "<>", "!=", "->"):
            tokens.append(_Token("OP", two_op, two_op))
            i += 2
            continue

        tokens.append(_Token("OP", ch, ch))
        i += 1

    return tokens


def _peel_outer_parens(tokens: list[_Token]) -> list[_Token]:
    """Remove trailing semicolons and any single enclosing `(...)` pair."""
    while tokens and tokens[-1].kind == "SEMI":
        tokens = tokens[:-1]
    while len(tokens) >= 2 and tokens[0].kind == "LPAREN" and tokens[-1].kind == "RPAREN":
        depth = 0
        wraps_all = True
        for idx, tok in enumerate(tokens):
            if tok.kind == "LPAREN":
                depth += 1
            elif tok.kind == "RPAREN":
                depth -= 1
                if depth == 0 and idx < len(tokens) - 1:
                    wraps_all = False
                    break
        if wraps_all and depth == 0:
            tokens = tokens[1:-1]
            while tokens and tokens[-1].kind == "SEMI":
                tokens = tokens[:-1]
        else:
            break
    return tokens


def _split_top_level_commas(tokens: list[_Token]) -> list[list[_Token]]:
    """Split a token slice on commas at paren depth 0."""
    parts: list[list[_Token]] = []
    cur: list[_Token] = []
    depth = 0
    for tok in tokens:
        if tok.kind == "LPAREN":
            depth += 1
            cur.append(tok)
        elif tok.kind == "RPAREN":
            depth = max(0, depth - 1)
            cur.append(tok)
        elif tok.kind == "COMMA" and depth == 0:
            if cur:
                parts.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        parts.append(cur)
    return parts


_NON_ALIAS_KEYWORDS = frozenset({
    "end", "null", "true", "false", "and", "or", "not", "is", "in", "like",
    "ilike", "between", "case", "when", "then", "else", "from", "where",
    "group", "having", "order", "limit", "offset", "fetch", "qualify",
    "window", "union", "intersect", "except", "asc", "desc", "distinct",
    "all", "over", "filter", "within", "as",
})

_NON_ALIAS_PRECEDING_WORDS = frozenset({
    "and", "or", "not", "is", "in", "like", "ilike", "between", "case",
    "when", "then", "else", "as", "distinct", "all", "collate", "over",
    "filter", "by",
})

_SELECT_TERMINATORS = frozenset({
    "from", "where", "group", "having", "qualify", "window", "order",
    "limit", "offset", "fetch", "union", "intersect", "except", "into",
})

_ORDER_BY_TERMINATORS = frozenset({
    "limit", "offset", "fetch", "for", "union", "intersect", "except",
})


def _norm_expr_tokens(tokens: list[_Token]) -> tuple[str, ...]:
    """Canonical lowercase token values for expression matching."""
    return tuple(tok.value for tok in tokens)


def _parse_select_list(tokens: list[_Token]) -> tuple[SelectItem, ...]:
    """Parse the outermost SELECT projection list."""
    # Find the first SELECT at depth 0 (after any WITH CTEs).
    # If the outermost query is `(SELECT ...) UNION ...`, peel the first branch.
    depth = 0
    sel_start = -1
    for idx, tok in enumerate(tokens):
        if tok.kind == "LPAREN":
            depth += 1
        elif tok.kind == "RPAREN":
            depth = max(0, depth - 1)
        elif depth == 0 and tok.kind == "WORD" and tok.value == "select":
            sel_start = idx + 1
            break

    if sel_start < 0:
        # Handle `(SELECT ...) UNION ALL (SELECT ...) ORDER BY ...`
        if tokens and tokens[0].kind == "LPAREN":
            d = 0
            for idx, tok in enumerate(tokens):
                if tok.kind == "LPAREN":
                    d += 1
                elif tok.kind == "RPAREN":
                    d -= 1
                    if d == 0:
                        return _parse_select_list(tokens[1:idx])
        return ()

    # Skip DISTINCT / ALL / TOP N
    pos = sel_start
    while pos < len(tokens):
        tok = tokens[pos]
        if tok.kind == "WORD" and tok.value in ("distinct", "all"):
            pos += 1
            continue
        if tok.kind == "WORD" and tok.value == "top" and pos + 1 < len(tokens):
            if tokens[pos + 1].kind == "NUMBER":
                pos += 2
                continue
        break

    # Collect tokens until the end of the SELECT projection list at depth 0
    depth = 0
    sel_end = len(tokens)
    for idx in range(pos, len(tokens)):
        tok = tokens[idx]
        if tok.kind == "LPAREN":
            depth += 1
        elif tok.kind == "RPAREN":
            depth = max(0, depth - 1)
        elif depth == 0 and (
            tok.kind == "SEMI"
            or (tok.kind == "WORD" and tok.value in _SELECT_TERMINATORS)
        ):
            sel_end = idx
            break

    raw_items = _split_top_level_commas(tokens[pos:sel_end])
    items: list[SelectItem] = []
    for item_idx, item_toks in enumerate(raw_items):
        if not item_toks:
            continue
        # Detect `*`, `t.*`, or BigQuery `* EXCEPT (...)` / `* REPLACE (...)`
        if (
            (item_toks[0].kind == "OP" and item_toks[0].value == "*")
            or (
                len(item_toks) >= 2
                and item_toks[-1].kind == "OP"
                and item_toks[-1].value == "*"
                and item_toks[-2].kind == "OP"
                and item_toks[-2].value == "."
            )
        ):
            items.append(SelectItem(item_idx, _norm_expr_tokens(item_toks), None, is_star=True))
            continue

        # Look for explicit `AS alias` at depth 0
        d = 0
        as_pos = -1
        for k, t in enumerate(item_toks):
            if t.kind == "LPAREN":
                d += 1
            elif t.kind == "RPAREN":
                d = max(0, d - 1)
            elif d == 0 and t.kind == "WORD" and t.value == "as":
                as_pos = k
        if as_pos > 0 and as_pos == len(item_toks) - 2:
            alias_tok = item_toks[-1]
            if alias_tok.kind in ("WORD", "IDENT"):
                expr_toks = _peel_outer_parens(item_toks[:as_pos])
                items.append(
                    SelectItem(item_idx, _norm_expr_tokens(expr_toks), alias_tok.value)
                )
                continue

        # Look for implicit trailing alias (`SUM(x) total` or `a.b alias`)
        if len(item_toks) >= 2:
            last = item_toks[-1]
            prev = item_toks[-2]
            is_candidate_alias = (
                last.kind == "IDENT"
                or (last.kind == "WORD" and last.value not in _NON_ALIAS_KEYWORDS)
            )
            prev_allows_alias = (
                prev.kind in ("RPAREN", "NUMBER", "STRING", "IDENT")
                or (prev.kind == "WORD" and prev.value not in _NON_ALIAS_PRECEDING_WORDS)
            )
            if is_candidate_alias and prev_allows_alias:
                expr_toks = _peel_outer_parens(item_toks[:-1])
                items.append(
                    SelectItem(item_idx, _norm_expr_tokens(expr_toks), last.value)
                )
                continue

        items.append(SelectItem(item_idx, _norm_expr_tokens(_peel_outer_parens(item_toks)), None))

    return tuple(items)


def _parse_order_by_items(tokens: list[_Token]) -> tuple[OrderByItem, ...]:
    """Parse comma-separated outermost ORDER BY items."""
    raw_items = _split_top_level_commas(tokens)
    parsed: list[OrderByItem] = []
    for item in raw_items:
        toks = list(item)
        if not toks:
            continue
        direction = "ASC"
        nulls: str | None = None

        # Strip trailing NULLS FIRST / NULLS LAST
        if (
            len(toks) >= 2
            and toks[-2].kind == "WORD"
            and toks[-2].value == "nulls"
            and toks[-1].kind == "WORD"
            and toks[-1].value in ("first", "last")
        ):
            nulls = toks[-1].value.upper()
            toks = toks[:-2]

        # Strip trailing ASC / DESC
        if toks and toks[-1].kind == "WORD" and toks[-1].value in ("asc", "desc"):
            direction = toks[-1].value.upper()
            toks = toks[:-1]

        # Strip trailing COLLATE <collation>
        if (
            len(toks) >= 2
            and toks[-2].kind == "WORD"
            and toks[-2].value == "collate"
            and toks[-1].kind in ("WORD", "IDENT")
        ):
            toks = toks[:-2]

        if not toks:
            continue

        toks = _peel_outer_parens(toks)
        if not toks:
            continue

        position: int | None = None
        if len(toks) == 1 and toks[0].kind == "NUMBER" and toks[0].value.isdigit():
            pos_val = int(toks[0].value)
            if pos_val >= 1:
                position = pos_val

        parsed.append(
            OrderByItem(
                expr_tokens=_norm_expr_tokens(toks),
                direction=direction,
                nulls=nulls,
                position=position,
            )
        )
    return tuple(parsed)


def extract_outer_clauses(sql: str) -> OuterQueryClauses:
    """Inspect ONLY the outermost SQL statement for ORDER BY and LIMIT clauses.

    Ignores comments, string literals, quoted identifiers, parenthesized CTEs,
    derived tables/subqueries, window specifications (`OVER (... ORDER BY ...)`
    and `WINDOW w AS (...)`), ordered aggregates (`STRING_AGG(... ORDER BY ...)`,
    `ARRAY_AGG(... ORDER BY ...)`), and `QUALIFY` expressions.
    """
    tokens = _peel_outer_parens(_tokenize_sql(sql))
    if not tokens:
        return OuterQueryClauses()

    depth = 0
    order_by_start = -1
    order_by_end = -1
    has_order = False
    has_lim = False
    limit_val: int | None = None

    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok.kind == "LPAREN":
            depth += 1
            i += 1
            continue
        if tok.kind == "RPAREN":
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth != 0:
            i += 1
            continue

        # Outermost ORDER BY
        if (
            tok.kind == "WORD"
            and tok.value == "order"
            and i + 1 < n
            and tokens[i + 1].kind == "WORD"
            and tokens[i + 1].value == "by"
        ):
            has_order = True
            order_by_start = i + 2
            # Scan forward at depth 0 until next clause terminator
            j = order_by_start
            d2 = 0
            while j < n:
                t2 = tokens[j]
                if t2.kind == "LPAREN":
                    d2 += 1
                elif t2.kind == "RPAREN":
                    d2 = max(0, d2 - 1)
                elif d2 == 0 and (
                    t2.kind == "SEMI"
                    or (t2.kind == "WORD" and t2.value in _ORDER_BY_TERMINATORS)
                ):
                    break
                j += 1
            order_by_end = j
            i = j
            continue

        # Outermost LIMIT N (or SQLite/MySQL LIMIT offset, count)
        if tok.kind == "WORD" and tok.value == "limit":
            if i + 1 < n and tokens[i + 1].kind == "WORD" and tokens[i + 1].value == "all":
                i += 2
                continue
            has_lim = True
            if i + 1 < n and tokens[i + 1].kind == "NUMBER" and tokens[i + 1].value.isdigit():
                first_num = int(tokens[i + 1].value)
                # Check SQLite/MySQL `LIMIT offset, count`
                if (
                    i + 3 < n
                    and tokens[i + 2].kind == "COMMA"
                    and tokens[i + 3].kind == "NUMBER"
                    and tokens[i + 3].value.isdigit()
                ):
                    limit_val = int(tokens[i + 3].value)
                    i += 4
                    continue
                limit_val = first_num
                i += 2
                continue
            i += 1
            continue

        # Outermost SQL-standard FETCH FIRST/NEXT N ROW(S) ONLY / WITH TIES
        if (
            tok.kind == "WORD"
            and tok.value == "fetch"
            and i + 1 < n
            and tokens[i + 1].kind == "WORD"
            and tokens[i + 1].value in ("first", "next")
        ):
            has_lim = True
            if i + 2 < n and tokens[i + 2].kind == "NUMBER" and tokens[i + 2].value.isdigit():
                limit_val = int(tokens[i + 2].value)
                i += 3
                continue
            limit_val = 1
            i += 2
            continue

        i += 1

    order_items = (
        _parse_order_by_items(tokens[order_by_start:order_by_end])
        if has_order and order_by_start >= 0
        else ()
    )
    select_items = _parse_select_list(tokens) if has_order else ()

    return OuterQueryClauses(
        has_order_by=has_order,
        has_limit=has_lim,
        limit=limit_val,
        order_by_items=order_items,
        select_items=select_items,
    )


def has_order_by(sql: str) -> bool:
    """True if the outermost SQL query has an ORDER BY clause."""
    return extract_outer_clauses(sql).has_order_by


def has_limit(sql: str) -> bool:
    """True if the outermost SQL query has a finite LIMIT / FETCH clause."""
    return extract_outer_clauses(sql).has_limit


def _unqualified_tail(expr_tokens: tuple[str, ...]) -> str | None:
    """For `a.b` or `b`, return trailing identifier `b`; else None."""
    if not expr_tokens:
        return None
    if len(expr_tokens) == 1:
        tok = expr_tokens[0]
        return tok if tok not in ("*", "(", ")") else None
    # Dotted identifier path: ident (. ident)+
    if len(expr_tokens) % 2 == 1 and all(
        expr_tokens[idx] == "." for idx in range(1, len(expr_tokens), 2)
    ):
        return expr_tokens[-1]
    return None


def _resolve_order_by_indices(
    clauses: OuterQueryClauses,
    gold_columns: tuple[str, ...] | None,
    num_cols: int,
) -> tuple[int, ...] | None:
    """Map every outer ORDER BY key to its 0-based projected column index.

    Returns None if any ORDER BY key cannot be unambiguously mapped to a
    projected column (in which case callers fall back to strict positional
    row order so out-of-order rows can never slip through).
    """
    if not clauses.order_by_items:
        return None

    has_star = any(item.is_star for item in clauses.select_items)
    usable_select = (
        clauses.select_items
        if (not has_star and len(clauses.select_items) == num_cols)
        else ()
    )

    resolved: list[int] = []
    for item in clauses.order_by_items:
        # 1. Ordinal position: ORDER BY 2 DESC
        if item.position is not None:
            if 1 <= item.position <= num_cols:
                resolved.append(item.position - 1)
                continue
            return None

        expr = item.expr_tokens
        tail = _unqualified_tail(expr)
        matched_idx: int | None = None

        if usable_select:
            # 2a. Exact expression match (e.g. `ORDER BY SUM(x)` or `ORDER BY t.score`)
            exact_expr = [s.index for s in usable_select if s.expr_tokens == expr]
            if len(exact_expr) == 1:
                matched_idx = exact_expr[0]
            elif len(exact_expr) > 1:
                return None

            # 2b. Exact alias match (e.g. `ORDER BY total` -> `SUM(x) AS total`)
            if matched_idx is None and len(expr) == 1:
                alias_hits = [s.index for s in usable_select if s.alias == expr[0]]
                if len(alias_hits) == 1:
                    matched_idx = alias_hits[0]
                elif len(alias_hits) > 1:
                    return None

            # 2c. Unqualified column tail match (`ORDER BY t.score` vs `SELECT score`
            # or `ORDER BY score` vs `SELECT t.score` without conflicting alias)
            if matched_idx is None and tail is not None:
                tail_hits = [
                    s.index
                    for s in usable_select
                    if (s.alias == tail)
                    or (s.alias is None and _unqualified_tail(s.expr_tokens) == tail)
                ]
                if len(tail_hits) == 1:
                    matched_idx = tail_hits[0]
                elif len(tail_hits) > 1:
                    return None

        # 3. Fallback to runtime column names (handles `SELECT * ... ORDER BY score`)
        if matched_idx is None and gold_columns is not None and len(gold_columns) == num_cols:
            target = tail if tail is not None else (expr[0] if len(expr) == 1 else None)
            if target is not None:
                col_hits = [
                    idx for idx, name in enumerate(gold_columns) if name.lower() == target
                ]
                if len(col_hits) == 1:
                    matched_idx = col_hits[0]
                elif len(col_hits) > 1:
                    return None

        if matched_idx is None:
            return None
        resolved.append(matched_idx)

    return tuple(resolved)


# ---------------------------------------------------------------------------
# Fast bipartite matching + symmetry-breaking column matcher (DE-01, DE-06)
# ---------------------------------------------------------------------------

def _max_bipartite_matching(
    num_left: int,
    num_right: int,
    adj: list[list[int]],
) -> int:
    """Hopcroft-Karp maximum bipartite matching size in O(E * sqrt(V))."""
    pair_u = [-1] * num_left
    pair_v = [-1] * num_right
    dist = [0] * num_left
    inf = num_left + 1

    def bfs() -> bool:
        queue: deque[int] = deque()
        found = False
        for u in range(num_left):
            if pair_u[u] == -1:
                dist[u] = 0
                queue.append(u)
            else:
                dist[u] = inf
        while queue:
            u = queue.popleft()
            du = dist[u]
            for v in adj[u]:
                pu = pair_v[v]
                if pu == -1:
                    found = True
                elif dist[pu] == inf:
                    dist[pu] = du + 1
                    queue.append(pu)
        return found

    def dfs(u: int) -> bool:
        du = dist[u]
        for v in adj[u]:
            pu = pair_v[v]
            if pu == -1 or (dist[pu] == du + 1 and dfs(pu)):
                pair_u[u] = v
                pair_v[v] = u
                return True
        dist[u] = inf
        return False

    matching = 0
    while bfs():
        for u in range(num_left):
            if pair_u[u] == -1 and dfs(u):
                matching += 1
    return matching


def _build_tie_groups_exact(
    rows: list[tuple[Any, ...]],
    key_indices: tuple[int, ...],
) -> list[tuple[int, int]]:
    """Partition ordered rows into contiguous tie groups sharing exact sort keys."""
    groups: list[tuple[int, int]] = []
    n = len(rows)
    start = 0
    anchor = tuple(rows[0][i] for i in key_indices)
    for r in range(1, n):
        key = tuple(rows[r][i] for i in key_indices)
        if key != anchor:
            groups.append((start, r))
            start = r
            anchor = key
    groups.append((start, n))
    return groups


def _build_tie_groups_tol(
    rows: list[tuple[tuple[Any, ...], ...]],
    key_indices: tuple[int, ...],
    rel_tol: Decimal,
    abs_tol: Decimal,
) -> list[tuple[int, int]]:
    """Partition ordered rows into contiguous tie groups under numeric tolerance."""
    groups: list[tuple[int, int]] = []
    n = len(rows)
    start = 0
    anchor = tuple(rows[0][i] for i in key_indices)
    for r in range(1, n):
        key = tuple(rows[r][i] for i in key_indices)
        if not all(_cells_equal(ka, kb, rel_tol, abs_tol) for ka, kb in zip(anchor, key)):
            groups.append((start, r))
            start = r
            anchor = key
    groups.append((start, n))
    return groups


def _rows_match_exact(
    expected: list[tuple[Any, ...]],
    actual: list[tuple[Any, ...]],
    order_matters: bool,
    tie_groups: list[tuple[int, int]] | None,
) -> bool:
    """Check whether two aligned exact-key tables are equivalent."""
    if not order_matters:
        return Counter(expected) == Counter(actual)
    if tie_groups is None:
        return expected == actual
    for start, end in tie_groups:
        if end - start == 1:
            if expected[start] != actual[start]:
                return False
        else:
            if Counter(expected[start:end]) != Counter(actual[start:end]):
                return False
    return True


def _match_bucket_tol(
    eb: list[tuple[tuple[Any, ...], ...]],
    ab: list[tuple[tuple[Any, ...], ...]],
    rel_tol: Decimal,
    abs_tol: Decimal,
) -> bool:
    """Exact bipartite/sorted tolerance matching for one non-numeric bucket."""
    m = len(eb)
    if m == 0:
        return True
    if m == 1:
        return all(_cells_equal(ca, cb, rel_tol, abs_tol) for ca, cb in zip(eb[0], ab[0]))

    # Fast O(m log m) sorted match when only one numeric column differs
    num_cols = [
        idx for idx in range(len(eb[0]))
        if eb[0][idx][0] in _NUMERIC_TAGS
    ]
    nested_approx = any(
        c[0] in ("STRUCT", "ARRAY") and _cell_has_approx(c)
        for c in eb[0]
    )
    if len(num_cols) == 1 and not nested_approx:
        nc = num_cols[0]
        se = sorted(eb, key=lambda r: _cell_numeric_decimal(r[nc]))  # type: ignore[arg-type,return-value]
        sa = sorted(ab, key=lambda r: _cell_numeric_decimal(r[nc]))  # type: ignore[arg-type,return-value]
        if all(_cells_equal(re[nc], ra[nc], rel_tol, abs_tol) for re, ra in zip(se, sa)):
            return True
        # Pure non-integral FLT cells are monotone in 1D so sorted failure is final;
        # mixed exact (INT/DEC) + approximate cells fall through to exact bipartite matching.
        if (
            all(r[nc][0] == "FLT" and not r[nc][2] for r in eb)
            and all(r[nc][0] == "FLT" and not r[nc][2] for r in ab)
        ):
            return False

    # General multi-column tolerance bipartite matching
    adj: list[list[int]] = [[] for _ in range(m)]
    for i, er in enumerate(eb):
        for j, ar in enumerate(ab):
            if all(_cells_equal(ca, cb, rel_tol, abs_tol) for ca, cb in zip(er, ar)):
                adj[i].append(j)
        if not adj[i]:
            return False
    return _max_bipartite_matching(m, m, adj) == m


def _bag_match_tol(
    exp_rows: list[tuple[tuple[Any, ...], ...]],
    act_rows: list[tuple[tuple[Any, ...], ...]],
    rel_tol: Decimal,
    abs_tol: Decimal,
) -> bool:
    """Multiset row equality under tolerance-aware cell matching."""
    if len(exp_rows) != len(act_rows):
        return False
    if not exp_rows:
        return True

    # Partition rows by their non-numeric exact parts (instant O(R*C) prune)
    exp_buckets: dict[tuple[Any, ...], list[tuple[tuple[Any, ...], ...]]] = defaultdict(list)
    act_buckets: dict[tuple[Any, ...], list[tuple[tuple[Any, ...], ...]]] = defaultdict(list)
    for row in exp_rows:
        sig = tuple(_cell_exact_parts(c) for c in row)
        exp_buckets[sig].append(row)
    for row in act_rows:
        sig = tuple(_cell_exact_parts(c) for c in row)
        act_buckets[sig].append(row)
    if exp_buckets.keys() != act_buckets.keys():
        return False

    for sig, eb in exp_buckets.items():
        ab = act_buckets[sig]
        if len(eb) != len(ab):
            return False

        # Optimistic O(len(eb)) exact-key cancellation fast path.
        # Because numeric tolerance is non-transitive (e.g. {1.000009, 1.000018}
        # vs {1.0, 1.000009}), greedy cancellation can leave an unmatchable
        # remainder even when a valid full matching exists. If the reduced
        # remainder fails, fall back to full uncancelled matching on (eb, ab).
        exp_exact = Counter(tuple(_cell_exact_key(c) for c in r) for r in eb)
        act_exact = Counter(tuple(_cell_exact_key(c) for c in r) for r in ab)
        common = exp_exact & act_exact
        if common:
            rem_e: list[tuple[tuple[Any, ...], ...]] = []
            need_e = Counter(common)
            for r in eb:
                k = tuple(_cell_exact_key(c) for c in r)
                if need_e[k] > 0:
                    need_e[k] -= 1
                else:
                    rem_e.append(r)
            rem_a: list[tuple[tuple[Any, ...], ...]] = []
            need_a = Counter(common)
            for r in ab:
                k = tuple(_cell_exact_key(c) for c in r)
                if need_a[k] > 0:
                    need_a[k] -= 1
                else:
                    rem_a.append(r)
            if not rem_e:
                continue
            if (
                len(exp_exact - common) == 1
                and len(act_exact - common) == 1
                and all(_cells_equal(ca, cb, rel_tol, abs_tol) for ca, cb in zip(rem_e[0], rem_a[0]))
            ):
                continue
            if _match_bucket_tol(rem_e, rem_a, rel_tol, abs_tol):
                continue
            # Optimistic exact cancellation failed: verify full uncancelled bucket.
            if not _match_bucket_tol(eb, ab, rel_tol, abs_tol):
                return False
        else:
            if (
                len(exp_exact) == 1
                and len(act_exact) == 1
                and all(_cells_equal(ca, cb, rel_tol, abs_tol) for ca, cb in zip(eb[0], ab[0]))
            ):
                continue
            if not _match_bucket_tol(eb, ab, rel_tol, abs_tol):
                return False

    return True


def _rows_match_tol(
    expected: list[tuple[tuple[Any, ...], ...]],
    actual: list[tuple[tuple[Any, ...], ...]],
    order_matters: bool,
    tie_groups: list[tuple[int, int]] | None,
    rel_tol: Decimal,
    abs_tol: Decimal,
) -> bool:
    """Check whether two aligned typed-cell tables match with numeric tolerance."""
    if not order_matters:
        return _bag_match_tol(expected, actual, rel_tol, abs_tol)
    if tie_groups is None:
        return all(
            all(_cells_equal(ca, cb, rel_tol, abs_tol) for ca, cb in zip(er, ar))
            for er, ar in zip(expected, actual)
        )
    for start, end in tie_groups:
        if end - start == 1:
            if not all(
                _cells_equal(ca, cb, rel_tol, abs_tol)
                for ca, cb in zip(expected[start], actual[start])
            ):
                return False
        else:
            if not _bag_match_tol(expected[start:end], actual[start:end], rel_tol, abs_tol):
                return False
    return True


def _col_multiset_sig(
    vec: tuple[Any, ...],
    order_matters: bool,
    tie_groups: list[tuple[int, int]] | None,
) -> Any:
    """Column-level invariant signature used for exact-mode pruning."""
    if order_matters:
        if tie_groups is None:
            return vec
        return tuple(
            vec[s] if e - s == 1 else frozenset(Counter(vec[s:e]).items())
            for s, e in tie_groups
        )
    return frozenset(Counter(vec).items())


def _monotone_indices_exist(
    expected_group_of_col: list[int],
    group_map: list[int],
    actual_group_cols: list[tuple[int, ...]],
) -> bool:
    """O(m log n) greedy check for a strictly increasing column assignment.

    Given each expected column's vector-group ID and the chosen actual group
    for each expected group, returns True iff there exists
    choice[0] < choice[1] < ... < choice[m-1] with choice[i] in
    actual_group_cols[group_map[expected_group_of_col[i]]].
    """
    prev = -1
    for eg in expected_group_of_col:
        cols = actual_group_cols[group_map[eg]]
        pos = bisect.bisect_right(cols, prev)
        if pos >= len(cols):
            return False
        prev = cols[pos]
    return True


def _match_columns_exact(
    expected: list[tuple[Any, ...]],
    actual: list[tuple[Any, ...]],
    order_matters: bool,
    tie_groups: list[tuple[int, int]] | None,
    column_order_matters: bool,
    allow_extra: bool,
) -> bool:
    """Find a valid exact column permutation or projection without O(k^k) blowup.

    Collapses columns sharing identical value vectors into equivalence classes.
    By row-bijection invariance, every expected equivalence class of size s
    must map atomically to one distinct actual equivalence class of size >= s
    (== s in strict mode).
    """
    num_rows = len(expected)
    num_cols = len(expected[0])
    num_pred = len(actual[0])

    # In strict unordered mode, pre-check sorted-row multisets and enrich column
    # signatures with each row's sorted multiset (both column-permutation invariant).
    exp_row_sigs: list[tuple[Any, ...]] | None = None
    act_row_sigs: list[tuple[Any, ...]] | None = None
    if not allow_extra:
        exp_row_sigs = [tuple(sorted(r)) for r in expected]
        act_row_sigs = [tuple(sorted(r)) for r in actual]
        if order_matters and tie_groups is None:
            if exp_row_sigs != act_row_sigs:
                return False
        elif order_matters and tie_groups is not None:
            for s, e in tie_groups:
                if Counter(exp_row_sigs[s:e]) != Counter(act_row_sigs[s:e]):
                    return False
        else:
            if Counter(exp_row_sigs) != Counter(act_row_sigs):
                return False

    # Group columns by exact column vector (symmetry breaking!)
    e_vec_to_cols: dict[tuple[Any, ...], list[int]] = defaultdict(list)
    for c in range(num_cols):
        vec = tuple(expected[r][c] for r in range(num_rows))
        e_vec_to_cols[vec].append(c)

    a_vec_to_cols: dict[tuple[Any, ...], list[int]] = defaultdict(list)
    for c in range(num_pred):
        vec = tuple(actual[r][c] for r in range(num_rows))
        a_vec_to_cols[vec].append(c)

    e_vecs = list(e_vec_to_cols.keys())
    e_col_lists = [tuple(e_vec_to_cols[v]) for v in e_vecs]
    e_sizes = [len(cols) for cols in e_col_lists]

    a_vecs = list(a_vec_to_cols.keys())
    a_col_lists = [tuple(a_vec_to_cols[v]) for v in a_vecs]
    a_sizes = [len(cols) for cols in a_col_lists]

    num_eg = len(e_vecs)
    num_ag = len(a_vecs)
    if num_eg > num_ag:
        return False
    if not allow_extra and num_eg != num_ag:
        return False

    # Map each original expected column to its E_group index (for monotone check)
    expected_group_of_col = [0] * num_cols
    for eg_idx, cols in enumerate(e_col_lists):
        for c in cols:
            expected_group_of_col[c] = eg_idx

    # Fast O(R * C) exact vector lookup when strict positional order holds
    if order_matters and tie_groups is None:
        a_index_by_vec = {vec: idx for idx, vec in enumerate(a_vecs)}
        group_map = [-1] * num_eg
        for eg_idx, vec in enumerate(e_vecs):
            ag_idx = a_index_by_vec.get(vec)
            if ag_idx is None:
                return False
            if allow_extra:
                if a_sizes[ag_idx] < e_sizes[eg_idx]:
                    return False
            else:
                if a_sizes[ag_idx] != e_sizes[eg_idx]:
                    return False
            group_map[eg_idx] = ag_idx
        if column_order_matters and allow_extra:
            return _monotone_indices_exist(expected_group_of_col, group_map, a_col_lists)
        return True

    # Build column-group signatures and candidate adjacency
    def _group_sig(
        vec: tuple[Any, ...],
        row_sigs: list[tuple[Any, ...]] | None,
    ) -> Any:
        base = _col_multiset_sig(vec, order_matters, tie_groups)
        if row_sigs is None:
            return base
        if order_matters and tie_groups is not None:
            return tuple(
                (vec[s], row_sigs[s])
                if e - s == 1
                else frozenset(Counter((vec[r], row_sigs[r]) for r in range(s, e)).items())
                for s, e in tie_groups
            )
        return frozenset(Counter(zip(vec, row_sigs)).items())

    e_sigs = [_group_sig(v, exp_row_sigs) for v in e_vecs]
    a_sigs = [_group_sig(v, act_row_sigs) for v in a_vecs]

    ag_by_sig: dict[Any, list[int]] = defaultdict(list)
    for ag_idx, sig in enumerate(a_sigs):
        ag_by_sig[sig].append(ag_idx)

    candidates: list[list[int]] = []
    for eg_idx in range(num_eg):
        need = e_sizes[eg_idx]
        cands = [
            ag_idx
            for ag_idx in ag_by_sig.get(e_sigs[eg_idx], ())
            if (a_sizes[ag_idx] >= need if allow_extra else a_sizes[ag_idx] == need)
        ]
        if not cands:
            return False
        candidates.append(cands)

    # Necessary bipartite matching condition before any backtracking
    if _max_bipartite_matching(num_eg, num_ag, candidates) != num_eg:
        return False

    # Order E_groups by Minimum Remaining Values (fewest candidates first)
    order = sorted(range(num_eg), key=lambda idx: (len(candidates[idx]), -e_sizes[idx]))

    # Incremental row-ID partition refinement during backtracking.
    # Each row starts in class 0; appending column values refines row IDs in O(R).
    def refine_and_check(
        exp_ids: list[int],
        act_ids: list[int],
        e_vec: tuple[Any, ...],
        a_vec: tuple[Any, ...],
    ) -> tuple[list[int], list[int]] | None:
        pair_to_id: dict[tuple[int, Any], int] = {}
        next_id = 0
        new_exp = [0] * num_rows
        for r in range(num_rows):
            pair = (exp_ids[r], e_vec[r])
            rid = pair_to_id.get(pair)
            if rid is None:
                rid = next_id
                pair_to_id[pair] = rid
                next_id += 1
            new_exp[r] = rid

        new_act = [0] * num_rows
        for r in range(num_rows):
            rid = pair_to_id.get((act_ids[r], a_vec[r]))
            if rid is None:
                return None
            new_act[r] = rid

        if not order_matters:
            if Counter(new_exp) != Counter(new_act):
                return None
        else:
            assert tie_groups is not None
            for s, e in tie_groups:
                if e - s == 1:
                    if new_exp[s] != new_act[s]:
                        return None
                elif Counter(new_exp[s:e]) != Counter(new_act[s:e]):
                    return None
        return new_exp, new_act

    used_ag = [False] * num_ag
    group_map = [-1] * num_eg
    init_ids = [0] * num_rows

    def backtrack(step: int, exp_ids: list[int], act_ids: list[int]) -> bool:
        if step == num_eg:
            if column_order_matters and allow_extra:
                return _monotone_indices_exist(expected_group_of_col, group_map, a_col_lists)
            return True
        eg_idx = order[step]
        e_vec = e_vecs[eg_idx]
        for ag_idx in candidates[eg_idx]:
            if used_ag[ag_idx]:
                continue
            refined = refine_and_check(exp_ids, act_ids, e_vec, a_vecs[ag_idx])
            if refined is None:
                continue
            used_ag[ag_idx] = True
            group_map[eg_idx] = ag_idx
            if backtrack(step + 1, refined[0], refined[1]):
                return True
            used_ag[ag_idx] = False
            group_map[eg_idx] = -1
        return False

    return backtrack(0, init_ids, init_ids)


def _col_compatible_tol(
    e_vec: tuple[tuple[Any, ...], ...],
    a_vec: tuple[tuple[Any, ...], ...],
    order_matters: bool,
    tie_groups: list[tuple[int, int]] | None,
    rel_tol: Decimal,
    abs_tol: Decimal,
) -> bool:
    """Check whether one expected column vector can match one actual column vector."""
    if order_matters and tie_groups is None:
        return all(_cells_equal(ca, cb, rel_tol, abs_tol) for ca, cb in zip(e_vec, a_vec))
    if order_matters and tie_groups is not None:
        for s, e in tie_groups:
            if e - s == 1:
                if not _cells_equal(e_vec[s], a_vec[s], rel_tol, abs_tol):
                    return False
            else:
                if not _bag_match_tol(
                    [(c,) for c in e_vec[s:e]],
                    [(c,) for c in a_vec[s:e]],
                    rel_tol,
                    abs_tol,
                ):
                    return False
        return True
    return _bag_match_tol(
        [(c,) for c in e_vec],
        [(c,) for c in a_vec],
        rel_tol,
        abs_tol,
    )


def _match_columns_tol(
    expected: list[tuple[tuple[Any, ...], ...]],
    actual: list[tuple[tuple[Any, ...], ...]],
    order_matters: bool,
    tie_groups: list[tuple[int, int]] | None,
    column_order_matters: bool,
    allow_extra: bool,
    rel_tol: Decimal,
    abs_tol: Decimal,
) -> bool:
    """Tolerance-aware column permutation / projection search with symmetry breaking.

    Deduplicates identical actual column vectors at every backtracking step
    and enforces canonical ordering across identical expected columns so wide
    tables with identical or all-NULL columns never explode combinatorially.
    """
    num_rows = len(expected)
    num_cols = len(expected[0])
    num_pred = len(actual[0])

    # Pre-check exact-parts sorted row multisets in strict mode
    if not allow_extra:
        exp_ep = [tuple(sorted(_cell_exact_parts(c) for c in r)) for r in expected]
        act_ep = [tuple(sorted(_cell_exact_parts(c) for c in r)) for r in actual]
        if order_matters and tie_groups is None:
            if exp_ep != act_ep:
                return False
        elif order_matters and tie_groups is not None:
            for s, e in tie_groups:
                if Counter(exp_ep[s:e]) != Counter(act_ep[s:e]):
                    return False
        else:
            if Counter(exp_ep) != Counter(act_ep):
                return False

    e_vecs = [tuple(expected[r][c] for r in range(num_rows)) for c in range(num_cols)]
    a_vecs = [tuple(actual[r][c] for r in range(num_rows)) for c in range(num_pred)]

    # Group identical actual column vectors (exact canonical key) for symmetry breaking
    a_key_to_gid: dict[tuple[Any, ...], int] = {}
    a_gid_of_col: list[int] = []
    a_group_cols: list[list[int]] = []
    a_group_rep_vec: list[tuple[tuple[Any, ...], ...]] = []
    for c in range(num_pred):
        key = tuple(_cell_exact_key(cell) for cell in a_vecs[c])
        gid = a_key_to_gid.get(key)
        if gid is None:
            gid = len(a_group_cols)
            a_key_to_gid[key] = gid
            a_group_cols.append([c])
            a_group_rep_vec.append(a_vecs[c])
        else:
            a_group_cols[gid].append(c)
        a_gid_of_col.append(gid)

    # Group identical expected column vectors for symmetry breaking
    e_key_to_gid: dict[tuple[Any, ...], int] = {}
    e_gid_of_col: list[int] = []
    e_group_rep_vec: list[tuple[tuple[Any, ...], ...]] = []
    for c in range(num_cols):
        key = tuple(_cell_exact_key(cell) for cell in e_vecs[c])
        gid = e_key_to_gid.get(key)
        if gid is None:
            gid = len(e_group_rep_vec)
            e_key_to_gid[key] = gid
            e_group_rep_vec.append(e_vecs[c])
        e_gid_of_col.append(gid)

    # Precompute compatibility between each distinct E_group and A_group
    compat_groups: list[list[int]] = []
    for eg_vec in e_group_rep_vec:
        cands = [
            ag_idx
            for ag_idx, ag_vec in enumerate(a_group_rep_vec)
            if _col_compatible_tol(eg_vec, ag_vec, order_matters, tie_groups, rel_tol, abs_tol)
        ]
        if not cands:
            return False
        compat_groups.append(cands)

    # Bipartite matching necessary condition at column level
    col_adj: list[list[int]] = []
    for c in range(num_cols):
        eg = e_gid_of_col[c]
        cands_cols = [ac for ag in compat_groups[eg] for ac in a_group_cols[ag]]
        col_adj.append(cands_cols)
    if _max_bipartite_matching(num_cols, num_pred, col_adj) != num_cols:
        return False

    # Case A: column_order_matters=True with extra_columns="tolerate"
    # Assign columns 0..num_cols-1 in order; for each compatible A_group, only
    # the smallest index > prev_j ever needs to be tried!
    if column_order_matters and allow_extra:
        chosen = [-1] * num_cols

        def backtrack_monotone(
            col_i: int,
            prev_j: int,
            exp_prefix: list[tuple[tuple[Any, ...], ...]],
            act_prefix: list[tuple[tuple[Any, ...], ...]],
            seen_pairs: frozenset[tuple[int, int]],
        ) -> bool:
            if col_i == num_cols:
                return True
            eg = e_gid_of_col[col_i]
            e_col = e_vecs[col_i]
            new_exp: list[tuple[tuple[Any, ...], ...]] | None = None
            for ag in compat_groups[eg]:
                cols = a_group_cols[ag]
                pos = bisect.bisect_right(cols, prev_j)
                if pos >= len(cols):
                    continue
                j = cols[pos]
                # Ensure enough columns remain after j for the rest of expected
                if num_pred - j < num_cols - col_i:
                    continue
                pair = (eg, ag)
                if pair in seen_pairs:
                    # Identical (e_col, a_col) pair already checked in prefix:
                    # duplicating it preserves row-matching outcomes identically.
                    chosen[col_i] = j
                    if backtrack_monotone(col_i + 1, j, exp_prefix, act_prefix, seen_pairs):
                        return True
                    chosen[col_i] = -1
                    continue
                if new_exp is None:
                    new_exp = [exp_prefix[r] + (e_col[r],) for r in range(num_rows)]
                a_col = a_vecs[j]
                new_act = [act_prefix[r] + (a_col[r],) for r in range(num_rows)]
                if not _rows_match_tol(new_exp, new_act, order_matters, tie_groups, rel_tol, abs_tol):
                    continue
                chosen[col_i] = j
                if backtrack_monotone(col_i + 1, j, new_exp, new_act, seen_pairs | {pair}):
                    return True
                chosen[col_i] = -1
            return False

        empty_rows: list[tuple[tuple[Any, ...], ...]] = [() for _ in range(num_rows)]
        return backtrack_monotone(0, -1, empty_rows, empty_rows, frozenset())

    # Case B: column_order_matters=False (strict or tolerate)
    # Order expected columns by MRV while keeping identical expected columns
    # adjacent so we can enforce non-decreasing A_group IDs across them.
    eg_order = sorted(
        range(len(e_group_rep_vec)),
        key=lambda eg: (
            sum(len(a_group_cols[ag]) for ag in compat_groups[eg]),
            len(compat_groups[eg]),
        ),
    )
    cols_by_eg: dict[int, list[int]] = defaultdict(list)
    for c in range(num_cols):
        cols_by_eg[e_gid_of_col[c]].append(c)
    col_order = [c for eg in eg_order for c in cols_by_eg[eg]]

    remaining_in_ag = [len(cols) for cols in a_group_cols]

    def backtrack_general(
        step: int,
        prev_eg: int,
        min_ag: int,
        exp_prefix: list[tuple[tuple[Any, ...], ...]],
        act_prefix: list[tuple[tuple[Any, ...], ...]],
        seen_pairs: frozenset[tuple[int, int]],
    ) -> bool:
        if step == num_cols:
            return True
        c = col_order[step]
        eg = e_gid_of_col[c]
        start_ag = min_ag if eg == prev_eg else 0
        e_col = e_vecs[c]
        new_exp: list[tuple[tuple[Any, ...], ...]] | None = None

        for ag in compat_groups[eg]:
            if ag < start_ag or remaining_in_ag[ag] == 0:
                continue
            pair = (eg, ag)
            if pair in seen_pairs:
                remaining_in_ag[ag] -= 1
                if backtrack_general(step + 1, eg, ag, exp_prefix, act_prefix, seen_pairs):
                    return True
                remaining_in_ag[ag] += 1
                continue
            if new_exp is None:
                new_exp = [exp_prefix[r] + (e_col[r],) for r in range(num_rows)]
            a_col = a_group_rep_vec[ag]
            new_act = [act_prefix[r] + (a_col[r],) for r in range(num_rows)]
            if not _rows_match_tol(new_exp, new_act, order_matters, tie_groups, rel_tol, abs_tol):
                continue
            remaining_in_ag[ag] -= 1
            if backtrack_general(step + 1, eg, ag, new_exp, new_act, seen_pairs | {pair}):
                return True
            remaining_in_ag[ag] += 1
        return False

    empty_rows = [() for _ in range(num_rows)]
    return backtrack_general(0, -1, 0, empty_rows, empty_rows, frozenset())


# ---------------------------------------------------------------------------
# Public comparison API
# ---------------------------------------------------------------------------

def compare(
    expected_rows: Sequence[Mapping[str, Any] | Sequence[Any]] | Any,
    agent_rows: Sequence[Mapping[str, Any] | Sequence[Any]] | Any,
    gold_sql: str,
    column_order_matters: bool = False,
    extra_columns: str = "reject",
    *,
    gold_columns: Sequence[str] | None = None,
    pred_columns: Sequence[str] | None = None,
    rel_tol: float = DEFAULT_REL_TOL,
    abs_tol: float = DEFAULT_ABS_TOL,
) -> str:
    """Spider/BIRD-style execution result-set comparison.

    Args:
        expected_rows: full result set from the gold SQL. Accepts list[dict],
            positional rows (e.g. list[tuple] / list[list]), or a ResultSet /
            ExecResult exposing `.positional_rows` (or `.rows`).
        agent_rows: full result set from the predicted SQL (same shapes).
        gold_sql: the gold SQL text, scanned at the outermost query level for
            ORDER BY and LIMIT clauses.
        column_order_matters: keep columns in SELECT order instead of searching
            for a column permutation. Under `extra_columns="tolerate"`,
            requires gold columns to appear in strictly increasing order inside
            the wider prediction.
        extra_columns: "reject" (default) or "tolerate" (returns
            "MATCH_EXTRA_COLUMNS" when prediction columns are a superset of
            gold columns with identical row counts and values).
        gold_columns: optional column names aligned with `expected_rows` (used
            to resolve ORDER BY sort keys when positional rows are passed).
        pred_columns: optional column names aligned with `agent_rows`.
        rel_tol: relative tolerance for approximate numeric cells (float /
            non-integer Decimal). Defaults to 1e-5.
        abs_tol: absolute tolerance for approximate numeric cells near zero.
            Defaults to 1e-12.

    Returns one of:
        MATCH               equivalent after canonicalization.
        MATCH_EXTRA_COLUMNS equivalent after projecting extra columns
                            (only when extra_columns="tolerate").
        MISMATCH            different row sets or shapes.
        EMPTY_BOTH          both 0 rows.
        EMPTY_ONE           only one side empty.
    """
    if not math.isfinite(rel_tol) or rel_tol < 0:
        raise ValueError(f"rel_tol must be finite and >= 0, got {rel_tol!r}")
    if not math.isfinite(abs_tol) or abs_tol < 0:
        raise ValueError(f"abs_tol must be finite and >= 0, got {abs_tol!r}")

    exp_raw, exp_cols = _extract_rows_and_columns(expected_rows, gold_columns)
    act_raw, _act_cols = _extract_rows_and_columns(agent_rows, pred_columns)

    if not exp_raw and not act_raw:
        return "EMPTY_BOTH"
    if not exp_raw or not act_raw:
        return "EMPTY_ONE"
    if len(exp_raw) != len(act_raw):
        return "MISMATCH"

    num_cols = len(exp_raw[0])
    num_pred = len(act_raw[0])
    if any(len(r) != num_cols for r in exp_raw) or any(len(r) != num_pred for r in act_raw):
        return "MISMATCH"

    allow_extra = extra_columns == "tolerate" and num_pred > num_cols
    if num_pred != num_cols and not allow_extra:
        return "MISMATCH"
    if num_cols == 0:
        return "MATCH_EXTRA_COLUMNS" if allow_extra else "MATCH"

    match_verdict = "MATCH_EXTRA_COLUMNS" if allow_extra else "MATCH"

    # Build typed cells and exact keys once in O(R * C)
    exp_cells = [tuple(_to_cell(v) for v in row) for row in exp_raw]
    act_cells = [tuple(_to_cell(v) for v in row) for row in act_raw]
    exp_exact = [tuple(_cell_exact_key(c) for c in row) for row in exp_cells]
    act_exact = [tuple(_cell_exact_key(c) for c in row) for row in act_cells]

    has_approx = (
        any(_cell_has_approx(c) for row in exp_cells for c in row)
        or any(_cell_has_approx(c) for row in act_cells for c in row)
    )
    rel_tol_dec = Decimal(str(rel_tol))
    abs_tol_dec = Decimal(str(abs_tol))

    clauses = extract_outer_clauses(gold_sql)
    order_matters = clauses.has_order_by
    sort_key_indices: tuple[int, ...] | None = None
    if order_matters:
        sort_key_indices = _resolve_order_by_indices(clauses, exp_cols, num_cols)

    tie_groups_exact: list[tuple[int, int]] | None = None
    if order_matters and sort_key_indices is not None:
        tie_groups_exact = _build_tie_groups_exact(exp_exact, sort_key_indices)
        # If every group has size 1, no ties exist in exact mode
        if all(e - s == 1 for s, e in tie_groups_exact):
            tie_groups_exact = None

    tie_groups_tol: list[tuple[int, int]] | None = None
    if has_approx and order_matters and sort_key_indices is not None:
        tie_groups_tol = _build_tie_groups_tol(exp_cells, sort_key_indices, rel_tol_dec, abs_tol_dec)
        if all(e - s == 1 for s, e in tie_groups_tol):
            tie_groups_tol = None

    # --- O(rows * cols) identity / prefix fast path ---
    if not allow_extra:
        if _rows_match_exact(exp_exact, act_exact, order_matters, tie_groups_exact):
            return "MATCH"
        if has_approx and _rows_match_tol(
            exp_cells, act_cells, order_matters, tie_groups_tol, rel_tol_dec, abs_tol_dec
        ):
            return "MATCH"
        if column_order_matters:
            return "MISMATCH"
    else:
        act_prefix_exact = [r[:num_cols] for r in act_exact]
        if _rows_match_exact(exp_exact, act_prefix_exact, order_matters, tie_groups_exact):
            return "MATCH_EXTRA_COLUMNS"
        if has_approx:
            act_prefix_cells = [r[:num_cols] for r in act_cells]
            if _rows_match_tol(
                exp_cells,
                act_prefix_cells,
                order_matters,
                tie_groups_tol,
                rel_tol_dec,
                abs_tol_dec,
            ):
                return "MATCH_EXTRA_COLUMNS"

    # --- General symmetry-breaking column search ---
    # Try exact search first (handles all non-approx cases and exact-equal floats fast)
    if _match_columns_exact(
        exp_exact,
        act_exact,
        order_matters,
        tie_groups_exact,
        column_order_matters,
        allow_extra,
    ):
        return match_verdict

    if has_approx and _match_columns_tol(
        exp_cells,
        act_cells,
        order_matters,
        tie_groups_tol,
        column_order_matters,
        allow_extra,
        rel_tol_dec,
        abs_tol_dec,
    ):
        return match_verdict

    return "MISMATCH"


def is_subset(
    small: Iterable[Mapping[str, Any] | Sequence[Any]],
    big: Iterable[Mapping[str, Any] | Sequence[Any]],
) -> bool:
    """True if every row in `small` appears in `big` under multiset semantics.

    Uses the same canonical normalization as compare(). A diagnosis helper
    (e.g. "did the prediction return a subset of the gold rows?"), not part of
    the verdict.
    """
    sc = Counter(row_to_tuple(r) for r in small)
    bc = Counter(row_to_tuple(r) for r in big)
    for k, v in sc.items():
        if bc[k] < v:
            return False
    return True
