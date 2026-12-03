# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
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
from decimal import Decimal
import csv
import difflib
import hashlib
import html
import json
import os
import pathlib
import re
import tempfile
from typing import Any, Iterable, Sequence

from .csv_safe import csv_safe_row, strip_csv_guard_row
from .review import (
    COMMENT_COLUMN,
    GATE_SOURCE,
    MODEL_COLUMNS,
    MODEL_SOURCE_PREFIX,
    NEAR_DUPLICATE_RATIO,
    NO,
    PERSON_SOURCE,
    YES,
    ordered_columns,
)

SCHEMA_VERSION = "1"
HUMAN_VERIFIED_COLUMN = "human_verified_by"
VALID_STEWARD_DECISIONS = frozenset({"approve", "wrong_definition", "not_a_question"})

# Exact CSP allowing self-contained offline styling and decision export while
# blocking all network, external script, image, font, and frame egress.
STEWARD_HTML_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline';"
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
        }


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


def _describe_metric_expr(expr: str) -> str:
    alias = ""
    m_alias = _ALIAS_TAIL.search(expr)
    core = expr
    if m_alias:
        alias = m_alias.group(1)
        core = expr[: m_alias.start()].strip()

    ratio = _extract_ratio_parts(core)
    if ratio:
        num, den, is_pct = ratio
        desc = f"Ratio of {num} to {den}"
        if is_pct and alias:
            return f"{desc} (percentage, as {alias})"
        if is_pct:
            return f"{desc} (percentage)"
        return f"{desc} (as {alias})" if alias else desc

    agg = _find_first_agg(core)
    if agg:
        label, inner = agg
        if inner == "*":
            desc = "Count of rows" if label == "Count" else f"{label} of rows"
        else:
            desc = f"{label} of {inner}"
        return f"{desc} (as {alias})" if alias else desc

    cleaned = _strip_table_alias(core)
    return f"{cleaned} (as {alias})" if alias and alias.lower() != cleaned.lower() else cleaned


def _classify_predicate(pred: str) -> tuple[str, str]:
    """Return ('exclusion' | 'inclusion', plain_english_text) for one predicate."""
    text = " ".join(pred.strip().split())
    # Unwrap balanced outer parens
    while text.startswith("(") and text.endswith(")"):
        depth = 0
        balanced = True
        for i, ch in enumerate(text):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and i < len(text) - 1:
                    balanced = False
                    break
        if balanced and depth == 0:
            text = text[1:-1].strip()
        else:
            break

    # Explicit exclusions first
    m = re.match(r"^(.+?)\s+NOT\s+IN\s*\((.+)\)$", text, re.I)
    if m:
        col = _strip_table_alias(m.group(1))
        vals = _clean_ident(m.group(2))
        return "exclusion", f"excludes {col} in ({vals})"

    m = re.match(r"^(.+?)\s*(?:!=|<>)\s*(.+)$", text)
    if m:
        col = _strip_table_alias(m.group(1))
        val = _clean_ident(m.group(2))
        return "exclusion", f"excludes {col} = {val}"

    m = re.match(r"^(.+?)\s+NOT\s+I?LIKE\s+(.+)$", text, re.I)
    if m:
        col = _strip_table_alias(m.group(1))
        val = _clean_ident(m.group(2))
        return "exclusion", f"excludes {col} matching {val}"

    m = re.match(r"^(.+?)\s+IS\s+NOT\s+NULL$", text, re.I)
    if m:
        col = _strip_table_alias(m.group(1))
        return "exclusion", f"excludes missing {col} (IS NOT NULL)"

    m = re.match(r"^NOT\s+(.+)$", text, re.I)
    if m:
        return "exclusion", f"excludes {_clean_ident(m.group(1))}"

    # Inclusions
    m = re.match(r"^(.+?)\s+IN\s*\((.+)\)$", text, re.I)
    if m:
        col = _strip_table_alias(m.group(1))
        vals = _clean_ident(m.group(2))
        return "inclusion", f"{col} in ({vals})"

    m = re.match(r"^(.+?)\s+BETWEEN\s+(.+?)\s+AND\s+(.+)$", text, re.I)
    if m:
        col = _strip_table_alias(m.group(1))
        return "inclusion", f"{col} between {_clean_ident(m.group(2))} and {_clean_ident(m.group(3))}"

    m = re.match(r"^(.+?)\s+IS\s+NULL$", text, re.I)
    if m:
        col = _strip_table_alias(m.group(1))
        return "inclusion", f"{col} is missing (IS NULL)"

    m = re.match(r"^(.+?)\s*(>=|<=|>|<|=)\s*(.+)$", text)
    if m:
        col = _strip_table_alias(m.group(1))
        op = m.group(2)
        val = _clean_ident(m.group(3))
        op_words = {
            "=": "equals",
            ">=": "at least",
            "<=": "at most",
            ">": "greater than",
            "<": "before / less than",
        }
        return "inclusion", f"{col} {op_words[op]} {val}"

    return "inclusion", _clean_ident(text)


