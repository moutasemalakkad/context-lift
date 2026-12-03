# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Attribute a paired-ablation flip to the context rule that caused it.

`ablate` says the context broke 3 questions and fixed 1. The next question is
always WHICH PIECE of the context did it: a context bundle is many rules, and
the fix is editing one rule, not throwing the bundle away. This module answers
it without any model call:

1. The context is parsed into RULES across four formats: arrow glossary lines
   (`"phrase" -> table.col`), ONBOARDING `"word" means ...` lines, profile
   `table.col is one of: ...` lines, and Markdown bullets citing qualified
   `table.column` identifiers or enum literal lists.
2. For every question the ablation flipped, both arms' SQL are resolved via
   FROM/JOIN table and alias maps into qualified `(TABLE, COLUMN)` pairs and
   qualified `(TABLE, COLUMN, LITERAL)` predicates.
3. A rule is a SUSPECT for a flip only when its qualified `table.column` pair
   or exact predicate literal matches the SQL change, never on an uncoupled
   bare column name like `status` or a bare table name like `accounts` alone.

This is the cheap, deterministic tier of context attribution. The literature
calls the principled version leave-one-out (re-running the arm once per rule
removed), which costs N paid runs, so practical systems narrow the candidate
set first and only LOO the survivors (AttriBoT, arXiv 2411.15102; ProCut,
arXiv 2508.02053). The report therefore ends with the shortlist of suspect
rules worth a leave-one-out arm.

A suspect is a lead, not a verdict: two rules naming the same qualified column
are indistinguishable here, and a rule can break a question without changing a
qualified column (for example by changing a join path). Flips no rule explains
stay unattributed rather than being forced onto an unrelated rule.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .ablate import AblationReport, _collapse_reps


@dataclass(frozen=True)
class Rule:
    """One line of context mapped to qualified warehouse identifiers and/or
    exact enum literals."""

    id: str
    phrase: str
    identifiers: tuple[str, ...]
    line_no: int
    text: str
    literals: tuple[str, ...] = ()
    format: str = "arrow"


@dataclass(frozen=True)
class RuleImpact:
    """Every flip one rule is suspected of causing."""

    rule: Rule
    broke: tuple[tuple[str, int], ...]  # (question id, reps affected)
    fixed: tuple[tuple[str, int], ...]
    introduced: tuple[str, ...]  # qualified pairs (and newly introduced tables)
    # Which cheap signal tied the rule to a flip: introduced_identifier,
    # phrase_in_literal, literal_changed_on_rule_column, rule_literal_introduced.
    signals: tuple[str, ...] = ()

    @property
    def net_broke(self) -> int:
        return len(self.broke) - len(self.fixed)


@dataclass(frozen=True)
class AttributionReport:
    """Suspect rules for an ablation's flips, worst offender first."""

    impacts: tuple[RuleImpact, ...]
    unattributed_broke: tuple[tuple[str, int], ...]
    unattributed_fixed: tuple[tuple[str, int], ...]
    n_rules: int
    n_broke: int
    n_fixed: int
    # Bullet lines with no qualified `table.column` (or enum list) in them.
    n_rule_lines_without_identifier: int = 0

    def summary(self) -> str:
        head = (f"attribution: {self.n_broke} broke / {self.n_fixed} fixed, "
                f"{self.n_rules} rules in the context")
        if self.n_rule_lines_without_identifier:
            head += (f" ({self.n_rule_lines_without_identifier} more rule lines carry "
                     "no table.column and cannot be attributed)")
        lines = [head]
        offenders = [i for i in self.impacts if i.broke]
        helpers = [i for i in self.impacts if i.fixed and not i.broke]
        if offenders:
            lines.append("")
            lines.append("suspect rules for regressions (worst first):")
            for impact in offenders:
                names = ", ".join(
                    f"{qid}{f' x{n}' if n > 1 else ''}" for qid, n in impact.broke
                )
                lines.append(f"  {impact.rule.id}  {impact.rule.text}")
                detail = (
                    f"introduced: {', '.join(impact.introduced)}"
                    if impact.introduced
                    else f"signals: {', '.join(impact.signals)}"
                )
                lines.append(f"        broke {names}  ({detail})")
        if helpers:
            lines.append("")
            lines.append("rules pulling their weight:")
            for impact in helpers:
                names = ", ".join(
                    f"{qid}{f' x{n}' if n > 1 else ''}" for qid, n in impact.fixed
                )
                lines.append(f"  {impact.rule.id}  fixed {names}")
        nothing_to_match = self.n_rules == 0
        if nothing_to_match and (self.unattributed_broke or self.unattributed_fixed):
            lines.append("")
            lines.append(
                "NOTHING IN THIS CONTEXT IS ATTRIBUTABLE: "
                f"{self.n_rule_lines_without_identifier} rule line(s) and not "
                "one names a table or a column, so no flip below can be tied "
                "to a rule. This is a property of the context, not of the "
                "questions.")
            lines.append(
                "  The rules may still be working: run `classes` to price the "
                "whole set, which needs no identifiers. To learn WHICH rule "
                "did what, name the table and column each one applies to.")
        for label, items in (
            ("broke", self.unattributed_broke),
            ("fixed", self.unattributed_fixed),
        ):
            if items:
                names = ", ".join(
                    f"{qid}{f' x{n}' if n > 1 else ''}" for qid, n in items
                )
                lines.append("")
                why = ("" if nothing_to_match else
                       "  (no rule matches the SQL change: likely a "
                       "join-path or phrasing effect, not an identifier)")
                lines.append(f"unattributed {label}: {names}{why}")
        if offenders:
            lines.append("")
            lines.append(
                "next step: re-run the with-context arm with each suspect rule "
                "removed (leave-one-out), one rule at a time, worst first."
            )
        return "\n".join(lines)


