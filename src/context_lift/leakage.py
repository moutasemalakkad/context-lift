# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Check that the context you added does not contain the answers you score on.

The whole enrichment loop is "add business context, re-measure". If the context
handed to the agent contains the eval questions or their SQL, the re-measure is
testing memory, not understanding, and the lift is fake. This is easy to do by
accident: verified queries, example SQL and golden queries are all things teams
put in a context bundle, and they are also the obvious source of gold answers.

The failure is silent. A leaked eval set makes every number go up, which looks
exactly like success.

Two tools here:

  check_leakage  does the context bundle contain any gold question or gold SQL?
  split_golds    a deterministic train/holdout split, so curation and scoring
                 use different questions in the first place

Prevention beats detection: split first, and only curate against the train
half. check_leakage catches what slips through anyway: a verified query pasted
in later, an aliased or reordered template twin, or a paraphrased question.
"""
from __future__ import annotations

import hashlib
import json
import math
import pathlib
import re
from dataclasses import dataclass
from typing import Any

# Literals and whitespace differ between a stored query and a pasted one, so
# they are masked before comparison.
_STRING_LITERAL = re.compile(r"(?<![A-Za-z0-9_])(?:rb|br|r|b)?'(?:\\.|''|[^'\\])*'", re.IGNORECASE)
_BQ_DQUOTE_PREFIXED_LITERAL = re.compile(
    r'(?<![A-Za-z0-9_])(?:rb|br|r|b)"(?:\\.|""|[^"\\])*"', re.IGNORECASE
)
_BQ_DQUOTE_VALUE_LITERAL = re.compile(
    r'(\b(?:like|ilike|rlike|regexp|between|then|else|when)\s+|(?:<>|!=|<=|>=|[=<>]|\|\|)\s*)'
    r'"(?:\\.|""|[^"\\])*"',
    re.IGNORECASE,
)
_NUMBER_LITERAL = re.compile(r"\b\d+(?:\.\d+)?\b")
_WHITESPACE = re.compile(r"\s+")
_PUNCTUATION = re.compile(r"[^\w\s]")
_SIMPLE_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")

# Below this many words, a "question" is too generic to be evidence of leakage
# ("total sales" will appear in any context bundle about sales).
_MIN_QUESTION_WORDS = 5
_MIN_CONTENT_TOKENS = 4

# SQL keywords that cannot serve as table or column aliases.
_SQL_CLAUSE_KEYWORDS = frozenset({
    "select", "distinct", "all", "from", "where", "join", "inner", "left",
    "right", "full", "outer", "cross", "natural", "on", "using", "group",
    "order", "by", "having", "limit", "offset", "union", "intersect", "except",
    "qualify", "window", "fetch", "for", "set", "values", "into", "as", "and",
    "or", "not", "in", "is", "null", "true", "false", "between", "like",
    "ilike", "case", "when", "then", "else", "end", "asc", "desc", "nulls",
    "first", "last", "with", "recursive", "over", "partition", "rows", "range",
    "exists", "any", "some", "cast",
})

# Stop words dropped when comparing questions by content-token similarity.
# Keep negations, quantifiers, and analytical operators (total, average, count,
# max, min, highest, lowest, rate, ratio, share) so distinct questions never
# collapse into false positives.
_QUESTION_STOP_WORDS = frozenset({
    "a", "an", "the", "of", "for", "in", "on", "at", "to", "with", "by",
    "from", "into", "over", "under", "during", "within", "across", "per",
    "each", "every", "all", "any", "some", "how", "many", "much", "what",
    "which", "who", "whom", "whose", "where", "when", "why", "is", "are",
    "was", "were", "be", "been", "being", "do", "does", "did", "have", "has",
    "had", "can", "could", "would", "should", "will", "may", "might", "shall",
    "show", "list", "give", "find", "get", "return", "compute", "calculate",
    "determine", "display", "report", "fetch", "pull", "tell", "me", "us",
    "our", "your", "their", "its", "this", "that", "these", "those", "and",
    "or", "as", "than", "then", "there", "here", "please", "query", "question",
    "faq", "q", "sql", "broken", "down", "grouped", "using", "based", "among",
    "across", "about", "does", "did", "been",
})

_QUESTION_SYNONYMS = {
    "sum": "total",
    "aggregate": "total",
    "overall": "total",
    "combined": "total",
    "avg": "average",
    "mean": "average",
    "amt": "amount",
    "rev": "revenue",
    "qty": "quantity",
    "cust": "customer",
    "dept": "department",
    "pct": "percent",
    "percentage": "percent",
    "num": "count",
    "number": "count",
    "cnt": "count",
    "yr": "year",
    "mo": "month",
    "qtr": "quarter",
    "geo": "region",
    "area": "region",
    "territory": "region",
    "prod": "product",
    "cat": "category",
    "client": "customer",
    "buyer": "customer",
    "user": "customer",
    "canceled": "cancelled",
    "center": "centre",
}

# Conflicting analytical intent tokens: if two questions name disjoint
# non-empty sets of these operators (e.g. "total" vs "average", or "highest"
# vs "lowest"), they ask for different calculations rather than paraphrases.
_ANALYTICAL_OPERATORS = frozenset({
    "total", "average", "count", "max", "maximum", "min", "minimum", "median",
    "highest", "lowest", "top", "bottom", "most", "least", "first", "last",
    "rate", "ratio", "share", "percent", "distinct", "unique", "margin",
    "profit", "revenue", "cost", "growth", "rank",
})

# Token specification for structural SQL normalization.
_SQL_LEX = re.compile(
    r"""
    (?P<line_comment>--[^\n]*|\#(?![>=#-])[^\n]*)
    |(?P<block_comment>/\*[\s\S]*?\*/)
    |(?P<str>(?<![A-Za-z0-9_])(?:rb|br|r|b)?'(?:\\.|''|[^'\\])*')
    |(?P<backtick>`[^`]+`)
    |(?P<bq_dstr>(?<![A-Za-z0-9_])(?:rb|br|r|b)"(?:\\.|""|[^"\\])*")
    |(?P<dquote>"(?:\\.|""|[^"\\])*")
    |(?P<bracket>\[[^\]]+\])
    |(?P<number>\b\d+(?:\.\d+)?\b)
    |(?P<op><>|!=|<=|>=|\|\||[=<>+\-*/(),.;])
    |(?P<word>[A-Za-z_][A-Za-z0-9_$]*)
    |(?P<ws>\s+)
    |(?P<other>.)
    """,
    re.VERBOSE | re.IGNORECASE,
)

# Clause boundary keywords at top level of a SELECT query.
_CLAUSE_STARTERS = frozenset({
    "select", "from", "where", "group", "having", "order", "limit", "offset",
    "qualify", "window", "union", "intersect", "except", "fetch",
})

_DQUOTE_LITERAL_PREV_OPS = frozenset({"=", "<>", "<", "<=", ">", ">=", "||"})
_DQUOTE_LITERAL_PREV_WORDS = frozenset({
    "like", "ilike", "rlike", "regexp", "between", "then", "else", "when", "default",
})
_STRING_ARG_FUNCTIONS = frozenset({
    "coalesce", "ifnull", "nullif", "if", "concat", "replace",
    "regexp_contains", "regexp_extract", "regexp_replace", "split",
    "starts_with", "ends_with", "contains_substr", "parse_date",
    "parse_timestamp", "format_date", "format_timestamp", "strpos",
    "instr", "substr", "substring", "ltrim", "rtrim", "trim",
})


@dataclass(frozen=True)
class _Tok:
    kind: str  # "WORD", "STR", "NUM", "OP"
    val: str


def _tokenize_sql(sql: str) -> list[_Tok]:
    """Lex SQL into normalized tokens, stripping comments and identifier quotes.

    Handles ANSI/SQLite/DuckDB double-quoted identifiers (e.g. `FROM "s"."t"`)
    alongside BigQuery double-quoted string literals (e.g. `WHERE status = "Complete"`,
    `IN ("A", "B")`, `r"..."`, and backslash-escaped quotes).
    """
    raw_items: list[tuple[str, str]] = []
    for m in _SQL_LEX.finditer(sql or ""):
        kind = m.lastgroup or "other"
        if kind in ("ws", "line_comment", "block_comment"):
            continue
        raw_items.append((kind, m.group()))

    has_backticks = any(kind == "backtick" for kind, _ in raw_items)
    tokens: list[_Tok] = []
    # Track enclosing parenthesis context: ("in" | "func:<name>" | "other")
    paren_stack: list[str] = []
    in_between_depth: set[int] = set()

    for idx, (kind, raw) in enumerate(raw_items):
        prev = tokens[-1] if tokens else None
        nxt = raw_items[idx + 1] if idx + 1 < len(raw_items) else None
        depth = len(paren_stack)

        if kind in ("str", "bq_dstr"):
            tokens.append(_Tok("STR", "'?'"))
        elif kind == "number":
            tokens.append(_Tok("NUM", "?"))
        elif kind == "backtick":
            inner = raw[1:-1].strip()
            parts = [p.strip() for p in inner.split(".") if p.strip()]
            for p_idx, part in enumerate(parts):
                if p_idx > 0:
                    tokens.append(_Tok("OP", "."))
                tokens.append(_Tok("WORD", part.lower()))
        elif kind == "dquote":
            inner = raw[1:-1].replace('\\"', '"').replace('""', '"').strip()
            is_ident_pos = (
                (prev is not None and prev in (
                    _Tok("WORD", "as"),
                    _Tok("WORD", "from"),
                    _Tok("WORD", "join"),
                    _Tok("OP", "."),
                ))
                or (nxt is not None and nxt == ("op", "."))
            )
            enclosing = paren_stack[-1] if paren_stack else ""
            in_str_func = (
                enclosing.startswith("func:")
                and (
                    enclosing[5:] in _STRING_ARG_FUNCTIONS
                    or prev == _Tok("OP", ",")
                )
            )
            is_between_rhs = (
                prev == _Tok("WORD", "and") and depth in in_between_depth
            )
            is_bq_literal = (
                not is_ident_pos
                and (
                    has_backticks
                    or (prev is not None and prev.kind == "OP" and prev.val in _DQUOTE_LITERAL_PREV_OPS)
                    or (prev is not None and prev.kind == "WORD" and prev.val in _DQUOTE_LITERAL_PREV_WORDS)
                    or enclosing == "in"
                    or is_between_rhs
                    or in_str_func
                    or not inner
                    or not _SIMPLE_IDENT_RE.fullmatch(inner)
                )
            )
            if is_between_rhs:
                in_between_depth.discard(depth)
            if is_bq_literal:
                tokens.append(_Tok("STR", "'?'"))
            elif inner:
                tokens.append(_Tok("WORD", inner.lower()))
        elif kind == "bracket":
            inner = raw[1:-1].strip()
            if inner:
                tokens.append(_Tok("WORD", inner.lower()))
        elif kind == "op":
            val = "<>" if raw == "!=" else raw
            if val == "(":
                if prev == _Tok("WORD", "in"):
                    paren_stack.append("in")
                elif prev is not None and prev.kind == "WORD" and prev.val not in _SQL_CLAUSE_KEYWORDS:
                    paren_stack.append(f"func:{prev.val}")
                else:
                    paren_stack.append("other")
            elif val == ")" and paren_stack:
                in_between_depth.discard(len(paren_stack))
                paren_stack.pop()
            tokens.append(_Tok("OP", val))
        elif kind == "word":
            low = raw.lower()
            if low == "between":
                in_between_depth.add(depth)
            elif low in _CLAUSE_STARTERS:
                in_between_depth.discard(depth)
            elif low == "and" and depth in in_between_depth:
                # Consumed by next operand (literal or word)
                pass
            tokens.append(_Tok("WORD", low))
        else:
            tokens.append(_Tok("OP", raw.lower()))

    # Drop trailing semicolons.
    while tokens and tokens[-1] == _Tok("OP", ";"):
        tokens.pop()
    return tokens


def _find_matching_paren(tokens: list[_Tok], open_idx: int) -> int:
    depth = 0
    for idx in range(open_idx, len(tokens)):
        if tokens[idx] == _Tok("OP", "("):
            depth += 1
        elif tokens[idx] == _Tok("OP", ")"):
            depth -= 1
            if depth == 0:
                return idx
    return len(tokens) - 1


def _format_tokens(tokens: list[_Tok]) -> str:
    """Render token list with deterministic spacing."""
    out: list[str] = []
    prev: _Tok | None = None
    for tok in tokens:
        if prev is None:
            out.append(tok.val)
        elif tok.val in (",", ")", ".", ";") or prev.val in ("(", "."):
            out.append(tok.val)
        elif tok.val == "(" and prev.kind == "WORD" and prev.val not in (
            "in", "not", "and", "or", "where", "having", "on", "from", "join",
            "select", "distinct", "as", "when", "then", "else", "over",
            "case", "exists", "union", "intersect", "except",
        ):
            # Function call: sum(x), count(*)
            out.append(tok.val)
        else:
            out.append(" " + tok.val)
        prev = tok
    return "".join(out).strip()


def _collapse_in_lists(tokens: list[_Tok]) -> list[_Tok]:
    """Normalize literal `IN (...)` / `NOT IN (...)` lists to scalar equality.

    Single-value `col IN ('X')` matches `col = 'X'` and `col NOT IN ('X')`
    matches `col <> 'X'`. Multi-value literal lists collapse to the same
    canonical equality placeholder so `IN ('A')`, `IN ('A', 'B')`, and
    `= 'A'` are transitive template twins while `IN (SELECT ...)` subqueries
    stay untouched.
    """
    out: list[_Tok] = []
    i = 0
    n = len(tokens)
    while i < n:
        if (
            tokens[i] == _Tok("WORD", "in")
            and i + 1 < n
            and tokens[i + 1] == _Tok("OP", "(")
        ):
            close = _find_matching_paren(tokens, i + 1)
            inner = tokens[i + 2:close]
            if inner and all(
                t.kind in ("STR", "NUM") or t == _Tok("OP", ",")
                for t in inner
            ):
                literals = [t for t in inner if t.kind in ("STR", "NUM")]
                if literals:
                    placeholder = _Tok("STR", "'?'") if any(
                        t.kind == "STR" for t in literals
                    ) else _Tok("NUM", "?")
                    if out and out[-1] == _Tok("WORD", "not"):
                        out.pop()
                        out.extend([_Tok("OP", "<>"), placeholder])
                    else:
                        out.extend([_Tok("OP", "="), placeholder])
                    i = close + 1
                    continue
        out.append(tokens[i])
        i += 1
    return out


def _normalize_join_keywords(tokens: list[_Tok]) -> list[_Tok]:
    """Canonicalize redundant SQL join modifiers (INNER JOIN -> JOIN, etc.)."""
    out: list[_Tok] = []
    i = 0
    n = len(tokens)
    while i < n:
        if (
            tokens[i] == _Tok("WORD", "inner")
            and i + 1 < n
            and tokens[i + 1] == _Tok("WORD", "join")
        ):
            out.append(tokens[i + 1])
            i += 2
            continue
        if (
            tokens[i].kind == "WORD"
            and tokens[i].val in ("left", "right", "full")
            and i + 2 < n
            and tokens[i + 1] == _Tok("WORD", "outer")
            and tokens[i + 2] == _Tok("WORD", "join")
        ):
            out.extend([tokens[i], tokens[i + 2]])
            i += 3
            continue
        out.append(tokens[i])
        i += 1
    return out


def _split_top_level(tokens: list[_Tok], sep: _Tok) -> list[list[_Tok]]:
    parts: list[list[_Tok]] = []
    cur: list[_Tok] = []
    depth = 0
    for tok in tokens:
        if tok == _Tok("OP", "("):
            depth += 1
        elif tok == _Tok("OP", ")"):
            depth = max(0, depth - 1)
        if depth == 0 and tok == sep:
            parts.append(cur)
            cur = []
        else:
            cur.append(tok)
    parts.append(cur)
    return parts


def _split_top_level_and(tokens: list[_Tok]) -> list[list[_Tok]] | None:
    """Split top-level `AND` conjuncts if there is no top-level `OR`.

    Respects `BETWEEN x AND y` so the `AND` inside a BETWEEN range stays intact.
    Returns None when a top-level `OR` is present (not purely conjunctive).
    """
    depth = 0
    in_between = False
    for tok in tokens:
        if tok == _Tok("OP", "("):
            depth += 1
        elif tok == _Tok("OP", ")"):
            depth = max(0, depth - 1)
        elif depth == 0 and tok == _Tok("WORD", "or"):
            return None

    parts: list[list[_Tok]] = []
    cur: list[_Tok] = []
    depth = 0
    in_between = False
    for tok in tokens:
        if tok == _Tok("OP", "("):
            depth += 1
            cur.append(tok)
        elif tok == _Tok("OP", ")"):
            depth = max(0, depth - 1)
            cur.append(tok)
        elif depth == 0 and tok == _Tok("WORD", "between"):
            in_between = True
            cur.append(tok)
        elif depth == 0 and tok == _Tok("WORD", "and"):
            if in_between:
                in_between = False
                cur.append(tok)
            else:
                parts.append(cur)
                cur = []
        else:
            cur.append(tok)
    parts.append(cur)
    return parts


def _collapse_same_col_or_eq(tokens: list[_Tok]) -> list[_Tok] | None:
    """Fold `col = '?' OR col = '?' ...` into canonical `'?' = col`."""
    parts = _split_top_level(tokens, _Tok("WORD", "or"))
    if len(parts) < 2:
        return None
    canonical_key: str | None = None
    canonical_toks: list[_Tok] | None = None
    for part in parts:
        if not part:
            return None
        cp = _canonicalize_predicate(part)
        # Expect a simple equality comparison against a masked literal.
        depth = 0
        eq_indices: list[int] = []
        for idx, tok in enumerate(cp):
            if tok == _Tok("OP", "("):
                depth += 1
            elif tok == _Tok("OP", ")"):
                depth = max(0, depth - 1)
            elif depth == 0 and tok == _Tok("OP", "="):
                eq_indices.append(idx)
            elif depth == 0 and tok.kind == "WORD" and tok.val in ("and", "or", "case", "between"):
                return None
        if len(eq_indices) != 1:
            return None
        ci = eq_indices[0]
        lhs, rhs = cp[:ci], cp[ci + 1:]
        has_literal_side = (
            (len(lhs) == 1 and lhs[0].kind in ("STR", "NUM") and bool(rhs))
            or (len(rhs) == 1 and rhs[0].kind in ("STR", "NUM") and bool(lhs))
        )
        if not has_literal_side:
            return None
        rendered = _format_tokens(cp)
        if canonical_key is None:
            canonical_key = rendered
            canonical_toks = cp
        elif rendered != canonical_key:
            return None
    return canonical_toks


def _canonicalize_predicate(tokens: list[_Tok]) -> list[_Tok]:
    """Canonicalize a single predicate: unwrap outer parens, fold same-column
    OR equality chains, normalize symmetric `=` / `<>`, and orient `>` / `>=`
    as `<` / `<=`."""
    toks = list(tokens)
    while (
        len(toks) >= 2
        and toks[0] == _Tok("OP", "(")
        and _find_matching_paren(toks, 0) == len(toks) - 1
    ):
        toks = toks[1:-1]

    # Fold `col = 'A' OR col = 'B'` so it matches `col IN ('A', 'B')` / `col = 'A'`.
    if toks and any(t == _Tok("WORD", "or") for t in toks):
        folded = _collapse_same_col_or_eq(toks)
        if folded is not None:
            return folded

    # Recursively normalize nested AND inside parens if present.
    if toks and any(t == _Tok("WORD", "and") for t in toks):
        sub_parts = _split_top_level_and(toks)
        if sub_parts and len(sub_parts) > 1:
            norm_parts = [_canonicalize_predicate(p) for p in sub_parts if p]
            deduped: list[list[_Tok]] = []
            seen_keys: set[str] = set()
            for part in sorted(norm_parts, key=_format_tokens):
                key = _format_tokens(part)
                if key not in seen_keys:
                    seen_keys.add(key)
                    deduped.append(part)
            rebuilt: list[_Tok] = []
            for idx, part in enumerate(deduped):
                if idx > 0:
                    rebuilt.append(_Tok("WORD", "and"))
                rebuilt.extend(part)
            return rebuilt

    # Find top-level binary comparison operator if the predicate is a simple comparison.
    depth = 0
    comp_indices: list[int] = []
    for idx, tok in enumerate(toks):
        if tok == _Tok("OP", "("):
            depth += 1
        elif tok == _Tok("OP", ")"):
            depth = max(0, depth - 1)
        elif depth == 0 and tok.kind == "OP" and tok.val in ("=", "<>", "<", "<=", ">", ">="):
            comp_indices.append(idx)
        elif depth == 0 and tok.kind == "WORD" and tok.val in ("and", "or", "case", "between"):
            return toks

    if len(comp_indices) == 1:
        ci = comp_indices[0]
        op = toks[ci].val
        lhs = toks[:ci]
        rhs = toks[ci + 1:]
        if lhs and rhs:
            if op in ("=", "<>"):
                if _format_tokens(lhs) > _format_tokens(rhs):
                    return rhs + [_Tok("OP", op)] + lhs
            elif op == ">":
                return rhs + [_Tok("OP", "<")] + lhs
            elif op == ">=":
                return rhs + [_Tok("OP", "<=")] + lhs
    return toks


def _normalize_boolean_expr(tokens: list[_Tok]) -> list[_Tok]:
    """Sort and deduplicate commutative top-level AND predicates and canonicalize comparisons."""
    parts = _split_top_level_and(tokens)
    if parts is None:
        folded = _collapse_same_col_or_eq(tokens)
        return folded if folded is not None else tokens
    norm_parts = [_canonicalize_predicate(p) for p in parts if p]
    if len(norm_parts) <= 1:
        return norm_parts[0] if norm_parts else tokens
    deduped: list[list[_Tok]] = []
    seen_keys: set[str] = set()
    for part in sorted(norm_parts, key=_format_tokens):
        key = _format_tokens(part)
        if key not in seen_keys:
            seen_keys.add(key)
            deduped.append(part)
    out: list[_Tok] = []
    for idx, part in enumerate(deduped):
        if idx > 0:
            out.append(_Tok("WORD", "and"))
        out.extend(part)
    return out


def _replace_word_map(tokens: list[_Tok], mapping: dict[str, str],
                      *, skip_after_dot: bool = True) -> list[_Tok]:
    """Replace standalone WORD tokens according to `mapping` (all levels)."""
    if not mapping:
        return tokens
    out: list[_Tok] = []
    for idx, tok in enumerate(tokens):
        prev_is_dot = idx > 0 and tokens[idx - 1] == _Tok("OP", ".")
        next_is_paren = idx + 1 < len(tokens) and tokens[idx + 1] == _Tok("OP", "(")
        if (
            tok.kind == "WORD"
            and tok.val in mapping
            and not (skip_after_dot and prev_is_dot)
            and not next_is_paren
        ):
            out.append(_Tok("WORD", mapping[tok.val]))
        else:
            out.append(tok)
    return out


_AGGREGATE_OR_WINDOW_FUNCS = frozenset({
    "sum", "avg", "count", "countif", "min", "max", "median", "stddev",
    "stddev_pop", "stddev_samp", "variance", "var_pop", "var_samp",
    "array_agg", "string_agg", "group_concat", "listagg",
    "approx_count_distinct", "percentile_cont", "percentile_disc",
    "any_value", "bit_and", "bit_or", "bool_and", "bool_or", "corr",
    "covar_pop", "covar_samp", "row_number", "rank", "dense_rank",
    "ntile", "lag", "lead", "first_value", "last_value", "nth_value",
})

_BINARY_PRECEDENCE_OPS = frozenset({"+", "-", "*", "/", "||"})

_NON_COLUMN_WORDS = _SQL_CLAUSE_KEYWORDS | frozenset({
    "current_date", "current_time", "current_timestamp", "localtime",
    "localtimestamp", "current_user", "session_user", "interval",
    "safe_cast", "try_cast",
})

_DATE_PART_FUNCS = frozenset({
    "date_diff", "date_trunc", "date_add", "date_sub", "date_part",
    "datediff", "dateadd", "timestamp_diff", "timestamp_trunc",
    "timestamp_add", "timestamp_sub", "datetime_diff", "datetime_trunc",
    "datetime_add", "datetime_sub", "time_diff", "time_trunc",
    "time_add", "time_sub",
})

_DATE_PART_UNITS = frozenset({
    "year", "years", "quarter", "quarters", "month", "months", "week",
    "weeks", "day", "days", "hour", "hours", "minute", "minutes",
    "second", "seconds", "millisecond", "milliseconds", "microsecond",
    "microseconds", "nanosecond", "nanoseconds", "dayofweek", "dayofyear",
    "isoweek", "isoyear", "date", "time", "epoch",
})

_JOIN_STARTER_WORDS = frozenset({
    "join", "inner", "left", "right", "full", "cross", "natural",
})


@dataclass
class _FromJoinItem:
    join_tokens: list[_Tok]
    join_kind: str
    target_tokens: list[_Tok]
    target_kind: str  # "table" or "subquery"
    target_name: str | None
    is_dotted: bool
    alias_tokens: list[_Tok]
    alias: str | None
    cond_kind: str | None  # "on", "using", or None
    cond_tokens: list[_Tok]


def _has_agg_or_window(tokens: list[_Tok]) -> bool:
    """True when `tokens` invokes an aggregate/window function or `OVER`."""
    n = len(tokens)
    for idx, tok in enumerate(tokens):
        if tok == _Tok("WORD", "over"):
            return True
        if (
            tok.kind == "WORD"
            and tok.val in _AGGREGATE_OR_WINDOW_FUNCS
            and idx + 1 < n
            and tokens[idx + 1] == _Tok("OP", "(")
        ):
            return True
    return False


def _parse_simple_select(tokens: list[_Tok]) -> dict[str, list[_Tok]] | None:
    """Split a top-level SELECT without set ops / QUALIFY / WINDOW into clauses."""
    if not tokens or tokens[0] != _Tok("WORD", "select"):
        return None
    clauses: dict[str, list[_Tok]] = {
        "distinct": [],
        "select": [],
        "from": [],
        "where": [],
        "group": [],
        "having": [],
        "order": [],
        "limit": [],
        "offset": [],
    }
    i = 1
    n = len(tokens)
    if i < n and tokens[i] in (_Tok("WORD", "distinct"), _Tok("WORD", "all")):
        clauses["distinct"] = [tokens[i]]
        i += 1
    current = "select"
    depth = 0
    while i < n:
        tok = tokens[i]
        if tok == _Tok("OP", "("):
            depth += 1
            clauses[current].append(tok)
            i += 1
            continue
        if tok == _Tok("OP", ")"):
            depth = max(0, depth - 1)
            clauses[current].append(tok)
            i += 1
            continue
        if depth == 0 and tok.kind == "WORD":
            if tok.val in ("union", "intersect", "except", "qualify", "window", "fetch"):
                return None
            if tok.val == "from":
                if clauses["from"]:
                    return None
                current = "from"
                i += 1
                continue
            if tok.val == "where":
                if clauses["where"]:
                    return None
                current = "where"
                i += 1
                continue
            if tok.val == "group" and i + 1 < n and tokens[i + 1] == _Tok("WORD", "by"):
                if clauses["group"]:
                    return None
                current = "group"
                i += 2
                continue
            if tok.val == "having":
                if clauses["having"]:
                    return None
                current = "having"
                i += 1
                continue
            if tok.val == "order" and i + 1 < n and tokens[i + 1] == _Tok("WORD", "by"):
                if clauses["order"]:
                    return None
                current = "order"
                i += 2
                continue
            if tok.val == "limit":
                if clauses["limit"]:
                    return None
                current = "limit"
                i += 1
                continue
            if tok.val == "offset":
                if clauses["offset"]:
                    return None
                current = "offset"
                i += 1
                continue
        clauses[current].append(tok)
        i += 1
    if not clauses["select"] or not clauses["from"]:
        return None
    return clauses


def _split_projection_alias(item: list[_Tok]) -> tuple[list[_Tok], str | None]:
    """Return `(expr_tokens, alias_name_or_none)` for one SELECT list item."""
    if (
        len(item) >= 3
        and item[-2] == _Tok("WORD", "as")
        and item[-1].kind == "WORD"
    ):
        return item[:-2], item[-1].val
    if (
        len(item) >= 2
        and item[-1].kind == "WORD"
        and item[-1].val not in _SQL_CLAUSE_KEYWORDS
        and (
            item[-2] == _Tok("OP", ")")
            or (
                item[-2].kind == "WORD"
                and item[-2].val not in _SQL_CLAUSE_KEYWORDS
            )
        )
    ):
        return item[:-1], item[-1].val
    return list(item), None


def _is_simple_column_ref(tokens: list[_Tok]) -> bool:
    """True for `col` or `a.b.col` (no operators or calls)."""
    if not tokens:
        return False
    if len(tokens) % 2 == 0:
        return False
    for idx, tok in enumerate(tokens):
        if idx % 2 == 0:
            if tok.kind != "WORD" or tok.val in _SQL_CLAUSE_KEYWORDS:
                return False
        else:
            if tok != _Tok("OP", "."):
                return False
    return True


def _extract_projection_map(
    select_tokens: list[_Tok],
    explicit_col_names: list[str] | None = None,
) -> tuple[bool, dict[str, list[_Tok]], list[tuple[str | None, list[_Tok]]]]:
    """Map each output column name of a SELECT list to its expression tokens."""
    items = _split_top_level(select_tokens, _Tok("OP", ","))
    if (
        len(items) == 1
        and items[0]
        and (
            items[0] == [_Tok("OP", "*")]
            or (len(items[0]) >= 2 and items[0][-1] == _Tok("OP", "*") and items[0][-2] == _Tok("OP", "."))
        )
    ):
        return True, {}, [(None, items[0])]
    col_map: dict[str, list[_Tok]] = {}
    ordered: list[tuple[str | None, list[_Tok]]] = []
    for idx, item in enumerate(items):
        if not item:
            continue
        expr, explicit_alias = _split_projection_alias(item)
        out_name = explicit_alias
        if out_name is None and _is_simple_column_ref(expr):
            out_name = expr[-1].val
        if explicit_col_names and idx < len(explicit_col_names):
            out_name = explicit_col_names[idx]
        if out_name:
            col_map[out_name] = expr
        ordered.append((out_name, expr))
    return False, col_map, ordered


def _parse_single_from_source(
    from_tokens: list[_Tok],
) -> tuple[str, Any, str | None] | None:
    """Parse a single non-joined FROM item: bare table or parenthesized subquery."""
    if not from_tokens:
        return None
    n = len(from_tokens)
    if from_tokens[0] == _Tok("OP", "("):
        close = _find_matching_paren(from_tokens, 0)
        inner = from_tokens[1:close]
        rest = from_tokens[close + 1:]
        alias: str | None = None
        if not rest:
            alias = None
        elif len(rest) == 1 and rest[0].kind == "WORD" and rest[0].val not in _SQL_CLAUSE_KEYWORDS:
            alias = rest[0].val
        elif (
            len(rest) == 2
            and rest[0] == _Tok("WORD", "as")
            and rest[1].kind == "WORD"
            and rest[1].val not in _SQL_CLAUSE_KEYWORDS
        ):
            alias = rest[1].val
        else:
            return None
        return ("subquery", inner, alias)

    if from_tokens[0].kind != "WORD" or from_tokens[0].val in _SQL_CLAUSE_KEYWORDS:
        return None
    # Consume optional dotted table reference.
    j = 1
    leaf = from_tokens[0].val
    while j + 1 < n and from_tokens[j] == _Tok("OP", ".") and from_tokens[j + 1].kind == "WORD":
        leaf = from_tokens[j + 1].val
        j += 2
    rest = from_tokens[j:]
    alias = None
    if not rest:
        alias = None
    elif len(rest) == 1 and rest[0].kind == "WORD" and rest[0].val not in _SQL_CLAUSE_KEYWORDS:
        alias = rest[0].val
    elif (
        len(rest) == 2
        and rest[0] == _Tok("WORD", "as")
        and rest[1].kind == "WORD"
        and rest[1].val not in _SQL_CLAUSE_KEYWORDS
    ):
        alias = rest[1].val
    else:
        return None
    return ("table", leaf, alias)


def _needs_parens_for_subst(expr: list[_Tok]) -> bool:
    """True when substituting `expr` into a larger expression needs parentheses."""
    if len(expr) <= 1:
        return False
    depth = 0
    for tok in expr:
        if tok == _Tok("OP", "("):
            depth += 1
        elif tok == _Tok("OP", ")"):
            depth = max(0, depth - 1)
        elif depth == 0 and (
            (tok.kind == "OP" and tok.val in _BINARY_PRECEDENCE_OPS)
            or (tok.kind == "WORD" and tok.val in ("and", "or", "case"))
        ):
            return True
    return False


def _substitute_source_refs(
    tokens: list[_Tok],
    source_names: set[str],
    col_map: dict[str, list[_Tok]],
    is_star: bool,
    *,
    outer_aliases: set[str] | None = None,
    qualify_star_table: str | None = None,
) -> list[_Tok] | None:
    """Substitute CTE/subquery column references in a clause token slice."""
    skip_aliases = outer_aliases or set()
    out: list[_Tok] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        # Never rewrite column names inside an independent nested subquery.
        if (
            tok == _Tok("OP", "(")
            and i + 1 < n
            and tokens[i + 1] in (_Tok("WORD", "select"), _Tok("WORD", "with"))
        ):
            close = _find_matching_paren(tokens, i)
            out.extend(tokens[i:close + 1])
            i = close + 1
            continue
        # Qualified reference `<src>.<col>`
        if (
            i + 2 < n
            and tok.kind == "WORD"
            and tok.val in source_names
            and tokens[i + 1] == _Tok("OP", ".")
            and (tokens[i + 2].kind == "WORD" or tokens[i + 2] == _Tok("OP", "*"))
            and not (out and out[-1] == _Tok("OP", "."))
        ):
            col_tok = tokens[i + 2]
            if col_tok == _Tok("OP", "*"):
                if is_star and qualify_star_table:
                    out.extend([_Tok("WORD", qualify_star_table), _Tok("OP", "."), col_tok])
                    i += 3
                    continue
                return None
            if col_tok.val in col_map:
                rep = col_map[col_tok.val]
                if _needs_parens_for_subst(rep) and (
                    (out and out[-1].kind == "OP" and out[-1].val in _BINARY_PRECEDENCE_OPS)
                    or (i + 3 < n and tokens[i + 3].kind == "OP" and tokens[i + 3].val in _BINARY_PRECEDENCE_OPS)
                ):
                    out.extend([_Tok("OP", "("), *rep, _Tok("OP", ")")])
                else:
                    out.extend(rep)
                i += 3
                continue
            if is_star:
                if qualify_star_table:
                    out.extend([_Tok("WORD", qualify_star_table), _Tok("OP", "."), col_tok])
                else:
                    out.append(col_tok)
                i += 3
                continue
            return None

        # Bare column reference matching an inner output column
        prev_is_dot_or_as = bool(out) and out[-1] in (_Tok("OP", "."), _Tok("WORD", "as"))
        next_is_paren = i + 1 < n and tokens[i + 1] == _Tok("OP", "(")
        if (
            tok.kind == "WORD"
            and tok.val in col_map
            and tok.val not in skip_aliases
            and tok.val not in _SQL_CLAUSE_KEYWORDS
            and not prev_is_dot_or_as
            and not next_is_paren
        ):
            rep = col_map[tok.val]
            if _needs_parens_for_subst(rep) and (
                (out and out[-1].kind == "OP" and out[-1].val in _BINARY_PRECEDENCE_OPS)
                or (i + 1 < n and tokens[i + 1].kind == "OP" and tokens[i + 1].val in _BINARY_PRECEDENCE_OPS)
            ):
                out.extend([_Tok("OP", "("), *rep, _Tok("OP", ")")])
            else:
                out.extend(rep)
            i += 1
            continue

        out.append(tok)
        i += 1
    return out


def _qualify_single_table_expr(
    tokens: list[_Tok],
    table_leaf: str,
    alias: str | None,
) -> list[_Tok]:
    """Qualify column references in a single-table SELECT expression or WHERE clause.

    Rewrites `<alias>.<col>`, `<schema>.<table>.<col>`, and bare `<col>` to
    `<table_leaf>.<col>`, while keeping nested subqueries, CAST type names,
    EXTRACT/DATE_* datetime parts, INTERVAL units, function names, and SQL
    keywords untouched.
    """
    src_names = {table_leaf}
    if alias:
        src_names.add(alias)
    out: list[_Tok] = []
    # Stack entries: (func_name_or_empty, in_cast_type)
    paren_stack: list[tuple[str, bool]] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        # Skip independent nested subqueries verbatim.
        if (
            tok == _Tok("OP", "(")
            and i + 1 < n
            and tokens[i + 1] in (_Tok("WORD", "select"), _Tok("WORD", "with"))
        ):
            close = _find_matching_paren(tokens, i)
            out.extend(tokens[i:close + 1])
            i = close + 1
            continue
        if tok == _Tok("OP", "("):
            func_name = ""
            if i > 0 and tokens[i - 1].kind == "WORD" and tokens[i - 1].val not in _SQL_CLAUSE_KEYWORDS:
                func_name = tokens[i - 1].val
            elif i > 0 and tokens[i - 1] == _Tok("WORD", "cast"):
                func_name = "cast"
            paren_stack.append((func_name, False))
            out.append(tok)
            i += 1
            continue
        if tok == _Tok("OP", ")"):
            if paren_stack:
                paren_stack.pop()
            out.append(tok)
            i += 1
            continue

        # Inside CAST(expr AS <type ...>), leave the entire type spec untouched.
        if paren_stack and paren_stack[-1][1]:
            out.append(tok)
            i += 1
            continue
        if (
            tok == _Tok("WORD", "as")
            and paren_stack
            and paren_stack[-1][0] in ("cast", "safe_cast", "try_cast")
        ):
            paren_stack[-1] = (paren_stack[-1][0], True)
            out.append(tok)
            i += 1
            continue

        # Dotted reference: e.g. `o.col` or `proj.ds.orders.col`
        if (
            i + 2 < n
            and tok.kind == "WORD"
            and tokens[i + 1] == _Tok("OP", ".")
            and (tokens[i + 2].kind == "WORD" or tokens[i + 2] == _Tok("OP", "*"))
            and not (out and out[-1] == _Tok("OP", "."))
        ):
            chain = [tok]
            end_idx = i + 1
            while (
                end_idx + 1 < n
                and tokens[end_idx] == _Tok("OP", ".")
                and (tokens[end_idx + 1].kind == "WORD" or tokens[end_idx + 1] == _Tok("OP", "*"))
            ):
                chain.append(tokens[end_idx + 1])
                end_idx += 2
            col_tok = chain[-1]
            tbl_tok = chain[-2]
            if tbl_tok.val in src_names:
                out.extend([_Tok("WORD", table_leaf), _Tok("OP", "."), col_tok])
            else:
                for c_idx, c_tok in enumerate(chain):
                    if c_idx > 0:
                        out.append(_Tok("OP", "."))
                    out.append(c_tok)
            i = end_idx
            continue

        # Bare column candidate
        prev_tok = tokens[i - 1] if i > 0 else None
        prev2_tok = tokens[i - 2] if i > 1 else None
        next_tok = tokens[i + 1] if i + 1 < n else None
        enclosing_func = paren_stack[-1][0] if paren_stack else ""
        is_extract_part = next_tok == _Tok("WORD", "from") and tok.val in _DATE_PART_UNITS
        is_date_func_part = enclosing_func in _DATE_PART_FUNCS and tok.val in _DATE_PART_UNITS
        is_interval_unit = (
            tok.val in _DATE_PART_UNITS
            and (
                prev_tok == _Tok("WORD", "interval")
                or (
                    prev_tok is not None
                    and prev_tok.kind in ("NUM", "STR")
                    and prev2_tok == _Tok("WORD", "interval")
                )
            )
        )
        if (
            tok.kind == "WORD"
            and tok.val not in _NON_COLUMN_WORDS
            and prev_tok not in (_Tok("OP", "."), _Tok("WORD", "as"))
            and next_tok != _Tok("OP", "(")
            and not is_extract_part
            and not is_date_func_part
            and not is_interval_unit
        ):
            out.extend([_Tok("WORD", table_leaf), _Tok("OP", "."), tok])
            i += 1
            continue

        out.append(tok)
        i += 1
    return out


def _parse_from_joins(from_tokens: list[_Tok]) -> list[_FromJoinItem] | None:
    """Parse a FROM clause with optional JOIN / comma-join items losslessly."""
    if not from_tokens:
        return None
    items: list[_FromJoinItem] = []
    i = 0
    n = len(from_tokens)

    while i < n:
        join_tokens: list[_Tok] = []
        if not items:
            join_kind = "base"
        else:
            if from_tokens[i] == _Tok("OP", ","):
                join_tokens = [from_tokens[i]]
                join_kind = ","
                i += 1
            else:
                j_words: list[str] = []
                while (
                    i < n
                    and from_tokens[i].kind == "WORD"
                    and from_tokens[i].val in ("natural", "left", "right", "full", "outer", "inner", "cross")
                ):
                    join_tokens.append(from_tokens[i])
                    j_words.append(from_tokens[i].val)
                    i += 1
                if i >= n or from_tokens[i] != _Tok("WORD", "join"):
                    return None
                join_tokens.append(from_tokens[i])
                j_words.append("join")
                i += 1
                join_kind = " ".join(j_words)

        if i >= n:
            return None

        # Target: either parenthesized subquery `(SELECT/WITH ...)` or `[schema.]table`
        if from_tokens[i] == _Tok("OP", "("):
            close = _find_matching_paren(from_tokens, i)
            inner = from_tokens[i + 1:close]
            if not inner or inner[0] not in (_Tok("WORD", "select"), _Tok("WORD", "with")):
                return None
            target_tokens = from_tokens[i:close + 1]
            target_kind = "subquery"
            target_name = None
            is_dotted = False
            i = close + 1
        elif from_tokens[i].kind == "WORD" and from_tokens[i].val not in _SQL_CLAUSE_KEYWORDS:
            start = i
            leaf = from_tokens[i].val
            i += 1
            is_dotted = False
            while i + 1 < n and from_tokens[i] == _Tok("OP", ".") and from_tokens[i + 1].kind == "WORD":
                leaf = from_tokens[i + 1].val
                is_dotted = True
                i += 2
            # Table-valued functions like UNNEST(...) or f(...) are not plain tables.
            if i < n and from_tokens[i] == _Tok("OP", "("):
                return None
            target_tokens = from_tokens[start:i]
            target_kind = "table"
            target_name = leaf
        else:
            return None

        # Optional [AS] alias
        alias_tokens: list[_Tok] = []
        alias: str | None = None
        if (
            i + 1 < n
            and from_tokens[i] == _Tok("WORD", "as")
            and from_tokens[i + 1].kind == "WORD"
            and from_tokens[i + 1].val not in _SQL_CLAUSE_KEYWORDS
        ):
            alias_tokens = from_tokens[i:i + 2]
            alias = from_tokens[i + 1].val
            i += 2
        elif (
            i < n
            and from_tokens[i].kind == "WORD"
            and from_tokens[i].val not in _SQL_CLAUSE_KEYWORDS
        ):
            alias_tokens = [from_tokens[i]]
            alias = from_tokens[i].val
            i += 1

        # Optional ON / USING condition (only valid on explicit JOIN items)
        cond_kind: str | None = None
        cond_tokens: list[_Tok] = []
        if i < n and from_tokens[i] == _Tok("WORD", "on"):
            cond_kind = "on"
            i += 1
            cond_start = i
            depth = 0
            while i < n:
                t = from_tokens[i]
                if t == _Tok("OP", "("):
                    depth += 1
                elif t == _Tok("OP", ")"):
                    depth = max(0, depth - 1)
                elif depth == 0 and (
                    t == _Tok("OP", ",")
                    or (t.kind == "WORD" and t.val in _JOIN_STARTER_WORDS)
                ):
                    break
                i += 1
            cond_tokens = from_tokens[cond_start:i]
            if not cond_tokens:
                return None
        elif i < n and from_tokens[i] == _Tok("WORD", "using"):
            cond_kind = "using"
            i += 1
            if i >= n or from_tokens[i] != _Tok("OP", "("):
                return None
            close = _find_matching_paren(from_tokens, i)
            cond_tokens = from_tokens[i:close + 1]
            i = close + 1

        items.append(_FromJoinItem(
            join_tokens=join_tokens,
            join_kind=join_kind,
            target_tokens=target_tokens,
            target_kind=target_kind,
            target_name=target_name,
            is_dotted=is_dotted,
            alias_tokens=alias_tokens,
            alias=alias,
            cond_kind=cond_kind,
            cond_tokens=cond_tokens,
        ))

    return items if items else None


def _rebuild_from_joins(items: list[_FromJoinItem]) -> list[_Tok]:
    out: list[_Tok] = []
    for item in items:
        out.extend(item.join_tokens)
        out.extend(item.target_tokens)
        out.extend(item.alias_tokens)
        if item.cond_kind == "on":
            out.append(_Tok("WORD", "on"))
            out.extend(item.cond_tokens)
        elif item.cond_kind == "using":
            out.append(_Tok("WORD", "using"))
            out.extend(item.cond_tokens)
    return out


def _cte_name_used_in_tokens(tokens: list[_Tok], cte_name: str) -> bool:
    """True when `cte_name` appears as an identifier anywhere in `tokens`."""
    for idx, tok in enumerate(tokens):
        if tok != _Tok("WORD", cte_name):
            continue
        if idx > 0 and tokens[idx - 1] in (_Tok("OP", "."), _Tok("WORD", "as")):
            continue
        if idx + 1 < len(tokens) and tokens[idx + 1] == _Tok("OP", "("):
            continue
        return True
    return False


def _flatten_joined_source_select(
    inner_tokens: list[_Tok],
    outer_tokens: list[_Tok],
    *,
    source_name: str | None = None,
    subquery_item_index: int | None = None,
    explicit_col_names: list[str] | None = None,
    allow_derived_inline: bool = False,
) -> list[_Tok] | None:
    """Flatten or inline a single-use CTE or derived subquery inside a FROM/JOIN.

    Handles:
    - Simple non-aggregated single-table CTE/subquery joined with other tables
      (`FROM cte JOIN other`, `LEFT JOIN`, `INNER JOIN`, `RIGHT JOIN`,
      `CROSS JOIN`, comma joins `FROM cte, other`): substitutes the underlying
      table into the join position, qualifies column references cleanly, and
      merges any inner WHERE predicate into outer WHERE (or into the JOIN's ON
      clause when the CTE is on the right side of a LEFT JOIN).
    - Non-flattenable single-use CTEs (e.g. with GROUP BY, DISTINCT, LIMIT, or
      window functions) when `allow_derived_inline=True`: inlines the CTE body
      as a parenthesized derived subquery at its single FROM/JOIN site so
      `WITH cte AS (...) SELECT ... FROM other JOIN cte` matches
      `SELECT ... FROM other JOIN (SELECT ...) cte`.
    """
    outer = _parse_simple_select(outer_tokens)
    if outer is None:
        return None
    items = _parse_from_joins(outer["from"])
    if items is None:
        return None

    target_idx: int | None = None
    if source_name is not None:
        if _table_referenced_elsewhere(outer_tokens, source_name):
            return None
        matches = [
            idx
            for idx, it in enumerate(items)
            if it.target_kind == "table" and not it.is_dotted and it.target_name == source_name
        ]
        if len(matches) != 1:
            return None
        target_idx = matches[0]
    elif subquery_item_index is not None:
        if not (0 <= subquery_item_index < len(items)):
            return None
        if items[subquery_item_index].target_kind != "subquery":
            return None
        target_idx = subquery_item_index
    else:
        return None

    target_item = items[target_idx]

    # Try Subcase 1: clause-merge a simple non-aggregated single-table CTE/subquery.
    inner = _parse_simple_select(inner_tokens)
    if inner is not None:
        inner_is_simple = (
            not inner["distinct"]
            and not inner["group"]
            and not inner["having"]
            and not inner["order"]
            and not inner["limit"]
            and not inner["offset"]
            and not _has_agg_or_window(inner["select"])
        )
        inner_from = _parse_single_from_source(inner["from"]) if inner_is_simple else None
        if inner_is_simple and inner_from is not None and inner_from[0] == "table":
            inner_leaf = inner_from[1]
            inner_alias = inner_from[2]

            # Build qualified inner projection map and qualified inner WHERE.
            raw_inner_is_star, _, _ = _extract_projection_map(
                inner["select"], explicit_col_names
            )
            inner_sel_items = _split_top_level(inner["select"], _Tok("OP", ","))
            qualified_inner_sel: list[_Tok] = []
            for p_idx, p_item in enumerate(inner_sel_items):
                if p_idx > 0:
                    qualified_inner_sel.append(_Tok("OP", ","))
                p_expr, p_al = _split_projection_alias(p_item)
                q_expr = _qualify_single_table_expr(p_expr, inner_leaf, inner_alias)
                qualified_inner_sel.extend(q_expr)
                if p_al:
                    qualified_inner_sel.extend([_Tok("WORD", "as"), _Tok("WORD", p_al)])
            inner_is_star, inner_col_map, _ = _extract_projection_map(
                qualified_inner_sel, explicit_col_names
            )
            if raw_inner_is_star:
                inner_is_star = True
            qualified_inner_where = (
                _qualify_single_table_expr(inner["where"], inner_leaf, inner_alias)
                if inner["where"]
                else []
            )

            outer_is_star, _, _ = _extract_projection_map(outer["select"])
            natural_unsafe = target_item.join_kind.startswith("natural") and not inner_is_star
            star_unsafe = outer_is_star and len(items) > 1 and not inner_is_star
            using_unsafe = False
            for it in items:
                if it.cond_kind == "using":
                    for utok in it.cond_tokens:
                        if utok.kind == "WORD" and utok.val in inner_col_map:
                            expected_ref = [_Tok("WORD", inner_leaf), _Tok("OP", "."), utok]
                            if inner_col_map[utok.val] != expected_ref:
                                using_unsafe = True
                                break
                if using_unsafe:
                    break

            has_later_right_or_full = any(
                it.join_kind in ("right join", "full join")
                for it in items[target_idx + 1:]
            )
            where_dest: str | None = "none"
            if qualified_inner_where:
                if target_item.join_kind == "left join":
                    if target_item.cond_kind == "on" and not has_later_right_or_full:
                        where_dest = "on"
                    else:
                        where_dest = None
                elif target_item.join_kind == "full join" or has_later_right_or_full:
                    where_dest = None
                else:
                    where_dest = "where"

            if not natural_unsafe and not star_unsafe and not using_unsafe and where_dest is not None:
                source_names: set[str] = set()
                if source_name is not None:
                    source_names.add(source_name)
                if target_item.alias:
                    source_names.add(target_item.alias)

                outer_select_items = _split_top_level(outer["select"], _Tok("OP", ","))
                outer_aliases: set[str] = set()
                for item in outer_select_items:
                    _, al = _split_projection_alias(item)
                    if al:
                        outer_aliases.add(al)

                sub_ok = True
                if outer_is_star:
                    new_sel = list(outer["select"])
                else:
                    new_sel = []
                    for s_idx, s_item in enumerate(outer_select_items):
                        if s_idx > 0:
                            new_sel.append(_Tok("OP", ","))
                        s_expr, s_al = _split_projection_alias(s_item)
                        sub_expr = _substitute_source_refs(
                            s_expr,
                            source_names,
                            inner_col_map,
                            inner_is_star,
                            qualify_star_table=inner_leaf,
                        )
                        if sub_expr is None:
                            sub_ok = False
                            break
                        new_sel.extend(sub_expr)
                        if s_al:
                            new_sel.extend([_Tok("WORD", "as"), _Tok("WORD", s_al)])

                new_items: list[_FromJoinItem] = []
                if sub_ok:
                    for idx, it in enumerate(items):
                        new_cond = list(it.cond_tokens)
                        if it.cond_kind == "on":
                            sub_cond = _substitute_source_refs(
                                it.cond_tokens,
                                source_names,
                                inner_col_map,
                                inner_is_star,
                                qualify_star_table=inner_leaf,
                            )
                            if sub_cond is None:
                                sub_ok = False
                                break
                            new_cond = sub_cond
                        if idx == target_idx:
                            if where_dest == "on":
                                new_cond = [
                                    _Tok("OP", "("), *new_cond, _Tok("OP", ")"),
                                    _Tok("WORD", "and"),
                                    _Tok("OP", "("), *qualified_inner_where, _Tok("OP", ")"),
                                ]
                            new_items.append(_FromJoinItem(
                                join_tokens=list(it.join_tokens),
                                join_kind=it.join_kind,
                                target_tokens=[_Tok("WORD", inner_leaf)],
                                target_kind="table",
                                target_name=inner_leaf,
                                is_dotted=False,
                                alias_tokens=[],
                                alias=None,
                                cond_kind=it.cond_kind,
                                cond_tokens=new_cond,
                            ))
                        else:
                            new_items.append(_FromJoinItem(
                                join_tokens=list(it.join_tokens),
                                join_kind=it.join_kind,
                                target_tokens=list(it.target_tokens),
                                target_kind=it.target_kind,
                                target_name=it.target_name,
                                is_dotted=it.is_dotted,
                                alias_tokens=list(it.alias_tokens),
                                alias=it.alias,
                                cond_kind=it.cond_kind,
                                cond_tokens=new_cond,
                            ))

                new_where: list[_Tok] = []
                if sub_ok:
                    if outer["where"]:
                        sub_where = _substitute_source_refs(
                            outer["where"],
                            source_names,
                            inner_col_map,
                            inner_is_star,
                            qualify_star_table=inner_leaf,
                        )
                        if sub_where is None:
                            sub_ok = False
                        elif where_dest == "where":
                            new_where = [
                                _Tok("OP", "("), *qualified_inner_where, _Tok("OP", ")"),
                                _Tok("WORD", "and"),
                                _Tok("OP", "("), *sub_where, _Tok("OP", ")"),
                            ]
                        else:
                            new_where = sub_where
                    elif where_dest == "where":
                        new_where = qualified_inner_where

                new_group: list[_Tok] = []
                if sub_ok and outer["group"]:
                    sub_group = _substitute_source_refs(
                        outer["group"],
                        source_names,
                        inner_col_map,
                        inner_is_star,
                        outer_aliases=outer_aliases,
                        qualify_star_table=inner_leaf,
                    )
                    if sub_group is None:
                        sub_ok = False
                    else:
                        new_group = sub_group

                new_having: list[_Tok] = []
                if sub_ok and outer["having"]:
                    sub_having = _substitute_source_refs(
                        outer["having"],
                        source_names,
                        inner_col_map,
                        inner_is_star,
                        outer_aliases=outer_aliases,
                        qualify_star_table=inner_leaf,
                    )
                    if sub_having is None:
                        sub_ok = False
                    else:
                        new_having = sub_having

                new_order: list[_Tok] = []
                if sub_ok and outer["order"]:
                    sub_order = _substitute_source_refs(
                        outer["order"],
                        source_names,
                        inner_col_map,
                        inner_is_star,
                        outer_aliases=outer_aliases,
                        qualify_star_table=inner_leaf,
                    )
                    if sub_order is None:
                        sub_ok = False
                    else:
                        new_order = sub_order

                if sub_ok:
                    merged = {
                        "distinct": list(outer["distinct"]),
                        "select": new_sel,
                        "from": _rebuild_from_joins(new_items),
                        "where": new_where,
                        "group": new_group,
                        "having": new_having,
                        "order": new_order,
                        "limit": list(outer["limit"]),
                        "offset": list(outer["offset"]),
                    }
                    return _rebuild_select_clauses(merged)

    # Subcase 2: inline non-flattenable single-use CTE as a parenthesized derived
    # subquery at its single FROM/JOIN site.
    if (
        allow_derived_inline
        and source_name is not None
        and explicit_col_names is None
        and inner_tokens
        and inner_tokens[0] in (_Tok("WORD", "select"), _Tok("WORD", "with"))
    ):
        inlined_items = list(items)
        alias_toks = (
            list(target_item.alias_tokens)
            if target_item.alias
            else [_Tok("WORD", "as"), _Tok("WORD", source_name)]
        )
        inlined_items[target_idx] = _FromJoinItem(
            join_tokens=list(target_item.join_tokens),
            join_kind=target_item.join_kind,
            target_tokens=[_Tok("OP", "("), *inner_tokens, _Tok("OP", ")")],
            target_kind="subquery",
            target_name=None,
            is_dotted=False,
            alias_tokens=alias_toks,
            alias=target_item.alias or source_name,
            cond_kind=target_item.cond_kind,
            cond_tokens=list(target_item.cond_tokens),
        )
        merged = dict(outer)
        merged["from"] = _rebuild_from_joins(inlined_items)
        return _rebuild_select_clauses(merged)

    return None


def _rebuild_select_clauses(clauses: dict[str, list[_Tok]]) -> list[_Tok]:
    rebuilt: list[_Tok] = [_Tok("WORD", "select")]
    rebuilt.extend(clauses["distinct"])
    rebuilt.extend(clauses["select"])
    rebuilt.append(_Tok("WORD", "from"))
    rebuilt.extend(clauses["from"])
    if clauses["where"]:
        rebuilt.append(_Tok("WORD", "where"))
        rebuilt.extend(clauses["where"])
    if clauses["group"]:
        rebuilt.extend([_Tok("WORD", "group"), _Tok("WORD", "by")])
        rebuilt.extend(clauses["group"])
    if clauses["having"]:
        rebuilt.append(_Tok("WORD", "having"))
        rebuilt.extend(clauses["having"])
    if clauses["order"]:
        rebuilt.extend([_Tok("WORD", "order"), _Tok("WORD", "by")])
        rebuilt.extend(clauses["order"])
    if clauses["limit"]:
        rebuilt.append(_Tok("WORD", "limit"))
        rebuilt.extend(clauses["limit"])
    if clauses["offset"]:
        rebuilt.append(_Tok("WORD", "offset"))
        rebuilt.extend(clauses["offset"])
    return rebuilt


def _table_referenced_elsewhere(tokens: list[_Tok], table_name: str) -> bool:
    """True if `table_name` is referenced in any nested FROM/JOIN subquery."""
    depth = 0
    for idx, tok in enumerate(tokens):
        if tok == _Tok("OP", "("):
            depth += 1
        elif tok == _Tok("OP", ")"):
            depth = max(0, depth - 1)
        elif (
            depth > 0
            and tok == _Tok("WORD", table_name)
            and idx > 0
            and tokens[idx - 1] in (_Tok("WORD", "from"), _Tok("WORD", "join"), _Tok("OP", ","))
        ):
            return True
    return False


def _flatten_single_source_select(
    inner_tokens: list[_Tok],
    outer_tokens: list[_Tok],
    *,
    source_name: str | None = None,
    explicit_col_names: list[str] | None = None,
) -> list[_Tok] | None:
    """Flatten a semantics-preserving single-use CTE or derived-table wrapper.

    Handles two exact cases:
    - Pass-through / sort / limit wrapper: outer reads only from inner with no
      WHERE / GROUP BY / HAVING / aggregates / windows and projects `*` or
      inner's output columns (optionally re-aliased or ordered/limited).
    - Simple filter / projection / join CTE: inner has no DISTINCT, GROUP BY,
      HAVING, ORDER BY, LIMIT, OFFSET, aggregates, or windows, so inner's FROM
      and WHERE merge cleanly into outer.
    """
    outer = _parse_simple_select(outer_tokens)
    inner = _parse_simple_select(inner_tokens)
    if outer is None or inner is None:
        return None

    from_src = _parse_single_from_source(outer["from"])
    if from_src is None:
        return None

    src_kind, src_val, src_alias = from_src
    source_names: set[str] = set()
    if source_name is not None:
        if src_kind != "table" or src_val != source_name:
            return None
        if _table_referenced_elsewhere(outer_tokens, source_name):
            return None
        source_names.add(source_name)
    else:
        if src_kind != "subquery":
            return None
    if src_alias:
        source_names.add(src_alias)

    inner_is_star, inner_col_map, inner_ordered = _extract_projection_map(
        inner["select"], explicit_col_names
    )
    outer_is_star, _outer_col_map, outer_ordered = _extract_projection_map(outer["select"])

    # Collect outer SELECT aliases so ORDER BY / GROUP BY / HAVING keep outer aliases intact.
    outer_select_items = _split_top_level(outer["select"], _Tok("OP", ","))
    outer_aliases: set[str] = set()
    for item in outer_select_items:
        _, al = _split_projection_alias(item)
        if al:
            outer_aliases.add(al)

    def _rewrite_outer_select() -> list[_Tok] | None:
        if outer_is_star:
            return list(inner["select"])
        rebuilt_sel: list[_Tok] = []
        for idx, item in enumerate(outer_select_items):
            if idx > 0:
                rebuilt_sel.append(_Tok("OP", ","))
            expr, al = _split_projection_alias(item)
            sub_expr = _substitute_source_refs(
                expr, source_names, inner_col_map, inner_is_star
            )
            if sub_expr is None:
                return None
            rebuilt_sel.extend(sub_expr)
            if al:
                rebuilt_sel.extend([_Tok("WORD", "as"), _Tok("WORD", al)])
        return rebuilt_sel

    # Subcase A: outer is a pure pass-through / re-projection / sort / limit wrapper.
    outer_is_passthrough = (
        not outer["where"]
        and not outer["group"]
        and not outer["having"]
        and not _has_agg_or_window(outer["select"])
        and (not outer["distinct"] or outer["distinct"] == inner["distinct"])
    )
    if outer_is_passthrough:
        # Check every outer projection item is `*` or a direct reference to an inner column.
        outer_refs_only_inner_cols = outer_is_star or all(
            _is_simple_column_ref(expr)
            and (
                (len(expr) == 1 and (expr[0].val in inner_col_map or inner_is_star))
                or (
                    len(expr) == 3
                    and expr[0].val in source_names
                    and (expr[2].val in inner_col_map or inner_is_star)
                )
            )
            for _, expr in outer_ordered
        )
        # If inner uses DISTINCT, narrowing the projected columns changes distinctness.
        distinct_safe = (
            not inner["distinct"]
            or outer_is_star
            or len(outer_ordered) == len(inner_ordered)
        )
        # Do not reorder or re-limit on top of an already-limited inner query.
        limit_safe = not (inner["limit"] or inner["offset"]) or not (
            outer["order"] or outer["limit"] or outer["offset"]
        )
        if outer_refs_only_inner_cols and distinct_safe and limit_safe:
            new_sel = _rewrite_outer_select()
            if new_sel is None:
                return None
            new_order = list(inner["order"])
            if outer["order"]:
                sub_order = _substitute_source_refs(
                    outer["order"],
                    source_names,
                    inner_col_map,
                    inner_is_star,
                    outer_aliases=outer_aliases,
                )
                if sub_order is None:
                    return None
                new_order = sub_order
            merged = {
                "distinct": list(inner["distinct"]),
                "select": new_sel,
                "from": list(inner["from"]),
                "where": list(inner["where"]),
                "group": list(inner["group"]),
                "having": list(inner["having"]),
                "order": new_order,
                "limit": list(outer["limit"]) if outer["limit"] else list(inner["limit"]),
                "offset": list(outer["offset"]) if outer["offset"] else list(inner["offset"]),
            }
            return _rebuild_select_clauses(merged)

    # Subcase B: inner is a simple non-aggregated filter / projection / join CTE.
    inner_is_simple_filter = (
        not inner["distinct"]
        and not inner["group"]
        and not inner["having"]
        and not inner["order"]
        and not inner["limit"]
        and not inner["offset"]
        and not _has_agg_or_window(inner["select"])
    )
    if inner_is_simple_filter:
        new_sel = _rewrite_outer_select()
        if new_sel is None:
            return None
        new_where: list[_Tok] = []
        if outer["where"]:
            sub_where = _substitute_source_refs(
                outer["where"], source_names, inner_col_map, inner_is_star
            )
            if sub_where is None:
                return None
            if inner["where"]:
                new_where = [
                    _Tok("OP", "("), *inner["where"], _Tok("OP", ")"),
                    _Tok("WORD", "and"),
                    _Tok("OP", "("), *sub_where, _Tok("OP", ")"),
                ]
            else:
                new_where = sub_where
        else:
            new_where = list(inner["where"])

        new_group = []
        if outer["group"]:
            sub_group = _substitute_source_refs(
                outer["group"],
                source_names,
                inner_col_map,
                inner_is_star,
                outer_aliases=outer_aliases,
            )
            if sub_group is None:
                return None
            new_group = sub_group

        new_having = []
        if outer["having"]:
            sub_having = _substitute_source_refs(
                outer["having"],
                source_names,
                inner_col_map,
                inner_is_star,
                outer_aliases=outer_aliases,
            )
            if sub_having is None:
                return None
            new_having = sub_having

        new_order = []
        if outer["order"]:
            sub_order = _substitute_source_refs(
                outer["order"],
                source_names,
                inner_col_map,
                inner_is_star,
                outer_aliases=outer_aliases,
            )
            if sub_order is None:
                return None
            new_order = sub_order

        merged = {
            "distinct": list(outer["distinct"]),
            "select": new_sel,
            "from": list(inner["from"]),
            "where": new_where,
            "group": new_group,
            "having": new_having,
            "order": new_order,
            "limit": list(outer["limit"]),
            "offset": list(outer["offset"]),
        }
        return _rebuild_select_clauses(merged)

    return None


def _strip_redundant_asc(order_tokens: list[_Tok]) -> list[_Tok]:
    """Drop default `ASC` modifiers from ORDER BY items (`ORDER BY x ASC` -> `ORDER BY x`)."""
    items = _split_top_level(order_tokens, _Tok("OP", ","))
    out: list[_Tok] = []
    for idx, item in enumerate(items):
        if idx > 0:
            out.append(_Tok("OP", ","))
        cleaned = list(item)
        if (
            len(cleaned) >= 4
            and cleaned[-3] == _Tok("WORD", "asc")
            and cleaned[-2] == _Tok("WORD", "nulls")
            and cleaned[-1] in (_Tok("WORD", "first"), _Tok("WORD", "last"))
        ):
            cleaned = cleaned[:-3] + cleaned[-2:]
        elif len(cleaned) >= 2 and cleaned[-1] == _Tok("WORD", "asc"):
            cleaned = cleaned[:-1]
        out.extend(cleaned)
    return out


def _normalize_select_tokens(
    tokens: list[_Tok],
    *,
    return_aliases: bool = False,
):
    """Structurally normalize one SELECT/WITH statement (recursive on CTEs/subqueries).

    When `return_aliases=True`, returns `(normalized_tokens, alias_to_slot)` where
    `alias_to_slot` maps each output column alias in this SELECT to a positional
    canonical slot name (`col_1`, `col_2`, ...) so outer CTE/subquery references
    normalize identically across renamed output aliases.
    """
    def _finish(res: list[_Tok], alias_slots: dict[str, str] | None = None):
        if return_aliases:
            return res, (alias_slots or {})
        return res

    if not tokens:
        return _finish([])
    toks = _collapse_in_lists(_normalize_join_keywords(tokens))

    # Handle top-level set operations (UNION / INTERSECT / EXCEPT) separately.
    depth = 0
    for idx, tok in enumerate(toks):
        if tok == _Tok("OP", "("):
            depth += 1
        elif tok == _Tok("OP", ")"):
            depth = max(0, depth - 1)
        elif depth == 0 and tok.kind == "WORD" and tok.val in ("union", "intersect", "except"):
            op_end = idx + 1
            if op_end < len(toks) and toks[op_end] in (_Tok("WORD", "all"), _Tok("WORD", "distinct")):
                op_end += 1
            left, left_slots = _normalize_select_tokens(toks[:idx], return_aliases=True)
            right = _normalize_select_tokens(toks[op_end:])
            return _finish(left + toks[idx:op_end] + right, left_slots)

    # 1. Parse and flatten simple single-use CTE wrappers, then canonicalize any remaining CTEs.
    cte_prefix: list[_Tok] = []
    cte_map: dict[str, str] = {}
    cte_col_slots: dict[str, dict[str, str]] = {}
    i = 0
    if toks and toks[0] == _Tok("WORD", "with"):
        is_recursive = False
        i = 1
        if i < len(toks) and toks[i] == _Tok("WORD", "recursive"):
            is_recursive = True
            i += 1
        parsed_ctes: list[tuple[str, list[str] | None, list[_Tok], list[_Tok]]] = []
        while i < len(toks):
            if toks[i].kind != "WORD":
                break
            orig_name = toks[i].val
            j = i + 1
            # Optional column list: WITH cte(a, b) AS (...)
            col_list: list[_Tok] = []
            col_names: list[str] | None = None
            if j < len(toks) and toks[j] == _Tok("OP", "("):
                col_end = _find_matching_paren(toks, j)
                col_list = toks[j:col_end + 1]
                col_names = [
                    t.val for t in toks[j + 1:col_end] if t.kind == "WORD"
                ] or None
                j = col_end + 1
            if j >= len(toks) or toks[j] != _Tok("WORD", "as"):
                break
            j += 1
            # Optional MATERIALIZED / NOT MATERIALIZED
            while j < len(toks) and toks[j].kind == "WORD" and toks[j].val in ("not", "materialized"):
                j += 1
            if j >= len(toks) or toks[j] != _Tok("OP", "("):
                break
            close = _find_matching_paren(toks, j)
            parsed_ctes.append((orig_name, col_names, col_list, toks[j + 1:close]))
            i = close + 1
            if i < len(toks) and toks[i] == _Tok("OP", ","):
                i += 1
                continue
            break

        main_toks = toks[i:]
        if not is_recursive and parsed_ctes and main_toks and main_toks[0] == _Tok("WORD", "select"):
            changed = True
            while changed and parsed_ctes:
                changed = False
                for cte_idx in range(len(parsed_ctes) - 1, -1, -1):
                    cte_name, cte_cols, _cte_col_list, cte_body = parsed_ctes[cte_idx]
                    # Do not inline a CTE still referenced by a subsequent CTE.
                    if any(
                        _cte_name_used_in_tokens(later_body, cte_name)
                        for _, _, _, later_body in parsed_ctes[cte_idx + 1:]
                    ):
                        continue
                    flattened = _flatten_single_source_select(
                        cte_body,
                        main_toks,
                        source_name=cte_name,
                        explicit_col_names=cte_cols,
                    )
                    if flattened is None:
                        flattened = _flatten_joined_source_select(
                            cte_body,
                            main_toks,
                            source_name=cte_name,
                            explicit_col_names=cte_cols,
                            allow_derived_inline=True,
                        )
                    if flattened is not None:
                        parsed_ctes.pop(cte_idx)
                        main_toks = flattened
                        changed = True
                        break

        if parsed_ctes:
            cte_prefix.append(_Tok("WORD", "with"))
            if is_recursive:
                cte_prefix.append(_Tok("WORD", "recursive"))
            for cte_index, (orig_name, _col_names, col_list, raw_body) in enumerate(parsed_ctes, 1):
                canon_name = f"cte_{cte_index}"
                body = _replace_word_map(raw_body, cte_map)
                norm_body, inner_slots = _normalize_select_tokens(body, return_aliases=True)
                cte_map[orig_name] = canon_name
                if inner_slots:
                    cte_col_slots[canon_name] = inner_slots
                if cte_index > 1:
                    cte_prefix.append(_Tok("OP", ","))
                cte_prefix.append(_Tok("WORD", canon_name))
                cte_prefix.extend(col_list)
                cte_prefix.extend([_Tok("WORD", "as"), _Tok("OP", "(")])
                cte_prefix.extend(norm_body)
                cte_prefix.append(_Tok("OP", ")"))
        toks = _replace_word_map(main_toks, cte_map)

    if not toks or toks[0] != _Tok("WORD", "select"):
        return _finish(cte_prefix + toks)

    # 1b. Flatten simple derived-table wrappers in single-source or joined FROM clauses.
    for _ in range(8):
        parsed_outer = _parse_simple_select(toks)
        if parsed_outer is None:
            break
        src = _parse_single_from_source(parsed_outer["from"])
        if src is not None and src[0] == "subquery":
            inner_sub = src[1]
            if inner_sub and inner_sub[0] == _Tok("WORD", "select"):
                flattened = _flatten_single_source_select(inner_sub, toks)
                if flattened is not None:
                    toks = flattened
                    continue
        join_items = _parse_from_joins(parsed_outer["from"])
        if join_items and len(join_items) >= 2:
            flattened = None
            for sub_idx, j_item in enumerate(join_items):
                if j_item.target_kind != "subquery":
                    continue
                inner_sub = j_item.target_tokens[1:-1]
                if not inner_sub or inner_sub[0] != _Tok("WORD", "select"):
                    continue
                flattened = _flatten_joined_source_select(
                    inner_sub,
                    toks,
                    subquery_item_index=sub_idx,
                    allow_derived_inline=False,
                )
                if flattened is not None:
                    break
            if flattened is not None:
                toks = flattened
                continue
        break

    # 2. Recursively normalize parenthesized subqueries `(SELECT ...)` or `(WITH ...)`,
    # recording each derived subquery's output column alias slots by start token index.
    sub_slots_by_open: dict[int, dict[str, str]] = {}
    rec_toks: list[_Tok] = []
    idx = 0
    while idx < len(toks):
        if (
            toks[idx] == _Tok("OP", "(")
            and idx + 1 < len(toks)
            and toks[idx + 1] in (_Tok("WORD", "select"), _Tok("WORD", "with"))
        ):
            close = _find_matching_paren(toks, idx)
            inner, inner_slots = _normalize_select_tokens(
                toks[idx + 1:close], return_aliases=True
            )
            open_pos = len(rec_toks)
            if inner_slots:
                sub_slots_by_open[open_pos] = inner_slots
            rec_toks.append(_Tok("OP", "("))
            rec_toks.extend(inner)
            rec_toks.append(_Tok("OP", ")"))
            idx = close + 1
            continue
        rec_toks.append(toks[idx])
        idx += 1
    toks = rec_toks

    # 3. Extract FROM / JOIN tables and aliases at top level, and strip table aliases.
    alias_to_table: dict[str, str] = {}
    table_col_slots: dict[str, dict[str, str]] = dict(cte_col_slots)
    tables_in_from: list[str] = []
    has_join = False
    has_derived = False
    sub_count = 0

    cleaned: list[_Tok] = []
    idx = 0
    depth = 0
    expect_table = False
    n = len(toks)
    while idx < n:
        tok = toks[idx]
        if tok == _Tok("OP", "("):
            if expect_table and depth == 0:
                close = _find_matching_paren(toks, idx)
                sub_count += 1
                has_derived = True
                canon_sub = f"sub_{sub_count}"
                if idx in sub_slots_by_open:
                    table_col_slots[canon_sub] = sub_slots_by_open[idx]
                cleaned.extend(toks[idx:close + 1])
                idx = close + 1
                # Optional [AS] alias after derived table
                if idx < n and toks[idx] == _Tok("WORD", "as") and idx + 1 < n and toks[idx + 1].kind == "WORD":
                    alias_to_table[toks[idx + 1].val] = canon_sub
                    idx += 2
                elif idx < n and toks[idx].kind == "WORD" and toks[idx].val not in _SQL_CLAUSE_KEYWORDS:
                    alias_to_table[toks[idx].val] = canon_sub
                    idx += 1
                tables_in_from.append(canon_sub)
                expect_table = False
                continue
            depth += 1
            cleaned.append(tok)
            idx += 1
            continue
        if tok == _Tok("OP", ")"):
            depth = max(0, depth - 1)
            cleaned.append(tok)
            idx += 1
            continue

        if depth == 0 and tok in (_Tok("WORD", "from"), _Tok("WORD", "join")):
            if tok == _Tok("WORD", "join"):
                has_join = True
            cleaned.append(tok)
            expect_table = True
            idx += 1
            continue

        if depth == 0 and tok == _Tok("OP", ",") and expect_table is False:
            in_from = False
            cdepth = 0
            for prev in reversed(cleaned):
                if prev == _Tok("OP", ")"):
                    cdepth += 1
                elif prev == _Tok("OP", "("):
                    cdepth = max(0, cdepth - 1)
                elif cdepth == 0 and prev.kind == "WORD" and prev.val in _CLAUSE_STARTERS:
                    in_from = prev.val == "from"
                    break
            cleaned.append(tok)
            if in_from:
                has_join = True
                expect_table = True
            idx += 1
            continue

        if depth == 0 and expect_table and tok.kind == "WORD" and tok.val not in _SQL_CLAUSE_KEYWORDS:
            ref = [tok]
            j = idx + 1
            while j + 1 < n and toks[j] == _Tok("OP", ".") and toks[j + 1].kind == "WORD":
                ref.extend([toks[j], toks[j + 1]])
                j += 2
            leaf_table = ref[-1].val
            tables_in_from.append(leaf_table)
            # Strip project/dataset/schema qualifiers so `proj.ds.orders` and
            # `orders` normalize to the same canonical table identifier.
            cleaned.append(ref[-1])
            if (
                j < n
                and toks[j] == _Tok("WORD", "as")
                and j + 1 < n
                and toks[j + 1].kind == "WORD"
                and toks[j + 1].val not in _SQL_CLAUSE_KEYWORDS
            ):
                alias_to_table[toks[j + 1].val] = leaf_table
                j += 2
            elif (
                j < n
                and toks[j].kind == "WORD"
                and toks[j].val not in _SQL_CLAUSE_KEYWORDS
            ):
                alias_to_table[toks[j].val] = leaf_table
                j += 1
            expect_table = False
            idx = j
            continue

        if depth == 0 and tok.kind == "WORD" and tok.val in _CLAUSE_STARTERS:
            expect_table = False

        cleaned.append(tok)
        idx += 1

    toks = cleaned

    # 4. Rewrite `<alias>.<col>` -> `<table_leaf>.<col>`, map CTE/derived-table
    # aliased output columns to positional slots (`col_k`), and strip redundant
    # table qualifiers on single-table queries.
    single_table = (
        len(tables_in_from) == 1 and not has_join and not has_derived
    )
    single_table_names = (
        {tables_in_from[0]} | set(alias_to_table.keys()) if single_table else set()
    )
    # Bare column alias slots when the query reads from a single CTE/subquery.
    sole_slot_map = (
        table_col_slots.get(tables_in_from[0], {})
        if len(tables_in_from) == 1
        else {}
    )
    rewritten: list[_Tok] = []
    idx = 0
    depth = 0
    while idx < len(toks):
        tok = toks[idx]
        if tok == _Tok("OP", "("):
            # Do not rewrite tokens inside already-normalized FROM derived tables.
            if idx > 0 and toks[idx - 1] in (_Tok("WORD", "from"), _Tok("WORD", "join")):
                close = _find_matching_paren(toks, idx)
                rewritten.extend(toks[idx:close + 1])
                idx = close + 1
                continue
            depth += 1
            rewritten.append(tok)
            idx += 1
            continue
        if tok == _Tok("OP", ")"):
            depth = max(0, depth - 1)
            rewritten.append(tok)
            idx += 1
            continue
        if (
            idx + 2 < len(toks)
            and tok.kind == "WORD"
            and toks[idx + 1] == _Tok("OP", ".")
            and (toks[idx + 2].kind == "WORD" or toks[idx + 2] == _Tok("OP", "*"))
        ):
            prev_tok = rewritten[-1] if rewritten else None
            is_table_ref = (
                prev_tok == _Tok("OP", ".")
                or (depth == 0 and prev_tok in (_Tok("WORD", "from"), _Tok("WORD", "join")))
            )
            if not is_table_ref:
                # Consume full dotted reference (e.g. proj.ds.orders.col) so
                # schema qualifiers on column references are stripped cleanly.
                chain = [tok]
                end_idx = idx + 1
                while (
                    end_idx + 1 < len(toks)
                    and toks[end_idx] == _Tok("OP", ".")
                    and (toks[end_idx + 1].kind == "WORD" or toks[end_idx + 1] == _Tok("OP", "*"))
                ):
                    chain.append(toks[end_idx + 1])
                    end_idx += 2
                col_tok = chain[-1]
                tbl_tok = chain[-2]
                target_tbl = alias_to_table.get(tbl_tok.val, tbl_tok.val)
                if col_tok.kind == "WORD" and target_tbl in table_col_slots:
                    mapped_col = table_col_slots[target_tbl].get(col_tok.val, col_tok.val)
                    col_tok = _Tok("WORD", mapped_col)
                if single_table and (
                    tbl_tok.val in single_table_names or target_tbl in single_table_names
                ):
                    rewritten.append(col_tok)
                    idx = end_idx
                    continue
                if len(chain) > 2 or tbl_tok.val in alias_to_table or col_tok != chain[-1]:
                    rewritten.extend([_Tok("WORD", target_tbl), _Tok("OP", "."), col_tok])
                    idx = end_idx
                    continue
        elif (
            sole_slot_map
            and tok.kind == "WORD"
            and tok.val in sole_slot_map
            and not (rewritten and rewritten[-1] in (_Tok("OP", "."), _Tok("WORD", "as")))
            and not (idx + 1 < len(toks) and toks[idx + 1] == _Tok("OP", "("))
        ):
            rewritten.append(_Tok("WORD", sole_slot_map[tok.val]))
            idx += 1
            continue
        rewritten.append(tok)
        idx += 1
    toks = rewritten

    # 5. Strip SELECT projection column aliases and inline them into GROUP BY / HAVING / ORDER BY.
    select_aliases: dict[str, list[_Tok]] = {}
    alias_slots: dict[str, str] = {}
    from_idx = None
    depth = 0
    for idx, tok in enumerate(toks):
        if tok == _Tok("OP", "("):
            depth += 1
        elif tok == _Tok("OP", ")"):
            depth = max(0, depth - 1)
        elif depth == 0 and idx > 0 and tok == _Tok("WORD", "from"):
            from_idx = idx
            break

    if from_idx is not None and toks[0] == _Tok("WORD", "select"):
        sel_start = 1
        prefix = [toks[0]]
        if sel_start < from_idx and toks[sel_start] in (_Tok("WORD", "distinct"), _Tok("WORD", "all")):
            prefix.append(toks[sel_start])
            sel_start += 1
        proj_items = _split_top_level(toks[sel_start:from_idx], _Tok("OP", ","))
        new_proj: list[_Tok] = []
        for p_idx, item in enumerate(proj_items):
            if p_idx > 0:
                new_proj.append(_Tok("OP", ","))
            stripped = list(item)
            alias_name: str | None = None
            if (
                len(stripped) >= 3
                and stripped[-2] == _Tok("WORD", "as")
                and stripped[-1].kind == "WORD"
            ):
                alias_name = stripped[-1].val
                expr = stripped[:-2]
                if expr:
                    select_aliases[alias_name] = expr
                    stripped = expr
            elif (
                len(stripped) >= 2
                and stripped[-1].kind == "WORD"
                and stripped[-1].val not in _SQL_CLAUSE_KEYWORDS
                and (
                    stripped[-2] == _Tok("OP", ")")
                    or (
                        stripped[-2].kind == "WORD"
                        and stripped[-2].val not in _SQL_CLAUSE_KEYWORDS
                    )
                )
            ):
                alias_name = stripped[-1].val
                expr = stripped[:-1]
                if expr:
                    select_aliases[alias_name] = expr
                    stripped = expr
            if alias_name:
                alias_slots[alias_name] = f"col_{p_idx + 1}"
            new_proj.extend(stripped)
        toks = prefix + new_proj + toks[from_idx:]

    # 6. Normalize clauses after FROM: inline SELECT aliases in GROUP/HAVING/ORDER,
    # and sort commutative AND predicates in ON, WHERE, and HAVING.
    result: list[_Tok] = []
    idx = 0
    depth = 0
    n = len(toks)
    while idx < n:
        tok = toks[idx]
        if tok == _Tok("OP", "("):
            depth += 1
            result.append(tok)
            idx += 1
            continue
        if tok == _Tok("OP", ")"):
            depth = max(0, depth - 1)
            result.append(tok)
            idx += 1
            continue

        if depth == 0 and tok in (_Tok("WORD", "where"), _Tok("WORD", "having"), _Tok("WORD", "on")):
            clause_kw = tok
            result.append(clause_kw)
            j = idx + 1
            cdepth = 0
            while j < n:
                t = toks[j]
                if t == _Tok("OP", "("):
                    cdepth += 1
                elif t == _Tok("OP", ")"):
                    cdepth = max(0, cdepth - 1)
                elif cdepth == 0 and t.kind == "WORD" and (
                    t.val in _CLAUSE_STARTERS
                    or (clause_kw == _Tok("WORD", "on") and t.val in (
                        "join", "left", "right", "full", "cross", "natural", "inner"
                    ))
                ):
                    break
                j += 1
            expr = toks[idx + 1:j]
            if clause_kw == _Tok("WORD", "having") and select_aliases:
                expr = _expand_select_aliases(expr, select_aliases)
            result.extend(_normalize_boolean_expr(expr))
            idx = j
            continue

        if depth == 0 and tok in (_Tok("WORD", "group"), _Tok("WORD", "order")):
            result.append(tok)
            j = idx + 1
            if j < n and toks[j] == _Tok("WORD", "by"):
                result.append(toks[j])
                j += 1
            start = j
            cdepth = 0
            while j < n:
                t = toks[j]
                if t == _Tok("OP", "("):
                    cdepth += 1
                elif t == _Tok("OP", ")"):
                    cdepth = max(0, cdepth - 1)
                elif cdepth == 0 and t.kind == "WORD" and t.val in _CLAUSE_STARTERS:
                    break
                j += 1
            clause_body = toks[start:j]
            if select_aliases:
                clause_body = _expand_select_aliases(clause_body, select_aliases)
            if tok == _Tok("WORD", "order"):
                clause_body = _strip_redundant_asc(clause_body)
            result.extend(clause_body)
            idx = j
            continue

        result.append(tok)
        idx += 1

    return _finish(cte_prefix + result, alias_slots)


def _expand_select_aliases(tokens: list[_Tok], aliases: dict[str, list[_Tok]]) -> list[_Tok]:
    out: list[_Tok] = []
    for idx, tok in enumerate(tokens):
        prev_is_dot = idx > 0 and tokens[idx - 1] == _Tok("OP", ".")
        next_is_paren = idx + 1 < len(tokens) and tokens[idx + 1] == _Tok("OP", "(")
        if (
            tok.kind == "WORD"
            and tok.val in aliases
            and not prev_is_dot
            and not next_is_paren
        ):
            out.extend(aliases[tok.val])
        else:
            out.append(tok)
    return out


def _normalize_sql_flat(sql: str) -> str:
    """Fast literal/whitespace normalization for inline fragment matching."""
    text = _STRING_LITERAL.sub("'?'", sql or "")
    text = _BQ_DQUOTE_PREFIXED_LITERAL.sub("'?'", text)
    text = _BQ_DQUOTE_VALUE_LITERAL.sub(r"\1'?'", text)
    text = _NUMBER_LITERAL.sub("?", text)
    return _WHITESPACE.sub(" ", text).strip().rstrip(";").strip().lower()


def _contains_bounded(needle: str, haystack: str) -> bool:
    """True when `needle` appears in `haystack` on identifier token boundaries.

    Prevents prefix or suffix identifier collisions such as `from orders`
    matching `from orders_archive`.
    """
    if not needle or not haystack:
        return False
    nlen = len(needle)
    hlen = len(haystack)
    first_word = needle[0].isalnum() or needle[0] == "_"
    last_word = needle[-1].isalnum() or needle[-1] == "_"
    start = 0
    while True:
        pos = haystack.find(needle, start)
        if pos < 0:
            return False
        left_ok = (
            not first_word
            or pos == 0
            or not (haystack[pos - 1].isalnum() or haystack[pos - 1] == "_")
        )
        end = pos + nlen
        right_ok = (
            not last_word
            or end == hlen
            or not (haystack[end].isalnum() or haystack[end] == "_")
        )
        if left_ok and right_ok:
            return True
        start = pos + 1


def normalize_sql(sql: str) -> str:
    """SQL reduced to its canonical structural shape.

    Masks string and numeric literals, strips comments and identifier quotes,
    canonicalizes JOIN/IN/comparison syntax, resolves and strips table and
    SELECT column aliases, normalizes CTE and derived-table names, and sorts
    commutative top-level AND predicates so aliased or reordered template twins
    produce the same canonical shape.
    """
    tokens = _tokenize_sql(sql)
    if not tokens:
        return ""
    if tokens[0] in (_Tok("WORD", "select"), _Tok("WORD", "with")):
        return _format_tokens(_normalize_select_tokens(tokens))
    # Non-SELECT fragment: still collapse literals/comments/whitespace cleanly.
    return _format_tokens(_collapse_in_lists(_normalize_join_keywords(tokens)))


def normalize_question(question: str) -> str:
    """Question reduced to comparable words: punctuation dropped, folded."""
    text = _PUNCTUATION.sub(" ", (question or "").lower())
    return _WHITESPACE.sub(" ", text).strip()


def _stem_word(word: str) -> str:
    """Lightweight deterministic English stemmer and synonym canonicalizer."""
    w = _QUESTION_SYNONYMS.get(word, word)
    if len(w) > 4 and w.endswith("ies"):
        w = w[:-3] + "y"
    elif len(w) > 4 and w.endswith("sses"):
        w = w[:-2]
    elif len(w) > 5 and w.endswith("ing"):
        base = w[:-3]
        if len(base) >= 3 and base[-1] == base[-2]:
            base = base[:-1]
        w = base
    elif len(w) > 4 and w.endswith("ed") and w not in ("cancelled", "returned", "shipped", "completed", "closed"):
        base = w[:-2]
        if len(base) >= 3 and base[-1] == base[-2]:
            base = base[:-1]
        w = base
    elif len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is", "as")):
        w = w[:-1]
    return _QUESTION_SYNONYMS.get(w, w)


def question_content_tokens(question: str) -> list[str]:
    """Ordered normalized content tokens of a question (stop words and bare
    numbers removed, light stemming and domain synonym folding applied).
    Supports Unicode word characters across non-English questions."""
    raw_words = re.findall(r"[^\W_]+", (question or "").lower())
    out: list[str] = []
    for w in raw_words:
        if w.isdigit() or re.fullmatch(r"\d+(?:st|nd|rd|th)", w):
            continue
        if w in _QUESTION_STOP_WORDS:
            continue
        stemmed = _stem_word(w)
        if not stemmed or stemmed in _QUESTION_STOP_WORDS:
            continue
        out.append(stemmed)
    return out


def question_similarity(
    q1: str,
    q2: str,
    *,
    idf: dict[str, float] | None = None,
) -> float:
    """Similarity in [0.0, 1.0] between two questions over normalized content
    tokens and bigrams (plus optional IDF-weighted cosine similarity).

    Returns 0.0 when either question has too few content tokens or when the two
    questions name conflicting analytical operators (e.g. "total" vs "average").
    """
    t1 = question_content_tokens(q1)
    t2 = question_content_tokens(q2)
    if len(t1) < _MIN_CONTENT_TOKENS or len(t2) < 3:
        return 0.0

    s1, s2 = set(t1), set(t2)
    ops1 = s1 & _ANALYTICAL_OPERATORS
    ops2 = s2 & _ANALYTICAL_OPERATORS
    if ops1 and ops2 and not (ops1 & ops2):
        return 0.0

    union_u = s1 | s2
    j1 = len(s1 & s2) / len(union_u) if union_u else 0.0

    b1 = set(zip(t1, t1[1:]))
    b2 = set(zip(t2, t2[1:]))
    union_b = b1 | b2
    j2 = len(b1 & b2) / len(union_b) if union_b else 0.0

    if idf:
        c1: dict[str, float] = {}
        c2: dict[str, float] = {}
        for tok in t1:
            c1[tok] = c1.get(tok, 0.0) + idf.get(tok, 1.0)
        for tok in t2:
            c2[tok] = c2.get(tok, 0.0) + idf.get(tok, 1.0)
        dot = sum(c1[k] * c2[k] for k in c1.keys() & c2.keys())
        n1 = math.sqrt(sum(v * v for v in c1.values()))
        n2 = math.sqrt(sum(v * v for v in c2.values()))
        cos = dot / (n1 * n2) if (n1 > 0 and n2 > 0) else 0.0
        # High content-token overlap with reordered phrases still scores well.
        return max(0.55 * j1 + 0.20 * j2 + 0.25 * cos, 0.70 * j1 + 0.30 * j2)

    return 0.72 * j1 + 0.28 * j2


_SQL_START_LINE = re.compile(r"^\s*(?:sql\s*:\s*)?(?:with\b|select\b)", re.I)
_FENCED_BLOCK = re.compile(r"```(?:sql)?\s*\n([\s\S]*?)```", re.I)
_PROSE_PREFIX_STOP = re.compile(
    r"^\s*(?:q\s*:|question\s*:|note\s*:|notes\s*:|use\s+it\b|explanation\s*:|#+|\-\s+\")",
    re.I,
)
_INLINE_SQL = re.compile(
    r"\b(?:with\s+[A-Za-z_]\w*\s+as\s*\([\s\S]*?\)\s*select\b|select\b)[^\n;]+",
    re.I,
)


def _split_sql_statements(block: str) -> list[str]:
    """Split a SQL code block on semicolons outside string literals and comments."""
    stmts: list[str] = []
    buf: list[str] = []
    for m in _SQL_LEX.finditer(block or ""):
        tok = m.group()
        if m.lastgroup == "op" and tok == ";":
            chunk = "".join(buf).strip()
            if chunk:
                stmts.append(chunk)
            buf = []
        else:
            buf.append(tok)
    tail = "".join(buf).strip()
    if tail:
        stmts.append(tail)
    return stmts


def _extract_sql_candidates(text: str) -> list[str]:
    """Extract candidate SQL statements from mixed prose/markdown context."""
    candidates: list[str] = []
    if not text:
        return candidates

    # 1. Fenced code blocks.
    for match in _FENCED_BLOCK.finditer(text):
        block = match.group(1).strip()
        for stmt in _split_sql_statements(block):
            stmt = stmt.strip()
            if stmt and re.match(r"^(?:with|select)\b", stmt, re.I):
                candidates.append(stmt)

    # 2. Line-grouped SQL blocks (e.g. `SQL: SELECT ...` or multi-line SELECT).
    lines = text.splitlines()
    buf: list[str] = []
    capturing = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            if capturing and buf:
                candidates.append("\n".join(buf))
                buf = []
                capturing = False
            continue
        if _SQL_START_LINE.match(line):
            if capturing and buf:
                candidates.append("\n".join(buf))
                buf = []
            cleaned = re.sub(r"^\s*sql\s*:\s*", "", line, flags=re.I)
            buf = [cleaned]
            capturing = True
            if cleaned.rstrip().endswith(";"):
                candidates.append("\n".join(buf))
                buf = []
                capturing = False
            continue
        if capturing:
            if not stripped or _PROSE_PREFIX_STOP.match(line):
                candidates.append("\n".join(buf))
                buf = []
                capturing = False
                continue
            buf.append(line)
            if stripped.endswith(";"):
                candidates.append("\n".join(buf))
                buf = []
                capturing = False
    if capturing and buf:
        candidates.append("\n".join(buf))

    # 3. Inline SELECT/WITH snippets inside prose sentences.
    for match in _INLINE_SQL.finditer(text):
        snippet = match.group(0).strip().rstrip(" .;")
        if snippet:
            candidates.append(snippet)

    return candidates


def _extract_question_candidates(text: str) -> list[str]:
    """Segment context into sentence/line units for question-paraphrase matching."""
    units: list[str] = []
    if not text:
        return units
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("```"):
            continue
        # Skip obvious SQL lines.
        if re.match(r"^(?:sql\s*:|select\b|from\b|where\b|group\s+by\b|order\s+by\b|join\b|inner\s+join\b|left\s+join\b)", line, re.I):
            continue
        cleaned = re.sub(r"^(?:[-*]\s*|#+\s*|(?:q|question|faq)\s*:\s*)", "", line, flags=re.I).strip()
        if cleaned:
            units.append(cleaned)
            # Also split multi-sentence lines on terminal punctuation.
            parts = [p.strip() for p in re.split(r"[.?!]+", cleaned) if p.strip()]
            if len(parts) > 1:
                units.extend(parts)
    return units


