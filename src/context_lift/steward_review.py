# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Business Steward Review Pack HTML generator, decision importer, and review
audit helpers.

Bridges SQL-authored candidate golds to non-SQL business stewards without
exposing raw PII or conflating AI pre-checks with human sign-off:

- `summarize_sql_contract`: pure-stdlib SQL analyzer that translates a query
  into a plain-English Answer Contract (metrics, sources, inclusions,
  exclusions, grain, ordering, and limit).
- `mask_preview_rows`: truncates result previews to at most 5 rows and masks
  emails, phone numbers, SSNs, UUIDs, long account/ID numbers, and sensitive
  PII columns before rendering.
- `render_steward_review_html`: writes a single offline, self-contained HTML
  review pack with collapsed SQL disclosures, separate AI pre-check badges vs
  `human_verified_by` sign-off, strict CSP, full HTML escaping, and offline
  `decisions.json` export.
- `import_steward_decisions`: imports exported `decisions.json` back into
  `review.csv` using `review.py` column conventions (`keep`, `reason`,
  `comment`, `source="reviewed"`, `human_verified_by`) so `review --harvest`
  and `review --sheet ... --out golds.csv` work out of the box.
- `compute_human_model_agreement`, `parse_gate_pass_funnel`, and
  `questions_are_near_duplicates`: hardened review audit and deduplication
  helpers ready for integration into `review.py`.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import csv
import difflib
import hashlib
import html
import json
import math
import os
import pathlib
import re
import tempfile
from typing import Any, Sequence

from .csv_safe import csv_safe_row, strip_csv_guard_row
from .io_atomic import atomic_write_text
from .metrics import z_for_confidence
from .review import (
    COMMENT_COLUMN,
    MODEL_SOURCE_PREFIX,
    NEAR_DUPLICATE_RATIO,
    NO,
    PERSON_SOURCE,
    YES,
    ordered_columns,
)

SCHEMA_VERSION = "1"
HUMAN_VERIFIED_COLUMN = "human_verified_by"
VALID_STEWARD_DECISIONS = frozenset({"approve", "wrong_definition", "not_a_question", "neither"})

# Exact CSP allowing self-contained offline styling and decision export while
# blocking all network, external script, image, font, base, form, and plugin egress.
STEWARD_HTML_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
    "base-uri 'none'; form-action 'none'; object-src 'none';"
)


# ---------------------------------------------------------------------------
# 1. Plain-English Answer Contract extractor
# ---------------------------------------------------------------------------

_LINE_COMMENT = re.compile(r"--[^\n]*")
_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_CTE_HEAD = re.compile(
    r"(?:\bWITH\b|,)\s*(?:RECURSIVE\s+)?([A-Za-z_]\w*)\s+AS\s*\(", re.I
)
_TABLE_REF = re.compile(
    r"\b(?:FROM|JOIN)\s+([`\"'\[]?[A-Za-z_][\w.\-`\"'\]]*)", re.I
)
_AGG_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Distinct count", re.compile(r"\bCOUNT\s*\(\s*DISTINCT\s+([^)]+)\)", re.I)),
    ("Count", re.compile(r"\bCOUNT\s*\(\s*([^)]+)\)", re.I)),
    ("Sum", re.compile(r"\bSUM\s*\(\s*([^)]+)\)", re.I)),
    ("Average", re.compile(r"\bAVG\s*\(\s*([^)]+)\)", re.I)),
    ("Minimum", re.compile(r"\bMIN\s*\(\s*([^)]+)\)", re.I)),
    ("Maximum", re.compile(r"\bMAX\s*\(\s*([^)]+)\)", re.I)),
)
_RATIO_PATTERN = re.compile(
    r"(?:SAFE_DIVIDE\s*\(\s*([^,]+),\s*([^)]+)\)|"
    r"((?:SUM|COUNT|AVG)\s*\([^)]*\))\s*/\s*(?:NULLIF\s*\(\s*)?"
    r"((?:SUM|COUNT|AVG)\s*\([^)]*\)))",
    re.I,
)
_ALIAS_TAIL = re.compile(r"\s+AS\s+[`\"']?([A-Za-z_]\w*)[`\"']?\s*$", re.I)


@dataclass(frozen=True)
class AnswerContract:
    """Plain-English contract describing what a SQL query measures."""

    summary: str
    metrics: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()
    inclusions: tuple[str, ...] = ()
    exclusions: tuple[str, ...] = ()
    grain: tuple[str, ...] = ()
    ordering: tuple[str, ...] = ()
    limit: int | None = None
    notes: tuple[str, ...] = ()
    join_rules: tuple[str, ...] = ()
    cte_steps: tuple[str, ...] = ()
    complex_sql_warning: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "summary": self.summary,
            "metrics": list(self.metrics),
            "sources": list(self.sources),
            "inclusions": list(self.inclusions),
            "exclusions": list(self.exclusions),
            "grain": list(self.grain),
            "ordering": list(self.ordering),
            "limit": self.limit,
            "notes": list(self.notes),
            "join_rules": list(self.join_rules),
            "cte_steps": list(self.cte_steps),
            "complex_sql_warning": self.complex_sql_warning,
        }


def compute_sql_sha256(sql: str) -> str:
    """Canonical SHA-256 hex digest binding a steward decision to exact gold SQL."""
    return hashlib.sha256((sql or "").strip().encode("utf-8")).hexdigest()


def _sql_hash_matches(stored_hash: str, raw_sql: str) -> bool:
    """Return True if stored_hash (64-char SHA-256 or legacy 12-char stamp) matches raw_sql."""
    stored = (stored_hash or "").strip().lower()
    if not stored:
        return True
    current = compute_sql_sha256(raw_sql)
    return stored == current or (len(stored) == 12 and current.startswith(stored))


def _extract_comments_and_clean_sql(sql: str) -> tuple[str, list[str]]:
    """Strip SQL comments outside single-quoted strings while keeping comment
    text as plain notes."""
    notes: list[str] = []
    out: list[str] = []
    i = 0
    n = len(sql)
    in_single = False
    while i < n:
        ch = sql[i]
        if in_single:
            out.append(ch)
            if ch == "'" and i + 1 < n and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            out.append(ch)
            i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            end = sql.find("\n", i + 2)
            if end < 0:
                end = n
            note = sql[i + 2 : end].strip()
            if note:
                notes.append(note)
            out.append(" ")
            i = end
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            if end < 0:
                note = sql[i + 2 :].strip()
                if note:
                    notes.append(note)
                break
            note = " ".join(sql[i + 2 : end].split())
            if note:
                notes.append(note)
            out.append(" ")
            i = end + 2
            continue
        out.append(ch)
        i += 1
    return "".join(out), notes


def _top_level_keyword_positions(sql: str, keywords: Sequence[str]) -> list[tuple[str, int, int]]:
    """Find top-level (paren depth 0, outside quotes) occurrences of SQL clause
    keywords, returning (keyword_upper, start_idx, end_idx)."""
    hits: list[tuple[str, int, int]] = []
    kw_patterns = [
        (kw, re.compile(r"\b" + r"\s+".join(kw.split()) + r"\b", re.I))
        for kw in keywords
    ]
    depth = 0
    in_single = False
    in_double = False
    in_backtick = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if in_single:
            if ch == "'" and i + 1 < n and sql[i + 1] == "'":
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == '"':
                in_double = False
            i += 1
            continue
        if in_backtick:
            if ch == "`":
                in_backtick = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "`":
            in_backtick = True
            i += 1
            continue
        if ch == "(":
            depth += 1
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0 and (ch.isalpha() or ch == "_"):
            matched = False
            for kw, pat in kw_patterns:
                m = pat.match(sql, i)
                if m:
                    # Ensure boundary before match
                    if i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] == "_"):
                        hits.append((kw, m.start(), m.end()))
                        i = m.end()
                        matched = True
                        break
            if matched:
                continue
        i += 1
    return hits


def _split_top_level(text: str, delimiter: str = ",") -> list[str]:
    """Split SQL text on a top-level delimiter outside parens and quotes."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_single = False
    in_double = False
    in_backtick = False
    i = 0
    n = len(text)
    dlen = len(delimiter)
    while i < n:
        ch = text[i]
        if in_single:
            buf.append(ch)
            if ch == "'" and i + 1 < n and text[i + 1] == "'":
                buf.append("'")
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            buf.append(ch)
            if ch == '"':
                in_double = False
            i += 1
            continue
        if in_backtick:
            buf.append(ch)
            if ch == "`":
                in_backtick = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if ch == "`":
            in_backtick = True
            buf.append(ch)
            i += 1
            continue
        if ch == "(":
            depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
            i += 1
            continue
        if depth == 0 and text[i : i + dlen] == delimiter:
            piece = "".join(buf).strip()
            if piece:
                parts.append(piece)
            buf = []
            i += dlen
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _split_top_level_and(clause: str) -> list[str]:
    """Split a WHERE or HAVING clause on top-level AND (preserving BETWEEN a AND b)."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_single = False
    in_between = False
    i = 0
    n = len(clause)
    and_pat = re.compile(r"\bAND\b", re.I)
    between_pat = re.compile(r"\bBETWEEN\b", re.I)
    while i < n:
        ch = clause[i]
        if in_single:
            buf.append(ch)
            if ch == "'" and i + 1 < n and clause[i + 1] == "'":
                buf.append("'")
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == "(":
            depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
            i += 1
            continue
        if depth == 0 and (i == 0 or not (clause[i - 1].isalnum() or clause[i - 1] == "_")):
            mb = between_pat.match(clause, i)
            if mb:
                in_between = True
                buf.append(clause[i : mb.end()])
                i = mb.end()
                continue
            ma = and_pat.match(clause, i)
            if ma:
                if in_between:
                    in_between = False
                    buf.append(clause[i : ma.end()])
                    i = ma.end()
                    continue
                piece = "".join(buf).strip()
                if piece:
                    parts.append(piece)
                buf = []
                i = ma.end()
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _clean_ident(expr: str) -> str:
    text = " ".join(expr.strip().split())
    text = text.replace("`", "").replace('"', "")
    return text


def _strip_table_alias(expr: str) -> str:
    cleaned = _clean_ident(expr)
    if re.fullmatch(r"[A-Za-z_]\w*\.[A-Za-z_]\w*", cleaned):
        return cleaned.split(".", 1)[1]
    return cleaned


def _find_matching_paren(text: str, open_idx: int) -> int:
    """Return index of the closing ')' matching `text[open_idx] == '('`, or -1."""
    depth = 0
    in_single = False
    in_double = False
    in_backtick = False
    i = open_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if in_single:
            if ch == "'" and i + 1 < n and text[i + 1] == "'":
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == '"':
                in_double = False
            i += 1
            continue
        if in_backtick:
            if ch == "`":
                in_backtick = False
            i += 1
            continue
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "`":
            in_backtick = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _unwrap_outer_parens(text: str) -> str:
    """Strip balanced outermost parentheses around `text`."""
    out = text.strip()
    while out.startswith("(") and out.endswith(")"):
        close_idx = _find_matching_paren(out, 0)
        if close_idx == len(out) - 1:
            out = out[1:-1].strip()
        else:
            break
    return out


def _extract_func_args(text: str, func_name: str) -> list[str] | None:
    """If `text` is a single call `func_name(arg1, arg2, ...)`, return top-level args."""
    cleaned = _unwrap_outer_parens(text)
    m = re.match(rf"^{re.escape(func_name)}\s*\(", cleaned, re.I)
    if not m:
        return None
    open_idx = m.end() - 1
    close_idx = _find_matching_paren(cleaned, open_idx)
    if close_idx != len(cleaned) - 1:
        return None
    inner = cleaned[open_idx + 1 : close_idx].strip()
    return _split_top_level(inner, ",")


def _unwrap_formatting_wrappers(text: str) -> str:
    """Peel outer ROUND/COALESCE/IFNULL/CAST wrappers and balanced parens."""
    cur = _unwrap_outer_parens(text)
    while True:
        prev = cur
        for fn in ("ROUND", "COALESCE", "IFNULL", "NULLIF"):
            args = _extract_func_args(cur, fn)
            if args and args[0].strip():
                cur = _unwrap_outer_parens(args[0])
                break
        else:
            cast_args = _extract_func_args(cur, "CAST")
            if cast_args and len(cast_args) == 1:
                m_as = re.search(
                    r"\s+AS\s+[A-Za-z_]\w*(?:\s*\([^()]*\))?\s*$",
                    cast_args[0],
                    re.I,
                )
                if m_as:
                    cur = _unwrap_outer_parens(cast_args[0][: m_as.start()])
        if cur == prev:
            break
    return cur


def _strip_scale_factor(expr: str) -> tuple[str, bool]:
    """Strip outer `* 100(.0)` / `100(.0) *` (pct=True) or `* 1.0` / `1.0 *`."""
    cur = expr.strip()
    is_pct = False
    while True:
        prev = cur
        m_lead_pct = re.match(r"^100(?:\.0+)?\s*\*\s*(.+)$", cur, re.S)
        if m_lead_pct:
            cur = _unwrap_outer_parens(m_lead_pct.group(1))
            is_pct = True
            continue
        m_trail_pct = re.match(r"^(.+?)\s*\*\s*100(?:\.0+)?$", cur, re.S)
        if m_trail_pct:
            cur = _unwrap_outer_parens(m_trail_pct.group(1))
            is_pct = True
            continue
        m_lead_one = re.match(r"^1(?:\.0+)\s*\*\s*(.+)$", cur, re.S)
        if m_lead_one:
            cur = _unwrap_outer_parens(m_lead_one.group(1))
            continue
        m_trail_one = re.match(r"^(.+?)\s*\*\s*1(?:\.0+)$", cur, re.S)
        if m_trail_one:
            cur = _unwrap_outer_parens(m_trail_one.group(1))
            continue
        if cur == prev:
            break
    return cur, is_pct


def _find_top_level_slash(text: str) -> int:
    """Return index of first top-level '/' operator outside quotes and parens, or -1."""
    depth = 0
    in_single = False
    in_double = False
    in_backtick = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_single:
            if ch == "'" and i + 1 < n and text[i + 1] == "'":
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == '"':
                in_double = False
            i += 1
            continue
        if in_backtick:
            if ch == "`":
                in_backtick = False
            i += 1
            continue
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "`":
            in_backtick = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and ch == "/":
            return i
        i += 1
    return -1


def _extract_ratio_parts(expr: str) -> tuple[str, str, bool] | None:
    """Extract (numerator, denominator, is_percentage) for SAFE_DIVIDE or `/` ratios."""
    core = _unwrap_formatting_wrappers(expr)
    is_pct = False

    # Case 1: top-level `/` (handles `100.0 * (SUM(...) - SUM(...)) / COUNT(*)`)
    slash_idx = _find_top_level_slash(core)
    if slash_idx > 0:
        raw_num = core[:slash_idx].strip()
        raw_den = core[slash_idx + 1 :].strip()
        raw_num, num_pct = _strip_scale_factor(raw_num)
        raw_den, den_pct = _strip_scale_factor(raw_den)
        is_pct = num_pct or den_pct
        num = _clean_ident(_unwrap_formatting_wrappers(raw_num))
        den = _clean_ident(_unwrap_formatting_wrappers(raw_den))
        if num and den and not re.fullmatch(r"[+-]?\d+(?:\.\d+)?", den):
            return num, den, is_pct

    # Case 2: scaled wrapper around SAFE_DIVIDE or parenthesized ratio
    unscaled, scale_pct = _strip_scale_factor(core)
    is_pct = is_pct or scale_pct
    unwrapped = _unwrap_formatting_wrappers(unscaled)

    safe_args = _extract_func_args(unwrapped, "SAFE_DIVIDE")
    if safe_args and len(safe_args) >= 2:
        raw_num, num_pct = _strip_scale_factor(safe_args[0])
        raw_den, den_pct = _strip_scale_factor(safe_args[1])
        num = _clean_ident(_unwrap_formatting_wrappers(raw_num))
        den = _clean_ident(_unwrap_formatting_wrappers(raw_den))
        if num and den:
            return num, den, is_pct or num_pct or den_pct

    if unwrapped != core:
        nested_slash = _find_top_level_slash(unwrapped)
        if nested_slash > 0:
            raw_num, num_pct = _strip_scale_factor(unwrapped[:nested_slash].strip())
            raw_den, den_pct = _strip_scale_factor(unwrapped[nested_slash + 1 :].strip())
            num = _clean_ident(_unwrap_formatting_wrappers(raw_num))
            den = _clean_ident(_unwrap_formatting_wrappers(raw_den))
            if num and den and not re.fullmatch(r"[+-]?\d+(?:\.\d+)?", den):
                return num, den, is_pct or num_pct or den_pct

    return None


_AGG_FUNC_HEAD = re.compile(r"\b(COUNT|SUM|AVG|MIN|MAX)\s*\(", re.I)
_AGG_LABELS = {
    "COUNT": "Count",
    "SUM": "Sum",
    "AVG": "Average",
    "MIN": "Minimum",
    "MAX": "Maximum",
}


def _find_first_agg(expr: str) -> tuple[str, str] | None:
    """Find the leftmost aggregate function call using paren-aware matching."""
    m = _AGG_FUNC_HEAD.search(expr)
    if not m:
        return None
    fn = m.group(1).upper()
    open_idx = m.end() - 1
    close_idx = _find_matching_paren(expr, open_idx)
    if close_idx < 0:
        return None
    inner = expr[open_idx + 1 : close_idx].strip()
    if fn == "COUNT" and re.match(r"^DISTINCT\b", inner, re.I):
        inner_clean = re.sub(r"^DISTINCT\s+", "", inner, count=1, flags=re.I).strip()
        return "Distinct count", _strip_table_alias(inner_clean)
    return _AGG_LABELS[fn], _strip_table_alias(inner)


def _extract_cte_bodies(clean_sql: str, _depth: int = 0) -> list[tuple[str, str]]:
    """Extract ordered (cte_name, cte_body_sql) pairs from a leading WITH clause."""
    if _depth > 8:
        return []
    text = clean_sql.lstrip()
    m_with = re.match(r"^WITH\b(?:\s+RECURSIVE\b)?", text, re.I)
    if not m_with:
        return []
    pos = m_with.end()
    n = len(text)
    ctes: list[tuple[str, str]] = []
    while pos < n:
        while pos < n and text[pos].isspace():
            pos += 1
        m_name = re.match(r"^[`\"]?([A-Za-z_]\w*)[`\"]?", text[pos:])
        if not m_name:
            break
        cte_name = m_name.group(1)
        pos += m_name.end()
        while pos < n and text[pos].isspace():
            pos += 1
        # Optional column list: WITH cte (col1, col2) AS (...)
        if pos < n and text[pos] == "(":
            col_close = _find_matching_paren(text, pos)
            if col_close < 0:
                break
            pos = col_close + 1
            while pos < n and text[pos].isspace():
                pos += 1
        m_as = re.match(r"^AS\b(?:\s+(?:NOT\s+)?MATERIALIZED\b)?", text[pos:], re.I)
        if not m_as:
            break
        pos += m_as.end()
        while pos < n and text[pos].isspace():
            pos += 1
        if pos >= n or text[pos] != "(":
            break
        close_idx = _find_matching_paren(text, pos)
        if close_idx < 0:
            break
        body = text[pos + 1 : close_idx].strip()
        if body:
            ctes.extend(_extract_cte_bodies(body, _depth + 1))
            ctes.append((cte_name, body))
        pos = close_idx + 1
        while pos < n and text[pos].isspace():
            pos += 1
        if pos < n and text[pos] == ",":
            pos += 1
            continue
        break
    return ctes


def _extract_clauses(clean_sql: str) -> dict[str, str]:
    """Extract outermost SELECT, FROM, WHERE, GROUP BY, HAVING, ORDER BY, LIMIT."""
    clauses_order = (
        "SELECT", "FROM", "WHERE", "GROUP BY", "HAVING",
        "QUALIFY", "ORDER BY", "LIMIT",
    )
    hits = _top_level_keyword_positions(clean_sql, clauses_order)
    # Use the outermost SELECT (after any WITH CTE definitions)
    select_idx = next((idx for idx, h in enumerate(hits) if h[0] == "SELECT"), None)
    if select_idx is None:
        return {}
    hits = hits[select_idx:]
    out: dict[str, str] = {}
    for idx, (kw, _start, end) in enumerate(hits):
        next_start = hits[idx + 1][1] if idx + 1 < len(hits) else len(clean_sql)
        body = clean_sql[end:next_start].strip().rstrip(";").strip()
        if kw not in out:
            out[kw] = body
    return out


_JOIN_KEYWORDS: tuple[str, ...] = (
    "LEFT OUTER JOIN",
    "RIGHT OUTER JOIN",
    "FULL OUTER JOIN",
    "LEFT JOIN",
    "RIGHT JOIN",
    "FULL JOIN",
    "INNER JOIN",
    "CROSS JOIN",
    "NATURAL JOIN",
    "JOIN",
)

_SQL_NON_ALIAS_KEYWORDS = frozenset({
    "ON", "USING", "WHERE", "GROUP", "ORDER", "HAVING", "LIMIT", "QUALIFY",
    "JOIN", "LEFT", "RIGHT", "FULL", "INNER", "OUTER", "CROSS", "NATURAL",
    "UNION", "INTERSECT", "EXCEPT", "SET", "VALUES", "SELECT", "FROM",
})