def _expr_is_agg_or_ratio(item: str) -> bool:
    core = _ALIAS_TAIL.sub("", item).strip()
    return bool(_extract_ratio_parts(core) or _find_first_agg(core))


def _collect_predicates(
    clause_map: dict[str, str],
    inclusions: list[str],
    exclusions: list[str],
) -> None:
    for clause_name in ("WHERE", "HAVING"):
        body = clause_map.get(clause_name, "")
        if not body:
            continue
        for pred in _split_top_level_and(body):
            kind, desc = _classify_predicate(pred)
            if clause_name == "HAVING":
                desc = f"group filter: {desc}"
            if kind == "exclusion":
                if desc not in exclusions:
                    exclusions.append(desc)
            else:
                if desc not in inclusions:
                    inclusions.append(desc)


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

    # Extract CTE bodies so tables, WHERE/HAVING filters, GROUP BY grain, and
    # aggregated CTE expressions are preserved instead of lost behind the outer SELECT.
    cte_bodies = _extract_cte_bodies(clean_sql)
    ctes = {name.lower() for name, _ in cte_bodies} | {
        m.group(1).lower() for m in _CTE_HEAD.finditer(clean_sql)
    }

    # Sources (real tables, excluding CTE aliases)
    sources: list[str] = []
    for m in _TABLE_REF.finditer(clean_sql):
        raw = m.group(1).strip("`\"'[]")
        parts = [p.strip("`\"'[]") for p in raw.split(".")]
        key = ".".join(parts[-2:]) if len(parts) >= 2 else parts[-1]
        if not key or key.lower() in ctes:
            continue
        if key not in sources:
            sources.append(key)

    cte_clauses_list: list[tuple[str, dict[str, str]]] = [
        (name, _extract_clauses(body)) for name, body in cte_bodies
    ]
    cte_agg_by_alias: dict[str, str] = {}
    cte_has_agg = False
    for _cte_name, cte_clauses in cte_clauses_list:
        cte_select = cte_clauses.get("SELECT", "")
        cte_select = re.sub(r"^DISTINCT\s+", "", cte_select, count=1, flags=re.I)
        for c_item in (_split_top_level(cte_select, ",") if cte_select else []):
            if _expr_is_agg_or_ratio(c_item):
                cte_has_agg = True
                m_alias = _ALIAS_TAIL.search(c_item)
                if m_alias:
                    cte_agg_by_alias[m_alias.group(1).lower()] = c_item

    clauses = _extract_clauses(clean_sql)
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

    group_items = (
        [_strip_table_alias(g) for g in _split_top_level(clauses["GROUP BY"], ",")]
        if clauses.get("GROUP BY") else []
    )
    outer_has_direct_agg = any(_expr_is_agg_or_ratio(item) for item in select_items)
    # Inherit GROUP BY grain from the last aggregating CTE when outer SELECT
    # projects/orders CTE output without its own GROUP BY or new aggregation.
    if not group_items and not outer_has_direct_agg:
        for _cte_name, cte_clauses in reversed(cte_clauses_list):
            if cte_clauses.get("GROUP BY"):
                group_items = [
                    _strip_table_alias(g)
                    for g in _split_top_level(cte_clauses["GROUP BY"], ",")
                ]
                break
    group_lower = {g.lower() for g in group_items}

    metrics: list[str] = []
    has_agg = False
    for item in select_items:
        is_agg = _expr_is_agg_or_ratio(item)
        if is_agg:
            has_agg = True
            metrics.append(_describe_metric_expr(item))
        else:
            bare = _strip_table_alias(_ALIAS_TAIL.sub("", item).strip())
            cte_expr = cte_agg_by_alias.get(bare.lower())
            if cte_expr is not None:
                has_agg = True
                m_outer_alias = _ALIAS_TAIL.search(item)
                if m_outer_alias:
                    resolved = _ALIAS_TAIL.sub("", cte_expr).strip() + f" AS {m_outer_alias.group(1)}"
                else:
                    resolved = cte_expr
                metrics.append(_describe_metric_expr(resolved))
            elif bare.lower() not in group_lower:
                metrics.append(_describe_metric_expr(item))
    if not metrics and select_items:
        metrics = [_describe_metric_expr(item) for item in select_items]
    if distinct_prefix and metrics:
        metrics[0] = f"Distinct {metrics[0]}"

    inclusions: list[str] = []
    exclusions: list[str] = []
    for _cte_name, cte_clauses in cte_clauses_list:
        _collect_predicates(cte_clauses, inclusions, exclusions)
    _collect_predicates(clauses, inclusions, exclusions)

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
                col = _strip_table_alias(item[: m_dir.start()].strip())
                direction = "highest first" if m_dir.group(1).upper() == "DESC" else "lowest first"
                ordering.append(f"{col} ({direction})")
            else:
                ordering.append(f"{_strip_table_alias(item)} (lowest first)")

    limit: int | None = None
    if clauses.get("LIMIT"):
        m_lim = re.match(r"(\d+)", clauses["LIMIT"].strip())
        if m_lim:
            limit = int(m_lim.group(1))

    # Build a single plain-English summary sentence
    metric_phrase = ", ".join(metrics[:3]) if metrics else "selected columns"
    if len(metrics) > 3:
        metric_phrase += f" (+{len(metrics) - 3} more)"
    parts = [f"Computes {metric_phrase}"]
    if sources:
        parts.append(f"from {', '.join(sources[:4])}")
    if group_items:
        parts.append(f"grouped by {', '.join(group_items[:4])}")
    if inclusions:
        parts.append(f"filtered to {'; '.join(inclusions[:3])}")
    if exclusions:
        parts.append(f"with {'; '.join(exclusions[:3])}")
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