# --- Rule parsing across all 4 formats ------------------------------------

# Format (a): arrow rules `- "phrase" -> targets` or `- phrase -> targets`
_ARROW_QUOTED = re.compile(r'^\s*[-*]\s*"(?P<phrase>[^"]+)"\s*->\s*(?P<targets>.+)$')
_ARROW_PLAIN = re.compile(r'^\s*[-*]\s*(?P<phrase>[^->\n]+?)\s*->\s*(?P<targets>.+)$')

# Format (b): ONBOARDING `"word" means ...` rules
_MEANS_RULE = re.compile(
    r'^\s*[-*]\s*"(?P<phrase>[^"]+)"\s+means\s+(?P<body>.+)$',
    re.IGNORECASE,
)

# Format (c): profile `table.col is one of: "A", "B", ...`
_PROFILE_RULE = re.compile(
    r"^\s*(?:[-*]\s*)?`?(?P<ident>[A-Za-z_][\w-]*(?:\.[A-Za-z_]\w*){1,3})`?"
    r"\s+is\s+one\s+of\s*:\s*(?P<values>.+)$",
    re.IGNORECASE,
)

# Format (d): generic Markdown bullet (`- ...` or `* ...`)
_BULLET_LINE = re.compile(r"^\s*[-*]\s+(?P<body>.+)$")

# A dotted identifier (`table.col`, `ds.table.col`, `proj-id.ds.table.col`).
_IDENTIFIER = re.compile(
    r"(?<![\w.-])`?([A-Za-z_][\w-]*(?:\.[A-Za-z_]\w*){1,3})`?(?![\w-])"
)

# Scoped table reference inside prose rules: `on `proj.ds.table`` / `in table` / `from table`
_ON_TABLE = re.compile(
    r"\b(?:on|in|from)\s+`?([A-Za-z_][\w-]*(?:\.[A-Za-z_]\w*){0,2})`?(?![\w-])",
    re.IGNORECASE,
)

# Bare column referenced in a predicate or aggregate inside an ONBOARDING/bullet rule.
_PREDICATE_COL = re.compile(
    r"(?<![\w.])`?([A-Za-z_][A-Za-z0-9_]*)`?\s*(?:=|<>|!=|<=|>=|<|>|\bIN\b|\bNOT\s+IN\b|\bLIKE\b|\bIS\b)",
    re.IGNORECASE,
)
_AGG_COL = re.compile(
    r"\b(?:SUM|AVG|COUNT|MIN|MAX)\s*\(\s*(?:DISTINCT\s+)?`?([A-Za-z_][A-Za-z0-9_]*)`?\s*\)",
    re.IGNORECASE,
)
_QUOTED_LIT = re.compile(r"'((?:[^']|'')*)'|\"([^\"]+)\"")

_PROSE_NOT_TABLES = frozenset({
    "the", "a", "an", "this", "that", "these", "those", "every", "all",
    "each", "any", "one", "two", "both", "order", "which", "when", "where",
    "what", "case", "time", "date", "year", "month", "day", "week", "hand",
    "usd", "cents", "percent", "percentage", "sql", "select", "table", "column",
})

