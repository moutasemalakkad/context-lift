# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Business definitions read out of a query log by counting, not by opinion.

The problem this solves. A round on one enterprise estate measured an agent
at 2 right of 18, and the failures were not vocabulary -- they were
arithmetic. The agent was asked for "the final shipping amount" and wrote
`SUM(shipping_charge)`. The answer key computed
`sum(line_total_shipping_amt) - sum(line_shipping_disc_amt)`. No glossary
entry fixes that, because the missing thing is a FORMULA.

Where the formula comes from matters more than what it says. A model can
guess one, and then an agent is being graded against a guess. A domain expert
can write one, and that is the right answer in production and was not
available. The third source is the one nobody uses: **the warehouse's own
query history already contains the formula, written by the analysts, many
times over.**

Measured on one estate's 4,000 statements of history:

    seen  34x   sum(count_of_eligible_days) - sum(count_of_oos_days)
    seen  14x   sum(line_total_shipping_amt) - sum(line_shipping_disc_amt)
    seen  11x   sum(allocated_qty) - sum(store_cancelled_qty)
    seen   7x   sum(final_shipping_amt) + sum(freight_rma_fees)
    seen   6x   sum(net_available_inventory) - sum(open_units)

The second line is the exact formula the agent got wrong, computed that way
by fourteen different queries. That is not an opinion about Acme's business;
it is Acme's business, counted.

**Frequency is the whole method, and it is also the leak defence.** A
reserved question's own SQL is in that log -- that is where the question came
from -- so mining every statement would hand the agent the answers. Two
rules stop it. Statements whose fingerprint matches a scored gold are
excluded outright. And a formula must appear `min_times` times across
DIFFERENT query shapes, because a convention repeats and one question's
answer does not.

What this deliberately does not do. It does not name the metric. `sum(a) -
sum(b)` seen 14 times is evidence that the subtraction is the convention;
calling it "final shipping amount" is a human's job and a guess if a model
does it. So the output says what the warehouse does and leaves the naming to
whoever reviews the file.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict

from .gate import _is_parameter_column, _PARAMETER_VALUE, strip_comments_preserving_strings
from .mine import fingerprint

# How many DIFFERENT query shapes must contain a formula before it is a
# convention rather than one analyst's arithmetic. Three is the lowest number
# that can be called a pattern, and on the estate this was written from it
# kept 8 formulas of 27 distinct ones.
MIN_TIMES = 3

# Column identifier with optional table alias and backtick/double quotes.
_COL_REF = r'(?:[`"]?[A-Za-z_][\w]{0,60}[`"]?\.)?[`"]?[A-Za-z_][\w]{0,60}[`"]?'
_AGG_ARG = (
    rf"(?:distinct\s+)?(?:coalesce\s*\(\s*(?:cast\s*\(\s*)?({_COL_REF})"
    rf"(?:\s+as\s+[A-Za-z0-9_(),\s]{{1,30}}\))?(?:\s*::\s*[A-Za-z0-9_()]{{1,25}})?"
    rf"\s*,\s*0(?:\.0+)?\s*\)"
    rf"|cast\s*\(\s*({_COL_REF})\s+as\s+[A-Za-z0-9_(),\s]{{1,30}}\)"
    rf"|({_COL_REF})(?:\s*::\s*[A-Za-z0-9_()]{{1,25}})?)"
)
_AGG_CALL = (
    rf"(?:(?:coalesce|nullif)\s*\(\s*)?"
    rf"\b(sum|count|avg|min|max)\s*\(\s*{_AGG_ARG}\s*\)"
    rf"(?:\s*,\s*0(?:\.0+)?\s*\))?"
)