_VALID_START_COL = re.compile(
    r"(?:^|_)(?:valid_from|effective_from|eff_from|start_dt|start_date|"
    r"from_dt|from_date|valid_start|effective_start|eff_start|"
    r"begin_dt|begin_date|active_from)(?:$|_)",
    re.I,
)
_VALID_END_COL = re.compile(
    r"(?:^|_)(?:valid_to|valid_thru|valid_through|valid_until|"
    r"effective_to|eff_to|end_dt|end_date|to_dt|to_date|"
    r"valid_end|effective_end|eff_end|expire_dt|expiry_dt|"
    r"expires_at|active_to)(?:$|_)",
    re.I,
)
_CURRENT_FLAG_COL = re.compile(
    r"(?:^|_)(?:is_current|current_flag|current_flg|current_ind|"
    r"is_latest|latest_flag|is_active_version)(?:$|_)",
    re.I,
)
_SOFT_DELETE_TS_COL: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:^|_)(?:deleted_at|deleted_on|deleted_dt|deleted_ts|deleted_date|del_dt)(?:$|_)", re.I), "deleted"),
    (re.compile(r"(?:^|_)(?:voided_at|voided_on|void_dt|void_date|voided_ts)(?:$|_)", re.I), "voided"),
    (re.compile(r"(?:^|_)(?:cancelled_at|canceled_at|cancel_dt|cancelled_dt|canceled_dt|cancel_date)(?:$|_)", re.I), "cancelled"),
    (re.compile(r"(?:^|_)(?:archived_at|archived_on|archive_dt|archived_dt)(?:$|_)", re.I), "archived"),
    (re.compile(r"(?:^|_)(?:removed_at|deactivated_at|purged_at)(?:$|_)", re.I), "removed"),
)
_NEG_BOOL_FLAG_COL: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:^|_)(?:is_internal|internal_flag|internal_flg|internal_ind)(?:$|_)", re.I), "internal"),
    (re.compile(r"(?:^|_)(?:is_void|is_voided|void_flag|void_flg|void_ind)(?:$|_)", re.I), "void"),
    (re.compile(r"(?:^|_)(?:is_tax|tax_flag|tax_flg|tax_ind)(?:$|_)", re.I), "tax"),
    (re.compile(r"(?:^|_)(?:is_deleted|deleted_flag|deleted_flg|del_flag)(?:$|_)", re.I), "deleted"),
    (re.compile(r"(?:^|_)(?:is_test|is_testing|test_flag|test_flg|is_dummy|is_demo|is_sandbox|is_synthetic)(?:$|_)", re.I), "test"),
    (re.compile(r"(?:^|_)(?:is_spam|spam_flag|spam_flg)(?:$|_)", re.I), "spam"),
    (re.compile(r"(?:^|_)(?:is_bot|bot_flag|bot_flg)(?:$|_)", re.I), "bot"),
    (re.compile(r"(?:^|_)(?:is_archived|archived_flag|archived_flg)(?:$|_)", re.I), "archived"),
    (re.compile(r"(?:^|_)(?:is_cancelled|is_canceled|cancelled_flag|canceled_flag)(?:$|_)", re.I), "cancelled"),
    (re.compile(r"(?:^|_)(?:is_fraud|is_fraudulent|fraud_flag)(?:$|_)", re.I), "fraud"),
    (re.compile(r"(?:^|_)(?:is_excluded|excluded_flag)(?:$|_)", re.I), "excluded"),
    (re.compile(r"(?:^|_)(?:is_duplicate|is_dup|duplicate_flag)(?:$|_)", re.I), "duplicate"),
    (re.compile(r"(?:^|_)(?:is_reversed|is_reversal|reversed_flag)(?:$|_)", re.I), "reversed"),
    (re.compile(r"(?:^|_)(?:is_refund|is_refunded|refund_flag)(?:$|_)", re.I), "refund"),
    (re.compile(r"(?:^|_)(?:is_staff|is_employee|staff_flag)(?:$|_)", re.I), "staff"),
)
_FALSY_LITERALS = frozenset({"0", "'0'", "false", "'false'", "'f'", "'n'", "'no'"})
_TRUTHY_LITERALS = frozenset({"1", "'1'", "true", "'true'", "'t'", "'y'", "'yes'"})


def _normalize_table_key(raw: str) -> str:
    cleaned = raw.strip("`\"'[] ")
    if not cleaned:
        return ""
    parts = [p.strip("`\"'[]") for p in cleaned.split(".") if p.strip("`\"'[]")]
    return ".".join(parts[-2:]) if len(parts) >= 2 else (parts[-1] if parts else "")


def _strip_aliases_in_expr(
    expr: str,
    *,
    alias_map: dict[str, str] | None = None,
    keep_table_prefix: bool = False,
) -> str:
    """Strip table alias prefixes (such as l., fx., ap.) outside quoted strings
    while keeping string literals, decimal numbers, and column names intact.

    When `keep_table_prefix=True` (multi-table scope), resolve aliases via
    `alias_map` and preserve `table.column` qualifiers so predicates on
    identically named columns across joined tables stay unambiguous.
    """
    text = " ".join(expr.strip().split())
    if not text:
        return ""
    norm_aliases = {k.lower(): v for k, v in (alias_map or {}).items()}
    out: list[str] = []
    i = 0
    n = len(text)
    ident_re = re.compile(r"[`\"]?([A-Za-z_]\w*)[`\"]?")
    while i < n:
        ch = text[i]
        if ch == "'":
            out.append(ch)
            i += 1
            while i < n:
                out.append(text[i])
                if text[i] == "'" and i + 1 < n and text[i + 1] == "'":
                    out.append("'")
                    i += 2
                    continue
                if text[i] == "'":
                    i += 1
                    break
                i += 1
            continue
        prev_is_ident = bool(out) and (out[-1][-1].isalnum() or out[-1][-1] in ("_", "."))
        if not prev_is_ident and (ch.isalpha() or ch in ("_", "`", '"')):
            m1 = ident_re.match(text, i)
            if m1:
                pos = m1.end()
                parts = [m1.group(1)]
                while pos < n and text[pos] == ".":
                    m_next = ident_re.match(text, pos + 1)
                    if not m_next:
                        break
                    parts.append(m_next.group(1))
                    pos = m_next.end()
                if len(parts) >= 2:
                    if keep_table_prefix:
                        prefix_raw = parts[-2]
                        resolved = norm_aliases.get(prefix_raw.lower(), prefix_raw)
                        short_tbl = resolved.split(".")[-1]
                        out.append(f"{short_tbl}.{parts[-1]}")
                    else:
                        out.append(parts[-1])
                    i = pos
                    continue
                # Strip backticks/double-quotes on bare identifiers too
                if ch in ("`", '"'):
                    out.append(parts[0])
                    i = m1.end()
                    continue
        out.append(ch)
        i += 1
    return " ".join("".join(out).split())


def _split_top_level_or(clause: str) -> list[str]:
    """Split a boolean expression on top-level OR outside parens and quotes."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_single = False
    i = 0
    n = len(clause)
    or_pat = re.compile(r"\bOR\b", re.I)
    while i < n:
        ch = clause[i]
        if in_single:
            buf.append(ch)
            if ch == "'" and i + 1 < n and clause[i + 1] == "'":
                buf.append("'")
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == "(":
            depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
            i += 1
            continue
        if depth == 0 and (i == 0 or not (clause[i - 1].isalnum() or clause[i - 1] == "_")):
            mo = or_pat.match(clause, i)
            if mo:
                piece = "".join(buf).strip()
                if piece:
                    parts.append(piece)
                buf = []
                i = mo.end()
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _split_top_level_add_sub(expr: str) -> list[tuple[str, str]]:
    """Split an arithmetic expression on top-level binary + and - operators."""
    terms: list[tuple[str, str]] = []
    buf: list[str] = []
    sign = "+"
    depth = 0
    in_single = False
    in_double = False
    in_backtick = False
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if in_single:
            buf.append(ch)
            if ch == "'" and i + 1 < n and expr[i + 1] == "'":
                buf.append("'")
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            buf.append(ch)
            if ch == '"':
                in_double = False
            i += 1
            continue
        if in_backtick:
            buf.append(ch)
            if ch == "`":
                in_backtick = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if ch == "`":
            in_backtick = True
            buf.append(ch)
            i += 1
            continue
        if ch == "(":
            depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
            i += 1
            continue
        if depth == 0 and ch in ("+", "-"):
            left = "".join(buf).rstrip()
            # Treat as binary only when preceded by an operand (not start, operator,
            # keyword like THEN/ELSE/WHEN, or scientific exponent like 1e-5).
            is_sci = bool(left) and left[-1] in ("e", "E") and len(left) >= 2 and left[-2].isdigit()
            is_unary = (
                not left
                or left[-1] in ("(", ",", "*", "/", "+", "-", "=", "<", ">")
                or bool(re.search(r"\b(?:WHEN|THEN|ELSE|AND|OR|NOT|CASE|IN|AS)\s*$", left, re.I))
                or is_sci
            )
            if not is_unary:
                terms.append((sign, left.strip()))
                sign = ch
                buf = []
                i += 1
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        terms.append((sign, tail))
    return terms


def _parse_case_expr(text: str) -> tuple[list[tuple[str, str]], str | None] | None:
    """Parse a complete `CASE ... END` expression into ([(cond, val), ...], else_val)."""
    cleaned = _unwrap_outer_parens(text)
    if not re.match(r"^CASE\b", cleaned, re.I) or not re.search(r"\bEND\s*$", cleaned, re.I):
        return None
    # Scan tokens at paren depth 0 outside quotes, tracking nested CASE..END depth.
    tokens: list[tuple[str, int, int]] = []
    kw_pat = re.compile(r"\b(CASE|WHEN|THEN|ELSE|END)\b", re.I)
    depth_paren = 0
    depth_case = 0
    in_single = False
    in_double = False
    in_backtick = False
    i = 0
    n = len(cleaned)
    end_pos = -1
    while i < n:
        ch = cleaned[i]
        if in_single:
            if ch == "'" and i + 1 < n and cleaned[i + 1] == "'":
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == '"':
                in_double = False
            i += 1
            continue
        if in_backtick:
            if ch == "`":
                in_backtick = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "`":
            in_backtick = True
            i += 1
            continue
        if ch == "(":
            depth_paren += 1
            i += 1
            continue
        if ch == ")":
            depth_paren = max(0, depth_paren - 1)
            i += 1
            continue
        if depth_paren == 0 and (ch.isalpha() or ch == "_"):
            if i == 0 or not (cleaned[i - 1].isalnum() or cleaned[i - 1] == "_"):
                m = kw_pat.match(cleaned, i)
                if m:
                    kw = m.group(1).upper()
                    if kw == "CASE":
                        depth_case += 1
                        if depth_case == 1:
                            tokens.append((kw, m.start(), m.end()))
                    elif kw == "END":
                        if depth_case == 1:
                            tokens.append((kw, m.start(), m.end()))
                            end_pos = m.end()
                        depth_case = max(0, depth_case - 1)
                    elif depth_case == 1:
                        tokens.append((kw, m.start(), m.end()))
                    i = m.end()
                    continue
        i += 1
    if not tokens or tokens[0][0] != "CASE" or tokens[-1][0] != "END":
        return None
    if end_pos != len(cleaned.rstrip()):
        return None

    # Detect simple CASE <subject> WHEN <val> ... vs searched CASE WHEN <cond> ...
    first_when_idx = next((idx for idx, t in enumerate(tokens) if t[0] == "WHEN"), None)
    if first_when_idx is None:
        return None
    subject = cleaned[tokens[0][2] : tokens[first_when_idx][1]].strip()

    branches: list[tuple[str, str]] = []
    else_val: str | None = None
    idx = first_when_idx
    while idx < len(tokens) - 1:
        kw, _st, en = tokens[idx]
        if kw == "WHEN":
            if idx + 1 >= len(tokens) or tokens[idx + 1][0] != "THEN":
                return None
            cond_raw = cleaned[en : tokens[idx + 1][1]].strip()
            then_en = tokens[idx + 1][2]
            next_st = tokens[idx + 2][1] if idx + 2 < len(tokens) else tokens[-1][1]
            val_raw = cleaned[then_en:next_st].strip()
            cond = f"{subject} = {cond_raw}" if subject else cond_raw
            branches.append((cond, val_raw))
            idx += 2
        elif kw == "ELSE":
            else_val = cleaned[en : tokens[-1][1]].strip()
            break
        else:
            idx += 1
    return (branches, else_val) if branches else None


def _unwrap_col_expr(expr: str) -> str:
    """Peel COALESCE/IFNULL/LOWER/UPPER/TRIM/CAST wrappers around a column expression."""
    cur = _unwrap_outer_parens(expr)
    while True:
        prev = cur
        for fn in ("COALESCE", "IFNULL", "NVL", "LOWER", "UPPER", "TRIM", "LTRIM", "RTRIM"):
            args = _extract_func_args(cur, fn)
            if args and args[0].strip():
                cur = _unwrap_outer_parens(args[0])
                break
        else:
            for fn in ("CAST", "SAFE_CAST"):
                cast_args = _extract_func_args(cur, fn)
                if cast_args and len(cast_args) == 1:
                    m_as = re.search(
                        r"\s+AS\s+[A-Za-z_]\w*(?:\s*\([^()]*\))?\s*$",
                        cast_args[0],
                        re.I,
                    )
                    if m_as:
                        cur = _unwrap_outer_parens(cast_args[0][: m_as.start()])
                        break
        if cur == prev:
            break
    return cur


def _is_literal_or_const(expr: str) -> bool:
    """True when `expr` is a literal or constant expression (not a table column)."""
    text = _unwrap_outer_parens(expr).strip()
    if not text:
        return True
    if re.fullmatch(r"'(?:''|[^'])*'", text):
        return True
    if re.fullmatch(r"[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", text):
        return True
    low = text.lower()
    if low in ("true", "false", "null", "current_date", "current_timestamp", "current_time"):
        return True
    if re.match(r"^(?:date|timestamp|datetime|time|interval)\s+'", text, re.I):
        return True
    if re.match(r"^(?:current_date|current_timestamp|now|getdate|today)\s*\(\s*\)$", text, re.I):
        return True
    return False


def _parse_table_and_alias(spec: str) -> tuple[str, str]:
    """Parse `table_name [AS alias]` or `(subquery) [AS alias]` into (table_key, alias)."""
    cleaned = spec.strip()
    if not cleaned:
        return "", ""
    if cleaned.startswith("("):
        close_idx = _find_matching_paren(cleaned, 0)
        if close_idx < 0:
            return "", ""
        tail = cleaned[close_idx + 1 :].strip()
        m_al = re.match(r"^(?:AS\s+)?[`\"]?([A-Za-z_]\w*)[`\"]?", tail, re.I)
        alias = m_al.group(1) if m_al and m_al.group(1).upper() not in _SQL_NON_ALIAS_KEYWORDS else ""
        return alias or "subquery", alias
    m_tbl = re.match(r"^([`\"'\[]?[A-Za-z_][\w.\-`\"'\]]*)", cleaned)
    if not m_tbl:
        return "", ""
    table_key = _normalize_table_key(m_tbl.group(1))
    rest = cleaned[m_tbl.end() :].strip()
    alias = ""
    if rest:
        m_al = re.match(r"^(?:AS\s+)?[`\"]?([A-Za-z_]\w*)[`\"]?", rest, re.I)
        if m_al and m_al.group(1).upper() not in _SQL_NON_ALIAS_KEYWORDS:
            alias = m_al.group(1)
    if not alias and table_key:
        alias = table_key.split(".")[-1]
    return table_key, alias


def _extract_from_joins(from_clause: str) -> tuple[dict[str, str], list[dict[str, str]]]:
    """Parse a FROM clause into (alias_map, joins) where each join carries
    `join_kind`, `target_table`, `alias`, and `on_clause`."""
    if not from_clause or not from_clause.strip():
        return {}, []
    alias_map: dict[str, str] = {}
    joins: list[dict[str, str]] = []
    hits = _top_level_keyword_positions(from_clause, _JOIN_KEYWORDS)

    base_part = from_clause[: hits[0][1]].strip() if hits else from_clause.strip()
    for piece in _split_top_level(base_part, ","):
        t_key, t_alias = _parse_table_and_alias(piece)
        if t_key:
            short = t_key.split(".")[-1].lower()
            alias_map[short] = t_key
            if t_alias:
                alias_map[t_alias.lower()] = t_key

    for idx, (kw, _start, end) in enumerate(hits):
        next_start = hits[idx + 1][1] if idx + 1 < len(hits) else len(from_clause)
        seg = from_clause[end:next_start].strip()
        kw_upper = " ".join(kw.upper().split())
        if "LEFT" in kw_upper:
            join_kind = "left join"
        elif "RIGHT" in kw_upper:
            join_kind = "right join"
        elif "FULL" in kw_upper:
            join_kind = "full join"
        elif "CROSS" in kw_upper:
            join_kind = "cross join"
        else:
            join_kind = "join"

        cond_hits = _top_level_keyword_positions(seg, ("ON", "USING"))
        if cond_hits:
            first_kw, c_start, c_end = cond_hits[0]
            target_spec = seg[:c_start].strip()
            on_clause = seg[c_end:].strip() if first_kw == "ON" else ""
        else:
            target_spec = seg
            on_clause = ""

        t_key, t_alias = _parse_table_and_alias(target_spec)
        if t_key:
            short = t_key.split(".")[-1].lower()
            alias_map[short] = t_key
            if t_alias:
                alias_map[t_alias.lower()] = t_key
        if on_clause:
            joins.append({
                "join_kind": join_kind,
                "target_table": t_key or t_alias or "joined table",
                "alias": t_alias,
                "on_clause": on_clause,
            })
    return alias_map, joins


def _find_top_level_comparison(pred: str) -> tuple[str, str, str] | None:
    """Split a single comparison `lhs <op> rhs` at paren depth 0 outside quotes."""
    text = _unwrap_outer_parens(pred)
    if not text:
        return None
    depth = 0
    in_single = False
    in_double = False
    in_backtick = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_single:
            if ch == "'" and i + 1 < n and text[i + 1] == "'":
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == '"':
                in_double = False
            i += 1
            continue
        if in_backtick:
            if ch == "`":
                in_backtick = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "`":
            in_backtick = True
            i += 1
            continue
        if ch == "(":
            depth += 1
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0:
            two = text[i : i + 2]
            if two in ("!=", "<>", ">=", "<="):
                lhs = text[:i].strip()
                rhs = text[i + 2 :].strip()
                if lhs and rhs:
                    return lhs, two, rhs
            if ch in ("=", ">", "<"):
                lhs = text[:i].strip()
                rhs = text[i + 1 :].strip()
                if lhs and rhs:
                    return lhs, ch, rhs
        i += 1
    return None


def _split_col_ref(expr: str) -> tuple[str, str] | None:
    """If `expr` (after unwrapping casts/case funcs) is a column reference, return (alias, col)."""
    core = _unwrap_col_expr(expr)
    cleaned = _clean_ident(core)
    if not cleaned or _is_literal_or_const(cleaned):
        return None
    m_qual = re.fullmatch(r"([A-Za-z_]\w*)\.([A-Za-z_]\w*)", cleaned)
    if m_qual:
        return m_qual.group(1).lower(), m_qual.group(2)
    m_bare = re.fullmatch(r"([A-Za-z_]\w*)", cleaned)
    if m_bare and m_bare.group(1).upper() not in _SQL_NON_ALIAS_KEYWORDS:
        return "", m_bare.group(1)
    return None


def _is_equi_join_key_pred(pred: str) -> bool:
    """True when `pred` is a pure cross-table equi-join key link (e.g. a.id = b.id)."""
    if len(_split_top_level_or(pred)) > 1:
        return False
    comp = _find_top_level_comparison(pred)
    if comp is None:
        return False
    lhs, op, rhs = comp
    if op != "=":
        return False
    if _is_literal_or_const(lhs) or _is_literal_or_const(rhs):
        return False
    left_ref = _split_col_ref(lhs)
    right_ref = _split_col_ref(rhs)
    if left_ref is None or right_ref is None:
        return False
    l_alias, _l_col = left_ref
    r_alias, _r_col = right_ref
    # Same-table equality (e.g. t.created_dt = t.updated_dt) is a filter, not a join key.
    if l_alias and r_alias and l_alias == r_alias:
        return False
    return True


def _extract_interval_bound(
    pred: str,
    target_alias: str = "",
) -> tuple[str, str, str, bool] | None:
    """Detect one half of an SCD-2 / date-as-of join interval.

    Returns (bound_kind: 'lower' | 'upper', date_col, bound_col, open_ended) or None.
    """
    text = _unwrap_outer_parens(pred)
    # Handle open-ended OR form: `(valid_to IS NULL OR txn_dt < valid_to)`
    or_parts = _split_top_level_or(text)
    if len(or_parts) == 2:
        null_col = ""
        cmp_part = ""
        for part in or_parts:
            p = _unwrap_outer_parens(part)
            m_null = re.match(r"^(.+?)\s+IS\s+NULL$", p, re.I)
            if m_null:
                null_ref = _split_col_ref(m_null.group(1))
                if null_ref:
                    null_col = null_ref[1].lower()
            else:
                cmp_part = p
        if null_col and cmp_part:
            inner = _extract_interval_bound(cmp_part, target_alias=target_alias)
            if inner and inner[0] == "upper" and inner[2].lower() == null_col:
                return ("upper", inner[1], inner[2], True)
        return None

    comp = _find_top_level_comparison(text)
    if comp is None:
        return None
    lhs, op, rhs = comp
    if op not in (">=", ">", "<=", "<"):
        return None
    if _is_literal_or_const(lhs) or _is_literal_or_const(rhs):
        return None

    open_ended = bool(
        _extract_func_args(lhs, "COALESCE")
        or _extract_func_args(rhs, "COALESCE")
        or _extract_func_args(lhs, "IFNULL")
        or _extract_func_args(rhs, "IFNULL")
    )
    l_ref = _split_col_ref(lhs)
    r_ref = _split_col_ref(rhs)
    if l_ref is None or r_ref is None:
        return None
    l_al, l_col = l_ref
    r_al, r_col = r_ref
    t_al = target_alias.lower()

    # Check lower bound: date >= start  OR  start <= date
    if op in (">=", ">"):
        if _VALID_START_COL.search(r_col) or (t_al and r_al == t_al and l_al != t_al and not _VALID_END_COL.search(r_col)):
            return ("lower", l_col, r_col, False)
        if _VALID_END_COL.search(l_col) or (t_al and l_al == t_al and r_al != t_al and not _VALID_START_COL.search(l_col)):
            return ("upper", r_col, l_col, open_ended)
    if op in ("<=", "<"):
        if _VALID_END_COL.search(r_col) or (t_al and r_al == t_al and l_al != t_al and not _VALID_START_COL.search(r_col)):
            return ("upper", l_col, r_col, open_ended)
        if _VALID_START_COL.search(l_col) or (t_al and l_al == t_al and r_al != t_al and not _VALID_END_COL.search(l_col)):
            return ("lower", r_col, l_col, False)
    return None


def _pair_scd2_predicates(
    preds: list[str],
    target_alias: str = "",
) -> tuple[list[str], list[str]]:
    """Pair SCD-2 / date-as-of predicates into plain-English rules.

    Returns (scd2_rules, remaining_predicates).
    """
    scd2_rules: list[str] = []
    consumed: set[int] = set()

    # Pass 1: BETWEEN valid_from AND valid_to
    between_re = re.compile(r"^(.+?)\s+BETWEEN\s+(.+?)\s+AND\s+(.+)$", re.I)
    for idx, pred in enumerate(preds):
        text = _unwrap_outer_parens(pred)
        mb = between_re.match(text)
        if not mb:
            continue
        date_ref = _split_col_ref(mb.group(1))
        lo_raw = mb.group(2).strip()
        hi_raw = mb.group(3).strip()
        if _is_literal_or_const(lo_raw) or _is_literal_or_const(hi_raw):
            continue
        lo_ref = _split_col_ref(lo_raw)
        hi_ref = _split_col_ref(hi_raw)
        if date_ref and lo_ref and hi_ref:
            is_validity = (
                bool(_VALID_START_COL.search(lo_ref[1]))
                or bool(_VALID_END_COL.search(hi_ref[1]))
                or (target_alias and lo_ref[0] == target_alias.lower() and hi_ref[0] == target_alias.lower())
            )
            if is_validity:
                consumed.add(idx)
                scd2_rules.append(
                    f"matched as of {date_ref[1]} between {lo_ref[1]} and {hi_ref[1]} (effective-dated)"
                )

    # Pass 2: paired lower (>= / >) and upper (< / <= / IS NULL OR <) bounds
    lowers: list[tuple[int, str, str]] = []
    uppers: list[tuple[int, str, str, bool]] = []
    for idx, pred in enumerate(preds):
        if idx in consumed:
            continue
        bound = _extract_interval_bound(pred, target_alias=target_alias)
        if bound is None:
            continue
        kind, d_col, b_col, open_ended = bound
        if kind == "lower":
            lowers.append((idx, d_col, b_col))
        else:
            uppers.append((idx, d_col, b_col, open_ended))

    for l_idx, d_col, start_col in lowers:
        if l_idx in consumed:
            continue
        match_upper = next(
            (u for u in uppers if u[0] not in consumed and u[1].lower() == d_col.lower()),
            None,
        )
        if match_upper is not None:
            u_idx, _ud, end_col, open_ended = match_upper
            consumed.add(l_idx)
            consumed.add(u_idx)
            if open_ended:
                scd2_rules.append(
                    f"matched as of {d_col} between {start_col} and {end_col} "
                    f"(open-ended when {end_col} is empty)"
                )
            else:
                scd2_rules.append(
                    f"matched as of {d_col} between {start_col} and {end_col} (effective-dated)"
                )

    remaining = [p for idx, p in enumerate(preds) if idx not in consumed]
    return scd2_rules, remaining


def _humanize_value_expr(val: str) -> str:
    """Strip wrappers and table aliases from a predicate RHS value cleanly."""
    cleaned = _unwrap_outer_parens(val)
    for fn in ("COALESCE", "IFNULL", "NVL"):
        args = _extract_func_args(cleaned, fn)
        if args and args[0].strip():
            first = _strip_aliases_in_expr(args[0])
            if len(args) >= 2 and args[1].strip():
                second = _strip_aliases_in_expr(args[1])
                return f"{first} (default {second})"
            return first
    for fn in ("CAST", "SAFE_CAST"):
        cast_args = _extract_func_args(cleaned, fn)
        if cast_args and len(cast_args) == 1:
            m_as = re.search(
                r"\s+AS\s+[A-Za-z_]\w*(?:\s*\([^()]*\))?\s*$",
                cast_args[0],
                re.I,
            )
            if m_as:
                return _strip_aliases_in_expr(cast_args[0][: m_as.start()])
    return _strip_aliases_in_expr(cleaned)


def describe_boolean(
    expr: str,
    *,
    alias_map: dict[str, str] | None = None,
    keep_table_prefix: bool = False,
    top_level_either: bool = False,
) -> tuple[str, str]:
    """Translate a SQL boolean predicate (possibly nested AND/OR) into plain
    English while preserving SQL precedence: top-level OR is split first and
    grouped AND branches are parenthesized; AND operands that contain top-level
    OR are parenthesized so `a OR b AND c` and `(a OR b) AND c` produce distinct
    descriptions.
    """
    text = _unwrap_outer_parens(" ".join((expr or "").strip().split()))
    if not text:
        return "inclusion", ""

    or_parts = _split_top_level_or(text)
    if len(or_parts) > 1:
        branch_descs: list[str] = []
        for branch in or_parts:
            branch_clean = _unwrap_outer_parens(branch)
            and_sub = _split_top_level_and(branch_clean)
            if len(and_sub) > 1:
                _, desc = describe_boolean(
                    branch_clean,
                    alias_map=alias_map,
                    keep_table_prefix=keep_table_prefix,
                    top_level_either=False,
                )
                if desc:
                    branch_descs.append(f"({desc})")
            else:
                _, desc = describe_boolean(
                    branch_clean,
                    alias_map=alias_map,
                    keep_table_prefix=keep_table_prefix,
                    top_level_either=False,
                )
                if desc:
                    branch_descs.append(desc)
        if not branch_descs:
            return "inclusion", ""
        if top_level_either:
            return "inclusion", "EITHER " + ", OR ".join(branch_descs)
        return "inclusion", " or ".join(branch_descs)

    and_parts = _split_top_level_and(text)
    if len(and_parts) > 1:
        part_res: list[tuple[str, str]] = []
        for part in and_parts:
            part_clean = _unwrap_outer_parens(part)
            has_inner_or = len(_split_top_level_or(part_clean)) > 1
            kind, desc = describe_boolean(
                part_clean,
                alias_map=alias_map,
                keep_table_prefix=keep_table_prefix,
                top_level_either=False,
            )
            if desc:
                if has_inner_or:
                    desc = f"({desc})"
                part_res.append((kind, desc))
        if not part_res:
            return "inclusion", ""
        all_excl = all(k == "exclusion" for k, _ in part_res)
        return ("exclusion" if all_excl else "inclusion"), " and ".join(d for _, d in part_res)

    return _classify_atomic_predicate(
        text,
        alias_map=alias_map,
        keep_table_prefix=keep_table_prefix,
    )


def _classify_predicate(
    pred: str,
    *,
    alias_map: dict[str, str] | None = None,
    keep_table_prefix: bool = False,
) -> tuple[str, str]:
    """Return ('exclusion' | 'inclusion', plain_english_text) for one predicate."""
    return describe_boolean(
        pred,
        alias_map=alias_map,
        keep_table_prefix=keep_table_prefix,
        top_level_either=False,
    )


def _classify_atomic_predicate(
    text: str,
    *,
    alias_map: dict[str, str] | None = None,
    keep_table_prefix: bool = False,
) -> tuple[str, str]:
    """Classify a single atomic SQL predicate without top-level AND/OR."""
    def _col(raw: str) -> str:
        return _strip_aliases_in_expr(
            _unwrap_col_expr(raw),
            alias_map=alias_map,
            keep_table_prefix=keep_table_prefix,
        )

    def _expr(raw: str) -> str:
        return _strip_aliases_in_expr(
            raw,
            alias_map=alias_map,
            keep_table_prefix=keep_table_prefix,
        )

    # Explicit exclusions first
    m = re.match(r"^(.+?)\s+NOT\s+IN\s*\((.+)\)$", text, re.I)
    if m:
        col = _col(m.group(1))
        vals = _expr(_clean_ident(m.group(2)))
        return "exclusion", f"excludes {col} in ({vals})"

    m = re.match(r"^(.+?)\s*(?:!=|<>)\s*(.+)$", text)
    if m:
        col = _col(m.group(1))
        val = _humanize_value_expr(m.group(2))
        return "exclusion", f"excludes {col} = {val}"

    m = re.match(r"^(.+?)\s+NOT\s+I?LIKE\s+(.+)$", text, re.I)
    if m:
        col = _col(m.group(1))
        val = _humanize_value_expr(m.group(2))
        return "exclusion", f"excludes {col} matching {val}"

    m = re.match(r"^(.+?)\s+IS\s+NOT\s+NULL$", text, re.I)
    if m:
        col = _col(m.group(1))
        return "exclusion", f"excludes missing {col}"

    m = re.match(r"^NOT\s+(.+)$", text, re.I)
    if m:
        inner = _unwrap_outer_parens(m.group(1))
        return "exclusion", f"excludes {_expr(inner)}"

    # IS NULL: soft-delete / void / cancel timestamps are exclusions; other columns are inclusions
    m = re.match(r"^(.+?)\s+IS\s+NULL$", text, re.I)
    if m:
        col = _col(m.group(1))
        col_leaf = col.rsplit(".", 1)[-1]
        for pat, label in _SOFT_DELETE_TS_COL:
            if pat.search(col_leaf):
                return "exclusion", f"excludes {label} rows (keeps only rows with no {col_leaf})"
        return "inclusion", f"{col} is empty"

    # Inclusions
    m = re.match(r"^(.+?)\s+IN\s*\((.+)\)$", text, re.I)
    if m:
        col = _col(m.group(1))
        vals = _expr(_clean_ident(m.group(2)))
        return "inclusion", f"{col} in ({vals})"

    m = re.match(r"^(.+?)\s+BETWEEN\s+(.+?)\s+AND\s+(.+)$", text, re.I)
    if m:
        col = _col(m.group(1))
        lo = _humanize_value_expr(m.group(2))
        hi = _humanize_value_expr(m.group(3))
        return "inclusion", f"{col} between {lo} and {hi}"

    comp = _find_top_level_comparison(text)
    if comp is not None:
        lhs_raw, op, rhs_raw = comp
        col = _col(lhs_raw)
        col_leaf = col.rsplit(".", 1)[-1]
        val = _humanize_value_expr(rhs_raw)
        if op == "=":
            val_low = val.strip().lower()
            if val_low in _FALSY_LITERALS:
                for pat, noun in _NEG_BOOL_FLAG_COL:
                    if pat.search(col_leaf):
                        return "exclusion", f"excludes {noun} rows (keeps only rows where {col_leaf} = {val})"
            if val_low in _TRUTHY_LITERALS and _CURRENT_FLAG_COL.search(col_leaf):
                return "inclusion", f"current record only ({col_leaf} equals {val})"
        op_words = {
            "=": "equals",
            ">=": "at least",
            "<=": "at most",
            ">": "greater than",
            "<": "before / less than",
        }
        return "inclusion", f"{col} {op_words[op]} {val}"

    return "inclusion", _expr(_clean_ident(text))


@dataclass
class _CteProfile:
    """Structured plain-English summary of a single CTE definition."""

    name: str
    real_sources: tuple[str, ...]
    grain: tuple[str, ...]
    inclusions: tuple[str, ...]
    exclusions: tuple[str, ...]
    join_rules: tuple[str, ...]
    col_descs: dict[str, str]
    col_raw_exprs: dict[str, str]
    metric_descs: tuple[str, ...]
    has_agg: bool
    upstream_ctes: tuple[str, ...] = ()


@dataclass
class _ExprContext:
    """Mutable collection context passed while humanizing one SELECT expression."""

    cte_profiles: dict[str, _CteProfile]
    alias_map: dict[str, str]
    used_zero_fallback: bool = False
    inline_exclusions: list[str] = None  # type: ignore[assignment]
    referenced_ctes: list[str] = None  # type: ignore[assignment]
    expand_cte_inline: bool = False
    group_cols: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.inline_exclusions is None:
            self.inline_exclusions = []
        if self.referenced_ctes is None:
            self.referenced_ctes = []


def _resolve_cte_col_ref(
    expr: str,
    ctx: _ExprContext,
) -> tuple[_CteProfile, str] | None:
    """If `expr` refers to a column exported by a CTE, return (cte_profile, col_name)."""
    if not ctx.cte_profiles:
        return None
    cleaned = _clean_ident(_unwrap_outer_parens(expr))
    m_qual = re.fullmatch(r"([A-Za-z_]\w*)\.([A-Za-z_]\w*)", cleaned)
    if m_qual:
        al = m_qual.group(1).lower()
        col = m_qual.group(2)
        target = ctx.alias_map.get(al, al).split(".")[-1].lower()
        profile = ctx.cte_profiles.get(target) or ctx.cte_profiles.get(al)
        if profile is not None and col.lower() in profile.col_descs:
            return profile, col
        return None
    m_bare = re.fullmatch(r"([A-Za-z_]\w*)", cleaned)
    if m_bare:
        col = m_bare.group(1)
        scoped_names = {v.split(".")[-1].lower() for v in ctx.alias_map.values() if v}
        scoped_matches = [
            p for name, p in ctx.cte_profiles.items()
            if name in scoped_names and col.lower() in p.col_descs
        ]
        if len(scoped_matches) == 1:
            return scoped_matches[0], col
        matches = [p for p in ctx.cte_profiles.values() if col.lower() in p.col_descs]
        if len(matches) == 1:
            return matches[0], col
    return None


def _sole_grouped_cte(ctx: _ExprContext) -> _CteProfile | None:
    """Return the sole FROM-target CTE when it carries an explicit GROUP BY grain."""
    if not ctx.cte_profiles or not ctx.alias_map:
        return None
    targets = list(dict.fromkeys(v.split(".")[-1].lower() for v in ctx.alias_map.values() if v))
    if len(targets) != 1:
        return None
    profile = ctx.cte_profiles.get(targets[0])
    if profile is not None and profile.grain:
        return profile
    return None


def _has_top_level_add_sub_words(text: str) -> bool:
    """True when `text` contains binary `plus` or `minus` at parenthesis depth 0."""
    depth = 0
    in_single = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_single:
            if ch == "'" and i + 1 < n and text[i + 1] == "'":
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0:
            if text[i : i + 6] == " plus " or text[i : i + 7] == " minus ":
                return True
        i += 1
    return False


def _split_top_level_mul(expr: str) -> list[str]:
    """Split an expression on top-level `*` operators outside parens and quotes."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_single = False
    in_double = False
    in_backtick = False
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if in_single:
            buf.append(ch)
            if ch == "'" and i + 1 < n and expr[i + 1] == "'":
                buf.append("'")
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            buf.append(ch)
            if ch == '"':
                in_double = False
            i += 1
            continue
        if in_backtick:
            buf.append(ch)
            if ch == "`":
                in_backtick = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if ch == "`":
            in_backtick = True
            buf.append(ch)
            i += 1
            continue
        if ch == "(":
            depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
            i += 1
            continue
        if depth == 0 and ch == "*":
            piece = "".join(buf).strip()
            if piece:
                parts.append(piece)
                buf = []
                i += 1
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _humanize_func_expr(core: str, ctx: _ExprContext) -> str | None:
    """Humanize common scalar SQL wrappers (COALESCE, CAST, ROUND, DATE_TRUNC, EXTRACT)."""
    for fn in ("COALESCE", "IFNULL", "NVL"):
        args = _extract_func_args(core, fn)
        if args and args[0].strip():
            if len(args) >= 3:
                last = args[-1].strip()
                if last in ("0", "0.0", "0.00"):
                    ctx.used_zero_fallback = True
                    items = [_humanize_sql_expr(a, ctx) for a in args[:-1] if a.strip()]
                    return f"first available of {', '.join(items)}" if len(items) > 1 else items[0]
                items = [_humanize_sql_expr(a, ctx) for a in args if a.strip()]
                return f"first available of {', '.join(items)}"
            first = _humanize_sql_expr(args[0], ctx)
            if len(args) >= 2 and args[1].strip() in ("0", "0.0", "0.00"):
                ctx.used_zero_fallback = True
                return first
            if len(args) >= 2 and args[1].strip():
                second = _humanize_sql_expr(args[1], ctx)
                return f"{first} (or {second} if missing)"
            return first

    for fn in ("ROUND", "NULLIF"):
        args = _extract_func_args(core, fn)
        if args and args[0].strip():
            return _humanize_sql_expr(args[0], ctx)

    for fn in ("CAST", "SAFE_CAST"):
        cast_args = _extract_func_args(core, fn)
        if cast_args and len(cast_args) == 1:
            m_as = re.search(
                r"\s+AS\s+[A-Za-z_]\w*(?:\s*\([^()]*\))?\s*$",
                cast_args[0],
                re.I,
            )
            if m_as:
                return _humanize_sql_expr(cast_args[0][: m_as.start()], ctx)

    trunc_args = _extract_func_args(core, "DATE_TRUNC")
    if trunc_args and len(trunc_args) >= 2:
        unit = trunc_args[0].strip().strip("'\"")
        col = _strip_aliases_in_expr(trunc_args[1])
        return f"{unit} of {col}"

    ext_args = _extract_func_args(core, "EXTRACT")
    if ext_args and len(ext_args) == 1:
        m_ext = re.match(r"^([A-Za-z_]+)\s+FROM\s+(.+)$", ext_args[0].strip(), re.I)
        if m_ext:
            return f"{m_ext.group(1).lower()} of {_strip_aliases_in_expr(m_ext.group(2))}"

    return None


