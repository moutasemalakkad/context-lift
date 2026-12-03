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
import os
import pathlib
import re
from dataclasses import dataclass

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
    (?P<line_comment>--[^\n]*|\#[^\n]*)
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
    """Collapse `IN ('?', '?', ...)` and `IN (?, ?, ...)` to `IN (?)`."""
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
                placeholder = _Tok("STR", "'?'") if any(
                    t.kind == "STR" for t in inner
                ) else _Tok("NUM", "?")
                out.extend([tokens[i], _Tok("OP", "("), placeholder, _Tok("OP", ")")])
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


def _canonicalize_predicate(tokens: list[_Tok]) -> list[_Tok]:
    """Canonicalize a single predicate: unwrap outer parens, normalize
    symmetric `=` / `<>`, and orient `>` / `>=` as `<` / `<=`."""
    toks = list(tokens)
    while (
        len(toks) >= 2
        and toks[0] == _Tok("OP", "(")
        and _find_matching_paren(toks, 0) == len(toks) - 1
    ):
        toks = toks[1:-1]

    # Recursively normalize nested AND inside parens if present.
    if toks and any(t == _Tok("WORD", "and") for t in toks):
        sub_parts = _split_top_level_and(toks)
        if sub_parts and len(sub_parts) > 1:
            norm_parts = [_canonicalize_predicate(p) for p in sub_parts if p]
            norm_parts.sort(key=_format_tokens)
            rebuilt: list[_Tok] = []
            for idx, part in enumerate(norm_parts):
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
    """Sort commutative top-level AND predicates and canonicalize comparisons."""
    parts = _split_top_level_and(tokens)
    if parts is None:
        return tokens
    norm_parts = [_canonicalize_predicate(p) for p in parts if p]
    if len(norm_parts) <= 1:
        return norm_parts[0] if norm_parts else tokens
    norm_parts.sort(key=_format_tokens)
    out: list[_Tok] = []
    for idx, part in enumerate(norm_parts):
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

    # 1. Normalize CTEs: `WITH [RECURSIVE] name AS ( ... ), ... <main>`
    cte_prefix: list[_Tok] = []
    cte_map: dict[str, str] = {}
    cte_col_slots: dict[str, dict[str, str]] = {}
    i = 0
    if toks and toks[0] == _Tok("WORD", "with"):
        cte_prefix.append(toks[0])
        i = 1
        if i < len(toks) and toks[i] == _Tok("WORD", "recursive"):
            cte_prefix.append(toks[i])
            i += 1
        cte_index = 0
        while i < len(toks):
            if toks[i].kind != "WORD":
                break
            orig_name = toks[i].val
            j = i + 1
            # Optional column list: WITH cte(a, b) AS (...)
            col_list: list[_Tok] = []
            if j < len(toks) and toks[j] == _Tok("OP", "("):
                col_end = _find_matching_paren(toks, j)
                col_list = toks[j:col_end + 1]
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
            cte_index += 1
            canon_name = f"cte_{cte_index}"
            body = _replace_word_map(toks[j + 1:close], cte_map)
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
            i = close + 1
            if i < len(toks) and toks[i] == _Tok("OP", ","):
                i += 1
                continue
            break
        toks = _replace_word_map(toks[i:], cte_map)

    if not toks or toks[0] != _Tok("WORD", "select"):
        return _finish(cte_prefix + toks)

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
            is_table_ref = prev_tok in (_Tok("WORD", "from"), _Tok("WORD", "join"), _Tok("OP", "."))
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
    numbers removed, light stemming and domain synonym folding applied)."""
    raw_words = re.findall(r"[a-z0-9]+", (question or "").lower())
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


def _extract_sql_candidates(text: str) -> list[str]:
    """Extract candidate SQL statements from mixed prose/markdown context."""
    candidates: list[str] = []
    if not text:
        return candidates

    # 1. Fenced code blocks.
    for match in _FENCED_BLOCK.finditer(text):
        block = match.group(1).strip()
        for stmt in block.split(";"):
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
        snippet = match.group(0).strip()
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
    context: str,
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
    retrieved = retrieved or {}
    everything = "\n".join([context] + [retrieved[k] for k in sorted(retrieved)])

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
        text = f"{context}\n{retrieved[gold_id]}" if gold_id in retrieved else everything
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
    path = pathlib.Path(registry)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(assignments, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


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