# `sum(x) - sum(y)`, `coalesce(sum(x), 0) - coalesce(sum(y), 0)`,
# `sum(x) / nullif(sum(y), 0)`.
_FORMULA = re.compile(
    rf"{_AGG_CALL}\s*([-+*/])\s*{_AGG_CALL}",
    re.I,
)
# `safe_divide(sum(x), sum(y))`
_SAFE_DIVIDE_FORMULA = re.compile(
    rf"\bsafe_divide\s*\(\s*{_AGG_CALL}\s*,\s*{_AGG_CALL}\s*\)",
    re.I,
)
# Row-level arithmetic inside one aggregate: `sum(l.debit_amt - l.credit_amt)`,
# `sum(coalesce(a, 0) - coalesce(b, 0))`, `sum(qty * unit_price)`.
_INNER_ARG = (
    rf"(?:coalesce\s*\(\s*(?:cast\s*\(\s*)?({_COL_REF})"
    rf"(?:\s+as\s+[A-Za-z0-9_(),\s]{{1,30}}\))?(?:\s*::\s*[A-Za-z0-9_()]{{1,25}})?"
    rf"\s*,\s*0(?:\.0+)?\s*\)"
    rf"|cast\s*\(\s*({_COL_REF})\s+as\s+[A-Za-z0-9_(),\s]{{1,30}}\)"
    rf"|({_COL_REF})(?:\s*::\s*[A-Za-z0-9_()]{{1,25}})?)"
)
_INNER_FORMULA = re.compile(
    rf"\b(sum|avg|min|max)\s*\(\s*{_INNER_ARG}\s*([-+*/])\s*{_INNER_ARG}\s*\)",
    re.I,
)

# Simple CASE: `CASE col WHEN 'x' THEN 'y' ... END` (also numeric codes).
_SIMPLE_CASE_HEAD = re.compile(rf"^\s*({_COL_REF})\s+(?=when\b)", re.I)
_SIMPLE_WHEN = re.compile(
    r"\bwhen\s+(?:'([^']{1,30})'|(\d{1,12}))\s+then\s+'([^']{1,60})'", re.I)

# Searched CASE: `CASE WHEN col = 'P' THEN 'Posted' WHEN col = 'D' THEN 'Draft' END`
_SEARCHED_WHEN_EQ = re.compile(
    rf"\bwhen\s+({_COL_REF})\s*=\s*(?:'([^']{{1,30}})'|(\d{{1,12}}))\s+then\s+'([^']{{1,60}})'",
    re.I,
)
_SEARCHED_WHEN_IN = re.compile(
    rf"\bwhen\s+({_COL_REF})\s+in\s*\(([^()]{{1,160}})\)\s+then\s+'([^']{{1,60}})'",
    re.I,
)

# WHERE / ON categorical code filters: `WHERE h.status = 'POSTED'`, `!= 'VOID'`, `IN (...)`
_WHERE_CLAUSE_START = re.compile(r"\b(?:WHERE|HAVING|QUALIFY|ON)\b", re.I)
_WHERE_CLAUSE_END = re.compile(
    r"\b(?:JOIN|WHERE|HAVING|QUALIFY|GROUP\s+BY|ORDER\s+BY|LIMIT|OFFSET|"
    r"WINDOW|UNION|EXCEPT|INTERSECT|SELECT)\b|;",
    re.I,
)


def _iter_case_blocks(text: str) -> list[str]:
    """Extract balanced `CASE ... END` inner bodies without crossing END boundaries."""
    from .gate import _strip_comments_and_mask_strings
    masked = _strip_comments_and_mask_strings(text)
    stack: list[int] = []
    blocks: list[str] = []
    for match in re.finditer(r"\b(?:CASE|END)\b", masked, re.I):
        word = match.group(0).upper()
        if word == "CASE":
            stack.append(match.end())
        elif stack:
            start = stack.pop()
            blocks.append(text[start:match.start()])
    return blocks
_WHERE_EQ = re.compile(
    rf"({_COL_REF})\s*(=|!=|<>)\s*'([^']{{1,40}})'",
    re.I,
)
_WHERE_IN = re.compile(
    rf"({_COL_REF})\s+(not\s+)?in\s*\(([^()]{{1,240}})\)",
    re.I,
)
_DATE_LIKE = re.compile(r"^\d{4}[-/]\d{2}(?:[-/]\d{2})?$")