_PROSE_NOT_COLUMNS = frozenset({
    "the", "a", "an", "this", "that", "it", "is", "are", "was", "were",
    "not", "and", "or", "in", "on", "of", "to", "for", "by", "from", "with",
    "where", "select", "as", "value", "values", "status_not", "means",
})

_NON_IDENT_DOT_PREFIXES = frozenset({"e", "i", "eg", "ie", "v", "vs", "mr", "ms", "dr"})


def _last_two_segments(name: str) -> str:
    """The last two dot-separated parts of a dotted name, as written."""
    parts = name.strip("`").split(".")
    return ".".join(parts[-2:])


def _leaf_segment(name: str) -> str:
    return name.strip("`").split(".")[-1]


def _extract_dotted_identifiers(text: str) -> list[str]:
    """Extract dotted `table.column` / `dataset.table` names outside quoted literals."""
    # Mask single-quoted and double-quoted literals so strings like `'v1.2'`
    # or `"a.b"` are not mistaken for SQL identifiers.
    masked = re.sub(r"'(?:[^']|'')*'|\"[^\"]*\"", " ", text or "")
    # Mask URLs so `docs.example.com` is not parsed as a table.column.
    masked = re.sub(r"https?://\S+", " ", masked)
    # Strip trailing inline comment (`# from q017`)
    masked = re.sub(r"\s+#.*$", "", masked)
    out: list[str] = []
    for raw in _IDENTIFIER.findall(masked):
        parts = raw.split(".")
        if parts[0].lower() in _NON_IDENT_DOT_PREFIXES:
            continue
        if any(p.isdigit() for p in parts):
            continue
        # Skip common filename extensions like `rules.md`, `golds.csv`, `foo.yaml`.
        if parts[-1].lower() in ("md", "csv", "json", "yaml", "yml", "sql", "txt", "py"):
            continue
        ident = _last_two_segments(raw)
        if ident not in out:
            out.append(ident)
    return out


def _extract_literals(text: str) -> tuple[str, ...]:
    """Extract string literals quoted with '...' or "..." in order, deduplicated."""
    # Ignore trailing `# comment`
    body = re.sub(r"\s+#.*$", "", text or "")
    found: list[str] = []
    for single, double in _QUOTED_LIT.findall(body):
        val = single.replace("''", "'") if single else double
        if val and val not in found:
            found.append(val)
    return tuple(found)


def _extract_scoped_table_columns(text: str) -> list[str]:
    """For prose like `cluster = 'USCA', on `proj.ds.dim_location``, pair the
    predicate/aggregate column with the named table -> `dim_location.cluster`."""
    masked_lits = re.sub(r"'(?:[^']|'')*'|\"[^\"]*\"", " 'LIT' ", text or "")
    table_match = None
    for m in _ON_TABLE.finditer(masked_lits):
        cand = m.group(1)
        leaf = _leaf_segment(cand)
        if leaf.lower() in _PROSE_NOT_TABLES:
            continue
        # Prefer explicit dotted names (`proj.ds.dim_location`) or backticked names.
        table_match = leaf
        if "." in cand or f"`{cand}`" in text:
            break
    if not table_match:
        return []

    cols: list[str] = []
    for pattern in (_PREDICATE_COL, _AGG_COL):
        for col in pattern.findall(masked_lits):
            if col.lower() in _PROSE_NOT_COLUMNS or col.lower() == table_match.lower():
                continue
            if col not in cols:
                cols.append(col)
    return [f"{table_match}.{col}" for col in cols]