# Similarity threshold for flagging a paraphrased question leak.
# This is a lexical token/bigram overlap heuristic (not a semantic model):
# at 0.68 it keeps false positives below 5% on distinct questions and catches
# close lexical or synonym-swapped rewordings, while free-form paraphrases
# that replace most vocabulary are often missed.
_QUESTION_SIMILARITY_THRESHOLD = 0.68


@dataclass(frozen=True)
class LeakFinding:
    """One gold whose question or SQL was found inside the context bundle."""

    gold_id: str
    kind: str  # "question" or "sql"
    detail: str


@dataclass(frozen=True)
class LeakageReport:
    """Whether the context under test contains the answers being scored."""

    findings: list[LeakFinding]
    n_golds: int
    n_context_chars: int

    @property
    def clean(self) -> bool:
        return not self.findings

    @property
    def leaked_ids(self) -> set[str]:
        return {f.gold_id for f in self.findings}

    def summary(self) -> str:
        if self.clean:
            return (
                f"no leakage: none of {self.n_golds} golds appear in "
                f"{self.n_context_chars:,} characters of context"
            )
        by_kind: dict[str, int] = {}
        for finding in self.findings:
            by_kind[finding.kind] = by_kind.get(finding.kind, 0) + 1
        lines = [
            f"LEAKAGE: {len(self.leaked_ids)} of {self.n_golds} golds appear in "
            f"the context bundle",
            "  " + ", ".join(f"{k}: {v}" for k, v in sorted(by_kind.items())),
            "",
            "  Any lift measured on these questions is memorization, not",
            "  understanding. Remove them from the context, or score on a",
            "  holdout that was never curated against.",
            "",
        ]
        for finding in self.findings[:10]:
            lines.append(f"  {finding.gold_id:<12} {finding.kind:<9} {finding.detail}")
        if len(self.findings) > 10:
            lines.append(f"  ... and {len(self.findings) - 10} more")
        return "\n".join(lines)