def _bare(name: str) -> str:
    """`t.line_total_shipping_amt` -> `line_total_shipping_amt`.

    Strips table aliases, backticks, and double quotes so the same column
    written in BigQuery, DuckDB, or ANSI SQL counts as one convention.
    """
    cleaned = (name or "").replace("`", "").replace('"', "").strip()
    return cleaned.rsplit(".", 1)[-1].lower()


def _first_nonempty(*values: str | None) -> str:
    for v in values:
        if v:
            return v
    return ""


def _is_code_literal(value: str) -> bool:
    text = (value or "").strip()
    if not text or len(text) > 40:
        return False
    if "%" in text or "_" == text:
        return False
    if _DATE_LIKE.match(text) or _PARAMETER_VALUE.search(text):
        return False
    return True


def _where_code_filters(text: str) -> list[tuple[str, str, str]]:
    """Extract `(bare_column, code, meaning)` triples from WHERE/HAVING/ON filters."""
    found: list[tuple[str, str, str]] = []
    for start in _WHERE_CLAUSE_START.finditer(text):
        end_match = _WHERE_CLAUSE_END.search(text, start.end())
        span = text[start.end():end_match.start() if end_match else len(text)]
        for col_raw, op, val in _WHERE_EQ.findall(span):
            col = _bare(col_raw)
            if not col or _is_parameter_column(col) or not _is_code_literal(val):
                continue
            meaning = ("excluded by default (WHERE filter)" if op in ("!=", "<>")
                       else "included by default (WHERE filter)")
            found.append((col, val.strip(), meaning))
        for col_raw, negated, body in _WHERE_IN.findall(span):
            col = _bare(col_raw)
            if not col or _is_parameter_column(col):
                continue
            meaning = ("excluded by default (WHERE filter)" if negated
                       else "included by default (WHERE filter)")
            for val in re.findall(r"'([^']{1,40})'", body):
                if _is_code_literal(val):
                    found.append((col, val.strip(), meaning))
    return found


def metric_formulas(sqls: list[str], min_times: int = MIN_TIMES,
                    exclude_fingerprints: set[str] | None = None
                    ) -> list[tuple[str, int]]:
    """Arithmetic over aggregates that many different queries agree on.

    Handles aggregate-op-aggregate (`sum(a) - sum(b)`, wrapped in COALESCE /
    NULLIF / CAST / `::type`), `safe_divide(sum(a), sum(b))`, and row-level
    arithmetic inside an aggregate (`sum(a - b)`, `sum(a * b)`).
    """
    excluded = exclude_fingerprints or set()
    shapes: dict[str, set[str]] = defaultdict(set)
    for sql in sqls:
        text = strip_comments_preserving_strings(sql or "")
        shape = fingerprint(text)
        if shape in excluded:
            continue
        for m in _FORMULA.finditer(text):
            f1 = m.group(1).lower()
            c1 = _bare(_first_nonempty(m.group(2), m.group(3), m.group(4)))
            op = m.group(5)
            f2 = m.group(6).lower()
            c2 = _bare(_first_nonempty(m.group(7), m.group(8), m.group(9)))
            if not c1 or not c2 or c1 == c2:
                continue
            shapes[f"{f1}({c1}) {op} {f2}({c2})"].add(shape)
        for m in _SAFE_DIVIDE_FORMULA.finditer(text):
            f1 = m.group(1).lower()
            c1 = _bare(_first_nonempty(m.group(2), m.group(3), m.group(4)))
            f2 = m.group(5).lower()
            c2 = _bare(_first_nonempty(m.group(6), m.group(7), m.group(8)))
            if not c1 or not c2 or c1 == c2:
                continue
            shapes[f"{f1}({c1}) / {f2}({c2})"].add(shape)
        for m in _INNER_FORMULA.finditer(text):
            fn = m.group(1).lower()
            c1 = _bare(_first_nonempty(m.group(2), m.group(3), m.group(4)))
            op = m.group(5)
            c2 = _bare(_first_nonempty(m.group(6), m.group(7), m.group(8)))
            if not c1 or not c2 or c1 == c2:
                continue
            shapes[f"{fn}({c1} {op} {c2})"].add(shape)
    return sorted(((f, len(s)) for f, s in shapes.items() if len(s) >= min_times),
                  key=lambda pair: (-pair[1], pair[0]))