def _humanize_agg_call(core: str, ctx: _ExprContext, *, in_ratio_den: bool = False) -> str | None:
    """If `core` is a single aggregate call like SUM(...), COUNT(...), AVG(...),
    optionally followed by `FILTER (WHERE ...)`, humanize it."""
    m = re.match(r"^(COUNT|SUM|AVG|MIN|MAX)\s*\(", core, re.I)
    if not m:
        return None
    open_idx = m.end() - 1
    close_idx = _find_matching_paren(core, open_idx)
    if close_idx < 0:
        return None
    filter_where: str | None = None
    if close_idx != len(core) - 1:
        tail = core[close_idx + 1 :].strip()
        m_filt = re.match(r"^FILTER\s*\(", tail, re.I)
        if not m_filt:
            return None
        f_open = m_filt.end() - 1
        f_close = _find_matching_paren(tail, f_open)
        if f_close != len(tail) - 1:
            return None
        f_inner = tail[f_open + 1 : f_close].strip()
        m_where = re.match(r"^WHERE\s+(.+)$", f_inner, re.I | re.S)
        if not m_where:
            return None
        filter_where = m_where.group(1).strip()
    fn = m.group(1).upper()
    inner_raw = core[open_idx + 1 : close_idx].strip()

    is_distinct = False
    if fn == "COUNT" and re.match(r"^DISTINCT\b", inner_raw, re.I):
        is_distinct = True
        inner_raw = re.sub(r"^DISTINCT\s+", "", inner_raw, count=1, flags=re.I).strip()

    multi_table = len(set(ctx.alias_map.values())) > 1
    sole_cte = _sole_grouped_cte(ctx)
    base_desc: str | None = None
    if inner_raw == "*" or (fn == "COUNT" and not is_distinct and inner_raw == "1"):
        if sole_cte is not None:
            if sole_cte.name not in ctx.referenced_ctes:
                ctx.referenced_ctes.append(sole_cte.name)
            outer_g = {g.lower() for g in ctx.group_cols}
            entity_cols = [g for g in sole_cte.grain if g.lower() not in outer_g] or list(sole_cte.grain)
            entity_label = ", ".join(entity_cols)
            if in_ratio_den:
                base_desc = f"total unique {entity_label}"
            else:
                base_desc = f"Count of unique {entity_label}" if fn == "COUNT" else f"{_AGG_LABELS[fn]} of unique {entity_label}"
        elif in_ratio_den:
            base_desc = "total records"
        else:
            base_desc = "Count of rows" if fn == "COUNT" else f"{_AGG_LABELS[fn]} of rows"

    if base_desc is None:
        label = "Distinct count" if is_distinct else _AGG_LABELS[fn]

        # Conditional aggregate: SUM(CASE WHEN ... THEN ... ELSE 0 END)
        parsed_case = _parse_case_expr(inner_raw)
        if parsed_case is not None:
            branches, else_val = parsed_case
            else_zero_or_null = (
                else_val is None
                or else_val.strip().upper() == "NULL"
                or else_val.strip() in ("0", "0.0", "0.00")
            )
            if len(branches) == 1 and else_zero_or_null:
                cond_raw, val_raw = branches[0]
                cond_kind, cond_desc = describe_boolean(
                    cond_raw,
                    alias_map=ctx.alias_map,
                    keep_table_prefix=multi_table,
                )
                val_clean = val_raw.strip()
                if cond_kind == "exclusion" and cond_desc and cond_desc not in ctx.inline_exclusions:
                    ctx.inline_exclusions.append(cond_desc)
                if fn == "SUM" and val_clean in ("1", "1.0"):
                    if sole_cte is not None:
                        if sole_cte.name not in ctx.referenced_ctes:
                            ctx.referenced_ctes.append(sole_cte.name)
                        outer_g = {g.lower() for g in ctx.group_cols}
                        entity_cols = [g for g in sole_cte.grain if g.lower() not in outer_g] or list(sole_cte.grain)
                        entity_noun = f"unique {', '.join(entity_cols)}"
                    else:
                        entity_noun = "records"
                    if cond_kind == "exclusion":
                        base_desc = f"number of {entity_noun}, {cond_desc}"
                    else:
                        base_desc = f"number of {entity_noun} where {cond_desc}"
                else:
                    val_desc = _humanize_sql_expr(val_raw, ctx)
                    if cond_kind == "exclusion":
                        base_desc = f"{label} of {val_desc}, {cond_desc}"
                    else:
                        base_desc = f"{label} of {val_desc} where {cond_desc}"

        if base_desc is None:
            inner_desc = _humanize_sql_expr(inner_raw, ctx)
            if _has_top_level_add_sub_words(inner_desc) or (" minus " in inner_desc or " plus " in inner_desc):
                base_desc = f"{label} of ({inner_desc})"
            else:
                base_desc = f"{label} of {inner_desc}"

    if filter_where:
        f_kind, f_desc = describe_boolean(
            filter_where,
            alias_map=ctx.alias_map,
            keep_table_prefix=multi_table,
        )
        if f_desc:
            if f_kind == "exclusion":
                if f_desc not in ctx.inline_exclusions:
                    ctx.inline_exclusions.append(f_desc)
                return f"{base_desc}, {f_desc}"
            return f"{base_desc} where {f_desc}"
    return base_desc