def _compute_idf(docs: list[list[str]]) -> dict[str, float]:
    n = len(docs)
    if n <= 1:
        return {}
    df: dict[str, int] = {}
    for tokens in docs:
        for tok in set(tokens):
            df[tok] = df.get(tok, 0) + 1
    return {tok: math.log((n + 1.0) / (count + 1.0)) + 1.0 for tok, count in df.items()}


def check_leakage(
    golds: list[tuple[str, str, str]],
    context: str | None,
    retrieved: dict[str, str] | None = None,
    *,
    question_threshold: float = _QUESTION_SIMILARITY_THRESHOLD,
) -> LeakageReport:
    """Look for gold questions and gold SQL inside a context bundle.

    Args:
        golds: (id, question, gold_sql) triples being scored.
        context: everything the agent is given at runtime, concatenated.
        retrieved: when a retriever chose the context per question,
            `{question_id: text}`. Each question is checked against the shared
            context plus its own retrieved text; reserved questions not in
            `retrieved` are checked against the union of all context.
        question_threshold: minimum content-token / n-gram similarity in [0, 1]
            to flag a paraphrased question leak.

    Detection checks both structural SQL equivalence (stripping table/column
    aliases, normalizing CTEs/subqueries, sorting commutative AND predicates,
    masking literals) and normalized question similarity (verbatim substring
    plus content-token / bigram Jaccard and IDF cosine similarity).
    """
    context_str = context or ""
    retrieved = retrieved or {}
    everything = "\n".join([context_str] + [retrieved[k] or "" for k in sorted(retrieved)])

    # Precompute normalized SQL shapes and question units per unique text blob.
    blob_cache: dict[str, tuple[set[str], str, str, list[str], dict[str, float]]] = {}

    def _index_blob(text: str) -> tuple[set[str], str, str, list[str], dict[str, float]]:
        if text not in blob_cache:
            sql_shapes = {
                shape
                for cand in _extract_sql_candidates(text)
                if (shape := normalize_sql(cand))
            }
            flat_sql = _normalize_sql_flat(text)
            q_flat = normalize_question(text)
            q_units = _extract_question_candidates(text)
            all_docs = [question_content_tokens(u) for u in q_units] + [
                question_content_tokens(q) for _, q, _ in golds
            ]
            idf = _compute_idf([d for d in all_docs if d])
            blob_cache[text] = (sql_shapes, flat_sql, q_flat, q_units, idf)
        return blob_cache[text]

    findings: list[LeakFinding] = []
    for gold_id, question, gold_sql in golds:
        text = f"{context_str}\n{retrieved[gold_id] or ''}" if gold_id in retrieved else everything
        sql_shapes, flat_sql, q_flat, q_units, idf = _index_blob(text)

        shape = normalize_sql(gold_sql)
        flat_gold = _normalize_sql_flat(gold_sql)
        sql_leaked = False
        if shape and (
            shape in sql_shapes
            or any(_contains_bounded(shape, cand) for cand in sql_shapes)
        ):
            sql_leaked = True
            findings.append(
                LeakFinding(gold_id, "sql", f"gold SQL structural match: {shape[:60]}...")
            )
        elif flat_gold and _contains_bounded(flat_gold, flat_sql):
            sql_leaked = True
            findings.append(
                LeakFinding(gold_id, "sql", f"gold SQL appears verbatim: {flat_gold[:60]}...")
            )

        words = normalize_question(question)
        if len(words.split()) >= _MIN_QUESTION_WORDS and _contains_bounded(words, q_flat):
            findings.append(
                LeakFinding(gold_id, "question", f'question appears verbatim: "{words[:60]}..."')
            )
        elif not sql_leaked and len(words.split()) >= _MIN_QUESTION_WORDS:
            best_sim = 0.0
            best_unit = ""
            for unit in q_units:
                sim = question_similarity(question, unit, idf=idf)
                if sim > best_sim:
                    best_sim = sim
                    best_unit = unit
            if best_sim >= question_threshold:
                findings.append(
                    LeakFinding(
                        gold_id,
                        "question",
                        f'question paraphrase ({best_sim:.2f}): "{best_unit[:60]}..."',
                    )
                )
    return LeakageReport(
        findings=findings, n_golds=len(golds), n_context_chars=len(everything or "")
    )