def code_mappings(sqls: list[str], min_times: int = MIN_TIMES,
                  exclude_fingerprints: set[str] | None = None
                  ) -> list[tuple[str, tuple[tuple[str, str], ...], int]]:
    """Inline code tables and repeated WHERE code filters that many queries agree on.

    Returns (column, ((code, meaning), ...), shapes) most-repeated first.
    Extracts simple CASE (`CASE col WHEN '1000' THEN 'CL' ...`), searched CASE
    (`CASE WHEN col = 'P' THEN 'Posted' ...`), and repeated WHERE/ON code
    filters (`WHERE status = 'POSTED'`, `WHERE status != 'VOID'`).
    """
    excluded = exclude_fingerprints or set()
    case_shapes: dict[tuple, set[str]] = defaultdict(set)
    where_shapes: dict[tuple[str, str, str], set[str]] = defaultdict(set)

    for sql in sqls:
        text = strip_comments_preserving_strings(sql or "")
        shape = fingerprint(text)
        if shape in excluded:
            continue

        # 1 & 2. Balanced CASE ... END blocks (both simple and searched CASE)
        for body in _iter_case_blocks(text):
            head = _SIMPLE_CASE_HEAD.match(body)
            if head:
                column = head.group(1)
                pairs = tuple(sorted(set(
                    ((c_str or c_num).strip(), m.strip())
                    for c_str, c_num, m in _SIMPLE_WHEN.findall(body[head.end():])
                )))
                if len(pairs) >= 2:
                    case_shapes[(_bare(column), pairs)].add(shape)
                continue

            by_col: dict[str, list[tuple[str, str]]] = defaultdict(list)
            for col_raw, c_str, c_num, label in _SEARCHED_WHEN_EQ.findall(body):
                by_col[_bare(col_raw)].append(((c_str or c_num).strip(), label.strip()))
            for col_raw, in_body, label in _SEARCHED_WHEN_IN.findall(body):
                col = _bare(col_raw)
                for c_val in re.findall(r"'([^']{1,30})'|(\b\d{1,12}\b)", in_body):
                    code = (c_val[0] or c_val[1]).strip()
                    if code:
                        by_col[col].append((code, label.strip()))
            for col, raw_pairs in by_col.items():
                pairs = tuple(sorted(set(raw_pairs)))
                if col and len(pairs) >= 2:
                    case_shapes[(col, pairs)].add(shape)

        # 3. Repeated WHERE/ON code filters
        for col, code, meaning in _where_code_filters(text):
            where_shapes[(col, code, meaning)].add(shape)

    out: list[tuple[str, tuple[tuple[str, str], ...], int]] = []
    case_columns: set[str] = set()
    for (col, pairs), seen in case_shapes.items():
        if len(seen) >= min_times:
            out.append((col, pairs, len(seen)))
            case_columns.add(col)

    # Group surviving WHERE code filters by column (skipping columns already
    # covered by an explicit CASE vocabulary mapping).
    where_by_col: dict[str, list[tuple[str, str, set[str]]]] = defaultdict(list)
    for (col, code, meaning), seen in where_shapes.items():
        if len(seen) >= min_times and col not in case_columns:
            where_by_col[col].append((code, meaning, seen))
    for col, entries in where_by_col.items():
        pairs = tuple(sorted((code, meaning) for code, meaning, _s in entries))
        count = max(len(seen) for _c, _m, seen in entries)
        out.append((col, pairs, count))

    return sorted(out, key=lambda t: (-t[2], t[0]))