def _humanize_sql_expr(
    expr: str,
    ctx: _ExprContext,
    *,
    in_ratio_den: bool = False,
) -> str:
    """Recursively translate a SQL metric/column expression into clean plain English."""
    core = _unwrap_outer_parens(expr)
    if not core:
        return ""
    # Strip Postgres `::type` casts cleanly when trailing
    core = re.sub(r"::[A-Za-z_]\w*(?:\s*\([^()]*\))?\s*$", "", core).strip()

    # 1. Compound top-level addition / subtraction (lower precedence than `*` and `/`)
    terms = _split_top_level_add_sub(core)
    if len(terms) >= 2:
        prev_expand = ctx.expand_cte_inline
        ctx.expand_cte_inline = True
        try:
            rendered_parts: list[str] = []
            for idx, (sign, term) in enumerate(terms):
                term_desc = _humanize_sql_expr(term, ctx)
                if idx == 0:
                    rendered_parts.append(f"-{term_desc}" if sign == "-" else term_desc)
                else:
                    op_word = "minus" if sign == "-" else "plus"
                    rendered_parts.append(f"{op_word} {term_desc}")
            return " ".join(rendered_parts)
        finally:
            ctx.expand_cte_inline = prev_expand

    # 2. Ratio expression (SAFE_DIVIDE or top-level `/`)
    ratio = _extract_ratio_parts(core)
    if ratio is not None:
        raw_num, raw_den, is_pct = ratio
        num_desc = _humanize_sql_expr(raw_num, ctx)
        den_desc = _humanize_sql_expr(raw_den, ctx, in_ratio_den=True)
        if _has_top_level_add_sub_words(num_desc):
            num_desc = f"({num_desc})"
        if _has_top_level_add_sub_words(den_desc):
            den_desc = f"({den_desc})"
        desc = f"Ratio of {num_desc} to {den_desc}"
        return f"{desc} (percentage)" if is_pct else desc

    # 2b. Compound top-level multiplication (e.g. (gross_amt_lcl - tax_amt_lcl) * fx_mult)
    factors = _split_top_level_mul(core)
    if len(factors) >= 2:
        prev_expand = ctx.expand_cte_inline
        ctx.expand_cte_inline = True
        try:
            rendered_factors: list[str] = []
            for factor in factors:
                f_desc = _humanize_sql_expr(factor, ctx)
                if _has_top_level_add_sub_words(f_desc):
                    f_desc = f"({f_desc})"
                rendered_factors.append(f_desc)
            return " * ".join(rendered_factors)
        finally:
            ctx.expand_cte_inline = prev_expand

    # 3. Scalar wrapper functions (COALESCE, CAST, ROUND, DATE_TRUNC, EXTRACT)
    fn_desc = _humanize_func_expr(core, ctx)
    if fn_desc is not None:
        return fn_desc

    # 4. Aggregate call (SUM, COUNT, AVG, MIN, MAX)
    agg_desc = _humanize_agg_call(core, ctx, in_ratio_den=in_ratio_den)
    if agg_desc is not None:
        return agg_desc

    # 5. Standalone CASE WHEN ... END expression
    parsed_case = _parse_case_expr(core)
    if parsed_case is not None:
        branches, else_val = parsed_case
        if (
            len(branches) == 1
            and branches[0][1].strip() in ("1", "1.0")
            and (else_val is not None and else_val.strip() in ("0", "0.0"))
        ):
            _ck, cond_desc = _classify_predicate(branches[0][0])
            return f"flag (1 when {cond_desc}, otherwise 0)"
        parts = []
        for cond_raw, val_raw in branches:
            _ck, cond_desc = _classify_predicate(cond_raw)
            val_desc = _humanize_sql_expr(val_raw, ctx)
            parts.append(f"{val_desc} when {cond_desc}")
        if else_val is not None:
            parts.append(f"otherwise {_humanize_sql_expr(else_val, ctx)}")
        return f"conditional ({'; '.join(parts)})"

    # 6. Reference to a CTE column
    cte_ref = _resolve_cte_col_ref(core, ctx)
    if cte_ref is not None:
        profile, col_name = cte_ref
        if profile.name not in ctx.referenced_ctes:
            ctx.referenced_ctes.append(profile.name)
        col_desc = profile.col_descs.get(col_name.lower(), col_name)
        if ctx.expand_cte_inline:
            src_note = f" from {', '.join(profile.real_sources)}" if profile.real_sources else ""
            if col_desc.lower() == col_name.lower():
                return f"{col_name}{src_note}"
            return f"{col_name} ({col_desc}{src_note})"
        return col_desc

    # 7. Other single function calls (e.g. ABS(COALESCE(x, 0)), GREATEST(a, 0)): humanize args
    m_fn = re.match(r"^([A-Za-z_]\w*)\s*\(", core)
    if m_fn:
        open_idx = m_fn.end() - 1
        close_idx = _find_matching_paren(core, open_idx)
        if close_idx == len(core) - 1:
            fn_name = m_fn.group(1)
            fn_args = _split_top_level(core[open_idx + 1 : close_idx], ",")
            if fn_args:
                human_args = [_humanize_sql_expr(a, ctx) for a in fn_args]
                return f"{fn_name}({', '.join(human_args)})"

    # 8. Simple expression fallback: strip table aliases
    return _strip_aliases_in_expr(core)


def _describe_metric_expr(
    expr: str,
    *,
    cte_profiles: dict[str, _CteProfile] | None = None,
    alias_map: dict[str, str] | None = None,
    group_cols: Sequence[str] = (),
) -> tuple[str, _ExprContext]:
    alias = ""
    m_alias = _ALIAS_TAIL.search(expr)
    core = expr
    if m_alias:
        alias = m_alias.group(1)
        core = expr[: m_alias.start()].strip()

    ctx = _ExprContext(
        cte_profiles=cte_profiles or {},
        alias_map=alias_map or {},
        group_cols=tuple(group_cols),
    )
    if not alias:
        direct_cte = _resolve_cte_col_ref(core, ctx)
        if direct_cte is not None:
            alias = direct_cte[1]
    desc = _humanize_sql_expr(core, ctx)

    # Combine trailing parenthetical qualifiers cleanly
    is_pct_tail = desc.endswith(" (percentage)")
    if is_pct_tail:
        desc = desc[: -len(" (percentage)")]

    qualifiers: list[str] = []
    if is_pct_tail:
        qualifiers.append("percentage")
    if ctx.used_zero_fallback:
        qualifiers.append("treating missing values as 0")
    if alias and alias.lower() != desc.lower():
        qualifiers.append(f"as {alias}")

    if qualifiers:
        desc = f"{desc} ({', '.join(qualifiers)})"
    return desc, ctx


def _expr_has_agg(item: str) -> bool:
    core = _ALIAS_TAIL.sub("", item).strip()
    return bool(_find_first_agg(core))


def _expr_is_agg_or_ratio(item: str) -> bool:
    core = _ALIAS_TAIL.sub("", item).strip()
    return bool(_extract_ratio_parts(core) or _find_first_agg(core))


def _format_exclusion_item_for_summary(exc: str) -> str:
    """Turn an exclusion item like `excludes status = 'VOID'` into clean text
    suitable after `excluding ...` without awkward `with excludes ...` grammar."""
    text = exc.strip()
    if re.match(r"^excludes\s+", text, re.I):
        text = re.sub(r"^excludes\s+", "", text, count=1, flags=re.I)
    else:
        text = re.sub(r"^([^:]+:\s*)excludes\s+", r"\1", text, count=1, flags=re.I)
    text = re.sub(r"\band\s+excludes\s+", "and ", text, flags=re.I)
    return text


def _select_item_grain_label(
    item: str,
    cte_profiles: dict[str, _CteProfile],
    alias_map: dict[str, str],
) -> str:
    """Resolve a SELECT expression to its clean column/grain name (for GROUP BY 1 / ALL / DISTINCT)."""
    m_al = _ALIAS_TAIL.search(item)
    if m_al:
        return m_al.group(1)
    core = item.strip()
    return _humanize_sql_expr(core, _ExprContext(cte_profiles, alias_map))


def _resolve_group_items(
    group_clause: str,
    select_items: Sequence[str],
    cte_profiles: dict[str, _CteProfile],
    alias_map: dict[str, str],
    *,
    distinct_select: bool = False,
) -> list[str]:
    """Resolve GROUP BY expressions (including positional `GROUP BY 1` and `GROUP BY ALL`)
    or CTE `SELECT DISTINCT` column grain."""
    if group_clause:
        cleaned = group_clause.strip()
        if cleaned.upper() == "ALL":
            out: list[str] = []
            for item in select_items:
                if not _expr_is_agg_or_ratio(item):
                    lbl = _select_item_grain_label(item, cte_profiles, alias_map)
                    if lbl and lbl != "*" and lbl not in out:
                        out.append(lbl)
            return out
        resolved: list[str] = []
        for g in _split_top_level(cleaned, ","):
            g_str = g.strip()
            if not g_str:
                continue
            if g_str.isdigit():
                pos = int(g_str)
                if 1 <= pos <= len(select_items):
                    lbl = _select_item_grain_label(select_items[pos - 1], cte_profiles, alias_map)
                    if lbl:
                        resolved.append(lbl)
                        continue
            resolved.append(_humanize_sql_expr(g_str, _ExprContext(cte_profiles, alias_map)))
        return resolved
    if distinct_select and select_items:
        distinct_cols: list[str] = []
        for item in select_items:
            if item.strip() == "*" or _expr_is_agg_or_ratio(item):
                return []
            lbl = _select_item_grain_label(item, cte_profiles, alias_map)
            if lbl and lbl not in distinct_cols:
                distinct_cols.append(lbl)
        return distinct_cols
    return []


_DATE_JOIN_COL_RE = re.compile(
    r"(?:^|_)(?:dt|date|day|month|mo|quarter|qtr|period|as_of|posting|invoice|inv|txn|order|ship|close|bill|billing|rate|fx|cal|fiscal|effective|eff|created|paid|booked|recognized)(?:$|_)",
    re.I,
)
_EXPLICIT_DATE_COL_RE = re.compile(
    r"(?:^|_)(?:dt|date|month|month_start|month_end|quarter|qtr|period|fiscal_date|as_of_date|as_of_dt|cal_dt|cal_date|rate_dt|rate_date|posting_dt|posting_date|inv_dt|inv_date|txn_dt|txn_date|order_dt|order_date|ship_dt|ship_date|close_dt|close_date|bill_dt|bill_date|paid_dt|paid_date|eff_dt|effective_date)(?:$|_)",
    re.I,
)
_FX_TABLE_RE = re.compile(r"(?:^|_)(?:fx|forex|exchange|rate|rates|currency)(?:$|_)", re.I)
_CALENDAR_TABLE_RE = re.compile(r"(?:^|_)(?:cal|calendar|fiscal|date|time|period)(?:$|_)", re.I)


def _extract_date_equi_join_rule(
    pred: str,
    *,
    target_table: str,
    target_alias: str,
) -> str | None:
    """Detect date-basis equality joins like `fx.rate_dt = inv.posting_dt` or
    `cal.cal_dt = inv.inv_dt` so stewards see WHICH date drives FX or fiscal matching."""
    if not _is_equi_join_key_pred(pred):
        return None
    comp = _find_top_level_comparison(pred)
    if comp is None:
        return None
    lhs, _op, rhs = comp
    l_ref = _split_col_ref(lhs)
    r_ref = _split_col_ref(rhs)
    if l_ref is None or r_ref is None:
        return None
    l_alias, l_col = l_ref
    r_alias, r_col = r_ref
    if not (_EXPLICIT_DATE_COL_RE.search(l_col) and _EXPLICIT_DATE_COL_RE.search(r_col)):
        return None
    tbl_leaf = target_table.split(".")[-1].lower()
    is_fx = bool(_FX_TABLE_RE.search(tbl_leaf))
    is_cal = bool(_CALENDAR_TABLE_RE.search(tbl_leaf))
    # Only surface date equi-joins when the column names differ (e.g. rate_dt = posting_dt)
    # or when joining a calendar / FX lookup table where the chosen date basis matters.
    if l_col.lower() == r_col.lower() and not (is_fx or is_cal):
        return None
    t_al = target_alias.lower()
    if t_al and l_alias == t_al and r_alias != t_al:
        target_col, source_col = l_col, r_col
    elif t_al and r_alias == t_al and l_alias != t_al:
        target_col, source_col = r_col, l_col
    else:
        target_col, source_col = l_col, r_col
    if is_fx:
        basis = "FX date matched on"
    elif is_cal:
        basis = "fiscal / calendar date matched on"
    else:
        basis = "date matched on"
    if source_col.lower() == target_col.lower():
        return f"{basis} {source_col}"
    return f"{basis} {source_col} (via {target_col})"


def _collect_clause_filters(
    clause_map: dict[str, str],
    inclusions: list[str],
    exclusions: list[str],
    join_rules: list[str],
    *,
    scope_tag: str = "",
) -> dict[str, str]:
    """Collect inclusions, exclusions, and join/as-of rules from FROM JOINs,
    WHERE, and HAVING in a single SELECT block. Returns the block's alias_map."""
    alias_map, joins = _extract_from_joins(clause_map.get("FROM", ""))
    multi_table = len(joins) > 0 or len(set(alias_map.values())) > 1
    # Map left-joined alias/table -> (short_table_name, right-side join key columns)
    # so only `<alias>.<join_key> IS NULL` is rewritten as an anti-join, leaving
    # non-key nullable columns like `c.churned_at IS NULL` intact.
    left_join_key_cols: dict[str, tuple[str, set[str]]] = {}
    for j in joins:
        if "LEFT" in j["join_kind"].upper():
            short_t = j["target_table"].split(".")[-1]
            aliases_for_j = {short_t.lower(), j["target_table"].lower()}
            if j["alias"]:
                aliases_for_j.add(j["alias"].lower())
            key_cols: set[str] = set()
            on_raw = _unwrap_outer_parens(j.get("on_clause") or "")
            if on_raw:
                for p in _split_top_level_and(on_raw):
                    if _is_equi_join_key_pred(p):
                        for tbl_ref, col_ref in re.findall(
                            r"[`\"]?([A-Za-z_]\w*)[`\"]?\.[`\"]?([A-Za-z_]\w*)[`\"]?",
                            p,
                        ):
                            if tbl_ref.lower() in aliases_for_j:
                                key_cols.add(col_ref.lower())
            for a_key in aliases_for_j:
                left_join_key_cols[a_key] = (short_t, key_cols)

    # 1. JOIN ... ON non-key predicates, explicit date-basis joins, and SCD-2 as-of rules
    for join in joins:
        target = join["target_table"]
        join_kind = join["join_kind"]
        on_body = _unwrap_outer_parens(join["on_clause"])
        if not on_body:
            continue
        join_scope = f"in {target} {join_kind}"
        per_join_rules: list[str] = []
        if len(_split_top_level_or(on_body)) > 1:
            kind, desc = describe_boolean(
                on_body,
                alias_map=alias_map,
                keep_table_prefix=multi_table,
                top_level_either=False,
            )
            if desc:
                per_join_rules.append(desc)
                tagged = f"{desc} ({join_scope})"
                if kind == "exclusion":
                    if tagged not in exclusions:
                        exclusions.append(tagged)
                else:
                    if tagged not in inclusions:
                        inclusions.append(tagged)
        else:
            raw_preds = _split_top_level_and(on_body)
            date_basis_rules: list[str] = []
            non_key_preds: list[str] = []
            for p in raw_preds:
                if _is_equi_join_key_pred(p):
                    d_rule = _extract_date_equi_join_rule(
                        p, target_table=target, target_alias=join["alias"]
                    )
                    if d_rule and d_rule not in date_basis_rules:
                        date_basis_rules.append(d_rule)
                else:
                    non_key_preds.append(p)
            if not non_key_preds and not date_basis_rules:
                continue
            scd2_rules, remaining = _pair_scd2_predicates(non_key_preds, target_alias=join["alias"])
            per_join_rules = list(date_basis_rules) + list(scd2_rules)
            for pred in remaining:
                kind, desc = describe_boolean(
                    pred,
                    alias_map=alias_map,
                    keep_table_prefix=multi_table,
                )
                if not desc:
                    continue
                per_join_rules.append(desc)
                tagged = f"{desc} ({join_scope})"
                if kind == "exclusion":
                    if tagged not in exclusions:
                        exclusions.append(tagged)
                else:
                    if tagged not in inclusions:
                        inclusions.append(tagged)
        if per_join_rules:
            rule_line = f"{target} ({join_kind}): {'; '.join(per_join_rules)}"
            if scope_tag:
                rule_line = f"{scope_tag} -> {rule_line}"
            if rule_line not in join_rules:
                join_rules.append(rule_line)

    # 2. WHERE and HAVING predicates (respecting SQL precedence: AND binds tighter than OR)
    for clause_name in ("WHERE", "HAVING"):
        body = clause_map.get(clause_name, "")
        if not body:
            continue
        unwrapped_body = _unwrap_outer_parens(body)
        or_branches = _split_top_level_or(unwrapped_body)
        if len(or_branches) > 1:
            _, combined = describe_boolean(
                unwrapped_body,
                alias_map=alias_map,
                keep_table_prefix=multi_table,
                top_level_either=True,
            )
            if combined:
                if clause_name == "HAVING":
                    combined = f"group filter: {combined}"
                if scope_tag:
                    combined = f"{combined} ({scope_tag})"
                if combined not in inclusions:
                    inclusions.append(combined)
            continue

        preds = _split_top_level_and(unwrapped_body)
        if clause_name == "WHERE":
            scd2_where, preds = _pair_scd2_predicates(preds)
            for s_rule in scd2_where:
                entry = f"{scope_tag}: {s_rule}" if scope_tag else s_rule
                if entry not in join_rules:
                    join_rules.append(entry)
        for pred in preds:
            # Anti-join detection: LEFT JOIN <t> <alias> ON ... = <alias>.<key>
            # ... WHERE <alias>.<key> IS NULL (restricted to actual join key columns).
            anti_matched = False
            if clause_name == "WHERE" and left_join_key_cols:
                m_null = re.match(
                    r"^[`\"]?([A-Za-z_]\w*)[`\"]?\.[`\"]?([A-Za-z_]\w*)[`\"]?\s+IS\s+NULL$",
                    _unwrap_outer_parens(pred).strip(),
                    re.I,
                )
                if m_null and m_null.group(1).lower() in left_join_key_cols:
                    target_tbl, key_cols = left_join_key_cols[m_null.group(1).lower()]
                    if m_null.group(2).lower() in key_cols:
                        desc = f"rows with no matching {target_tbl}"
                        if scope_tag:
                            desc = f"{desc} ({scope_tag})"
                        if desc not in inclusions:
                            inclusions.append(desc)
                        anti_matched = True
            if anti_matched:
                continue
            kind, desc = describe_boolean(
                pred,
                alias_map=alias_map,
                keep_table_prefix=multi_table,
            )
            if not desc:
                continue
            if clause_name == "HAVING":
                desc = f"group filter: {desc}"
            if scope_tag:
                desc = f"{desc} ({scope_tag})"
            if kind == "exclusion":
                if desc not in exclusions:
                    exclusions.append(desc)
            else:
                if desc not in inclusions:
                    inclusions.append(desc)
    return alias_map


def _collect_predicates(
    clause_map: dict[str, str],
    inclusions: list[str],
    exclusions: list[str],
) -> None:
    """Backward-compatible wrapper collecting WHERE, HAVING, and JOIN ON filters."""
    _collect_clause_filters(clause_map, inclusions, exclusions, [])


def _strip_single_quoted_literals(sql_text: str) -> str:
    """Replace single-quoted string contents with empty quotes for safe construct scanning."""
    out: list[str] = []
    i = 0
    n = len(sql_text)
    while i < n:
        ch = sql_text[i]
        if ch == "'":
            out.append("''")
            i += 1
            while i < n:
                if sql_text[i] == "'" and i + 1 < n and sql_text[i + 1] == "'":
                    i += 2
                    continue
                if sql_text[i] == "'":
                    i += 1
                    break
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _split_top_level_set_ops_with_kind(sql_text: str) -> list[tuple[str, str]]:
    """Split a SQL query on top-level UNION [ALL|DISTINCT] / INTERSECT / EXCEPT.

    Returns a list of `(operator_name, branch_sql)` tuples where the first branch
    has `operator_name == ""` and subsequent branches carry the normalized
    operator name (e.g. `"UNION ALL"`, `"EXCEPT"`, `"INTERSECT"`).
    """
    set_op_re = re.compile(r"\b(?:UNION(?:\s+ALL|\s+DISTINCT)?|INTERSECT|EXCEPT)\b", re.I)
    branches: list[tuple[str, str]] = []
    start = 0
    pending_op = ""
    depth = 0
    in_single = False
    i = 0
    n = len(sql_text)
    while i < n:
        ch = sql_text[i]
        if in_single:
            if ch == "'" and i + 1 < n and sql_text[i + 1] == "'":
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == "(":
            depth += 1
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0 and (i == 0 or not (sql_text[i - 1].isalnum() or sql_text[i - 1] == "_")):
            m = set_op_re.match(sql_text, i)
            if m:
                chunk = sql_text[start:i].strip()
                if chunk:
                    branches.append((pending_op, chunk))
                pending_op = " ".join(m.group(0).upper().split())
                i = m.end()
                start = i
                continue
        i += 1
    tail = sql_text[start:].strip()
    if tail:
        branches.append((pending_op, tail))
    return branches


def _split_top_level_set_ops(sql_text: str) -> list[str]:
    """Split a SQL query on top-level UNION [ALL] / INTERSECT / EXCEPT."""
    return [branch for _, branch in _split_top_level_set_ops_with_kind(sql_text)]


def _extract_derived_subqueries(sql_text: str) -> list[str]:
    """Extract parenthesized `(SELECT ...)` derived tables inside FROM/JOIN clauses."""
    found: list[str] = []
    pat = re.compile(r"\b(?:FROM|JOIN)\s*\(", re.I)
    for m in pat.finditer(sql_text):
        open_idx = m.end() - 1
        depth = 1
        in_single = False
        i = open_idx + 1
        n = len(sql_text)
        while i < n and depth > 0:
            ch = sql_text[i]
            if in_single:
                if ch == "'" and i + 1 < n and sql_text[i + 1] == "'":
                    i += 2
                    continue
                if ch == "'":
                    in_single = False
                i += 1
                continue
            if ch == "'":
                in_single = True
                i += 1
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            i += 1
        if depth == 0:
            inner = sql_text[open_idx + 1 : i - 1].strip()
            if re.match(r"^(?:WITH|SELECT)\b", inner, re.I):
                found.append(inner)
    return found


def _has_comma_join(sql_text: str) -> bool:
    """Return True if any SELECT block's FROM clause contains a top-level comma join."""
    for branch in _split_top_level_set_ops(sql_text):
        from_body = _extract_clauses(branch).get("FROM", "")
        if from_body and len(_split_top_level(from_body, ",")) > 1:
            return True
    return False


def _detect_complex_sql_constructs(sql_text: str) -> list[str]:
    """Return human-readable names of complex SQL constructs that may be only partially summarized."""
    unquoted = _strip_single_quoted_literals(sql_text)
    constructs: list[str] = []
    if re.search(r"\bUNION(?:\s+ALL)?\b", unquoted, re.I):
        constructs.append("UNION")
    if re.search(r"\b(?:INTERSECT|EXCEPT)\b", unquoted, re.I):
        constructs.append("set operation")
    if re.search(r"\bQUALIFY\b", unquoted, re.I):
        constructs.append("QUALIFY")
    if re.search(r"\bOVER\s*\(", unquoted, re.I):
        constructs.append("window function")
    if re.search(r"\bEXISTS\s*\(", unquoted, re.I):
        constructs.append("EXISTS subquery")
    if re.search(r"\bIN\s*\(\s*SELECT\b", unquoted, re.I):
        constructs.append("IN subquery")
    if re.search(
        r"(?:=|<>|!=|<=|>=|<|>|,|\bSELECT|\bWHERE|\bAND|\bOR|\bCASE|\bWHEN|\bTHEN|\bELSE)\s*\(\s*SELECT\b",
        unquoted,
        re.I,
    ):
        constructs.append("scalar/correlated subquery")
    if _has_comma_join(unquoted):
        constructs.append("comma join")
    if re.search(r"\bFILTER\s*\(\s*WHERE\b", unquoted, re.I):
        constructs.append("FILTER (WHERE ...)")
    return constructs