# The default split seed. ITS VALUE MUST NEVER CHANGE, whatever the project is
# called. The split is a hash of the gold id plus this string, and the whole
# point is stability: "adding questions never moves an existing one across the
# line, so a holdout score stays comparable across an engagement." Change this
# and every existing curate/holdout split reshuffles, which silently puts every
# committed result on a different split.
SPLIT_SEED = "trueness"


def _hash_position(seed: str, gold_id: str) -> float:
    digest = hashlib.sha256(f"{seed}:{gold_id}".encode()).hexdigest()
    return int(digest[:8], 16) / 0xFFFFFFFF


def _load_registry(registry: dict[str, str] | pathlib.Path | str | None) -> dict[str, str]:
    if registry is None:
        return {}
    if isinstance(registry, dict):
        return dict(registry)
    path = pathlib.Path(registry)
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"split registry {path} must be a JSON object")
    return {str(k): str(v) for k, v in raw.items()}


def _save_registry(registry: dict[str, str] | pathlib.Path | str | None,
                   assignments: dict[str, str]) -> None:
    if registry is None:
        return
    if isinstance(registry, dict):
        registry.update(assignments)
        return
    from .io_atomic import atomic_write_json

    atomic_write_json(pathlib.Path(registry), assignments, indent=2, sort_keys=True)