def render_metrics(formulas: list[tuple[str, int]], total_shapes: int) -> str:
    """The rules file. Every line carries its own count, so a reviewer
    disagrees with the evidence rather than with the author."""
    lines = [
        "# Metric conventions, counted from this warehouse's own query history",
        "",
        f"Read out of {total_shapes} distinct query shapes. Nothing here was",
        "written by a person or a model: each line is arithmetic that this many",
        "DIFFERENT queries agreed on, so a reader can disagree with the count",
        "rather than with an author.",
        "",
        "A formula is listed only when three or more different query shapes",
        "contain it, because a convention repeats and one analyst's arithmetic",
        "does not. Queries matching a scored question were excluded before",
        "counting, so no answer key leaked in here.",
        "",
        "The names are NOT given. `sum(a) - sum(b)` seen 14 times is evidence",
        "that the subtraction is the convention; deciding it is called \"final",
        "shipping amount\" is a person's job, and a guess if anything else does",
        "it. Add the name beside a line when you know it.",
        "",
        "## Rules",
        "",
    ]
    for formula, times in formulas:
        lines.append(f"- Compute it as `{formula}`. "
                     f"[{times} different queries in this warehouse do]")
    if not formulas:
        lines.append("- nothing repeated often enough to be a convention")
    return "\n".join(lines) + "\n"


def render_vocabulary(mappings: list[tuple[str, tuple, int]]) -> str:
    """The vocabulary file, as the spec reader expects it."""
    lines = ["# Code meanings, counted from this warehouse's own query history.",
             "# Each entry is a CASE mapping this many different queries wrote",
             "# inline. Nobody chose these; they were counted.",
             "terms:"]
    for column, pairs, times in mappings:
        for code, meaning in pairs:
            lines.append(f"  - name: \"{column} = {code}\"")
            lines.append(f"    definition: \"in {column}, {code} means "
                         f"{meaning}. Seen in {times} different queries.\"")
    if not mappings:
        lines.append("  []")
    return "\n".join(lines) + "\n"


# --- auditing an answer key against the conventions -------------------------
#
# Why this exists, and it is the finding that produced it. A round measured
# +0.0 with 19 of 19 reserved answers CHANGED by the written context, which
# means the context was read and used. One failure read like this:
#
#     the rule:       a question about a quarter means `fiscal_quarter`,
#                     not EXTRACT(QUARTER FROM ...)
#     without rules:  EXTRACT(QUARTER FROM store_open_date)
#     with rules:     d.fiscal_quarter JOIN dim_gbl_date     <- obeyed exactly
#     the ANSWER KEY: DATE_TRUNC(store_open_date, QUARTER)   <- calendar quarter
#
# The agent did what it was told and scored worse for it, because the analyst
# who wrote that key used a calendar quarter. One analyst's query is not the
# same thing as the warehouse's convention, and a round that grades a
# well-informed agent against one analyst's habits measures the habits.
#
# The project's own design document warns about exactly this and cites BIRD
# Mini-Dev, where an audit found 52.8% of golds wrong. Nobody had run that
# audit here.
#
# Every check below asks one question: does this key contradict something
# many different queries in this warehouse agree on? It names the key and the
# evidence and decides nothing. A convention seen in fourteen query shapes is
# strong evidence and still not a verdict on one question.

# A time grain computed with a calendar function, where the warehouse keeps a
# fiscal column for the same grain. `fiscal_week` and `EXTRACT(WEEK ...)`
# disagree in most retail calendars, and the gold that mixes them is not
# wrong so much as answering a different question than the one asked.
_CALENDAR_GRAIN = re.compile(
    r"\b(?:extract\s*\(\s*(week|month|quarter|year)\b"
    r"|date_trunc\s*\(\s*'(week|month|quarter|year)'"
    r"|date_trunc\s*\([^,]{1,60},\s*(week|month|quarter|year)\b)", re.I)