def _mask_cell_value(col_name: str, value: Any) -> str:
    if value is None:
        return "NULL"
    col_tag = _column_is_pii(col_name)
    if col_tag is not None:
        return col_tag
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (float, Decimal)):
        return str(value)
    if isinstance(value, int):
        if abs(value) >= 10**9:
            return "[REDACTED_ID]"
        return str(value)
    text = str(value)
    stripped = text.strip()
    if _ISO_DATE_RE.match(stripped) or _DECIMAL_STR_RE.match(stripped):
        return stripped
    masked = _EMAIL_RE.sub("[REDACTED_EMAIL]", text)
    masked = _UUID_RE.sub("[REDACTED_ID]", masked)
    masked = _SSN_RE.sub("[REDACTED_SSN]", masked)
    masked = _CARD_LIKE_RE.sub("[REDACTED_ID]", masked)
    masked = _PHONE_RE.sub("[REDACTED_PHONE]", masked)
    masked = _LONG_DIGITS_RE.sub("[REDACTED_ID]", masked)
    if len(masked) > MAX_CELL_CHARS:
        masked = masked[: MAX_CELL_CHARS - 3] + "..."
    return masked


def mask_preview_rows(
    rows: Sequence[dict[str, Any]], max_rows: int = 5
) -> list[dict[str, str]]:
    """Truncate result rows to at most `max_rows` (default 5) and mask PII."""
    if max_rows < 0:
        raise ValueError(f"max_rows must be >= 0, got {max_rows}")
    out: list[dict[str, str]] = []
    for row in list(rows)[:max_rows]:
        out.append({str(col): _mask_cell_value(str(col), val) for col, val in row.items()})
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


def row_domains(row: dict[str, Any]) -> tuple[str, ...]:
    """Extract normalized domain/tag labels from candidate metadata columns."""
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