def parse_rules(text: str) -> list[Rule]:
    """Parse attributable rules out of a context file across all 4 formats:

      (a) arrow rules: `- "phrase" -> TABLE.COL` or `- phrase -> TABLE.COL`
      (b) ONBOARDING rules: `- "word" means ... on TABLE`
      (c) profile rules: `- table.col is one of: "A", "B"`
      (d) Markdown bullets citing qualified `table.column` or explicit enum
          literal lists (2+ quoted enum values or `exactly '...'`).

    Non-rule prose and bare-column bullets with no table name (`- every query
    filters status = 'active'`) are skipped and counted by
    `count_rule_lines_without_identifier`.
    """
    rules: list[Rule] = []
    for line_no, raw_line in enumerate((text or "").splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue

        # (c) Profile rule: `[-] table.col is one of: "v1", "v2"`
        prof = _PROFILE_RULE.match(line)
        if prof:
            ident = _last_two_segments(prof.group("ident"))
            lits = _extract_literals(prof.group("values"))
            rules.append(
                Rule(
                    id=f"R{len(rules) + 1:03d}",
                    phrase=ident.lower(),
                    identifiers=(ident,),
                    line_no=line_no,
                    text=line,
                    literals=lits,
                    format="profile",
                )
            )
            continue

        # (a) Arrow rule: `- "phrase" -> targets` or `- phrase -> targets`
        arrow = _ARROW_QUOTED.match(line) or _ARROW_PLAIN.match(line)
        if arrow:
            phrase = arrow.group("phrase").strip().strip('"').strip().lower()
            targets = arrow.group("targets")
            idents = _extract_dotted_identifiers(targets)
            if not idents:
                idents = _extract_scoped_table_columns(targets)
            if not idents:
                continue
            lits = _extract_literals(targets)
            rules.append(
                Rule(
                    id=f"R{len(rules) + 1:03d}",
                    phrase=phrase,
                    identifiers=tuple(idents),
                    line_no=line_no,
                    text=line,
                    literals=lits,
                    format="arrow",
                )
            )
            continue

        # (b) ONBOARDING rule: `- "word" means ...`
        means = _MEANS_RULE.match(line)
        if means:
            phrase = means.group("phrase").strip().lower()
            body = means.group("body")
            # Pair `col = 'X' on proj.ds.tbl` first so `proj.ds.tbl` doesn't
            # produce a spurious `ds.tbl` pair when we already resolved `tbl.col`.
            scoped = _extract_scoped_table_columns(body)
            # Also capture any explicitly dotted `table.column` outside `on ...`
            body_without_on = _ON_TABLE.sub(" ", body) if scoped else body
            dotted = _extract_dotted_identifiers(body_without_on)
            idents = list(dict.fromkeys(dotted + scoped))
            lits = _extract_literals(body)
            if not idents and not lits:
                continue
            rules.append(
                Rule(
                    id=f"R{len(rules) + 1:03d}",
                    phrase=phrase,
                    identifiers=tuple(idents),
                    line_no=line_no,
                    text=line,
                    literals=lits,
                    format="onboarding",
                )
            )
            continue

        # (d) Markdown bullet citing qualified `table.column` or enum literals
        bullet = _BULLET_LINE.match(line)
        if bullet:
            body = bullet.group("body")
            scoped = _extract_scoped_table_columns(body)
            body_without_on = _ON_TABLE.sub(" ", body) if scoped else body
            dotted = _extract_dotted_identifiers(body_without_on)
            idents = list(dict.fromkeys(dotted + scoped))
            lits = _extract_literals(body)
            # Accept a bullet with qualified `table.column` identifiers, OR a
            # bullet explicitly listing enum literals (2+ quoted literals, or
            # explicit `enum`/`exactly` marker) without falling for bare
            # `status = 'active'` filters lacking a table name.
            is_enum_bullet = len(lits) >= 2 or (
                len(lits) == 1
                and bool(re.search(r"\b(?:enum|exactly|one\s+of|values?\s*:)\b", body, re.I))
            )
            if not idents and not is_enum_bullet:
                continue
            phrase_seed = idents[0].lower() if idents else (lits[0].lower() if lits else "")
            rules.append(
                Rule(
                    id=f"R{len(rules) + 1:03d}",
                    phrase=phrase_seed,
                    identifiers=tuple(idents),
                    line_no=line_no,
                    text=line,
                    literals=lits,
                    format="bullet",
                )
            )
    return rules


def count_rule_lines_without_identifier(text: str) -> int:
    """Bullet lines parse_rules left out: no qualified `table.column` or enum
    list to match a flip against. Reported beside the rule count, not silently
    dropped."""
    attributable = {rule.line_no for rule in parse_rules(text)}
    return sum(
        1
        for line_no, line in enumerate((text or "").splitlines(), start=1)
        if line.strip().startswith(("- ", "* ")) and line_no not in attributable
    )


# --- SQL identifier, alias, and predicate extraction ----------------------

_SQL_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SQL_LITERAL = re.compile(r"'((?:[^']|'')*)'|\"([^\"]*)\"")
_SQL_COMMENTS = re.compile(r"--[^\n]*|/\*[\s\S]*?\*/|\#[^\n]*")
_SQL_SINGLE_STRINGS = re.compile(r"'(?:[^']|'')*'")

_SQL_KEYWORDS = frozenset({
    "SELECT", "DISTINCT", "ALL", "FROM", "WHERE", "JOIN", "INNER", "LEFT",
    "RIGHT", "FULL", "OUTER", "CROSS", "NATURAL", "ON", "USING", "GROUP",
    "ORDER", "BY", "HAVING", "LIMIT", "OFFSET", "UNION", "INTERSECT", "EXCEPT",
    "QUALIFY", "WINDOW", "FETCH", "FOR", "SET", "VALUES", "INTO", "AS", "AND",
    "OR", "NOT", "IN", "IS", "NULL", "TRUE", "FALSE", "BETWEEN", "LIKE",
    "ILIKE", "CASE", "WHEN", "THEN", "ELSE", "END", "ASC", "DESC", "NULLS",
    "FIRST", "LAST", "WITH", "RECURSIVE", "OVER", "PARTITION", "ROWS", "RANGE",
    "EXISTS", "ANY", "SOME", "CAST", "EXTRACT", "YEAR", "MONTH", "DAY", "HOUR",
    "MINUTE", "SECOND", "COUNT", "SUM", "AVG", "MIN", "MAX", "ROUND", "COALESCE",
    "IFNULL", "NULLIF", "COUNTIF", "FORMAT_TIMESTAMP", "TIMESTAMP_DIFF",
    "SUBSTR", "SUBSTRING", "LOWER", "UPPER", "TRIM", "LENGTH", "REAL", "INT",
    "INT64", "FLOAT64", "STRING", "NUMERIC", "DATE", "TIMESTAMP", "DATETIME",
})

# Matches `FROM` or `JOIN` followed by a 1-, 2-, or 3-part table name (with
# optional backticks/double-quotes/brackets) and an optional `[AS] alias`.
_TABLE_REF_PART = r"(?:`[^`]+`|\"[^\"]+\"|\[[^\]]+\]|[A-Za-z_][\w-]*)"
_TABLE_REF_FULL = rf"{_TABLE_REF_PART}(?:\s*\.\s*{_TABLE_REF_PART}){{0,2}}"
_FROM_JOIN_TABLE = re.compile(
    rf"\b(?:FROM|JOIN)\s+"
    rf"(?P<table>{_TABLE_REF_FULL})"
    rf"(?:\s+(?:AS\s+)?(?P<alias>[A-Za-z_][A-Za-z0-9_]*))?",
    re.IGNORECASE,
)
_COMMA_TABLE = re.compile(
    rf",\s*(?P<table>{_TABLE_REF_FULL})"
    rf"(?:\s+(?:AS\s+)?(?P<alias>[A-Za-z_][A-Za-z0-9_]*))?",
    re.IGNORECASE,
)

# Qualified column reference `prefix.col` (including quoted segments).
_QUALIFIED_REF = re.compile(
    r"(?<![\w.])(?:`([^`]+)`|\"([^\"]+)\"|([A-Za-z_][A-Za-z0-9_]*))\s*\.\s*"
    r"(?:`([^`]+)`|\"([^\"]+)\"|([A-Za-z_][A-Za-z0-9_]*))(?![\w(])"
)

# SQL predicate carrying string literal(s): `[prefix.]col (=|!=|<>|LIKE|IN|NOT IN) ('...' | (...))`
_SQL_PREDICATE = re.compile(
    r"(?<![\w.])(?:(?P<prefix>`[^`]+`|\"[^\"]+\"|[A-Za-z_][A-Za-z0-9_]*)\s*\.\s*)?"
    r"(?P<col>`[^`]+`|\"[^\"]+\"|[A-Za-z_][A-Za-z0-9_]*)"
    r"\s*(?P<op>=|<>|!=|\bNOT\s+IN\b|\bIN\b|\bILIKE\b|\bLIKE\b)\s*"
    r"(?P<rhs>\(\s*(?:'(?:[^']|'')*'|\"[^\"]*\")(?:\s*,\s*(?:'(?:[^']|'')*'|\"[^\"]*\"))*\s*\)"
    r"|'(?:[^']|'')*'|\"[^\"]*\")",
    re.IGNORECASE,
)


def _strip_quotes(name: str) -> str:
    return name.strip().strip('`"[]').strip()


def _split_table_ref(raw: str) -> list[str]:
    """Split a possibly backtick-quoted dotted table reference into segments."""
    cleaned = raw.strip()
    if cleaned.startswith("`") and cleaned.endswith("`") and cleaned.count("`") == 2:
        return [p.strip() for p in cleaned[1:-1].split(".") if p.strip()]
    return [_strip_quotes(p) for p in cleaned.split(".") if _strip_quotes(p)]


def _mask_comments_and_strings(sql: str) -> str:
    """Replace SQL comments and single-quoted literals with spaces, preserving
    structure for table/alias/column parsing."""
    out = _SQL_COMMENTS.sub(" ", sql or "")
    out = _SQL_SINGLE_STRINGS.sub(" '' ", out)
    return out


def sql_tokens(sql: str) -> set[str]:
    """Uppercased identifier-shaped tokens in one SQL string."""
    return {t.upper() for t in _SQL_TOKEN.findall(sql or "")}


def sql_literals(sql: str) -> set[str]:
    """String literals in one SQL string, as written: a case change
    ('Under Construction' -> 'under construction') is the change that
    breaks a query, so it must not be normalized away here."""
    cleaned = _SQL_COMMENTS.sub(" ", sql or "")
    return {(a.replace("''", "'") if a else b) for a, b in _SQL_LITERAL.findall(cleaned)}


def _parse_sql_tables_and_aliases(
    sql: str,
) -> tuple[set[str], dict[str, str], set[tuple[str, str]]]:
    """Return `(tables, alias_to_table, dataset_table_pairs)` in uppercase."""
    masked = _mask_comments_and_strings(sql)
    tables: set[str] = set()
    alias_to_table: dict[str, str] = {}
    dataset_table_pairs: set[tuple[str, str]] = set()

    def _register(raw_table: str, alias: str | None) -> None:
        parts = _split_table_ref(raw_table)
        if not parts:
            return
        leaf = parts[-1].upper()
        if leaf in _SQL_KEYWORDS:
            return
        tables.add(leaf)
        alias_to_table[leaf] = leaf
        if len(parts) >= 2:
            dataset_table_pairs.add((parts[-2].upper(), leaf))
        if alias and alias.upper() not in _SQL_KEYWORDS:
            alias_to_table[alias.upper()] = leaf

    for match in _FROM_JOIN_TABLE.finditer(masked):
        _register(match.group("table"), match.group("alias"))
        # Also pick up ANSI-89 comma-joined tables immediately following FROM:
        # `FROM orders o, accounts a WHERE ...`
        pos = match.end()
        while True:
            cm = _COMMA_TABLE.match(masked, pos)
            if not cm:
                break
            _register(cm.group("table"), cm.group("alias"))
            pos = cm.end()

    return tables, alias_to_table, dataset_table_pairs


def _extract_sql_qualified_pairs(sql: str) -> tuple[set[tuple[str, str]], set[str]]:
    """Resolve SQL column references to qualified `(TABLE, COLUMN)` pairs
    (plus `(DATASET, TABLE)` pairs from FROM/JOIN) and the set of tables in
    the query.

    - Explicit `<alias>.<col>` resolves `<alias>` through FROM/JOIN aliases to
      `(TABLE, COL)`.
    - For single-table queries (`len(tables) == 1`), unqualified non-keyword
      column tokens resolve to `(sole_table, COL)`.
    - For multi-table queries, unqualified tokens are never blindly attributed
      to tables absent from the query, and qualified references bind strictly
      to their resolved table.
    """
    tables, alias_to_table, dataset_table_pairs = _parse_sql_tables_and_aliases(sql)
    masked = _mask_comments_and_strings(sql)
    pairs: set[tuple[str, str]] = set(dataset_table_pairs)

    # Remove `FROM/JOIN table_ref` spans so `dataset.table` inside FROM isn't
    # misread as a column reference on `dataset`.
    without_table_refs = _FROM_JOIN_TABLE.sub(" ", masked)

    for match in _QUALIFIED_REF.finditer(without_table_refs):
        prefix = (match.group(1) or match.group(2) or match.group(3) or "").upper()
        col = (match.group(4) or match.group(5) or match.group(6) or "").upper()
        if not prefix or not col or col in _SQL_KEYWORDS:
            continue
        if prefix in alias_to_table:
            pairs.add((alias_to_table[prefix], col))
        elif "." in prefix:
            # Backticked `ds.table`.`col`
            leaf = prefix.split(".")[-1]
            pairs.add((alias_to_table.get(leaf, leaf), col))
        else:
            pairs.add((prefix, col))

    # On single-table queries, unqualified column names unambiguously belong to
    # that single table (`SELECT DEPARTMENT_NAME FROM SIS_DEPARTMENT`).
    if len(tables) == 1:
        sole_table = next(iter(tables))
        # Strip qualified refs and function call names (`SUM(`) before scanning
        # bare column tokens.
        bare_scan = _QUALIFIED_REF.sub(" ", without_table_refs)
        bare_scan = re.sub(r"\b[A-Za-z_][A-Za-z0-9_]*\s*\(", " (", bare_scan)
        for tok in _SQL_TOKEN.findall(bare_scan):
            upper = tok.upper()
            if upper in _SQL_KEYWORDS or upper == sole_table or upper in alias_to_table:
                continue
            pairs.add((sole_table, upper))

    return pairs, tables


def _extract_sql_column_literals(sql: str) -> dict[tuple[str, str], set[str]]:
    """Map resolved `(TABLE, COLUMN)` pairs to exact literal values used in
    predicates against that column."""
    tables, alias_to_table, _ = _parse_sql_tables_and_aliases(sql)
    cleaned = _SQL_COMMENTS.sub(" ", sql or "")
    out: dict[tuple[str, str], set[str]] = {}

    for match in _SQL_PREDICATE.finditer(cleaned):
        raw_prefix = match.group("prefix")
        col = _strip_quotes(match.group("col")).upper()
        if not col or col in _SQL_KEYWORDS:
            continue
        lits = {
            (a.replace("''", "'") if a else b)
            for a, b in _SQL_LITERAL.findall(match.group("rhs"))
        }
        if not lits:
            continue

        if raw_prefix:
            prefix = _strip_quotes(raw_prefix).split(".")[-1].upper()
            table = alias_to_table.get(prefix, prefix)
            out.setdefault((table, col), set()).update(lits)
        elif len(tables) == 1:
            sole = next(iter(tables))
            out.setdefault((sole, col), set()).update(lits)
        elif tables:
            # Unqualified column in a multi-table query: bind only to tables
            # actually present in this query's FROM/JOIN, never unrelated tables.
            for table in tables:
                out.setdefault((table, col), set()).update(lits)

    return out


def _rule_pairs(rule: Rule) -> set[tuple[str, str]]:
    """Qualified `(TABLE, COLUMN)` (or `(DATASET, TABLE)`) pairs for a rule."""
    pairs: set[tuple[str, str]] = set()
    for identifier in rule.identifiers:
        table, dot, column = identifier.partition(".")
        if dot and table and column:
            pairs.add((table.upper(), column.upper()))
    return pairs


def _rule_tokens(rule: Rule) -> set[str]:
    """The table and column tokens referenced by a rule (kept for inspection
    and backward compatibility; attribution matches qualified pairs, never
    uncoupled bare tokens)."""
    tokens = set()
    for identifier in rule.identifiers:
        table, _, column = identifier.partition(".")
        if table:
            tokens.add(table.upper())
        if column:
            tokens.add(column.upper())
    return tokens


def attribute(
    ablation: AblationReport,
    sql_without: dict[str, str],
    sql_with: dict[str, str],
    rules: list[Rule],
    n_rule_lines_without_identifier: int = 0,
) -> AttributionReport:
    """Map each flip in an ablation to the rules that plausibly caused it.

    Matching is strictly table-qualified via SQL FROM/JOIN alias resolution and
    exact predicate literals:
    - `introduced_identifier`: a qualified `(TABLE, COLUMN)` (or `(DATASET, TABLE)`)
      named by the rule was introduced in `with_sql`. Never matches an uncoupled
      bare column name (like `status` on another table) or a bare table name
      without its column.
    - `literal_changed_on_rule_column`: a predicate on one of the rule's
      qualified `(TABLE, COLUMN)` pairs carries a new literal in `with_sql`.
    - `rule_literal_introduced`: an exact enum literal listed in the rule was
      introduced on the rule's qualified column (or anywhere in `new_literals`
      for table-less enum-list rules).
    - `phrase_in_literal`: the rule's business phrase appears inside a new
      literal in `with_sql` (scoped to the rule's tables when the rule names
      tables).
    """
    per_rule_broke: dict[str, list[str]] = {r.id: [] for r in rules}
    per_rule_fixed: dict[str, list[str]] = {r.id: [] for r in rules}
    per_rule_introduced: dict[str, set[str]] = {r.id: set() for r in rules}
    per_rule_signals: dict[str, set[str]] = {r.id: set() for r in rules}
    rule_by_id = {r.id: r for r in rules}
    rule_pairs_map = {r.id: _rule_pairs(r) for r in rules}
    rule_tables_map = {
        r.id: {t for t, _ in rule_pairs_map[r.id]} for r in rules
    }
    unattributed_broke: list[str] = []
    unattributed_fixed: list[str] = []

    for flip_ids, per_rule, unattributed in (
        (ablation.broke_ids, per_rule_broke, unattributed_broke),
        (ablation.fixed_ids, per_rule_fixed, unattributed_fixed),
    ):
        for observation_id in flip_ids:
            with_sql = sql_with.get(observation_id, "")
            without_sql = sql_without.get(observation_id, "")

            with_pairs, with_tables = _extract_sql_qualified_pairs(with_sql)
            without_pairs, without_tables = _extract_sql_qualified_pairs(without_sql)
            introduced_pairs = with_pairs - without_pairs

            with_col_lits = _extract_sql_column_literals(with_sql)
            without_col_lits = _extract_sql_column_literals(without_sql)
            new_literals = sql_literals(with_sql) - sql_literals(without_sql)

            matched = False
            for rule in rules:
                signals: set[str] = set()
                r_pairs = rule_pairs_map[rule.id]
                r_tables = rule_tables_map[rule.id]

                # 1. Qualified `(TABLE, COLUMN)` or `(DATASET, TABLE)` introduced.
                pair_hits = r_pairs & introduced_pairs
                if pair_hits:
                    signals.add("introduced_identifier")
                    for table, col in pair_hits:
                        per_rule_introduced[rule.id].add(f"{table}.{col}")
                        if table not in without_tables:
                            per_rule_introduced[rule.id].add(table)

                # 2. Predicate literal changed on one of the rule's qualified columns.
                if new_literals and r_pairs:
                    for pair in r_pairs:
                        after = with_col_lits.get(pair, set())
                        before = without_col_lits.get(pair, set())
                        if after and after != before:
                            signals.add("literal_changed_on_rule_column")
                            break

                # 3. Exact enum literal from the rule introduced into SQL.
                if rule.literals and new_literals:
                    if r_pairs:
                        # Scoped strictly to predicates on this rule's qualified column(s).
                        for pair in r_pairs:
                            added_col_lits = with_col_lits.get(pair, set()) - without_col_lits.get(pair, set())
                            if any(lit in added_col_lits for lit in rule.literals):
                                signals.add("rule_literal_introduced")
                                break
                    else:
                        if any(lit in new_literals for lit in rule.literals):
                            signals.add("rule_literal_introduced")

                # 4. Business phrase became a string literal in with_sql (scoped
                # to the rule's tables when the rule names any).
                if (
                    rule.phrase
                    and new_literals
                    and any(rule.phrase in literal.lower() for literal in new_literals)
                    and (not r_tables or bool(r_tables & with_tables))
                ):
                    signals.add("phrase_in_literal")

                if signals:
                    per_rule[rule.id].append(observation_id)
                    per_rule_signals[rule.id] |= signals
                    matched = True

            if not matched:
                unattributed.append(observation_id)

    impacts = [
        RuleImpact(
            rule=rule_by_id[rule_id],
            broke=tuple(_collapse_reps(tuple(per_rule_broke[rule_id]))),
            fixed=tuple(_collapse_reps(tuple(per_rule_fixed[rule_id]))),
            introduced=tuple(sorted(per_rule_introduced[rule_id])),
            signals=tuple(sorted(per_rule_signals[rule_id])),
        )
        for rule_id in per_rule_broke
        if per_rule_broke[rule_id] or per_rule_fixed[rule_id]
    ]
    impacts.sort(key=lambda i: (-len(i.broke), len(i.fixed), i.rule.line_no))

    return AttributionReport(
        impacts=tuple(impacts),
        unattributed_broke=tuple(_collapse_reps(tuple(unattributed_broke))),
        unattributed_fixed=tuple(_collapse_reps(tuple(unattributed_fixed))),
        n_rules=len(rules),
        n_broke=len(_collapse_reps(ablation.broke_ids)),
        n_fixed=len(_collapse_reps(ablation.fixed_ids)),
        n_rule_lines_without_identifier=n_rule_lines_without_identifier,
    )