def golds_using_a_calendar_grain(golds: list[tuple[str, str, str]],
                                 fiscal_columns: set[str]
                                 ) -> list[tuple[str, str, str]]:
    """(gold id, the grain, the fiscal column that exists instead).

    `golds` is (id, question, sql). `fiscal_columns` is what the warehouse
    actually has, read from its own query history rather than assumed: a
    warehouse with no fiscal calendar must not be told to use one.
    """
    out = []
    for gid, question, sql in golds:
        for match in _CALENDAR_GRAIN.finditer(strip_comments_preserving_strings(sql or "")):
            grain = (match.group(1) or match.group(2) or match.group(3) or "").lower()
            column = f"fiscal_{grain}"
            if grain and column in fiscal_columns:
                out.append((gid, grain, column))
                break
    return out


def fiscal_columns_in(sqls: list[str]) -> set[str]:
    """The fiscal grain columns this warehouse actually uses."""
    from .gate import _strip_comments_and_mask_strings
    cleaned = " ".join(_strip_comments_and_mask_strings(s or "") for s in sqls)
    found = set(re.findall(r"\bfiscal_(week|month|period|quarter|half|year)\b",
                           cleaned, re.I))
    return {f"fiscal_{g.lower()}" for g in found}


def golds_using_half_a_formula(golds: list[tuple[str, str, str]],
                               formulas: list[tuple[str, int]]
                               ) -> list[tuple[str, str, str, int]]:
    """(gold id, the column it used, the convention, how many queries agree).

    A warehouse that computes something as `sum(a) - sum(b)` in fourteen
    different query shapes has a convention. A key that sums `a` alone and
    calls the result the same thing is reporting a gross figure where the
    business reports a net one, and an agent that gets it right by the
    convention scores wrong against that key.

    Only the FIRST operand is checked. `sum(b)` alone is usually a different
    question: "how much discount did we give" is a fair thing to ask, and
    flagging it would bury the real cases.
    """
    parsed = []
    for formula, times in formulas:
        match = re.fullmatch(r"(\w+)\((\w+)\)\s*([-+*/])\s*(\w+)\((\w+)\)",
                             formula)
        if match:
            parsed.append((match.group(2), match.group(5), formula, times))
            continue
        inner = re.fullmatch(r"(\w+)\((\w+)\s*([-+*/])\s*(\w+)\)", formula)
        if inner:
            parsed.append((inner.group(2), inner.group(4), formula, times))
    out = []
    for gid, _question, sql in golds:
        text = strip_comments_preserving_strings(sql or "").lower()
        for first, second, formula, times in parsed:
            if re.search(rf"\b{re.escape(first)}\b", text) \
                    and not re.search(rf"\b{re.escape(second)}\b", text):
                out.append((gid, first, formula, times))
                break
    return out


def golds_asking_the_same_question(golds: list[tuple[str, str, str]]
                                   ) -> list[tuple[str, ...]]:
    """Groups of golds whose questions read the same, with different SQL.

    One question cannot have two right answers. `review` already prints this
    at the sheet stage, and it is printed again here because on one estate it
    was printed, read, and left in -- and both members of the pair then
    failed the round for the same reason.

    It calls `review`'s own grouping rather than repeating it. A first
    version of this function wrote a second, stricter rule and found nothing
    where `review` had found a pair, which is the duplicate-implementation
    fault this project keeps paying for: two notions of "the same question"
    will disagree, and the day they disagree is the day one of them is
    trusted.
    """
    from .review import _same_question_groups
    asked = [(gid, question) for gid, question, _sql in golds if (question or "").strip()]
    return [tuple(ids) for ids in _same_question_groups(asked) if len(ids) > 1]