def _human_signoff_info(row: dict[str, str]) -> tuple[str, str, str]:
    """Return (label, status_class, preselected_decision) for genuine human
    sign-off ONLY (never populated from model-reviewed drafts)."""
    source = (row.get("source") or "").strip()
    verifier = (row.get(HUMAN_VERIFIED_COLUMN) or "").strip()
    if source != PERSON_SOURCE:
        return "Human sign-off: pending", "human-pending", ""
    keep = (row.get("keep") or "").strip().lower()
    reason = (row.get("reason") or "").strip().lower()
    if keep in YES:
        decision = "approve"
    elif keep in NO:
        decision = "not_a_question" if reason == "not_a_question" else "wrong_definition"
    else:
        decision = ""
    who = f" by {verifier}" if verifier else ""
    return f"Human sign-off: verified{who}", "human-verified", decision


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

    contract_rows = [
        ("Metrics", ", ".join(contract.metrics) or "none detected"),
        ("Sources", ", ".join(contract.sources) or (table or "not specified")),
        ("Grain", ", ".join(contract.grain) or "not specified"),
        ("Inclusions", "; ".join(contract.inclusions) or "none"),
        ("Exclusions", "; ".join(contract.exclusions) or "none"),
    ]
    if contract.ordering:
        contract_rows.append(("Ordering", ", ".join(contract.ordering)))
    if contract.limit is not None:
        contract_rows.append(("Limit", f"top {contract.limit} row(s)"))
    if contract.notes:
        contract_rows.append(("SQL notes", "; ".join(contract.notes)))

    dl_items = "".join(
        f"<div class=\"kv\"><dt>{_e(k)}</dt><dd>{_e(v)}</dd></div>"
        for k, v in contract_rows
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
    note_req_cls = " note-required" if preselected == "wrong_definition" else ""

    return (
        f"<article class=\"card{note_req_cls}\" data-candidate-id=\"{_e(cid)}\"{domain_attr}>\n"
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
  --verified-bg: #dcfce7;
  --verified-ink: #166534;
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
.human-verified { background: var(--verified-bg); color: var(--verified-ink); }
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

  function syncCardValidation(card, showMissingError) {
    var dec = selectedDecision(card);
    var noteEl = card.querySelector('.business-note');
    var errEl = card.querySelector('.note-error');
    var noteVal = (noteEl && noteEl.value || '').trim();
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
      note: (noteEl && noteEl.value) || ''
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
        note: (noteEl && noteEl.value) || ''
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
      var entry = items[cid];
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
      decisions.push({
        id: cid,
        decision: dec,
        business_note: noteVal,
        human_verified_by: reviewer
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
    reviewerInput.addEventListener('input', saveDraft);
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
) -> pathlib.Path:
    """Render a self-contained offline HTML review pack for Business Stewards.

    - Zero external servers, CDNs, fonts, or network requests.
    - Strict CSP and complete HTML escaping on all dynamic strings.
    - SQL is collapsed inside `<details><summary>View SQL</summary>` by default.
    - AI pre-checks are displayed separately from `human_verified_by` sign-off.
    - Supports optional `--domain` pre-filtering and client-side domain filter UI.
    """
    rows = _load_candidates(candidates)
    active_domain = (domain or "").strip() or None
    if active_domain:
        # When candidate rows carry domain/tag metadata, pre-filter cleanly to the active domain.
        has_domain_meta = any(row_domains(r) for r in rows)
        wanted = active_domain.lower()
        if has_domain_meta:
            rows = [
                r for r in rows
                if any(d.lower() == wanted for d in row_domains(r))
            ]
        else:
            def _table_prefix_match(row: dict[str, str]) -> bool:
                parts = [
                    p.strip("`\"'[]").lower()
                    for p in (row.get("table") or "").split(".")
                    if p.strip()
                ]
                return wanted in parts[:-1] or (len(parts) == 1 and parts[0] == wanted)

            prefix_matched = [r for r in rows if _table_prefix_match(r)]
            if prefix_matched:
                rows = prefix_matched

    previews = previews or {}
    cards_html = "\n".join(
        _render_card(idx, row, previews.get((row.get("id") or "").strip()))
        for idx, row in enumerate(rows)
    )
    if not cards_html:
        cards_html = "<div class=\"card\"><p>No candidate questions to review.</p></div>"

    # Build client-side domain filter options whenever candidate domain metadata exists.
    domain_counts: Counter[str] = Counter()
    domain_display: dict[str, str] = {}
    for row in rows:
        for d in row_domains(row):
            key = d.lower()
            domain_counts[key] += 1
            domain_display.setdefault(key, d)
    domain_filter_html = ""
    if domain_display:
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

    active_domain_badge = (
        f"<span class=\"pill pill-domain-active\" data-active-domain=\"{_e(active_domain)}\">"
        f"Domain: {_e(active_domain)}</span>"
        if active_domain else ""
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
    <div class="toolbar">
      <label for="human-verified-by">
        <span>Reviewed by (human_verified_by)</span>
        <input id="human-verified-by" name="human_verified_by" type="text" placeholder="Your name or email handle">
      </label>
      {domain_filter_html}
      <button id="export-decisions" class="export-btn" type="button">Export decisions.json</button>
      <button id="clear-draft" class="secondary-btn" type="button">Clear saved draft</button>
      <div id="progress-count" class="progress">0 of {len(rows)} decided</div>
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
</div>
<script>{_STEWARD_JS}</script>
</body>
</html>
"""
    target = pathlib.Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(doc, encoding="utf-8")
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
    if isinstance(payload, list):
        top_reviewer = ""
        items = payload
    elif isinstance(payload, dict):
        top_reviewer = str(payload.get(HUMAN_VERIFIED_COLUMN) or "").strip()
        items = payload.get("decisions")
        if not isinstance(items, list):
            raise ValueError(f"{decisions_file}: missing 'decisions' list")
    else:
        raise ValueError(f"{decisions_file}: expected JSON object or list")

    with sheet.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        columns = list(reader.fieldnames or [])
        rows = [strip_csv_guard_row(dict(r)) for r in reader]

    by_id: dict[str, dict[str, str]] = {
        (row.get("id") or "").strip(): row for row in rows
    }

    for required in ("keep", "reason", COMMENT_COLUMN, "source", HUMAN_VERIFIED_COLUMN):
        if required not in columns:
            columns.append(required)
    columns = ordered_columns(columns)

    updated = approved = wrong_def = not_q = comments_added = 0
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

        if decision == "approve":
            row["keep"] = "yes"
            row["reason"] = "matches"
            approved += 1
        elif decision == "wrong_definition":
            row["keep"] = "no"
            row["reason"] = "does_not_match"
            wrong_def += 1
        else:
            row["keep"] = "no"
            row["reason"] = "not_a_question"
            not_q += 1

        if note:
            row[COMMENT_COLUMN] = note
            comments_added += 1
        row["source"] = PERSON_SOURCE
        row[HUMAN_VERIFIED_COLUMN] = reviewer
        updated += 1

    target = pathlib.Path(out_path) if out_path is not None else sheet
    _atomic_write_csv(target, columns, rows)

    return {
        "updated": updated,
        "approved": approved,
        "wrong_definition": wrong_def,
        "not_a_question": not_q,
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
    if text in NO or text in ("wrong_definition", "not_a_question"):
        return "no"
    return ""


def compute_human_model_agreement(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Compute human-vs-model agreement STRICTLY on rows reviewed by a human
    (`source == "reviewed"`).

    Untouched AI drafts (where `review --draft` copied `model_keep` into
    `keep` and set `source = "model-reviewed:<model>"`) are NEVER counted as
    human decisions. When 0 rows were human-reviewed, returns
    `human_reviewed = 0`, `compared = 0`, and `rate = None` rather than
    fabricating 100% agreement.
    """
    human_rows = [
        r for r in rows
        if str(r.get("source") or "").strip().lower() == PERSON_SOURCE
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

    agreed = sum(1 for h, m in compared if h == m)
    n_comp = len(compared)
    return {
        "human_reviewed": len(human_rows),
        "untouched_model_drafts": untouched_drafts,
        "compared": n_comp,
        "agreed": agreed,
        "disagreed": n_comp - agreed,
        "rate": (agreed / n_comp) if n_comp else None,
        "person_kept": sum(1 for h, _ in compared if h == "yes"),
        "model_kept": sum(1 for _, m in compared if m == "yes"),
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