def split_golds(
    gold_ids: list[str],
    holdout_fraction: float = 0.3,
    seed: str = SPLIT_SEED,
    family_of: "dict[str, str] | None" = None,
    spent: "set[str] | None" = None,
    external_context: str = "",
    registry: "dict[str, str] | pathlib.Path | str | None" = None,
) -> tuple[list[str], list[str]]:
    """Split gold ids into (curate_against, hold_out), deterministically and
    monotonically.

    `external_context` is a REASON, and giving one reserves every gold: the
    working half comes back empty. It exists for context nobody in the loop
    authored, where a split protects against nothing.

    Hashing each id independently (never slicing a family's sorted list by
    `len(family) * holdout_fraction`) guarantees monotonic stability as the
    gold set grows: adding questions to any family NEVER moves an existing gold
    from curate to holdout or from holdout to curate.

    When `registry` is supplied (a dict or path to a JSON file), previously
    assigned ids stay permanently pinned to their recorded split, and any new
    ids are recorded atomically on return. When `family_of` is combined with a
    persisted `registry`, brand-new multi-member families whose hashes all fell
    on one side can be balanced on first registration while every already-pinned
    id remains permanently fixed.

    `spent` is ids that must NOT be reserved: they always land in the working
    (curate) half.
    """
    if external_context:
        if not external_context.strip():
            raise ValueError(
                "external_context needs a reason, not an empty string: "
                "reserving every gold changes what the numbers mean and the "
                "claim has to be attributable")
        return [], list(gold_ids)
    if not 0.0 < holdout_fraction < 1.0:
        raise ValueError("holdout_fraction must be between 0 and 1")

    spent = spent or set()
    pinned = _load_registry(registry)
    assignments: dict[str, str] = dict(pinned)
    curate: list[str] = []
    holdout: list[str] = []

    if not family_of:
        for gold_id in gold_ids:
            if gold_id in spent:
                curate.append(gold_id)
                assignments[gold_id] = "curate"
                continue
            if gold_id in pinned and pinned[gold_id] in ("curate", "holdout"):
                side = pinned[gold_id]
            else:
                side = "holdout" if _hash_position(seed, gold_id) < holdout_fraction else "curate"
                assignments[gold_id] = side
            (holdout if side == "holdout" else curate).append(gold_id)
        _save_registry(registry, assignments)
        return curate, holdout

    # Stratified ordering with strictly monotonic per-ID assignment.
    # Every ID's split is decided solely by (pinned registry entry, if any) or
    # its independent per-ID hash `_hash_position(seed, gold_id)`, so adding
    # new golds to any family NEVER shifts an existing gold across the line.
    families: dict[str, list[str]] = {}
    for gold_id in gold_ids:
        if gold_id in spent:
            curate.append(gold_id)
            assignments[gold_id] = "curate"
            continue
        families.setdefault(family_of.get(gold_id) or "", []).append(gold_id)

    for _family, members in sorted(families.items()):
        ordered = sorted(
            members,
            key=lambda g: hashlib.sha256(f"{seed}:{g}".encode()).hexdigest(),
        )
        # First honor any pinned assignments; assign unpinned members by per-ID hash.
        family_sides: dict[str, str] = {}
        unpinned: list[str] = []
        for gold_id in ordered:
            if gold_id in pinned and pinned[gold_id] in ("curate", "holdout"):
                family_sides[gold_id] = pinned[gold_id]
            else:
                side = "holdout" if _hash_position(seed, gold_id) < holdout_fraction else "curate"
                family_sides[gold_id] = side
                unpinned.append(gold_id)

        # If a persisted registry is active and a brand-new family of size >= 2
        # (no members previously pinned) landed wholly on one side, balance one
        # member so the family is represented on both sides; once persisted in
        # `registry`, that assignment is permanently pinned for all future runs.
        if registry is not None and len(ordered) >= 2 and len(unpinned) == len(ordered):
            sides = set(family_sides.values())
            if sides == {"curate"}:
                family_sides[ordered[0]] = "holdout"
            elif sides == {"holdout"}:
                family_sides[ordered[-1]] = "curate"

        for gold_id in ordered:
            side = family_sides[gold_id]
            assignments[gold_id] = side
            (holdout if side == "holdout" else curate).append(gold_id)

    _save_registry(registry, assignments)
    return curate, holdout