def _extract_tables_from_sql(sql_fragment: str) -> list[str]:
    found: list[str] = []
    for m in _TABLE_REF.finditer(sql_fragment):
        key = _normalize_table_key(m.group(1))
        if key and key not in found:
            found.append(key)
    return found


def summarize_sql_contract(
    sql: str,
    question: str = "",
    comment: str = "",
) -> AnswerContract:
    """Translate a candidate SQL query into a plain-English Answer Contract."""
    clean_sql, sql_notes = _extract_comments_and_clean_sql(sql or "")
    notes_list = list(sql_notes)
    if comment and comment.strip():
        notes_list.append(comment.strip())

    # Extract CTE bodies so tables, JOIN ON / WHERE / HAVING filters, GROUP BY
    # grain, and aggregated CTE expressions are preserved instead of lost.
    cte_bodies = _extract_cte_bodies(clean_sql)
    ctes = {name.lower() for name, _ in cte_bodies} | {
        m.group(1).lower() for m in _CTE_HEAD.finditer(clean_sql)
    }

    # Sources (real tables, excluding CTE aliases)
    sources: list[str] = []
    for key in _extract_tables_from_sql(clean_sql):
        if key.lower() in ctes:
            continue
        if key not in sources:
            sources.append(key)

    # Profile each CTE in declaration order
    cte_clauses_list: list[tuple[str, dict[str, str]]] = [
        (name, _extract_clauses(body)) for name, body in cte_bodies
    ]
    cte_profiles: dict[str, _CteProfile] = {}
    cte_profiles_ordered: list[_CteProfile] = []
    cte_has_agg = False

    for (cte_name, cte_body), (_n2, cte_clauses) in zip(cte_bodies, cte_clauses_list):
        c_inc: list[str] = []
        c_exc: list[str] = []
        c_jrules: list[str] = []
        c_alias_map = _collect_clause_filters(cte_clauses, c_inc, c_exc, c_jrules)

        # Resolve this CTE's real warehouse sources (following upstream CTEs)
        c_real_sources: list[str] = []
        c_upstream_ctes: list[str] = []
        for tbl in _extract_tables_from_sql(cte_body):
            tl = tbl.lower()
            if tl in cte_profiles:
                up_name = cte_profiles[tl].name
                if up_name not in c_upstream_ctes:
                    c_upstream_ctes.append(up_name)
                for upstream_src in cte_profiles[tl].real_sources:
                    if upstream_src not in c_real_sources:
                        c_real_sources.append(upstream_src)
            elif tl not in ctes:
                if tbl not in c_real_sources:
                    c_real_sources.append(tbl)

        cte_select_raw = cte_clauses.get("SELECT", "")
        cte_distinct = bool(re.match(r"^DISTINCT\b", cte_select_raw, re.I))
        cte_select = re.sub(r"^DISTINCT\s+", "", cte_select_raw, count=1, flags=re.I)
        cte_select_items = _split_top_level(cte_select, ",") if cte_select else []
        c_grain = tuple(
            _resolve_group_items(
                cte_clauses.get("GROUP BY", ""),
                cte_select_items,
                cte_profiles,
                c_alias_map,
                distinct_select=cte_distinct,
            )
        )
        c_grain_lower = {g.lower() for g in c_grain}

        col_descs: dict[str, str] = {}
        col_raw_exprs: dict[str, str] = {}
        c_metric_descs: list[str] = []
        c_has_agg = False

        for c_item in cte_select_items:
            m_al = _ALIAS_TAIL.search(c_item)
            core_item = c_item[: m_al.start()].strip() if m_al else c_item.strip()
            out_col = m_al.group(1) if m_al else _strip_table_alias(core_item)
            desc_no_alias, expr_ctx = _describe_metric_expr(
                core_item, cte_profiles=cte_profiles, alias_map=c_alias_map, group_cols=c_grain
            )
            desc_full, _ = _describe_metric_expr(
                c_item, cte_profiles=cte_profiles, alias_map=c_alias_map, group_cols=c_grain
            )
            for inl_exc in expr_ctx.inline_exclusions:
                tag = f"{inl_exc} (in {out_col} metric)" if out_col else inl_exc
                if tag not in c_exc:
                    c_exc.append(tag)
            item_is_agg = _expr_is_agg_or_ratio(c_item)
            if item_is_agg:
                c_has_agg = True
                cte_has_agg = True
                c_metric_descs.append(desc_full)
            elif out_col and out_col.lower() not in c_grain_lower and (
                expr_ctx.referenced_ctes
                or (
                    m_al is not None
                    and desc_no_alias.lower() != out_col.lower()
                    and desc_no_alias.lower() != _strip_table_alias(core_item).lower()
                )
            ):
                c_metric_descs.append(desc_full)
            if out_col:
                col_descs[out_col.lower()] = desc_no_alias
                col_raw_exprs[out_col.lower()] = c_item

        profile = _CteProfile(
            name=cte_name,
            real_sources=tuple(c_real_sources),
            grain=c_grain,
            inclusions=tuple(c_inc),
            exclusions=tuple(c_exc),
            join_rules=tuple(c_jrules),
            col_descs=col_descs,
            col_raw_exprs=col_raw_exprs,
            metric_descs=tuple(c_metric_descs),
            has_agg=c_has_agg,
            upstream_ctes=tuple(c_upstream_ctes),
        )
        cte_profiles[cte_name.lower()] = profile
        cte_profiles_ordered.append(profile)

    # Split top-level set operations (UNION / UNION ALL / INTERSECT / EXCEPT)
    # on the outermost query BEFORE extracting branch 1 clauses so set-op
    # keywords and subsequent branches never bleed into branch 1 predicates.
    outer_select_hits = _top_level_keyword_positions(clean_sql, ("SELECT",))
    outer_sql = clean_sql[outer_select_hits[0][1]:] if outer_select_hits else clean_sql
    set_branches_with_op = _split_top_level_set_ops_with_kind(outer_sql)
    primary_branch_sql = set_branches_with_op[0][1] if set_branches_with_op else outer_sql
    clauses = _extract_clauses(primary_branch_sql)
    inclusions: list[str] = []
    exclusions: list[str] = []
    join_rules: list[str] = []

    # Tag CTE-level filters with CTE name when multiple distinct CTEs carry filters
    multi_cte_sources = len(cte_profiles_ordered) >= 2 and len(sources) >= 2
    for profile in cte_profiles_ordered:
        scope = f"in {profile.name}" if multi_cte_sources else ""
        for inc in profile.inclusions:
            tagged = f"{inc} ({scope})" if (scope and "(" not in inc) else (f"{profile.name}: {inc}" if scope else inc)
            if tagged not in inclusions:
                inclusions.append(tagged)
        for exc in profile.exclusions:
            tagged = f"{exc} ({scope})" if (scope and "(" not in exc) else (f"{profile.name}: {exc}" if scope else exc)
            if tagged not in exclusions:
                exclusions.append(tagged)
        for jr in profile.join_rules:
            tagged = f"{profile.name}: {jr}" if scope else jr
            if tagged not in join_rules:
                join_rules.append(tagged)

    branch1_scope = "branch 1" if len(set_branches_with_op) > 1 else ""
    outer_alias_map = _collect_clause_filters(
        clauses, inclusions, exclusions, join_rules, scope_tag=branch1_scope
    )

    # Recurse into UNION / INTERSECT / EXCEPT branches and derived FROM/JOIN subqueries
    # so filters inside combined branches or subqueries are surfaced cleanly.
    if len(set_branches_with_op) > 1:
        for b_idx, (op_name, branch_sql) in enumerate(set_branches_with_op[1:], start=2):
            b_clauses = _extract_clauses(branch_sql)
            if op_name.upper().startswith("EXCEPT"):
                b_inc: list[str] = []
                b_exc: list[str] = []
                b_jrules: list[str] = []
                _collect_clause_filters(b_clauses, b_inc, b_exc, b_jrules)
                b_tables = _extract_tables_from_sql(branch_sql)
                tbl_label = ", ".join(b_tables) if b_tables else f"branch {b_idx}"
                detail_parts = b_inc + b_exc
                if detail_parts:
                    exc_line = (
                        f"excludes rows from {tbl_label} where "
                        f"{'; '.join(detail_parts)} (EXCEPT)"
                    )
                else:
                    exc_line = f"excludes rows matching {tbl_label} (EXCEPT)"
                if exc_line not in exclusions:
                    exclusions.append(exc_line)
                for jr in b_jrules:
                    tagged_jr = f"EXCEPT branch {b_idx} -> {jr}"
                    if tagged_jr not in join_rules:
                        join_rules.append(tagged_jr)
            else:
                tag = f"{op_name} branch {b_idx}" if op_name else f"branch {b_idx}"
                _collect_clause_filters(
                    b_clauses, inclusions, exclusions, join_rules, scope_tag=tag
                )
    for sub_idx, sub_sql in enumerate(_extract_derived_subqueries(clean_sql), start=1):
        sub_branches = _split_top_level_set_ops(sub_sql)
        for sb_idx, sb_sql in enumerate(sub_branches, start=1):
            tag = (
                f"subquery {sub_idx} branch {sb_idx}"
                if len(sub_branches) > 1
                else (f"subquery {sub_idx}" if sub_idx > 1 else "subquery")
            )
            _collect_clause_filters(
                _extract_clauses(sb_sql), inclusions, exclusions, join_rules, scope_tag=tag
            )

    complex_constructs = _detect_complex_sql_constructs(clean_sql)
    complex_sql_warning = (
        f"Complex SQL: partial plain-English summary "
        f"(uses {', '.join(complex_constructs)}; review raw SQL before approving)"
        if complex_constructs
        else ""
    )

    select_body = clauses.get("SELECT", "")
    distinct_prefix = False
    if re.match(r"^DISTINCT\b", select_body, re.I):
        distinct_prefix = True
        select_body = re.sub(r"^DISTINCT\s+", "", select_body, count=1, flags=re.I)

    select_items = _split_top_level(select_body, ",") if select_body else []
    # When outer SELECT is `SELECT *` over a CTE, surface the final CTE's columns
    if len(select_items) == 1 and select_items[0].strip() == "*" and cte_clauses_list:
        last_cte_sel = cte_clauses_list[-1][1].get("SELECT", "")
        last_cte_sel = re.sub(r"^DISTINCT\s+", "", last_cte_sel, count=1, flags=re.I)
        if last_cte_sel:
            select_items = _split_top_level(last_cte_sel, ",")

    group_items = _resolve_group_items(
        clauses.get("GROUP BY", ""),
        select_items,
        cte_profiles,
        outer_alias_map,
    )
    outer_has_direct_agg = any(_expr_has_agg(item) for item in select_items)
    # Inherit GROUP BY grain from the last aggregating CTE when outer SELECT
    # projects/combines CTE output without its own GROUP BY or new aggregation.
    if not group_items and not outer_has_direct_agg:
        for profile in reversed(cte_profiles_ordered):
            if profile.grain:
                group_items = list(profile.grain)
                break
    group_lower = {g.lower() for g in group_items}

    metrics: list[str] = []
    has_agg = False
    referenced_ctes_all: list[str] = []
    outer_combines_multiple_ctes = False

    for item in select_items:
        is_agg = _expr_is_agg_or_ratio(item)
        if is_agg:
            has_agg = True
            desc, expr_ctx = _describe_metric_expr(
                item, cte_profiles=cte_profiles, alias_map=outer_alias_map, group_cols=group_items
            )
            if len(expr_ctx.referenced_ctes) >= 2:
                outer_combines_multiple_ctes = True
            metrics.append(desc)
            for inl_exc in expr_ctx.inline_exclusions:
                if inl_exc not in exclusions:
                    exclusions.append(inl_exc)
            for cname in expr_ctx.referenced_ctes:
                if cname not in referenced_ctes_all:
                    referenced_ctes_all.append(cname)
        else:
            m_item_alias = _ALIAS_TAIL.search(item)
            item_alias = m_item_alias.group(1) if m_item_alias else ""
            core_no_alias = item[: m_item_alias.start()].strip() if m_item_alias else item.strip()
            bare = _strip_aliases_in_expr(core_no_alias)
            if bare.lower() in group_lower or (item_alias and item_alias.lower() in group_lower):
                continue
            human_core = _humanize_sql_expr(
                core_no_alias, _ExprContext(cte_profiles, outer_alias_map, group_cols=tuple(group_items))
            )
            if human_core.lower() in group_lower:
                continue
            desc, expr_ctx = _describe_metric_expr(
                item, cte_profiles=cte_profiles, alias_map=outer_alias_map, group_cols=group_items
            )
            if len(expr_ctx.referenced_ctes) >= 2:
                outer_combines_multiple_ctes = True
            for cname in expr_ctx.referenced_ctes:
                if cname not in referenced_ctes_all:
                    referenced_ctes_all.append(cname)
                if cte_profiles[cname.lower()].has_agg:
                    has_agg = True
            for inl_exc in expr_ctx.inline_exclusions:
                if inl_exc not in exclusions:
                    exclusions.append(inl_exc)
            metrics.append(desc)

    if not metrics and select_items:
        metrics = [
            _describe_metric_expr(
                item, cte_profiles=cte_profiles, alias_map=outer_alias_map, group_cols=group_items
            )[0]
            for item in select_items
        ]
    if distinct_prefix and metrics:
        metrics[0] = f"Distinct {metrics[0]}"

    # Build multi-CTE calculation steps when multiple CTEs aggregate independently,
    # chain into downstream CTEs, or are combined by the outer query.
    cte_steps: list[str] = []
    agg_cte_profiles = [p for p in cte_profiles_ordered if p.has_agg]
    show_cte_steps = (
        outer_combines_multiple_ctes
        or len(agg_cte_profiles) >= 2
        or (len(cte_profiles_ordered) >= 2 and any(p.upstream_ctes for p in cte_profiles_ordered))
    )
    if show_cte_steps:
        outer_from_ctes = {
            cte_profiles[t].name
            for t in outer_alias_map.values()
            if t in cte_profiles
        }
        needed_cte_names = {
            p.name for p in cte_profiles_ordered if p.has_agg or p.name in referenced_ctes_all
        } | outer_from_ctes
        # Include transitively referenced upstream CTEs in declaration order
        changed = True
        while changed:
            changed = False
            for p in cte_profiles_ordered:
                if p.name in needed_cte_names:
                    for up in p.upstream_ctes:
                        if up not in needed_cte_names:
                            needed_cte_names.add(up)
                            changed = True
        step_profiles = [p for p in cte_profiles_ordered if p.name in needed_cte_names]
        for p in step_profiles:
            src_label = f" (from {', '.join(p.real_sources)})" if p.real_sources else ""
            step_parts = []
            if p.metric_descs:
                step_parts.append(f"computes {', '.join(p.metric_descs)}")
            else:
                step_parts.append("prepares intermediate rows")
            if p.grain:
                step_parts.append(f"aggregated separately per {', '.join(p.grain)}")
            elif p.has_agg:
                step_parts.append("aggregated separately into a single total")
            detail = f"{p.name}{src_label}: {', '.join(step_parts)}"
            if p.inclusions:
                detail += f"; filtered to {'; '.join(p.inclusions)}"
            if p.exclusions:
                excl_step = [_format_exclusion_item_for_summary(e) for e in p.exclusions]
                detail += f"; excluding {'; '.join(excl_step)}"
            if p.join_rules:
                detail += f"; join rules: {'; '.join(p.join_rules)}"
            cte_steps.append(detail)
        if len(agg_cte_profiles) >= 2:
            src_note = f" across {', '.join(sources)}" if sources else ""
            cte_steps.append(
                f"Each CTE aggregates independently at its own grain before combining "
                f"in the outer query, avoiding row fan-out{src_note}."
            )

    if group_items:
        grain = tuple(group_items)
    elif has_agg or cte_has_agg:
        grain = ("overall summary (single row)",)
    else:
        grain = ("row-level records",)

    ordering: list[str] = []
    if clauses.get("ORDER BY"):
        for item in _split_top_level(clauses["ORDER BY"], ","):
            m_dir = re.search(r"\b(ASC|DESC)\b\s*(?:NULLS\s+(?:FIRST|LAST))?$", item, re.I)
            if m_dir:
                col_raw = item[: m_dir.start()].strip()
                col = _humanize_sql_expr(col_raw, _ExprContext({}, outer_alias_map))
                direction = "highest first" if m_dir.group(1).upper() == "DESC" else "lowest first"
                ordering.append(f"{col} ({direction})")
            else:
                col = _humanize_sql_expr(item, _ExprContext({}, outer_alias_map))
                ordering.append(f"{col} (lowest first)")

    limit: int | None = None
    if clauses.get("LIMIT"):
        m_lim = re.match(r"(\d+)", clauses["LIMIT"].strip())
        if m_lim:
            limit = int(m_lim.group(1))

    # Build a complete plain-English summary sentence without truncating multi-CTE formulas
    metric_phrase = ", ".join(metrics) if metrics else "selected columns"
    parts = [f"Computes {metric_phrase}"]
    if sources:
        parts.append(f"from {', '.join(sources)}")
    if group_items:
        parts.append(f"grouped by {', '.join(group_items)}")
    if inclusions:
        parts.append(f"filtered to {'; '.join(inclusions)}")
    if exclusions:
        excl_summary = [_format_exclusion_item_for_summary(e) for e in exclusions]
        parts.append(f"excluding {'; '.join(excl_summary)}")
    if join_rules:
        parts.append(f"using join rules: {'; '.join(join_rules)}")
    if limit is not None:
        parts.append(f"limited to top {limit} row(s)")
    summary = ", ".join(parts) + "."

    return AnswerContract(
        summary=summary,
        metrics=tuple(metrics),
        sources=tuple(sources),
        inclusions=tuple(inclusions),
        exclusions=tuple(exclusions),
        grain=grain,
        ordering=tuple(ordering),
        limit=limit,
        notes=tuple(notes_list),
        join_rules=tuple(join_rules),
        cte_steps=tuple(cte_steps),
        complex_sql_warning=complex_sql_warning,
    )


# ---------------------------------------------------------------------------
# 2. Masked 5-row result preview
# ---------------------------------------------------------------------------

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?$")
_DECIMAL_STR_RE = re.compile(r"^[+-]?\d+\.\d+(?:[eE][+-]?\d+)?$")
_PHONE_RE = re.compile(
    r"(?<!\w)(?:\+?\d{1,3}[\s.\-]?)?(?:\(\d{3}\)|\d{3})[\s.\-]\d{3}[\s.\-]\d{4}(?!\w)"
)
# Anchor away from decimal fractions (`7712484.1234567890123`) so unrounded
# dollar and NPS floats are never mangled into `7712484.[REDACTED_ID]`.
_LONG_DIGITS_RE = re.compile(r"(?<!\.)\b\d{10,}\b(?!\.\d)")
_CARD_LIKE_RE = re.compile(r"\b(?:\d{4}[\s\-]){3}\d{4}\b")
_SECRET_TOKEN_RE = re.compile(
    r"(?:"
    r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"
    r"|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
    r"|\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{12,}|AIza[A-Za-z0-9_-]{20,}|"
    r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"xox[baprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|dapi[a-f0-9]{16,})\b"
    r")"
)

_PII_COL_EXACT = frozenset({
    "email", "e_mail", "email_address", "user_email", "customer_email",
    "phone", "phone_number", "mobile", "telephone", "tel",
    "ssn", "social_security", "social_security_number", "tax_id", "tin",
    "passport", "passport_number", "dob", "birth_date", "date_of_birth",
    "first_name", "last_name", "full_name", "customer_name", "user_name",
    "person_name", "employee_name", "contact_name",
    "address", "street", "street_address", "home_address", "mailing_address",
    "ip", "ip_address", "credit_card", "card_number", "iban", "bank_account",
    "account_number", "account_no", "account_id", "customer_id", "user_id",
    "member_id", "person_id", "employee_id",
})
_PII_COL_SUFFIXES = (
    "_email", "_phone", "_ssn", "_dob", "_address", "_ip_address",
    "_credit_card", "_card_number", "_account_number",
)

MAX_CELL_CHARS = 200


def _column_is_pii(col_name: str) -> str | None:
    """Return a redaction tag if `col_name` names a sensitive PII column."""
    key = (col_name or "").strip().lower()
    if key in _PII_COL_EXACT or key.endswith(_PII_COL_SUFFIXES):
        if "email" in key:
            return "[REDACTED_EMAIL]"
        if "phone" in key or "mobile" in key or key in ("tel", "telephone"):
            return "[REDACTED_PHONE]"
        if "ssn" in key or "social_security" in key:
            return "[REDACTED_SSN]"
        if key.endswith("_id") or "account" in key:
            return "[REDACTED_ID]"
        return "[REDACTED_PII]"
    return None


_NON_GROUPING_INT_COL_RE = re.compile(
    r"(?:^|_)(?:id|ids|key|code|cd|num|no|nbr|year|yr|fy|month|mo|day|date|dt|time|"
    r"zip|postal|port|sku|upc|ean|asin|isbn|version|ver|rank|seq|idx|index|"
    r"epoch|timestamp|ts)(?:$|_)",
    re.I,
)
_RATE_LIKE_COL_RE = re.compile(
    r"(?:^|_)(?:rate|ratio|fx|exchange|factor|weight|coeff|multiplier|share|"
    r"prob|probability|ctr|cvr|pct|percent|margin_pct)(?:$|_)",
    re.I,
)
_CURRENCY_COL_RE = re.compile(
    r"(?:^|_)(?:usd|eur|gbp|cad|aud|chf|sgd|jpy|dollar|dollars|currency|"
    r"amt|amount|arr|mrr|acv|tcv|aov|price|cost|spend|balance|fee|fees|"
    r"billings|payout|refund|salary|payroll|ebitda)(?:$|_)",
    re.I,
)
_COUNT_LIKE_COL_RE = re.compile(
    r"(?:^|_)(?:count|cnt|qty|quantity|units|seats|headcount|tickets|orders|customers|users|rows|num)(?:$|_)",
    re.I,
)
_LEADING_ZERO_CODE_RE = re.compile(r"^[+-]?0\d+")


def _is_currency_preview_col(col_name: str) -> bool:
    name = col_name or ""
    if not _CURRENCY_COL_RE.search(name):
        return False
    if _NON_GROUPING_INT_COL_RE.search(name):
        return False
    if _RATE_LIKE_COL_RE.search(name):
        return False
    if _COUNT_LIKE_COL_RE.search(name):
        return False
    return True


_MEASURE_INT_COL_RE = re.compile(
    r"(?:^|_)(?:usd|eur|gbp|cad|aud|chf|sgd|jpy|dollar|dollars|currency|"
    r"amt|amount|arr|mrr|acv|tcv|aov|gmv|revenue|sales|profit|margin|ebitda|"
    r"price|cost|spend|balance|fee|fees|billings|payout|refund|salary|payroll|"
    r"total|sum|volume|budget|forecast|actual|actuals|"
    r"count|cnt|qty|quantity|units|seats|headcount|tickets|orders|customers|users|rows|views|clicks|impressions)(?:$|_)",
    re.I,
)


def _format_decimal_preview(col_name: str, dec: Decimal) -> str:
    """Format a float or Decimal for human readability in Steward preview tables:
    strips IEEE-754 float tails, formats explicit currency/USD columns to fixed
    2 decimal places (849,417.30, 5,509,104.00), groups large aggregates with
    commas (clean integers for exact .0 non-currency values), preserves small
    rates/ratios like 0.0045, and never adds commas to ID, code, year, or
    timestamp columns."""
    if dec.is_nan() or dec.is_infinite():
        return str(dec)
    is_currency = _is_currency_preview_col(col_name)
    if dec == 0:
        return "0.00" if is_currency else "0"

    neg = dec < 0
    abs_d = -dec if neg else dec
    no_commas = bool(_NON_GROUPING_INT_COL_RE.search(col_name or ""))

    if is_currency:
        try:
            q = abs_d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        except InvalidOperation:
            return ("-" if neg else "") + f"{abs_d:.4g}"
        int_part, _, frac_part = format(q, "f").partition(".")
        int_fmt = f"{int(int_part):,}"
        rendered = f"{int_fmt}.{frac_part}"
        return ("-" if neg and q != 0 else "") + rendered

    if abs_d < 1:
        # Snap IEEE-754 float tails (for example 0.0045000000000000005 -> 0.0045)
        if abs_d >= Decimal("1e-12"):
            try:
                abs_d = Decimal(f"{float(abs_d):.10g}")
            except (InvalidOperation, ValueError, OverflowError):
                pass
        if abs_d < 1:
            try:
                if abs_d >= Decimal("0.01"):
                    q = abs_d.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
                    txt = format(q, "f").rstrip("0").rstrip(".")
                elif abs_d >= Decimal("0.000001"):
                    exp = abs_d.adjusted()
                    places = max(4, -exp + 3)
                    q = abs_d.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
                    txt = format(q, "f").rstrip("0").rstrip(".")
                else:
                    txt = f"{abs_d:.4g}"
            except InvalidOperation:
                txt = f"{abs_d:.4g}"
            if not txt or txt == "0":
                return "0"
            return ("-" if neg else "") + txt

    is_rate = bool(_RATE_LIKE_COL_RE.search(col_name or "")) and abs_d < 10
    quant = Decimal("0.0001") if is_rate else Decimal("0.01")
    try:
        q = abs_d.quantize(quant, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return ("-" if neg else "") + f"{abs_d:.4g}"
    int_part, _, frac_part = format(q, "f").partition(".")
    frac_clean = frac_part.rstrip("0")
    int_fmt = int_part if no_commas else f"{int(int_part):,}"
    rendered = f"{int_fmt}.{frac_clean}" if frac_clean else int_fmt
    if rendered == "0":
        return "0"
    return ("-" if neg else "") + rendered


def _mask_cell_value(
    col_name: str,
    value: Any,
    *,
    format_numbers: bool = True,
) -> str:
    if value is None:
        return "NULL"
    col_tag = _column_is_pii(col_name)
    if col_tag is not None:
        return col_tag
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        if not math.isfinite(value) or not format_numbers:
            return str(value)
        try:
            return _format_decimal_preview(col_name, Decimal(str(value)))
        except InvalidOperation:
            return str(value)
    if isinstance(value, Decimal):
        if not format_numbers:
            return str(value)
        return _format_decimal_preview(col_name, value)
    if isinstance(value, int):
        is_measure = bool(_MEASURE_INT_COL_RE.search(col_name or "")) and not bool(
            _NON_GROUPING_INT_COL_RE.search(col_name or "")
        )
        if abs(value) >= 10**9 and not is_measure:
            return "[REDACTED_ID]"
        if not format_numbers or _NON_GROUPING_INT_COL_RE.search(col_name or ""):
            return str(value)
        if _is_currency_preview_col(col_name):
            return f"{value:,}.00"
        return f"{value:,}"
    text = str(value)
    stripped = text.strip()
    if _ISO_DATE_RE.match(stripped):
        return stripped
    if _DECIMAL_STR_RE.match(stripped):
        if not format_numbers or _LEADING_ZERO_CODE_RE.match(stripped):
            return stripped
        try:
            return _format_decimal_preview(col_name, Decimal(stripped))
        except InvalidOperation:
            return stripped
    masked = _SECRET_TOKEN_RE.sub("[REDACTED_TOKEN]", text)
    masked = _EMAIL_RE.sub("[REDACTED_EMAIL]", masked)
    masked = _UUID_RE.sub("[REDACTED_ID]", masked)
    masked = _SSN_RE.sub("[REDACTED_SSN]", masked)
    masked = _CARD_LIKE_RE.sub("[REDACTED_ID]", masked)
    masked = _PHONE_RE.sub("[REDACTED_PHONE]", masked)
    masked = _LONG_DIGITS_RE.sub("[REDACTED_ID]", masked)
    if len(masked) > MAX_CELL_CHARS:
        masked = masked[: MAX_CELL_CHARS - 3] + "..."
    return masked


def mask_preview_rows(
    rows: Sequence[dict[str, Any]],
    max_rows: int = 5,
    *,
    format_numbers: bool = True,
) -> list[dict[str, str]]:
    """Truncate result rows to at most `max_rows` (default 5), mask PII, and
    cleanly format numeric preview values."""
    if max_rows < 0:
        raise ValueError(f"max_rows must be >= 0, got {max_rows}")
    out: list[dict[str, str]] = []
    for row in list(rows)[:max_rows]:
        out.append({
            str(col): _mask_cell_value(str(col), val, format_numbers=format_numbers)
            for col, val in row.items()
        })
    return out


# ---------------------------------------------------------------------------
# 3. Self-contained Steward Review Pack HTML generator
# ---------------------------------------------------------------------------

def _e(value: Any) -> str:
    """Strict HTML escape with quote=True for every dynamic string."""
    return html.escape("" if value is None else str(value), quote=True)


def _load_candidates(
    candidates: Sequence[dict[str, Any]] | str | pathlib.Path,
) -> list[dict[str, str]]:
    if isinstance(candidates, (str, pathlib.Path)):
        with open(candidates, newline="", encoding="utf-8") as handle:
            return [strip_csv_guard_row(dict(row)) for row in csv.DictReader(handle)]
    return [{str(k): ("" if v is None else str(v)) for k, v in row.items()} for row in candidates]


_GENERIC_SCHEMAS = frozenset({
    "main", "public", "default", "dbo", "temp", "tmp",
    "information_schema", "pg_catalog", "sqlite_master",
})


def explicit_row_domains(row: dict[str, Any]) -> tuple[str, ...]:
    """Extract normalized domain/tag labels strictly from explicit CSV metadata columns."""
    seen: dict[str, str] = {}
    for col in ("domain", "domains", "domain_tags", "tags"):
        raw = row.get(col)
        if not raw:
            continue
        items = raw if isinstance(raw, (list, tuple)) else re.split(r"[,;|]", str(raw))
        for item in items:
            cleaned = str(item).strip()
            if not cleaned:
                continue
            key = cleaned.lower()
            if key not in seen:
                seen[key] = cleaned
    return tuple(seen.values())


def _schema_from_table_name(table: str) -> str:
    """Extract a non-generic schema/dataset name from a schema-qualified table."""
    parts = [p.strip("`\"'[]") for p in (table or "").split(".") if p.strip("`\"'[]")]
    if len(parts) < 2:
        return ""
    schema = parts[-2]
    if schema.lower() in _GENERIC_SCHEMAS:
        return ""
    return schema


def inferred_row_schema_domains(row: dict[str, Any]) -> tuple[str, ...]:
    """Infer domain labels from non-generic table schemas in `table` or `gold_sql`."""
    seen: dict[str, str] = {}
    table_schema = _schema_from_table_name(str(row.get("table") or ""))
    if table_schema:
        seen[table_schema.lower()] = table_schema
    if not seen:
        sql = str(row.get("gold_sql") or "")
        if sql.strip():
            clean_sql, _ = _extract_comments_and_clean_sql(sql)
            ctes = {name.lower() for name, _ in _extract_cte_bodies(clean_sql)} | {
                m.group(1).lower() for m in _CTE_HEAD.finditer(clean_sql)
            }
            for src in _extract_tables_from_sql(clean_sql):
                if src.lower() in ctes:
                    continue
                schema = _schema_from_table_name(src)
                if schema and schema.lower() not in seen:
                    seen[schema.lower()] = schema
    return tuple(seen.values())


def row_domains(row: dict[str, Any], *, include_schema: bool = True) -> tuple[str, ...]:
    """Extract normalized domain labels from explicit metadata columns, falling
    back to non-generic table-schema inference when `include_schema` is True."""
    explicit = explicit_row_domains(row)
    if explicit or not include_schema:
        return explicit
    return inferred_row_schema_domains(row)


def _row_matches_domain_prefix(row: dict[str, Any], wanted: str) -> bool:
    """True when a row's table or SQL source tables match a domain schema or prefix."""
    candidates: list[str] = []
    tbl = str(row.get("table") or "").strip()
    if tbl:
        candidates.append(tbl)
    sql = str(row.get("gold_sql") or "").strip()
    if sql:
        clean_sql, _ = _extract_comments_and_clean_sql(sql)
        ctes = {name.lower() for name, _ in _extract_cte_bodies(clean_sql)} | {
            m.group(1).lower() for m in _CTE_HEAD.finditer(clean_sql)
        }
        for src in _extract_tables_from_sql(clean_sql):
            if src.lower() not in ctes:
                candidates.append(src)
    for ref in candidates:
        parts = [p.strip("`\"'[]").lower() for p in ref.split(".") if p.strip("`\"'[]")]
        if not parts:
            continue
        if wanted in parts[:-1]:
            return True
        tail = parts[-1]
        if tail == wanted or tail.startswith(f"{wanted}_"):
            return True
    return False


def _ai_precheck_info(row: dict[str, str]) -> tuple[str, str]:
    """Return (label, status_class) for the AI pre-check badge, kept strictly
    separate from human verification."""
    model_keep = (row.get("model_keep") or "").strip().lower()
    model_reason = (row.get("model_reason") or "").strip()
    source = (row.get("source") or "").strip()
    model_name = ""
    if source.startswith(MODEL_SOURCE_PREFIX):
        model_name = source[len(MODEL_SOURCE_PREFIX) :].strip()
    if not model_keep and model_name:
        # Older sheet drafted before model_keep existed: treat keep as draft only
        model_keep = (row.get("keep") or "").strip().lower()
        model_reason = (row.get("reason") or "").strip()
    if not model_keep:
        return "AI pre-check: none", "ai-none"
    model_tag = f" ({model_name})" if model_name else ""
    reason_tag = f" [{model_reason}]" if model_reason else ""
    verdict = "suggested keep" if model_keep in YES else "suggested reject"
    return f"AI pre-check{model_tag}: {verdict}{reason_tag} (not human sign-off)", "ai-draft"


def _is_person_source(source: str | None) -> bool:
    s = (source or "").strip().lower()
    return s == PERSON_SOURCE or s.endswith(f":{PERSON_SOURCE}")


def _steward_sql_tampered(row: dict[str, str]) -> bool:
    """Return True if a human-reviewed row carries a stored sql_sha256 that does
    not match its current gold_sql."""
    if not _is_person_source(row.get("source")):
        return False
    stored = (row.get("sql_sha256") or "").strip()
    if not stored:
        return False
    return not _sql_hash_matches(stored, row.get("gold_sql") or "")


def _human_signoff_info(row: dict[str, str]) -> tuple[str, str, str]:
    """Return (label, status_class, preselected_decision) for genuine human
    sign-off ONLY (never populated from model-reviewed drafts, never carrying
    forward stale approvals after SQL changes, and never rendering a green
    approval badge on rejected rows)."""
    source = (row.get("source") or "").strip()
    verifier = (row.get(HUMAN_VERIFIED_COLUMN) or "").strip()
    if not _is_person_source(source):
        return "Human sign-off: pending", "human-pending", ""
    if _steward_sql_tampered(row):
        return "Human sign-off: pending (SQL changed)", "human-pending", ""
    keep = (row.get("keep") or "").strip().lower()
    reason = (row.get("reason") or "").strip().lower()
    who = f" (by {verifier})" if verifier else ""
    if keep in YES or keep in ("approve", "approved"):
        return f"Human decision: Approved{who}", "human-approved", "approve"
    if keep in NO or keep in ("wrong_definition", "not_a_question", "neither", "reject", "rejected"):
        if reason == "neither" or keep == "neither":
            return f"Human decision: Neither{who}", "human-neither", "neither"
        if reason == "not_a_question" or keep == "not_a_question":
            return f"Human decision: Not a business question{who}", "human-not-a-question", "not_a_question"
        if reason in ("does_not_match", "wrong_definition") or keep == "wrong_definition":
            return f"Human decision: Wrong definition{who}", "human-wrong-definition", "wrong_definition"
        return f"Human decision: Rejected{who}", "human-rejected", "wrong_definition"
    return "Human sign-off: pending", "human-pending", ""


def _render_preview_table(rows: Sequence[dict[str, Any]]) -> str:
    masked = mask_preview_rows(rows, max_rows=5)
    if not masked:
        return ""
    cols = list(masked[0].keys())
    head_cells = "".join(f"<th>{_e(c)}</th>" for c in cols)
    body_rows = []
    for r in masked:
        cells = "".join(f"<td>{_e(r.get(c, ''))}</td>" for c in cols)
        body_rows.append(f"<tr>{cells}</tr>")
    return (
        "<div class=\"preview-wrap\">"
        "<div class=\"section-label\">Sample output (up to 5 rows, PII masked)</div>"
        "<div class=\"table-scroll\">"
        f"<table class=\"preview-table\"><thead><tr>{head_cells}</tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody></table>"
        "</div></div>"
    )


def _render_card(
    index: int,
    row: dict[str, str],
    preview_rows: Sequence[dict[str, Any]] | None = None,
) -> str:
    cid = (row.get("id") or f"row-{index + 1}").strip()
    question = (row.get("wording") or "").strip() or (row.get("question") or "").strip() or "(no question text)"
    sql = (row.get("gold_sql") or "").strip()
    table = (row.get("table") or "").strip()
    existing_comment = (row.get(COMMENT_COLUMN) or "").strip()
    contract = summarize_sql_contract(sql, question=question, comment="")

    ai_label, ai_cls = _ai_precheck_info(row)
    human_label, human_cls, preselected = _human_signoff_info(row)

    def _radio(value: str, text: str) -> str:
        checked = " checked" if preselected == value else ""
        radio_name = f"decision-{index}"
        return (
            f"<label class=\"choice\">"
            f"<input type=\"radio\" name=\"{_e(radio_name)}\" value=\"{_e(value)}\"{checked}>"
            f"<span>{_e(text)}</span>"
            f"</label>"
        )

    contract_rows: list[tuple[str, str, bool]] = [
        ("Metrics", ", ".join(contract.metrics) or "none detected", False),
        ("Sources", ", ".join(contract.sources) or (table or "not specified"), False),
        ("Grain", ", ".join(contract.grain) or "not specified", False),
        ("Inclusions", "; ".join(contract.inclusions) or "none", False),
        ("Exclusions", "; ".join(contract.exclusions) or "none", False),
    ]
    if contract.join_rules:
        contract_rows.append(("Join & As-Of Rules", "; ".join(contract.join_rules), True))
    if contract.cte_steps:
        contract_rows.append(("Calculation Steps", "; ".join(contract.cte_steps), True))
    if contract.ordering:
        contract_rows.append(("Ordering", ", ".join(contract.ordering), False))
    if contract.limit is not None:
        contract_rows.append(("Limit", f"top {contract.limit} row(s)", False))
    if contract.notes:
        contract_rows.append(("SQL notes", "; ".join(contract.notes), True))

    dl_items = "".join(
        f"<div class=\"{'kv kv-wide' if wide else 'kv'}\"><dt>{_e(k)}</dt><dd>{_e(v)}</dd></div>"
        for k, v, wide in contract_rows
    )

    preview_html = _render_preview_table(preview_rows) if preview_rows else ""
    table_badge = f"<span class=\"pill pill-table\">{_e(table)}</span>" if table else ""
    domains = row_domains(row)
    domain_badges = "".join(
        f"<span class=\"pill pill-domain\">{_e(d)}</span>" for d in domains
    )
    domain_attr = (
        f" data-domains=\"{_e(','.join(d.lower() for d in domains))}\""
        if domains else ""
    )
    sql_hash = compute_sql_sha256(sql)
    sql_tampered = _steward_sql_tampered(row)
    raw_verifier = (row.get(HUMAN_VERIFIED_COLUMN) or "").strip()
    initial_verifier = (
        raw_verifier
        if (_is_person_source(row.get("source")) and not sql_tampered)
        else ""
    )
    tamper_banner = (
        f"    <div class=\"complex-sql-banner\" role=\"alert\">"
        f"SQL changed since {_e(raw_verifier or 'steward')} approved; re-review required</div>\n"
        if sql_tampered
        else ""
    )
    complex_banner = (
        f"    <div class=\"complex-sql-banner\" role=\"note\">{_e(contract.complex_sql_warning)}</div>\n"
        if contract.complex_sql_warning
        else ""
    )
    note_req_cls = " note-required" if preselected == "wrong_definition" else ""

    return (
        f"<article class=\"card{note_req_cls}\" data-candidate-id=\"{_e(cid)}\""
        f" data-sql-sha256=\"{_e(sql_hash)}\""
        f" data-initial-verifier=\"{_e(initial_verifier)}\""
        f" data-initial-decision=\"{_e(preselected)}\""
        f" data-initial-note=\"{_e(existing_comment)}\"{domain_attr}>\n"
        f"  <div class=\"card-head\">\n"
        f"    <div class=\"card-meta\">\n"
        f"      <span class=\"pill pill-id\">{_e(cid)}</span>\n"
        f"      {table_badge}\n"
        f"      {domain_badges}\n"
        f"    </div>\n"
        f"    <div class=\"status-badges\">\n"
        f"      <span class=\"badge {ai_cls}\" data-role=\"ai-precheck\">{_e(ai_label)}</span>\n"
        f"      <span class=\"badge {human_cls}\" data-role=\"human-signoff\">{_e(human_label)}</span>\n"
        f"    </div>\n"
        f"  </div>\n"
        f"  <h2 class=\"question\">{_e(question)}</h2>\n"
        f"  <section class=\"contract\">\n"
        f"    <div class=\"section-label\">Plain-English Answer Contract</div>\n"
        f"{tamper_banner}"
        f"{complex_banner}"
        f"    <p class=\"contract-summary\">{_e(contract.summary)}</p>\n"
        f"    <dl class=\"kv-grid\">{dl_items}</dl>\n"
        f"  </section>\n"
        f"  {preview_html}\n"
        f"  <details class=\"sql-toggle\">\n"
        f"    <summary>View SQL</summary>\n"
        f"    <pre><code>{_e(sql or '(no SQL)')}</code></pre>\n"
        f"  </details>\n"
        f"  <fieldset class=\"decision-box\">\n"
        f"    <legend>Steward Decision</legend>\n"
        f"    <div class=\"choices\">\n"
        f"      {_radio('approve', 'Approve: matches business definition')}\n"
        f"      {_radio('wrong_definition', 'Wrong definition: explain business rule below')}\n"
        f"      {_radio('not_a_question', 'Not a business question')}\n"
        f"      {_radio('neither', 'Neither answer is right')}\n"
        f"    </div>\n"
        f"    <label class=\"note-label\">\n"
        f"      <span>Business note <span class=\"note-hint\">(required when Wrong definition is selected)</span></span>\n"
        f"      <textarea class=\"business-note\" rows=\"2\" "
        f"placeholder=\"Explain the correct metric, filter, or grain in plain business terms\">{_e(existing_comment)}</textarea>\n"
        f"    </label>\n"
        f"    <div class=\"note-error\" role=\"alert\"></div>\n"
        f"  </fieldset>\n"
        f"</article>"
    )


_STEWARD_CSS = """
:root {
  color-scheme: light;
  --bg: #f6f7f9;
  --surface: #ffffff;
  --ink: #18202c;
  --muted: #526074;
  --border: #d8dee8;
  --accent: #1d4ed8;
  --ai-bg: #eef2ff;
  --ai-ink: #3730a3;
  --pending-bg: #fef3c7;
  --pending-ink: #78350f;
  --approved-bg: #dcfce7;
  --approved-ink: #166534;
  --rejected-bg: #fee2e2;
  --rejected-ink: #991b1b;
  --notq-bg: #e2e8f0;
  --notq-ink: #334155;
  --error-ink: #b91c1c;
  --error-bg: #fef2f2;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  background: var(--bg);
  color: var(--ink);
  line-height: 1.5;
}
.page { max-width: 960px; margin: 0 auto; padding: 24px 16px 64px; }
header.topbar {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 20px;
  margin-bottom: 20px;
}
.title-row { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin-bottom: 6px; }
header.topbar h1 { margin: 0; font-size: 1.45rem; }
header.topbar p.subtitle { margin: 0 0 16px; color: var(--muted); font-size: 0.95rem; }
.toolbar {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  align-items: flex-end;
}
.toolbar label { display: flex; flex-direction: column; gap: 4px; font-size: 0.85rem; color: var(--muted); }
.toolbar input[type="text"],
.toolbar select {
  padding: 8px 10px;
  border: 1px solid var(--border);
  border-radius: 6px;
  font-size: 0.95rem;
  background: #ffffff;
  color: var(--ink);
}
.toolbar input[type="text"] { min-width: 240px; }
.toolbar select { min-width: 170px; }
button.export-btn {
  background: var(--accent);
  color: #ffffff;
  border: none;
  border-radius: 6px;
  padding: 9px 16px;
  font-size: 0.95rem;
  font-weight: 600;
  cursor: pointer;
}
button.export-btn:hover { opacity: 0.92; }
button.secondary-btn {
  background: #f1f5f9;
  color: #1e293b;
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 8px 12px;
  font-size: 0.88rem;
  font-weight: 600;
  cursor: pointer;
}
button.secondary-btn:hover { background: #e2e8f0; }
button.warn-confirm-btn {
  background: #92400e;
  color: #ffffff;
  border: none;
  border-radius: 6px;
  padding: 7px 14px;
  font-size: 0.88rem;
  font-weight: 600;
  cursor: pointer;
}
button.warn-confirm-btn:hover { opacity: 0.92; }
.progress { font-size: 0.9rem; color: var(--muted); margin-left: auto; }
.autosave-status { margin-top: 8px; font-size: 0.82rem; color: var(--muted); min-height: 1.2em; }
.export-status { margin-top: 8px; font-size: 0.9rem; color: var(--muted); }
.export-status.is-error { color: var(--error-ink); font-weight: 600; }
.warning-banner {
  margin-top: 12px;
  background: var(--pending-bg);
  color: var(--pending-ink);
  border: 1px solid #d97706;
  border-radius: 8px;
  padding: 12px 14px;
  font-size: 0.9rem;
}
.warning-banner[hidden] { display: none; }
.warning-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
.noscript-box {
  background: var(--pending-bg);
  color: var(--pending-ink);
  border: 1px solid #d97706;
  border-radius: 8px;
  padding: 12px 16px;
  margin-bottom: 16px;
  font-size: 0.9rem;
}
.pack-footer {
  margin-top: 24px;
  padding-top: 12px;
  border-top: 1px solid var(--border);
  font-size: 0.78rem;
  color: var(--muted);
  text-align: right;
}
.pack-footer a {
  color: inherit;
  text-decoration: none;
  opacity: 0.8;
}
.pack-footer a:hover {
  text-decoration: underline;
  opacity: 1;
}
.card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 18px 20px;
  margin-bottom: 16px;
}
.card.missing-note { border-color: var(--error-ink); }
.card-head {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 10px;
}
.card-meta, .status-badges { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.complex-sql-banner {
  background: var(--pending-bg);
  color: var(--pending-ink);
  border: 1px solid #f59e0b;
  border-radius: 6px;
  padding: 8px 12px;
  margin: 0 0 10px;
  font-size: 0.88rem;
  font-weight: 600;
}
.pill, .badge {
  display: inline-block;
  font-size: 0.78rem;
  padding: 2px 8px;
  border-radius: 999px;
  font-weight: 600;
}
.pill-id { background: #e2e8f0; color: #1e293b; font-family: ui-monospace, Menlo, monospace; }
.pill-table { background: #f1f5f9; color: #334155; font-family: ui-monospace, Menlo, monospace; }
.pill-domain { background: #e0f2fe; color: #075985; }
.pill-domain-active { background: var(--pending-bg); color: var(--pending-ink); }
.pill-amber { background: var(--pending-bg); color: var(--pending-ink); }
.ai-draft { background: var(--ai-bg); color: var(--ai-ink); border: 1px solid #c7d2fe; }
.ai-none { background: #f1f5f9; color: var(--muted); }
.human-pending { background: var(--pending-bg); color: var(--pending-ink); }
.human-approved { background: var(--approved-bg); color: var(--approved-ink); border: 1px solid #86efac; }
.human-wrong-definition,
.human-rejected { background: var(--rejected-bg); color: var(--rejected-ink); border: 1px solid #fca5a5; }
.human-not-a-question,
.human-neither { background: var(--notq-bg); color: var(--notq-ink); border: 1px solid #cbd5e1; }
h2.question { margin: 4px 0 14px; font-size: 1.15rem; }
.section-label {
  font-size: 0.76rem;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--muted);
  font-weight: 700;
  margin-bottom: 6px;
}
.contract {
  background: #f8fafc;
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px 14px;
  margin-bottom: 12px;
}
.contract-summary { margin: 0 0 10px; font-size: 0.95rem; }
.kv-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 8px 14px; margin: 0; }
.kv-wide { grid-column: 1 / -1; }
.kv dt { font-size: 0.78rem; color: var(--muted); font-weight: 700; }
.kv dd { margin: 0; font-size: 0.9rem; word-break: break-word; }
.preview-wrap { margin-bottom: 12px; }
.table-scroll { overflow-x: auto; border: 1px solid var(--border); border-radius: 6px; }
table.preview-table { width: 100%; border-collapse: collapse; font-size: 0.85rem; }
table.preview-table th, table.preview-table td {
  text-align: left;
  padding: 6px 10px;
  border-bottom: 1px solid var(--border);
}
table.preview-table th { background: #f1f5f9; font-weight: 600; }
details.sql-toggle {
  margin-bottom: 12px;
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 8px 12px;
  background: #fbfcfd;
}
details.sql-toggle summary { cursor: pointer; font-size: 0.88rem; font-weight: 600; color: var(--muted); }
details.sql-toggle pre {
  margin: 10px 0 0;
  overflow-x: auto;
  font-size: 0.82rem;
  font-family: ui-monospace, Menlo, Consolas, monospace;
}
fieldset.decision-box {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px 14px;
  margin: 0;
}
fieldset.decision-box legend { font-size: 0.82rem; font-weight: 700; color: var(--muted); padding: 0 6px; }
.choices { display: flex; flex-wrap: wrap; gap: 10px 18px; margin-bottom: 10px; }
label.choice { display: flex; align-items: center; gap: 6px; font-size: 0.92rem; cursor: pointer; }
.note-label { display: flex; flex-direction: column; gap: 4px; font-size: 0.84rem; color: var(--muted); }
.card.note-required .note-hint { color: var(--pending-ink); font-weight: 700; }
textarea.business-note {
  width: 100%;
  padding: 8px 10px;
  border: 1px solid var(--border);
  border-radius: 6px;
  font-family: inherit;
  font-size: 0.92rem;
}
.card.missing-note textarea.business-note {
  border-color: var(--error-ink);
  background: var(--error-bg);
}
.note-error {
  display: none;
  margin-top: 6px;
  font-size: 0.84rem;
  font-weight: 600;
  color: var(--error-ink);
}
.card.missing-note .note-error { display: block; }
#fallback-json {
  width: 100%;
  margin-top: 10px;
  font-family: ui-monospace, Menlo, monospace;
  font-size: 0.8rem;
  display: none;
}
"""

_STEWARD_JS = """
(function () {
  var packRoot = document.getElementById('steward-pack');
  var storageKey = (packRoot && packRoot.getAttribute('data-pack-id')) || 'contextlift_steward_pack_default';
  var cards = Array.prototype.slice.call(document.querySelectorAll('.card[data-candidate-id]'));
  var reviewerInput = document.getElementById('human-verified-by');
  var domainSelect = document.getElementById('domain-filter-select');
  var progressEl = document.getElementById('progress-count');
  var autosaveEl = document.getElementById('autosave-status');
  var statusEl = document.getElementById('export-status');
  var exportBtn = document.getElementById('export-decisions');
  var clearDraftBtn = document.getElementById('clear-draft');
  var partialBanner = document.getElementById('partial-export-warning');
  var partialText = document.getElementById('partial-warning-text');
  var confirmPartialBtn = document.getElementById('confirm-partial-export');
  var cancelPartialBtn = document.getElementById('cancel-partial-export');
  var fallbackArea = document.getElementById('fallback-json');

  function selectedDecision(card) {
    var checked = card.querySelector('input[type="radio"]:checked');
    return checked ? checked.value : '';
  }

  function setStatus(text, isError) {
    if (!statusEl) return;
    statusEl.textContent = text || '';
    if (isError) {
      statusEl.classList.add('is-error');
    } else {
      statusEl.classList.remove('is-error');
    }
  }

  function setAutosave(text) {
    if (autosaveEl) {
      autosaveEl.textContent = text || '';
    }
  }

  function hidePartialWarning() {
    if (partialBanner) {
      partialBanner.hidden = true;
    }
  }

  function updateSignoffBadge(card) {
    var badge = card.querySelector('[data-role="human-signoff"]');
    if (!badge) return;
    var dec = selectedDecision(card);
    var noteEl = card.querySelector('.business-note');
    var noteVal = (noteEl && noteEl.value || '').trim();
    var initDec = card.getAttribute('data-initial-decision') || '';
    var initNote = (card.getAttribute('data-initial-note') || '').trim();
    var initVerifier = (card.getAttribute('data-initial-verifier') || '').trim();
    var curReviewer = (reviewerInput && reviewerInput.value || '').trim();
    var untouched = Boolean(initVerifier && dec === initDec && noteVal === initNote);
    var whoName = untouched ? initVerifier : (curReviewer || initVerifier);
    var whoSuffix = whoName ? ' (by ' + whoName + ')' : '';
    badge.classList.remove(
      'human-pending', 'human-approved', 'human-wrong-definition',
      'human-not-a-question', 'human-neither', 'human-rejected'
    );
    if (dec === 'approve') {
      badge.classList.add('human-approved');
      badge.textContent = 'Human decision: Approved' + whoSuffix;
    } else if (dec === 'wrong_definition') {
      badge.classList.add('human-wrong-definition');
      badge.textContent = 'Human decision: Wrong definition' + whoSuffix;
    } else if (dec === 'not_a_question') {
      badge.classList.add('human-not-a-question');
      badge.textContent = 'Human decision: Not a business question' + whoSuffix;
    } else if (dec === 'neither') {
      badge.classList.add('human-neither');
      badge.textContent = 'Human decision: Neither' + whoSuffix;
    } else {
      badge.classList.add('human-pending');
      badge.textContent = 'Human sign-off: pending';
    }
  }

  function syncCardValidation(card, showMissingError) {
    var dec = selectedDecision(card);
    var noteEl = card.querySelector('.business-note');
    var errEl = card.querySelector('.note-error');
    var noteVal = (noteEl && noteEl.value || '').trim();
    updateSignoffBadge(card);
    if (dec === 'wrong_definition') {
      card.classList.add('note-required');
      if (noteEl) noteEl.required = true;
    } else {
      card.classList.remove('note-required');
      if (noteEl) noteEl.required = false;
    }
    if (dec === 'wrong_definition' && !noteVal && showMissingError) {
      card.classList.add('missing-note');
      if (errEl) {
        errEl.textContent = 'Business note is required when Wrong definition is selected.';
      }
      return false;
    }
    if (dec !== 'wrong_definition' || noteVal) {
      card.classList.remove('missing-note');
      if (errEl) errEl.textContent = '';
    }
    return true;
  }

  var initialState = {
    reviewer: (reviewerInput && reviewerInput.value) || '',
    items: {}
  };
  cards.forEach(function (card) {
    var cid = card.getAttribute('data-candidate-id') || '';
    var noteEl = card.querySelector('.business-note');
    initialState.items[cid] = {
      decision: selectedDecision(card),
      note: (noteEl && noteEl.value) || '',
      sql_sha256: card.getAttribute('data-sql-sha256') || ''
    };
  });

  function applyDomainFilter() {
    var wanted = domainSelect ? (domainSelect.value || '').trim().toLowerCase() : '';
    var visible = 0;
    cards.forEach(function (card) {
      if (!wanted) {
        card.hidden = false;
        card.style.display = '';
        visible += 1;
        return;
      }
      var raw = (card.getAttribute('data-domains') || '').toLowerCase();
      var list = raw ? raw.split(',') : [];
      var match = list.indexOf(wanted) !== -1;
      card.hidden = !match;
      card.style.display = match ? '' : 'none';
      if (match) visible += 1;
    });
    updateProgress(visible, wanted);
  }

  function updateProgress(visibleCount, activeDomain) {
    var done = 0;
    cards.forEach(function (card) {
      if (selectedDecision(card)) done += 1;
    });
    if (progressEl) {
      var text = done + ' of ' + cards.length + ' decided';
      if (activeDomain && typeof visibleCount === 'number') {
        text += ' (showing ' + visibleCount + ' in ' + activeDomain + ')';
      }
      progressEl.textContent = text;
    }
  }

  function saveDraft() {
    var snapshot = {
      reviewer: (reviewerInput && reviewerInput.value) || '',
      items: {},
      saved_at: new Date().toISOString()
    };
    cards.forEach(function (card) {
      var cid = card.getAttribute('data-candidate-id') || '';
      var noteEl = card.querySelector('.business-note');
      snapshot.items[cid] = {
        decision: selectedDecision(card),
        note: (noteEl && noteEl.value) || '',
        sql_sha256: card.getAttribute('data-sql-sha256') || ''
      };
    });
    try {
      window.localStorage.setItem(storageKey, JSON.stringify(snapshot));
      setAutosave('Draft saved locally in this browser.');
    } catch (e) {
      // Storage unavailable (private mode or locked file:// origin); continue safely.
    }
  }

  function applyState(state) {
    if (!state || typeof state !== 'object') return;
    if (reviewerInput && typeof state.reviewer === 'string') {
      reviewerInput.value = state.reviewer;
    }
    var items = state.items || {};
    cards.forEach(function (card) {
      var cid = card.getAttribute('data-candidate-id') || '';
      var cardHash = card.getAttribute('data-sql-sha256') || '';
      var entry = items[cid];
      // Do not restore a stale draft decision if the candidate SQL changed.
      if (entry && entry.sql_sha256 && cardHash && entry.sql_sha256 !== cardHash) {
        syncCardValidation(card, false);
        return;
      }
      var radios = card.querySelectorAll('input[type="radio"]');
      var noteEl = card.querySelector('.business-note');
      var targetDec = entry && typeof entry.decision === 'string' ? entry.decision : '';
      Array.prototype.forEach.call(radios, function (radio) {
        radio.checked = radio.value === targetDec;
      });
      if (noteEl && entry && typeof entry.note === 'string') {
        noteEl.value = entry.note;
      }
      syncCardValidation(card, false);
    });
  }

  function restoreDraft() {
    try {
      var raw = window.localStorage.getItem(storageKey);
      if (!raw) return;
      var parsed = JSON.parse(raw);
      applyState(parsed);
      setAutosave('Restored locally saved draft from this browser.');
    } catch (e) {
      // Ignore corrupt or unavailable localStorage gracefully.
    }
  }

  function collectValidatedPayload() {
    var reviewer = (reviewerInput && reviewerInput.value || '').trim();
    if (!reviewer) {
      setStatus('Enter your name in Reviewed by (human_verified_by) before exporting.', true);
      if (reviewerInput) reviewerInput.focus();
      return null;
    }
    var decisions = [];
    var undecidedIds = [];
    var missingNoteCards = [];
    cards.forEach(function (card) {
      var cid = card.getAttribute('data-candidate-id') || '';
      var cardHash = card.getAttribute('data-sql-sha256') || '';
      var dec = selectedDecision(card);
      if (!dec) {
        undecidedIds.push(cid);
        syncCardValidation(card, false);
        return;
      }
      var noteEl = card.querySelector('.business-note');
      var noteVal = (noteEl && noteEl.value || '').trim();
      if (dec === 'wrong_definition' && !noteVal) {
        syncCardValidation(card, true);
        missingNoteCards.push(card);
        return;
      }
      syncCardValidation(card, false);
      var initDec = card.getAttribute('data-initial-decision') || '';
      var initNote = (card.getAttribute('data-initial-note') || '').trim();
      var initVerifier = (card.getAttribute('data-initial-verifier') || '').trim();
      var effectiveVerifier = (initVerifier && dec === initDec && noteVal === initNote)
        ? initVerifier
        : reviewer;
      decisions.push({
        id: cid,
        decision: dec,
        business_note: noteVal,
        human_verified_by: effectiveVerifier,
        sql_sha256: cardHash
      });
    });
    if (missingNoteCards.length > 0) {
      var missingIds = missingNoteCards.map(function (c) {
        return c.getAttribute('data-candidate-id') || '';
      });
      setStatus(
        'Cannot export: add a business note for ' + missingNoteCards.length +
        ' Wrong definition item(s): ' + missingIds.join(', ') + '.',
        true
      );
      if (domainSelect && domainSelect.value) {
        domainSelect.value = '';
        applyDomainFilter();
      }
      var firstNote = missingNoteCards[0].querySelector('.business-note');
      if (firstNote) {
        firstNote.focus();
        if (typeof firstNote.scrollIntoView === 'function') {
          firstNote.scrollIntoView({ behavior: 'smooth', block: 'center' });
        }
      }
      return null;
    }
    if (decisions.length === 0) {
      setStatus('Select at least one decision before exporting.', true);
      return null;
    }
    return {
      reviewer: reviewer,
      decisions: decisions,
      undecidedIds: undecidedIds
    };
  }

  function performDownload(validated) {
    hidePartialWarning();
    var payload = {
      schema_version: '1',
      human_verified_by: validated.reviewer,
      exported_at: new Date().toISOString(),
      decisions: validated.decisions
    };
    var jsonText = JSON.stringify(payload, null, 2);
    if (fallbackArea) {
      fallbackArea.value = jsonText;
      fallbackArea.style.display = 'block';
    }
    var remainingNote = validated.undecidedIds.length > 0
      ? ' (' + validated.undecidedIds.length + ' undecided item(s) omitted).'
      : '.';
    try {
      var blob = new Blob([jsonText], { type: 'application/json' });
      var url = URL.createObjectURL(blob);
      var a = document.createElement('a');
      a.href = url;
      a.download = 'decisions.json';
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
      setStatus('Exported ' + validated.decisions.length + ' decision(s) to decisions.json' + remainingNote, false);
    } catch (err) {
      setStatus('Copy the JSON below and save it as decisions.json' + remainingNote, false);
    }
  }

  restoreDraft();
  applyDomainFilter();

  cards.forEach(function (card) {
    card.addEventListener('change', function () {
      syncCardValidation(card, false);
      hidePartialWarning();
      applyDomainFilter();
      saveDraft();
    });
    var noteEl = card.querySelector('.business-note');
    if (noteEl) {
      noteEl.addEventListener('input', function () {
        syncCardValidation(card, false);
        saveDraft();
      });
    }
  });

  if (reviewerInput) {
    reviewerInput.addEventListener('input', function () {
      cards.forEach(updateSignoffBadge);
      saveDraft();
    });
  }

  if (domainSelect) {
    domainSelect.addEventListener('change', applyDomainFilter);
  }

  if (clearDraftBtn) {
    clearDraftBtn.addEventListener('click', function () {
      try {
        window.localStorage.removeItem(storageKey);
      } catch (e) {
        // Ignore unavailable localStorage.
      }
      applyState(initialState);
      hidePartialWarning();
      if (fallbackArea) {
        fallbackArea.value = '';
        fallbackArea.style.display = 'none';
      }
      applyDomainFilter();
      setStatus('', false);
      setAutosave('Saved draft cleared.');
    });
  }

  if (exportBtn) {
    exportBtn.addEventListener('click', function () {
      var validated = collectValidatedPayload();
      if (!validated) return;
      if (validated.undecidedIds.length > 0) {
        var previewIds = validated.undecidedIds.slice(0, 5).join(', ');
        var extra = validated.undecidedIds.length > 5
          ? ' and ' + (validated.undecidedIds.length - 5) + ' more'
          : '';
        if (partialText) {
          partialText.textContent =
            'Warning: ' + validated.undecidedIds.length + ' of ' + cards.length +
            ' item(s) are still undecided (' + previewIds + extra +
            '). Partial exports leave undecided rows blank in review.csv. ' +
            'Review the remaining items or confirm a partial export below.';
        }
        if (partialBanner) {
          partialBanner.hidden = false;
        }
        setStatus(
          validated.undecidedIds.length + ' item(s) are still undecided. Confirm partial export above or finish reviewing.',
          false
        );
        return;
      }
      performDownload(validated);
    });
  }

  if (confirmPartialBtn) {
    confirmPartialBtn.addEventListener('click', function () {
      var validated = collectValidatedPayload();
      if (!validated) return;
      performDownload(validated);
    });
  }

  if (cancelPartialBtn) {
    cancelPartialBtn.addEventListener('click', function () {
      hidePartialWarning();
      setStatus('Partial export cancelled.', false);
    });
  }
})();
"""


def render_steward_review_html(
    candidates: Sequence[dict[str, Any]] | str | pathlib.Path,
    out_path: str | pathlib.Path,
    *,
    title: str = "Business Steward Review Pack",
    previews: dict[str, Sequence[dict[str, Any]]] | None = None,
    domain: str | None = None,
    domain_warning: str | None = None,
    pre_filtered: bool = False,
) -> pathlib.Path:
    """Render a self-contained offline HTML review pack for Business Stewards.

    - Zero external servers, CDNs, fonts, or network requests.
    - Strict CSP and complete HTML escaping on all dynamic strings.
    - SQL is collapsed inside `<details><summary>View SQL</summary>` by default.
    - AI pre-checks are displayed separately from `human_verified_by` sign-off.
    - Supports optional `--domain` pre-filtering (fail-closed when domain
      metadata is missing) and client-side domain filter UI.
    """
    rows = _load_candidates(candidates)
    active_domain = (domain or "").strip() or None
    warning_text = (domain_warning or "").strip() or None

    if active_domain and not pre_filtered:
        total_before = len(rows)
        wanted = active_domain.lower()
        has_explicit = any(explicit_row_domains(r) for r in rows)
        if has_explicit:
            avail = sorted({d for r in rows for d in explicit_row_domains(r)}, key=str.lower)
            rows = [
                r for r in rows
                if any(d.lower() == wanted for d in explicit_row_domains(r))
            ]
            if not rows and total_before > 0 and not warning_text:
                avail_note = f" Available domains in sheet: {', '.join(avail)}." if avail else ""
                warning_text = (
                    f"Domain filter '{active_domain}' matched 0 of {total_before} candidate(s)."
                    f"{avail_note}"
                )
        else:
            prefix_matched = [r for r in rows if _row_matches_domain_prefix(r, wanted)]
            if prefix_matched:
                rows = prefix_matched
            else:
                detected_schemas = sorted(
                    {d for r in rows for d in inferred_row_schema_domains(r)},
                    key=str.lower,
                )
                rows = []
                if total_before > 0 and not warning_text:
                    schema_note = (
                        f" (detected table schemas: {', '.join(detected_schemas)})"
                        if detected_schemas else ""
                    )
                    warning_text = (
                        f"Domain filter '{active_domain}' matched 0 of {total_before} candidate(s): "
                        f"the sheet has no domain/tags column and no table matched '{active_domain}'"
                        f"{schema_note}. Pass --spec SPEC_DIR or add a 'domain' column to review.csv."
                    )

    previews = previews or {}
    cards_html = "\n".join(
        _render_card(idx, row, previews.get((row.get("id") or "").strip()))
        for idx, row in enumerate(rows)
    )
    if not cards_html:
        if active_domain:
            cards_html = (
                f"<div class=\"card\"><p>No candidate questions matched domain "
                f"&quot;{_e(active_domain)}&quot;.</p></div>"
            )
        else:
            cards_html = "<div class=\"card\"><p>No candidate questions to review.</p></div>"

    # Build client-side domain filter options whenever explicit domain metadata
    # exists OR multiple table-schema domains are detected across candidates.
    has_explicit_domains = any(explicit_row_domains(row) for row in rows)
    domain_counts: Counter[str] = Counter()
    domain_display: dict[str, str] = {}
    for row in rows:
        for d in row_domains(row):
            key = d.lower()
            domain_counts[key] += 1
            domain_display.setdefault(key, d)
    domain_filter_html = ""
    if domain_display and (has_explicit_domains or len(domain_display) >= 2):
        opts = [f"<option value=\"\">All domains ({len(rows)})</option>"]
        for key in sorted(domain_display):
            label = domain_display[key]
            opts.append(
                f"<option value=\"{_e(key)}\">{_e(label)} ({domain_counts[key]})</option>"
            )
        domain_filter_html = (
            "<label for=\"domain-filter-select\" class=\"domain-filter\">"
            "<span>Filter by domain</span>"
            f"<select id=\"domain-filter-select\" name=\"domain_filter\">{''.join(opts)}</select>"
            "</label>"
        )

    if active_domain and warning_text and not rows:
        active_domain_badge = (
            f"<span class=\"pill pill-domain-active\" data-active-domain=\"{_e(active_domain)}\">"
            f"Domain filter: {_e(active_domain)} (0 matched)</span>"
        )
    elif active_domain:
        active_domain_badge = (
            f"<span class=\"pill pill-domain-active\" data-active-domain=\"{_e(active_domain)}\">"
            f"Domain: {_e(active_domain)}</span>"
        )
    else:
        active_domain_badge = ""

    domain_warning_html = (
        f"<div id=\"domain-filter-warning\" class=\"warning-banner\" role=\"alert\">"
        f"{_e(warning_text)}</div>"
        if warning_text else ""
    )

    pack_fingerprint = hashlib.sha256(
        json.dumps(
            {
                "title": title,
                "domain": active_domain or "",
                "items": [
                    ((r.get("id") or "").strip(), (r.get("question") or "").strip())
                    for r in rows
                ],
            },
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()[:16]
    pack_id = f"contextlift_steward_pack_{pack_fingerprint}"

    initial_decided = sum(1 for row in rows if _human_signoff_info(row)[2])

    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="{STEWARD_HTML_CSP}">
<title>{_e(title)}</title>
<style>{_STEWARD_CSS}</style>
</head>
<body>
<div class="page" id="steward-pack" data-pack-id="{_e(pack_id)}">
  <header class="topbar">
    <div class="title-row">
      <h1>{_e(title)}</h1>
      {active_domain_badge}
    </div>
    <p class="subtitle">Review each candidate's plain-English contract and sample output. AI pre-checks are advisory only and never replace human sign-off. Export decisions.json when finished.</p>
    {domain_warning_html}
    <div class="toolbar">
      <label for="human-verified-by">
        <span>Reviewed by (human_verified_by)</span>
        <input id="human-verified-by" name="human_verified_by" type="text" placeholder="Your name or email handle">
      </label>
      {domain_filter_html}
      <button id="export-decisions" class="export-btn" type="button">Export decisions.json</button>
      <button id="clear-draft" class="secondary-btn" type="button">Clear saved draft</button>
      <div id="progress-count" class="progress">{initial_decided} of {len(rows)} decided</div>
    </div>
    <div id="autosave-status" class="autosave-status" aria-live="polite"></div>
    <div id="partial-export-warning" class="warning-banner" role="alert" hidden>
      <div id="partial-warning-text"></div>
      <div class="warning-actions">
        <button id="confirm-partial-export" class="warn-confirm-btn" type="button">Confirm partial export</button>
        <button id="cancel-partial-export" class="secondary-btn" type="button">Keep reviewing</button>
      </div>
    </div>
    <div id="export-status" class="export-status" role="status"></div>
    <textarea id="fallback-json" rows="6" readonly aria-label="Exported decisions JSON"></textarea>
  </header>
  <noscript>
    <div class="noscript-box">
      JavaScript is disabled in this browser, so the Export decisions.json button cannot run. Record your decisions directly in review.csv (set keep to yes or no, write your business note in comment, and set source to reviewed).
    </div>
  </noscript>
  <main>
{cards_html}
  </main>
  <footer class="pack-footer">
    <a href="https://github.com/moutasemalakkad/context-lift" rel="noopener noreferrer">Generated by contextlift</a>
  </footer>
</div>
<script>{_STEWARD_JS}</script>
</body>
</html>
"""
    target = pathlib.Path(out_path)
    atomic_write_text(target, doc, mode=0o600, encoding="utf-8")
    return target


# ---------------------------------------------------------------------------
# 4. Steward decision importer (decisions.json -> review.csv)
# ---------------------------------------------------------------------------

def _atomic_write_csv(
    path: pathlib.Path, columns: Sequence[str], rows: Sequence[dict[str, str]]
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".review-", suffix=".tmp", dir=str(path.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(columns))
            writer.writeheader()
            for row in rows:
                writer.writerow(csv_safe_row({c: row.get(c, "") for c in columns}))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def import_steward_decisions(
    sheet_path: str | pathlib.Path,
    decisions_path: str | pathlib.Path,
    *,
    out_path: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Import Business Steward `decisions.json` into `review.csv`.

    Mapping onto `review.py` schema so `review.finish()` and `review.harvest()`
    work unchanged:
    - `approve` -> `keep = "yes"`, `reason = "matches"`, `source = "reviewed"`
    - `wrong_definition` -> `keep = "no"`, `reason = "does_not_match"`,
      `comment = business_note`, `source = "reviewed"`
    - `not_a_question` -> `keep = "no"`, `reason = "not_a_question"`,
      `source = "reviewed"`
    - Records `human_verified_by` (adding the column if absent) and leaves
      `model_keep` / `model_reason` untouched so human-vs-model agreement can
      be measured honestly.
    - Escapes all written cells with `csv_safe_row` (including `gold_sql`,
      `comment`, and `human_verified_by`) to block spreadsheet formula injection.
    """
    sheet = pathlib.Path(sheet_path)
    decisions_file = pathlib.Path(decisions_path)
    payload = json.loads(decisions_file.read_text(encoding="utf-8"))
    schema_v1_plus = False
    if isinstance(payload, list):
        top_reviewer = ""
        items = payload
    elif isinstance(payload, dict):
        top_reviewer = str(payload.get(HUMAN_VERIFIED_COLUMN) or "").strip()
        raw_sv = payload.get("schema_version")
        if raw_sv is not None and str(raw_sv).strip() != "":
            try:
                schema_v1_plus = float(str(raw_sv).strip()) >= 1.0
            except ValueError:
                schema_v1_plus = True
        items = payload.get("decisions")
        if not isinstance(items, list):
            raise ValueError(f"{decisions_file}: missing 'decisions' list")
    else:
        raise ValueError(f"{decisions_file}: expected JSON object or list")

    with sheet.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        columns = list(reader.fieldnames or [])
        rows = [strip_csv_guard_row(dict(r)) for r in reader]

    by_id: dict[str, dict[str, str]] = {
        (row.get("id") or "").strip(): row for row in rows
    }

    for required in ("keep", "reason", COMMENT_COLUMN, "source", HUMAN_VERIFIED_COLUMN, "sql_sha256"):
        if required not in columns:
            columns.append(required)
    columns = ordered_columns(columns)

    updated = approved = wrong_def = not_q = neither = comments_added = 0
    unknown_ids: list[str] = []

    for entry in items:
        if not isinstance(entry, dict):
            raise ValueError("each decision entry must be a JSON object")
        cid = str(entry.get("id") or "").strip()
        decision = str(entry.get("decision") or "").strip().lower()
        note = str(entry.get("business_note") or "").strip()
        reviewer = str(entry.get(HUMAN_VERIFIED_COLUMN) or top_reviewer).strip()

        if decision not in VALID_STEWARD_DECISIONS:
            raise ValueError(
                f"candidate {cid!r}: invalid decision {decision!r}; "
                f"expected one of {sorted(VALID_STEWARD_DECISIONS)}"
            )
        if not reviewer:
            raise ValueError(
                f"candidate {cid!r}: missing human_verified_by reviewer name"
            )
        row = by_id.get(cid)
        if row is None:
            unknown_ids.append(cid)
            continue

        raw_sql = row.get("gold_sql") or ""
        current_hash = compute_sql_sha256(raw_sql)
        approved_hash = str(entry.get("sql_sha256") or "").strip().lower()
        if (schema_v1_plus or raw_sql.strip()) and not approved_hash:
            raise ValueError(
                f"candidate {cid!r}: missing sql_sha256 binding decision to gold_sql; "
                "export decisions from the steward HTML pack or supply sql_sha256"
            )
        if approved_hash:
            hash_matches = (
                approved_hash == current_hash
                or (len(approved_hash) == 12 and current_hash.startswith(approved_hash))
            )
            if not hash_matches:
                raise ValueError(
                    f"candidate {cid!r}: gold_sql changed since steward approval "
                    f"(approved sql_sha256={approved_hash[:16]}, current={current_hash[:16]}); "
                    "re-review required before importing decisions"
                )

        if decision == "approve":
            row["keep"] = "yes"
            row["reason"] = "matches"
            approved += 1
        elif decision == "wrong_definition":
            row["keep"] = "no"
            row["reason"] = "does_not_match"
            wrong_def += 1
        elif decision == "neither":
            row["keep"] = "no"
            row["reason"] = "neither"
            neither += 1
        else:
            row["keep"] = "no"
            row["reason"] = "not_a_question"
            not_q += 1

        if note:
            row[COMMENT_COLUMN] = note
            comments_added += 1
        prev_source = (row.get("source") or "").strip()
        if prev_source.lower().startswith("xray-fork"):
            row["source"] = f"xray-fork:{PERSON_SOURCE}"
        else:
            row["source"] = PERSON_SOURCE
        row[HUMAN_VERIFIED_COLUMN] = reviewer
        row["sql_sha256"] = current_hash if raw_sql.strip() else approved_hash
        updated += 1

    target = pathlib.Path(out_path) if out_path is not None else sheet
    _atomic_write_csv(target, columns, rows)

    return {
        "updated": updated,
        "approved": approved,
        "wrong_definition": wrong_def,
        "not_a_question": not_q,
        "neither": neither,
        "comments_added": comments_added,
        "unknown_ids": unknown_ids,
        "sheet_path": str(target),
    }


# ---------------------------------------------------------------------------
# 5. Review audit and deduplication helpers (ready for M5 review.py wiring)
# ---------------------------------------------------------------------------

def _norm_yes_no(value: Any) -> str:
    text = ("" if value is None else str(value)).strip().lower()
    if text in YES or text in ("accept", "approve", "approved"):
        return "yes"
    if text in NO or text in ("wrong_definition", "not_a_question", "neither"):
        return "no"
    return ""


def compute_human_model_agreement(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Compute human-vs-model agreement STRICTLY on rows reviewed by a human
    (`source == "reviewed"`), including 2x2 confusion counts, chance-corrected
    Cohen's kappa (with asymptotic SE and 95% CI), and Gwet's AC1.

    Untouched AI drafts (where `review --draft` copied `model_keep` into
    `keep` and set `source = "model-reviewed:<model>"`) are NEVER counted as
    human decisions. When 0 rows were human-reviewed, returns
    `human_reviewed = 0`, `compared = 0`, and `rate = None` rather than
    fabricating 100% agreement.
    """
    human_rows = [
        r for r in rows
        if _is_person_source(r.get("source"))
    ]
    untouched_drafts = sum(
        1 for r in rows
        if str(r.get("source") or "").strip().lower().startswith(MODEL_SOURCE_PREFIX)
    )
    compared: list[tuple[str, str]] = []
    for row in human_rows:
        human_dec = _norm_yes_no(row.get("keep"))
        model_raw = row.get("model_keep")
        if not (model_raw or "").strip():
            model_raw = row.get("model_decision")
        model_dec = _norm_yes_no(model_raw)
        if human_dec and model_dec:
            compared.append((human_dec, model_dec))

    n_comp = len(compared)
    both_kept = sum(1 for h, m in compared if h == "yes" and m == "yes")
    both_rejected = sum(1 for h, m in compared if h == "no" and m == "no")
    person_only_kept = sum(1 for h, m in compared if h == "yes" and m == "no")
    model_only_kept = sum(1 for h, m in compared if h == "no" and m == "yes")
    agreed = both_kept + both_rejected
    person_kept = both_kept + person_only_kept
    model_kept = both_kept + model_only_kept

    rate = (agreed / n_comp) if n_comp else None
    kappa: float | None = None
    kappa_se: float | None = None
    kappa_ci_low: float | None = None
    kappa_ci_high: float | None = None
    ac1: float | None = None

    if n_comp > 0 and rate is not None:
        p_o = rate
        p_h_yes = person_kept / n_comp
        p_m_yes = model_kept / n_comp
        p_e = p_h_yes * p_m_yes + (1.0 - p_h_yes) * (1.0 - p_m_yes)
        if p_e < 1.0 - 1e-12:
            kappa = (p_o - p_e) / (1.0 - p_e)
            # Asymptotic standard error for Cohen's kappa (Fleiss, Cohen & Everitt 1969)
            p11 = both_kept / n_comp
            p00 = both_rejected / n_comp
            p10 = person_only_kept / n_comp
            p01 = model_only_kept / n_comp
            r1 = p_h_yes
            r0 = 1.0 - r1
            c1 = p_m_yes
            c0 = 1.0 - c1
            one_minus_pe = 1.0 - p_e
            term_diag = (
                p11 * (one_minus_pe - (r1 + c1) * (1.0 - p_o)) ** 2
                + p00 * (one_minus_pe - (r0 + c0) * (1.0 - p_o)) ** 2
            )
            term_off = (1.0 - p_o) ** 2 * (
                p10 * (c1 + r0) ** 2 + p01 * (c0 + r1) ** 2
            )
            term_sub = (p_o * p_e - 2.0 * p_e + p_o) ** 2
            var_k = max(0.0, term_diag + term_off - term_sub) / (n_comp * (one_minus_pe ** 4))
            kappa_se = math.sqrt(var_k)
            z = z_for_confidence(0.95)
            kappa_ci_low = max(-1.0, kappa - z * kappa_se)
            kappa_ci_high = min(1.0, kappa + z * kappa_se)
        # Gwet's AC1 (resistant to the prevalence paradox when marginals are skewed)
        pi_yes = 0.5 * (p_h_yes + p_m_yes)
        pe_ac1 = 2.0 * pi_yes * (1.0 - pi_yes)
        if pe_ac1 < 1.0 - 1e-12:
            ac1 = (p_o - pe_ac1) / (1.0 - pe_ac1)

    return {
        "human_reviewed": len(human_rows),
        "untouched_model_drafts": untouched_drafts,
        "compared": n_comp,
        "agreed": agreed,
        "disagreed": n_comp - agreed,
        "rate": rate,
        "person_kept": person_kept,
        "model_kept": model_kept,
        "both_kept": both_kept,
        "both_rejected": both_rejected,
        "person_only_kept": person_only_kept,
        "model_only_kept": model_only_kept,
        "cohen_kappa": round(kappa, 4) if kappa is not None else None,
        "cohen_kappa_se": round(kappa_se, 4) if kappa_se is not None else None,
        "cohen_kappa_ci": (
            [round(kappa_ci_low, 4), round(kappa_ci_high, 4)]
            if kappa_ci_low is not None and kappa_ci_high is not None
            else None
        ),
        "gwet_ac1": round(ac1, 4) if ac1 is not None else None,
    }


def _gate_status_is_clean(raw_status: Any) -> bool:
    status = ("" if raw_status is None else str(raw_status)).strip()
    if not status:
        return True
    low = status.lower()
    return low in ("ok", "pass", "passed", "clean") or low.startswith("ok (")


def parse_gate_pass_funnel(
    text_or_counts: Sequence[dict[str, Any]] | dict[str, Any] | str,
) -> dict[str, Any]:
    """Compute or parse the candidate gate-pass funnel accurately.

    Fixes `review._funnel` (review.py:570) where:
    - `gate_status` values like `"ok (warning)"`, `" OK "`, or `""` were not
      counted as clean and leaked into `defects`.
    - multi-defect rows (`"DEFECT_A+DEFECT_B"`) inflated defect counts above
      the candidate total without separating `failed` row counts from per-defect
      occurrences.
    """
    if isinstance(text_or_counts, str):
        text = text_or_counts.strip()
        # Support summary lines like "25 candidates, 18 passed the gate, defects: ..."
        m = re.search(
            r"(\d+)\s+candidates?\s*,\s*(\d+)\s+passed(?:\s+the\s+gate)?",
            text,
            re.I,
        )
        if m:
            total = int(m.group(1))
            clean = int(m.group(2))
            defects: dict[str, int] = {}
            m_def = re.search(r"defects:\s*([^\n]+)", text, re.I)
            if m_def and m_def.group(1).strip().lower() != "none":
                for pair in re.finditer(r"([A-Za-z_][\w\-]*)\s+(\d+)", m_def.group(1)):
                    defects[pair.group(1)] = int(pair.group(2))
            failed = max(0, total - clean)
            return {
                "candidates": total,
                "clean": clean,
                "failed": failed,
                "pass_rate": (clean / total) if total else 0.0,
                "defects": defects,
            }
        # Otherwise treat non-empty lines as individual gate_status entries
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        rows = [{"gate_status": line} for line in lines]
        return parse_gate_pass_funnel(rows)

    if isinstance(text_or_counts, dict):
        total = int(text_or_counts.get("candidates", 0))
        clean = int(text_or_counts.get("clean", 0))
        failed = int(text_or_counts.get("failed", max(0, total - clean)))
        defects_raw = dict(text_or_counts.get("defects") or {})
        defects_clean = {
            k: int(v) for k, v in defects_raw.items() if not _gate_status_is_clean(k)
        }
        return {
            "candidates": total,
            "clean": clean,
            "failed": failed,
            "pass_rate": (clean / total) if total else 0.0,
            "defects": defects_clean,
        }

    # Sequence of candidate row dicts
    rows_list = list(text_or_counts)
    clean_rows = 0
    failed_rows = 0
    defect_counts: Counter[str] = Counter()
    tables: Counter[str] = Counter()
    for row in rows_list:
        raw_status = (row.get("gate_status") or "").strip()
        if _gate_status_is_clean(raw_status):
            clean_rows += 1
        else:
            failed_rows += 1
            for part in raw_status.split("+"):
                token = part.strip()
                if token and not _gate_status_is_clean(token):
                    defect_counts[token] += 1
        tables[(row.get("table") or "(unknown table)").strip() or "(unknown table)"] += 1
    total = len(rows_list)
    return {
        "candidates": total,
        "clean": clean_rows,
        "failed": failed_rows,
        "pass_rate": (clean_rows / total) if total else 0.0,
        "defects": dict(defect_counts),
        "tables": len(tables),
        "largest": tables.most_common(3),
    }


# Distinguishing analytical, financial, cohort, and granularity qualifiers.
# If two questions differ on any of these tokens (or on numeric/period tokens),
# they ask different business questions and must NEVER be merged as duplicates.
DISTINGUISHING_QUALIFIERS = frozenset({
    # Financial & accounting definitions
    "net", "gross", "revenue", "margin", "profit", "cost", "costs", "spend",
    "expense", "expenses", "ebitda", "arr", "mrr", "gmv", "aov", "ltv", "cac",
    "bookings", "billings", "refund", "refunds", "discount", "discounts",
    "tax", "pretax", "posttax", "realized", "unrealized", "billed", "unbilled",
    "invoiced", "collected", "deferred", "recognized", "budget", "actual",
    "actuals", "forecast", "variance", "profitability", "markup",
    # Lifecycle, cohort, and order status
    "active", "inactive", "churned", "churn", "retained", "retention",
    "new", "returning", "existing", "lost", "won", "open", "closed",
    "pending", "completed", "complete", "cancelled", "canceled", "shipped",
    "delivered", "returned", "trial", "paid", "unpaid", "free", "freemium",
    "enterprise", "smb", "consumer", "b2b", "b2c",
    # Cadence and time horizon
    "daily", "weekly", "monthly", "quarterly", "annual", "annually", "yearly",
    "ytd", "mtd", "qtd", "wtd", "mom", "qoq", "yoy", "wow",
    "day", "days", "week", "weeks", "month", "months", "quarter", "quarters",
    "year", "years", "current", "previous", "prior", "last", "next",
    "trailing", "rolling", "cumulative", "fiscal", "calendar",
    # Named months and weekdays
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
    "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    # Aggregation, rate vs count, direction, and scope
    "count", "rate", "rates", "ratio", "share", "percent", "percentage",
    "average", "avg", "mean", "median", "min", "minimum", "max", "maximum",
    "distinct", "unique", "first", "top", "bottom", "highest", "lowest",
    "most", "least", "before", "after", "inbound", "outbound",
    "domestic", "international", "billing", "shipping", "direct", "indirect",
    "organic", "non", "without", "excluding", "except", "including",
})

_NUMERIC_OR_PERIOD_TOKEN = re.compile(
    r"^(?:\d+|q[1-4]|fy\d{2,4}|h[12]|p\d{2})$", re.I
)


_FILLER_STOPWORDS = frozenset({
    "a", "an", "the", "of", "for", "in", "each", "by", "per", "to", "on",
    "at", "is", "are", "was", "were", "be", "what", "which", "there",
    "do", "does", "did", "we", "our", "me", "us", "show", "get", "give",
    "list", "find",
})


def _normalize_question_text(text: str) -> str:
    kept = "".join(c if c.isalnum() or c.isspace() else " " for c in (text or "").lower())
    return " ".join(kept.split())


def questions_are_near_duplicates(
    q1: str, q2: str, ratio: float = NEAR_DUPLICATE_RATIO
) -> bool:
    """True when `q1` and `q2` ask the same question (formatting/minor wording
    variants), while refusing to merge questions that differ on distinguishing
    business qualifiers (e.g., Net vs Gross, Active vs Churned, Monthly vs
    Annual, New vs Returning, Revenue vs Margin, Count vs Rate) or numeric /
    period literals (e.g., Q1 vs Q2, 2024 vs 2025, top 5 vs top 10).
    """
    left = _normalize_question_text(q1)
    right = _normalize_question_text(q2)
    if not left or not right:
        return False
    if left == right:
        return True

    toks_left = set(left.split())
    toks_right = set(right.split())
    diff_toks = toks_left ^ toks_right
    for tok in diff_toks:
        if tok in DISTINGUISHING_QUALIFIERS or _NUMERIC_OR_PERIOD_TOKEN.match(tok):
            return False

    # If the only differences are phrasing stopwords (e.g., "in each" vs "by"),
    # the two questions share identical business content tokens.
    content_left = [t for t in left.split() if t not in _FILLER_STOPWORDS]
    content_right = [t for t in right.split() if t not in _FILLER_STOPWORDS]
    if content_left and content_left == content_right:
        return True

    shorter, longer = sorted((len(left), len(right)))
    if not longer or shorter / longer < ratio:
        return False
    return difflib.SequenceMatcher(None, left, right).ratio() >= ratio
