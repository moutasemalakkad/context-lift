# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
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
    source_file: str = ""
    source_line: int | None = None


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
    file: str = ""
    source_file: str = ""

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
# Hyphens are permitted only on the project segment of a 3- or 4-part BigQuery
# identifier, never on a 2-part `table.col` (blocks prose like `Closed-Won.x`).
_IDENTIFIER = re.compile(
    r"(?<![\w.-])`?("
    r"[A-Za-z_][\w-]*(?:\.[A-Za-z_]\w*){2,3}"
    r"|[A-Za-z_]\w*\.[A-Za-z_]\w*"
    r")`?(?![\w-]|\.[A-Za-z_0-9])"
)
_STRICT_IDENT_PART = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Scoped table reference inside prose rules: `on `proj.ds.table`` / `in table` / `from table`
_ON_TABLE = re.compile(
    r"\b(?:on|in|from)\s+`?("
    r"[A-Za-z_][\w-]*(?:\.[A-Za-z_]\w*){2}"
    r"|[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?"
    r")`?(?![\w-]|\.[A-Za-z_0-9])",
    re.IGNORECASE,
)

# Bare column referenced in a SQL predicate or aggregate inside an ONBOARDING/bullet rule.
# Enforces real identifier boundaries (no leading dot or hyphen like `.Won` or `Closed-Won`)
# and requires a SQL predicate RHS (literal, number, bool/null, IN (...), LIKE 'LIT',
# IS [NOT] NULL/TRUE/FALSE, or BETWEEN) so prose like `Open pipeline = stage_cd NOT IN ...`
# or `Revenue is calculated` never leaks bogus column names.
_PREDICATE_COL = re.compile(
    r"(?<![\w.-])`?([A-Za-z_][A-Za-z0-9_]*)`?\s*(?:"
    r"(?:=|<>|!=|<=|>=|<|>)\s*(?:'LIT'|-?\d+(?:\.\d+)?\b|"
    r"\b(?:TRUE|FALSE|NULL|CURRENT_DATE|CURRENT_TIMESTAMP)\b|(?:DATE|TIMESTAMP)\s+'LIT')"
    r"|\b(?:NOT\s+)?IN\s*\("
    r"|\b(?:NOT\s+)?I?LIKE\s+'LIT'"
    r"|\bIS\s+(?:NOT\s+)?(?:NULL|TRUE|FALSE)\b"
    r"|\b(?:NOT\s+)?BETWEEN\s+(?:'LIT'|-?\d+(?:\.\d+)?\b)"
    r")",
    re.IGNORECASE,
)
_AGG_COL = re.compile(
    r"\b(?:SUM|AVG|COUNT|MIN|MAX)\s*\(\s*(?:DISTINCT\s+)?`?([A-Za-z_][A-Za-z0-9_]*)`?\s*\)",
    re.IGNORECASE,
)
_QUOTED_LIT = re.compile(r"'((?:[^']|'')*)'|\"([^\"]+)\"")

_PRED_INTRODUCERS = frozenset({
    "where", "and", "or", "not", "when", "if", "then", "else", "on", "in",
    "from", "means", "with", "without", "having", "has", "have", "uses",
    "use", "using", "require", "requires", "requiring", "filter", "filters",
    "filtering", "exclude", "excludes", "excluding", "include", "includes",
    "including", "keep", "keeps", "only", "for", "of", "by", "to", "that",
    "which", "set", "check", "checks", "ensure", "ensures", "assert",
    "match", "matches", "is", "are", "be", "the", "a", "an", "all", "any",
    "every", "rows", "records", "entries", "items",
})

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
        ident_parts = ident.split(".")
        if len(ident_parts) != 2 or not all(_STRICT_IDENT_PART.match(p) for p in ident_parts):
            continue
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
        if not _STRICT_IDENT_PART.match(leaf) or leaf.lower() in _PROSE_NOT_TABLES:
            continue
        # Prefer explicit dotted names (`proj.ds.dim_location`) or backticked names.
        table_match = leaf
        if "." in cand or f"`{cand}`" in text:
            break
    if not table_match:
        return []

    cols: list[str] = []
    for m in _PREDICATE_COL.finditer(masked_lits):
        col = m.group(1)
        if not _STRICT_IDENT_PART.match(col):
            continue
        if col.lower() in _PROSE_NOT_COLUMNS or col.lower() == table_match.lower():
            continue
        is_backticked = masked_lits[m.start()] == "`"
        before = masked_lits[: m.start()]
        prev_word = re.search(r"([A-Za-z_][A-Za-z0-9_-]*)[ \t]+$", before)
        if (
            prev_word
            and not is_backticked
            and "_" not in col
            and prev_word.group(1).lower() not in _PRED_INTRODUCERS
        ):
            continue
        if col not in cols:
            cols.append(col)
    for col in _AGG_COL.findall(masked_lits):
        if not _STRICT_IDENT_PART.match(col):
            continue
        if col.lower() in _PROSE_NOT_COLUMNS or col.lower() == table_match.lower():
            continue
        if col not in cols:
            cols.append(col)
    return [f"{table_match}.{col}" for col in cols]


_SOURCE_FILE_MARKER = re.compile(
    r"^<!--\s*([^\s<>]+\.(?:md|txt|ya?ml|json))\s*-->$",
    re.IGNORECASE,
)


def parse_rules(text: str, source_file: str = "") -> list[Rule]:
    """Parse attributable rules out of a context file across all 4 formats:

      (a) arrow rules: `- "phrase" -> TABLE.COL` or `- phrase -> TABLE.COL`
      (b) ONBOARDING rules: `- "word" means ... on TABLE`
      (c) profile rules: `- table.col is one of: "A", "B"`
      (d) Markdown bullets citing qualified `table.column` or explicit enum
          literal lists (2+ quoted enum values or `exactly '...'`).

    Tracks `<!-- filename.md -->` block headers (emitted when reading a spec
    directory) so each rule carries its `source_file` and per-file `source_line`
    while `line_no` stays the 1-based line index in `text`.

    Non-rule prose and bare-column bullets with no table name (`- every query
    filters status = 'active'`) are skipped and counted by
    `count_rule_lines_without_identifier`.
    """
    rules: list[Rule] = []
    current_source = str(source_file or "").strip()
    current_file_line = 0
    for line_no, raw_line in enumerate((text or "").splitlines(), start=1):
        line = raw_line.strip()
        marker = _SOURCE_FILE_MARKER.match(line)
        if marker:
            current_source = marker.group(1).strip()
            current_file_line = 0
            continue
        current_file_line += 1
        if not line:
            continue

        file_line = current_file_line if current_source else None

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
                    source_file=current_source,
                    source_line=file_line,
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
                    source_file=current_source,
                    source_line=file_line,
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
                    source_file=current_source,
                    source_line=file_line,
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
                    source_file=current_source,
                    source_line=file_line,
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


_SQL_STRING_OR_COMMENT = re.compile(
    r"'(?:[^']|'')*'|\"[^\"]*\"|--[^\n]*|/\*[\s\S]*?\*/|\#[^\n]*"
)


def _strip_sql_comments_preserving_strings(sql: str) -> str:
    """Strip SQL comments outside quoted string literals so `--`, `/*`, or `#`
    inside a string literal (e.g. `'Order #123'` or `'A--B'`) is never cut."""
    def _repl(match: re.Match[str]) -> str:
        tok = match.group(0)
        if tok.startswith(("'", '"')):
            return tok
        return " "
    return _SQL_STRING_OR_COMMENT.sub(_repl, sql or "")


def _mask_comments_and_strings(sql: str) -> str:
    """Replace SQL comments and single-quoted literals with spaces/empty string
    in a single lexical pass, preserving structure for table/alias/column parsing."""
    def _repl(match: re.Match[str]) -> str:
        tok = match.group(0)
        if tok.startswith("'"):
            return " '' "
        if tok.startswith('"'):
            return tok
        return " "
    return _SQL_STRING_OR_COMMENT.sub(_repl, sql or "")


def sql_tokens(sql: str) -> set[str]:
    """Uppercased identifier-shaped tokens in one SQL string."""
    return {t.upper() for t in _SQL_TOKEN.findall(sql or "")}


def sql_literals(sql: str) -> set[str]:
    """String literals in one SQL string, as written: a case change
    ('Under Construction' -> 'under construction') is the change that
    breaks a query, so it must not be normalized away here."""
    cleaned = _strip_sql_comments_preserving_strings(sql)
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


# SQL predicate carrying string, numeric, or boolean literal(s) with operator polarity.
_SQL_PREDICATE_FULL = re.compile(
    r"(?<![\w.])(?:(?P<prefix>`[^`]+`|\"[^\"]+\"|[A-Za-z_][A-Za-z0-9_]*)\s*\.\s*)?"
    r"(?P<col>`[^`]+`|\"[^\"]+\"|[A-Za-z_][A-Za-z0-9_]*)"
    r"\s*(?P<op>=|<>|!=|\bNOT\s+IN\b|\bIN\b|\bNOT\s+LIKE\b|\bILIKE\b|\bLIKE\b|\bIS\s+NOT\b|\bIS\b)\s*"
    r"(?P<rhs>"
    r"\(\s*(?:'(?:[^']|'')*'|\"[^\"]*\"|-?\d+(?:\.\d+)?|\bTRUE\b|\bFALSE\b)"
    r"(?:\s*,\s*(?:'(?:[^']|'')*'|\"[^\"]*\"|-?\d+(?:\.\d+)?|\bTRUE\b|\bFALSE\b))*\s*\)"
    r"|'(?:[^']|'')*'|\"[^\"]*\"|-?\d+(?:\.\d+)?\b|\b(?:TRUE|FALSE)\b"
    r")",
    re.IGNORECASE,
)
_SQL_RHS_SCALAR = re.compile(
    r"'((?:[^']|'')*)'|\"([^\"]*)\"|(-?\d+(?:\.\d+)?)\b|\b(TRUE|FALSE)\b",
    re.IGNORECASE,
)

# Utility / shared lookup tables and cross-cutting filter columns (S9).
_UTILITY_TABLE_RE = re.compile(
    r"(?:^|_)(?:FX|FOREX|EXCHANGE_RATES?|CURRENCY_RATES?|RATES_DAILY|"
    r"CALENDAR|DATE_DIM|DIM_DATE|DIM_CALENDAR|DIM_TIME|TIME_DIM|"
    r"DIM_CURRENCY|DIM_FX|DIM_COMPANY|DIM_ENTITY|COMPANIES_LOOKUP|"
    r"FX_RATES|EXCHANGE_RATE)(?:$|_)",
    re.IGNORECASE,
)
_SHARED_FILTER_COLUMNS = frozenset({
    "COMPANY_CODE", "COMPANY_ID", "ENTITY_CODE", "ENTITY_ID",
    "LEGAL_ENTITY", "LEGAL_ENTITY_ID", "LEGAL_ENTITY_CODE",
    "ORG_ID", "TENANT_ID", "CURRENCY_CODE", "CURRENCY", "CCY",
    "FX_RATE", "FX_MULT", "EXCHANGE_MULT", "USD_RATE", "EXCHANGE_RATE", "RATE_TO_USD",
    "RATE_DATE", "AS_OF_DATE",
    "DELETED_AT", "VOIDED_AT", "CREATED_AT", "UPDATED_AT",
    "IS_DELETED", "IS_VOID", "IS_TEST", "IS_INTERNAL", "IS_INTERCOMPANY",
})
_UTILITY_TOPIC_TOKENS = frozenset({
    "fx", "forex", "exchange", "currency", "currencies", "ccy", "usd",
    "eur", "gbp", "rate", "rates", "conversion", "convert", "calendar",
    "fiscal", "date", "company", "companies", "intercompany", "entity",
    "entities", "tenant", "org", "deleted", "internal", "test", "lookup",
})
_GENERIC_METRIC_TOKENS = frozenset({
    "a", "an", "the", "of", "in", "on", "to", "for", "by", "with", "from",
    "and", "or", "is", "are", "as", "per", "all", "any", "only", "active",
    "total", "adjusted", "daily", "weekly", "monthly", "quarterly", "annual",
    "yearly", "current", "prior", "default", "standard", "valid", "new",
    "net", "gross", "count", "sum", "avg", "average", "rate", "ratio",
    "metric", "rule", "value", "values", "rows", "row", "data",
})

# Negation and polarity patterns for U-08 rule-to-SQL polarity matching.
_RULE_EXCLUDE_VERB_RE = re.compile(
    r"\b(?:exclude|excludes|excluding|omit|omits|omitting|ignore|ignores|"
    r"ignoring|drop|drops|dropping|without|never\s+include|"
    r"do\s+not\s+include|not\s+include|filters?\s+out|filtering\s+out)\b",
    re.IGNORECASE,
)
_NEGATED_PHRASE_RE = re.compile(
    r"(?:\bnon[-_\s]+[a-z][a-z0-9_-]*"
    r"|\bnot\s+[a-z][a-z0-9_-]*"
    r"|\b(?:exclude|excludes|excluding|omit|omits|omitting|ignore|ignores|"
    r"ignoring|drop|drops|dropping|without|never\s+include|do\s+not\s+include|"
    r"filter\s+out|filtering\s+out)\b"
    r"|\b(?:inactive|disabled|invalid|unverified|unpaid|unfulfilled|"
    r"canceled|cancelled|voided|void|churned|deleted|negative|"
    r"noncarcinogenic|nonoperating)\b)",
    re.IGNORECASE,
)
_NEGATED_PREFIX_STEM_RE = re.compile(
    r"\b(?:non[-_\s]+|not\s+)([a-z][a-z0-9_]{2,})\b",
    re.IGNORECASE,
)
_NEGATED_ADJECTIVE_STEMS = {
    "inactive": "active",
    "disabled": "enabled",
    "invalid": "valid",
    "unverified": "verified",
    "unpaid": "paid",
    "unfulfilled": "fulfilled",
    "noncarcinogenic": "carcinogenic",
    "nonoperating": "operating",
    "negative": "positive",
}
_POSITIVE_VALUES = frozenset({
    "+", "y", "yes", "true", "t", "1", "positive", "pos",
    "active", "enabled", "valid", "operating", "carcinogenic",
    "billable", "recurring", "verified", "paid",
})
_NEGATIVE_VALUES = frozenset({
    "-", "n", "no", "false", "f", "0", "negative", "neg",
    "inactive", "disabled", "invalid", "non-operating", "non_operating",
    "nonoperating", "non-carcinogenic", "non_carcinogenic", "noncarcinogenic",
    "cancelled", "canceled", "void", "voided", "deleted", "churned",
    "unpaid", "unverified", "unfulfilled",
})
_EXTRA_COL_DETAIL_RE = re.compile(
    r"different column count:\s*gold\s+(\d+),\s*prediction\s+(\d+)",
    re.IGNORECASE,
)


def _norm_sql_op(op_raw: str) -> str:
    cleaned = re.sub(r"\s+", " ", (op_raw or "").strip().upper())
    if cleaned in ("!=", "<>", "NOT IN", "NOT LIKE", "IS NOT"):
        return "!="
    return "="


def _extract_rhs_values(rhs: str) -> set[str]:
    vals: set[str] = set()
    for sq, dq, num, boolean in _SQL_RHS_SCALAR.findall(rhs or ""):
        if sq:
            vals.add(sq.replace("''", "'"))
        elif dq:
            vals.add(dq)
        elif num:
            vals.add(num)
        elif boolean:
            vals.add(boolean.upper())
    return vals


def _extract_sql_predicates(sql: str) -> dict[tuple[str, str], set[tuple[str, str]]]:
    """Map resolved `(TABLE, COLUMN)` pairs to `(op_norm, value)` predicates."""
    tables, alias_to_table, _ = _parse_sql_tables_and_aliases(sql)
    cleaned = _SQL_COMMENTS.sub(" ", sql or "")
    out: dict[tuple[str, str], set[tuple[str, str]]] = {}

    for match in _SQL_PREDICATE_FULL.finditer(cleaned):
        raw_prefix = match.group("prefix")
        col = _strip_quotes(match.group("col")).upper()
        if not col or col in _SQL_KEYWORDS:
            continue
        op_norm = _norm_sql_op(match.group("op"))
        vals = _extract_rhs_values(match.group("rhs"))
        if not vals:
            continue
        entries = {(op_norm, v) for v in vals}
        if raw_prefix:
            prefix = _strip_quotes(raw_prefix).split(".")[-1].upper()
            table = alias_to_table.get(prefix, prefix)
            out.setdefault((table, col), set()).update(entries)
        elif len(tables) == 1:
            sole = next(iter(tables))
            out.setdefault((sole, col), set()).update(entries)
        elif tables:
            for table in tables:
                out.setdefault((table, col), set()).update(entries)
    return out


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


def _value_polarity(val: str, negated_stems: set[str] | None = None) -> int:
    """Return +1 for clearly positive values, -1 for negative values, 0 for neutral."""
    norm = (val or "").strip().lower()
    if not norm:
        return 0
    if norm in _NEGATIVE_VALUES or norm.startswith(("non-", "non_")):
        return -1
    if norm in _POSITIVE_VALUES:
        return 1
    if negated_stems and norm in negated_stems:
        return 1
    return 0


def _rule_subject_text(rule: Rule) -> str:
    """Return the subject/phrase portion of a rule line for polarity and topic checks."""
    body = re.sub(r"\s+#.*$", "", rule.text or "").strip()
    body = re.sub(r"^\s*[-*]\s+", "", body)
    if rule.format in ("arrow", "onboarding") and rule.phrase:
        return rule.phrase
    for sep in ("->", " means ", " refers to "):
        idx = body.lower().find(sep)
        if idx > 0:
            return body[:idx].strip().strip('"').strip()
    return body


def _extract_rule_predicates(rule: Rule) -> set[tuple[str, str, str]]:
    """Extract `(COL_UPPER, op_norm, value)` predicates declared inside a rule."""
    body = re.sub(r"\s+#.*$", "", rule.text or "")
    preds: set[tuple[str, str, str]] = set()
    for clause in body.split(";"):
        for match in _SQL_PREDICATE_FULL.finditer(clause):
            col = _strip_quotes(match.group("col")).upper()
            if not col or col in _SQL_KEYWORDS:
                continue
            op_norm = _norm_sql_op(match.group("op"))
            prefix = clause[: match.start()]
            # English exclusion prefix ("Exclude rows where status = 'VOID'")
            # flips positive `=` to exclusion `!=` without double-negating `!=`.
            if op_norm == "=" and _RULE_EXCLUDE_VERB_RE.search(prefix):
                op_norm = "!="
            for val in _extract_rhs_values(match.group("rhs")):
                preds.add((col, op_norm, val))
    return preds


def _negated_stems(rule: Rule) -> set[str]:
    """Extract positive root words negated by a rule's phrase (e.g. `non-carcinogenic` -> `carcinogenic`)."""
    subj = _rule_subject_text(rule)
    combined = f"{rule.phrase or ''} {subj}"
    stems: set[str] = set()
    for match in _NEGATED_PREFIX_STEM_RE.finditer(combined):
        stems.add(match.group(1).lower())
    for tok in re.findall(r"[a-z]+", combined.lower()):
        if tok in _NEGATED_ADJECTIVE_STEMS:
            stems.add(_NEGATED_ADJECTIVE_STEMS[tok])
    return stems


def _is_multi_value_enum_rule(rule: Rule, rule_preds: set[tuple[str, str, str]]) -> bool:
    """True when a rule documents multiple enum values (neutral across values)."""
    if rule.format == "profile":
        return True
    if len(rule.literals) >= 2 and not rule_preds:
        return True
    # Multi-clause mapping documenting both positive and negative values on one line
    # (e.g. `"carcinogenic" -> label = '+'; "non-carcinogenic" -> label = '-'`).
    if rule_preds:
        pols = {_value_polarity(v) for _, op, v in rule_preds if op == "="}
        if 1 in pols and -1 in pols:
            return True
    return False


def _rule_polarity(rule: Rule, rule_preds: set[tuple[str, str, str]]) -> int:
    """Return -1 for negated/exclusion rules, +1 for explicitly positive rules, 0 for neutral."""
    if _is_multi_value_enum_rule(rule, rule_preds):
        if rule_preds and all(op == "!=" for _, op, _ in rule_preds):
            return -1
        return 0
    subj = _rule_subject_text(rule)
    phrase_text = f"{rule.phrase or ''} {subj}"
    if _NEGATED_PHRASE_RE.search(phrase_text):
        return -1
    if rule_preds:
        neg_stems = _negated_stems(rule)
        eff = []
        for _col, op, val in rule_preds:
            if op == "!=":
                eff.append(-1)
            else:
                eff.append(_value_polarity(val, neg_stems))
        if eff and all(p == -1 for p in eff):
            return -1
        if eff and all(p == 1 for p in eff):
            return 1
    return 0


def _pred_val_matches(a: str, b: str) -> bool:
    if a == b:
        return True
    al, bl = a.lower(), b.lower()
    if al in ("true", "false") and al == bl:
        return True
    return False


def _pair_predicates_compatible(
    rule_pol: int,
    rule_preds: set[tuple[str, str, str]],
    neg_stems: set[str],
    pair: tuple[str, str],
    added_preds: set[tuple[str, str]],
    n_rule_pairs: int,
) -> bool:
    """Verify SQL predicate polarity/values introduced on `pair` do not contradict `rule`."""
    if not added_preds:
        return True
    col = pair[1]
    col_preds = {(op, val) for c, op, val in rule_preds if c == col}
    if not col_preds and n_rule_pairs == 1 and rule_preds:
        col_preds = {(op, val) for _, op, val in rule_preds}

    compatible_any = False
    for sql_op, sql_val in added_preds:
        # 1. Explicit predicate match on same column & operator & value
        if any(sql_op == rop and _pred_val_matches(sql_val, rval) for rop, rval in col_preds):
            compatible_any = True
            continue
        # 2. Explicit operator inversion on the same literal (e.g. rule `!= 'cancelled'` vs SQL `= 'cancelled'`)
        if any(sql_op != rop and _pred_val_matches(sql_val, rval) for rop, rval in col_preds):
            continue
        # 3. Negated rule (`non-carcinogenic`, `not active`, `exclude cancelled`, `inactive`, `non-operating`)
        #    must NOT be credited/blamed for positive `col = '+'` / positive-value predicates.
        if rule_pol == -1 and sql_op == "=":
            vp = _value_polarity(sql_val, neg_stems)
            if vp > 0:
                continue
            # If the negated rule explicitly defines specific negative value(s) or
            # exclusions on this column (e.g. `label = '-'` or `status != 'cancelled'`),
            # an unrelated positive equality (`label = '+'` or `status = 'Complete'`) does not match.
            if col_preds and vp >= 0:
                continue
        compatible_any = True
    return compatible_any


def _compute_shared_schema(
    rules: list[Rule],
    rule_pairs_map: dict[str, set[tuple[str, str]]],
) -> tuple[set[str], set[str]]:
    """Identify shared utility/lookup tables and cross-cutting filter columns (S9)."""
    shared_tables: set[str] = set()
    shared_columns: set[str] = set(_SHARED_FILTER_COLUMNS)

    table_partners: dict[str, set[str]] = {}
    table_multi_rule_count: dict[str, int] = {}
    col_multi_rule_count: dict[str, int] = {}

    for r in rules:
        pairs = rule_pairs_map[r.id]
        tables = {t for t, _ in pairs}
        cols = {c for _, c in pairs}
        for t in tables:
            if _UTILITY_TABLE_RE.search(t):
                shared_tables.add(t)
        if len(tables) >= 2:
            for t in tables:
                table_multi_rule_count[t] = table_multi_rule_count.get(t, 0) + 1
                table_partners.setdefault(t, set()).update(tables - {t})
        if len(cols) >= 2:
            for c in cols:
                col_multi_rule_count[c] = col_multi_rule_count.get(c, 0) + 1

    # Any table co-occurring with >= 2 distinct other fact tables across >= 2 rules
    # acts as a shared lookup/dimension table for this ruleset.
    for t, count in table_multi_rule_count.items():
        if count >= 2 and len(table_partners.get(t, set())) >= 2:
            shared_tables.add(t)

    # Any column appearing across >= 2 multi-column rules alongside other columns
    # acts as a shared cross-cutting filter/join column.
    for c, count in col_multi_rule_count.items():
        if count >= 2:
            shared_columns.add(c)

    return shared_tables, shared_columns


def _word_tokens(text: str) -> set[str]:
    return {t.lower() for t in re.findall(r"[A-Za-z][A-Za-z0-9]*", text or "") if len(t) > 1}


def _ident_word_tokens(ident: str) -> set[str]:
    return {p.lower() for p in re.split(r"[^A-Za-z0-9]+", ident or "") if len(p) > 1}


def _rule_topic_tokens(rule: Rule) -> set[str]:
    subj = _rule_subject_text(rule)
    return _word_tokens(subj)


def _rule_is_about_shared_pairs(
    rule: Rule,
    matched_pairs: set[tuple[str, str]],
    with_sql: str,
    question_text: str = "",
) -> bool:
    """True when a rule whose only matched pairs are shared/utility tables or columns
    is genuinely a utility rule for that table/column OR aligns with the query's metric."""
    if rule.format == "profile":
        return True
    topic = _rule_topic_tokens(rule)
    if not topic:
        return True
    matched_words: set[str] = set()
    for t, c in matched_pairs:
        matched_words |= _ident_word_tokens(t) | _ident_word_tokens(c)
    if topic & (matched_words | _UTILITY_TOPIC_TOKENS):
        return True
    # Otherwise this is a domain/metric rule (e.g. "Active ARR", "Adjusted Net Revenue")
    # whose only dotted reference happened to be a shared lookup table or column.
    # Require distinctive metric-term alignment with the question or non-utility SQL tokens.
    distinctive = topic - _GENERIC_METRIC_TOKENS
    if not distinctive:
        return False
    query_tokens = _word_tokens(question_text)
    sql_non_utility = _ident_word_tokens(with_sql) - matched_words - _UTILITY_TOPIC_TOKENS
    return bool(distinctive & (query_tokens | sql_non_utility))


def _is_extra_column_mismatch(detail: str) -> bool:
    match = _EXTRA_COL_DETAIL_RE.search(detail or "")
    return bool(match) and int(match.group(2)) > int(match.group(1))


def _phrase_in_literal(phrase: str, literal: str) -> bool:
    """Word-boundary match so `'active'` never falsely matches `'inactive'`."""
    p = (phrase or "").strip().lower()
    lit = (literal or "").lower()
    if not p or not lit:
        return False
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(p)}(?![a-z0-9])", lit))


def attribute(
    ablation: AblationReport,
    sql_without: dict[str, str],
    sql_with: dict[str, str],
    rules: list[Rule],
    n_rule_lines_without_identifier: int = 0,
    *,
    questions: dict[str, str] | None = None,
    failure_details: dict[str, str] | None = None,
) -> AttributionReport:
    """Map each flip in an ablation to the rules that plausibly caused it.

    Matching is strictly table-qualified via SQL FROM/JOIN alias resolution,
    predicate polarity compatibility (U-08), and shared utility/lookup table
    gating (S9):
    - `introduced_identifier`: a qualified `(TABLE, COLUMN)` (or `(DATASET, TABLE)`)
      named by the rule was introduced in `with_sql`. Never matches an uncoupled
      bare column name (like `status` on another table), a bare table name
      without its column, or an unrelated metric rule sharing only a utility
      lookup table (`fx_rates_daily`) or shared filter column (`company_code`).
    - `literal_changed_on_rule_column`: a predicate on one of the rule's
      qualified `(TABLE, COLUMN)` pairs carries a polarity-compatible new literal
      in `with_sql`.
    - `rule_literal_introduced`: an exact enum literal listed in the rule was
      introduced on the rule's qualified column (with matching polarity) or
      anywhere in `new_literals` for table-less enum-list rules.
    - `phrase_in_literal`: the rule's business phrase appears on word boundaries
      inside a new literal in `with_sql` (scoped to the rule's tables when the
      rule names any).
    """
    per_rule_broke: dict[str, list[str]] = {r.id: [] for r in rules}
    per_rule_fixed: dict[str, list[str]] = {r.id: [] for r in rules}
    per_rule_introduced: dict[str, set[str]] = {r.id: set() for r in rules}
    per_rule_signals: dict[str, set[str]] = {r.id: set() for r in rules}
    per_rule_weight: dict[str, int] = {r.id: 0 for r in rules}
    rule_by_id = {r.id: r for r in rules}
    rule_pairs_map = {r.id: _rule_pairs(r) for r in rules}
    rule_tables_map = {
        r.id: {t for t, _ in rule_pairs_map[r.id]} for r in rules
    }
    shared_tables, shared_columns = _compute_shared_schema(rules, rule_pairs_map)
    rule_preds_map = {r.id: _extract_rule_predicates(r) for r in rules}
    rule_pol_map = {r.id: _rule_polarity(r, rule_preds_map[r.id]) for r in rules}
    rule_neg_stems_map = {r.id: _negated_stems(r) for r in rules}

    rule_primary_pairs_map: dict[str, set[tuple[str, str]]] = {}
    rule_shared_pairs_map: dict[str, set[tuple[str, str]]] = {}
    for r in rules:
        pairs = rule_pairs_map[r.id]
        s_pairs = {(t, c) for t, c in pairs if t in shared_tables or c in shared_columns}
        p_pairs = pairs - s_pairs
        rule_shared_pairs_map[r.id] = s_pairs
        rule_primary_pairs_map[r.id] = p_pairs

    unattributed_broke: list[str] = []
    unattributed_fixed: list[str] = []
    q_map = questions or {}
    detail_map = failure_details or {}

    # At K > 1, a question marked "unstable" by per_question_status flipped in
    # both directions (or varied within unchanged context) across reps. Exclude
    # unstable base questions from deterministic broke/fixed attribution so the
    # same question is never blamed as both broke and fixed.
    unstable_bases: set[str] = set()
    if (ablation.n_reps or 1) > 1 and ablation.per_question:
        unstable_bases = {
            str(entry.get("id") or "")
            for entry in ablation.per_question
            if entry.get("status") == "unstable"
        }
    effective_broke_ids = tuple(
        oid for oid in ablation.broke_ids if oid.split("#rep")[0] not in unstable_bases
    )
    effective_fixed_ids = tuple(
        oid for oid in ablation.fixed_ids if oid.split("#rep")[0] not in unstable_bases
    )

    for is_broke, flip_ids, per_rule, unattributed in (
        (True, effective_broke_ids, per_rule_broke, unattributed_broke),
        (False, effective_fixed_ids, per_rule_fixed, unattributed_fixed),
    ):
        for observation_id in flip_ids:
            base_qid = observation_id.split("#rep")[0]
            with_sql = sql_with.get(observation_id, "")
            without_sql = sql_without.get(observation_id, "")
            q_text = q_map.get(observation_id) or q_map.get(base_qid) or ""
            fail_detail = detail_map.get(observation_id) or detail_map.get(base_qid) or ""
            extra_col_miss = is_broke and _is_extra_column_mismatch(fail_detail)

            with_pairs, with_tables = _extract_sql_qualified_pairs(with_sql)
            without_pairs, without_tables = _extract_sql_qualified_pairs(without_sql)
            introduced_pairs = with_pairs - without_pairs

            with_col_lits = _extract_sql_column_literals(with_sql)
            without_col_lits = _extract_sql_column_literals(without_sql)
            with_preds = _extract_sql_predicates(with_sql)
            without_preds = _extract_sql_predicates(without_sql)
            new_literals = sql_literals(with_sql) - sql_literals(without_sql)

            flip_candidates: list[tuple[int, Rule, set[str], set[str]]] = []
            for rule in rules:
                signals: set[str] = set()
                r_pairs = rule_pairs_map[rule.id]
                r_tables = rule_tables_map[rule.id]
                r_primary_pairs = rule_primary_pairs_map[rule.id]
                r_shared_pairs = rule_shared_pairs_map[rule.id]
                r_preds = rule_preds_map[rule.id]
                r_pol = rule_pol_map[rule.id]
                r_neg_stems = rule_neg_stems_map[rule.id]

                matched_pairs: set[tuple[str, str]] = set()
                cand_introduced: set[str] = set()
                pred_lit_hit_pairs: set[tuple[str, str]] = set()

                # 1. Qualified `(TABLE, COLUMN)` or `(DATASET, TABLE)` introduced.
                pair_hits = r_pairs & introduced_pairs
                compatible_pair_hits: set[tuple[str, str]] = set()
                for pair in pair_hits:
                    added_preds = with_preds.get(pair, set()) - without_preds.get(pair, set())
                    if not _pair_predicates_compatible(
                        r_pol, r_preds, r_neg_stems, pair, added_preds, len(r_pairs)
                    ):
                        continue
                    compatible_pair_hits.add(pair)
                if compatible_pair_hits:
                    signals.add("introduced_identifier")
                    matched_pairs |= compatible_pair_hits
                    for table, col in compatible_pair_hits:
                        cand_introduced.add(f"{table}.{col}")
                        if table not in without_tables:
                            cand_introduced.add(table)

                # 2. Predicate literal changed on one of the rule's qualified columns.
                if (new_literals or with_preds != without_preds) and r_pairs:
                    for pair in r_pairs:
                        after_lits = with_col_lits.get(pair, set())
                        before_lits = without_col_lits.get(pair, set())
                        added_preds = with_preds.get(pair, set()) - without_preds.get(pair, set())
                        lit_changed = bool(after_lits and after_lits != before_lits)
                        if not lit_changed and not added_preds:
                            continue
                        if not _pair_predicates_compatible(
                            r_pol, r_preds, r_neg_stems, pair, added_preds, len(r_pairs)
                        ):
                            continue
                        if lit_changed:
                            signals.add("literal_changed_on_rule_column")
                            matched_pairs.add(pair)
                            pred_lit_hit_pairs.add(pair)

                # 3. Exact enum literal from the rule introduced into SQL.
                if rule.literals and new_literals:
                    if r_pairs:
                        # Scoped strictly to predicates on this rule's qualified column(s).
                        for pair in r_pairs:
                            added_col_lits = with_col_lits.get(pair, set()) - without_col_lits.get(pair, set())
                            added_preds = with_preds.get(pair, set()) - without_preds.get(pair, set())
                            if any(lit in added_col_lits for lit in rule.literals):
                                if not _pair_predicates_compatible(
                                    r_pol, r_preds, r_neg_stems, pair, added_preds, len(r_pairs)
                                ):
                                    continue
                                signals.add("rule_literal_introduced")
                                matched_pairs.add(pair)
                                pred_lit_hit_pairs.add(pair)
                    else:
                        if any(lit in new_literals for lit in rule.literals):
                            signals.add("rule_literal_introduced")

                # 4. Business phrase became a string literal in with_sql (scoped
                # to the rule's tables when the rule names any).
                phrase_lit_hit = False
                if (
                    rule.phrase
                    and new_literals
                    and any(_phrase_in_literal(rule.phrase, literal) for literal in new_literals)
                    and (not r_tables or bool(r_tables & with_tables))
                ):
                    signals.add("phrase_in_literal")
                    phrase_lit_hit = True

                if not signals:
                    continue

                # S9 relevance gate: prevent blaming/crediting unrelated metric rules
                # solely because of a shared utility/FX lookup table or shared filter column.
                if matched_pairs and not phrase_lit_hit and matched_pairs <= r_shared_pairs:
                    if r_primary_pairs:
                        # Metric rule has its own primary fact-table/metric columns:
                        # require at least one primary pair to be present in with_sql.
                        if not (r_primary_pairs & with_pairs):
                            continue
                        # If the only SQL change was adding a shared column (e.g. extra SELECT
                        # display column) with no new table and no predicate literal change on
                        # that column, do not blame the metric rule.
                        if not pred_lit_hit_pairs and with_tables == without_tables and with_preds == without_preds:
                            continue
                    else:
                        # Rule only carries shared/utility pairs: allow attribution only if
                        # the rule is dedicated to that utility/shared concept OR aligns with
                        # the query's metric/domain.
                        if not _rule_is_about_shared_pairs(rule, matched_pairs, with_sql, q_text):
                            continue

                # Extra-column mismatch guard: when a strict-scoring regression is solely an
                # extra display column (same tables, same predicates), avoid blaming unrelated
                # metric rules whose primary columns were not introduced.
                if (
                    extra_col_miss
                    and not phrase_lit_hit
                    and with_tables == without_tables
                    and with_preds == without_preds
                    and r_primary_pairs
                    and not (r_primary_pairs & introduced_pairs)
                ):
                    continue

                primary_matched = matched_pairs - r_shared_pairs
                primary_pred_hit = pred_lit_hit_pairs - r_shared_pairs
                if primary_pred_hit:
                    weight = 4
                elif primary_matched:
                    weight = 3
                elif phrase_lit_hit or ("rule_literal_introduced" in signals and not r_pairs):
                    weight = 2
                else:
                    weight = 1
                flip_candidates.append((weight, rule, cand_introduced, signals))

            # Prefer domain/metric-specific rules over ubiquitous shared-column bystanders
            # (`deleted_at`, `company_code`, `fx_mult`) when both match the same flip.
            if any(w >= 2 for w, _, _, _ in flip_candidates):
                selected = [item for item in flip_candidates if item[0] >= 2]
            else:
                selected = flip_candidates

            if not selected:
                unattributed.append(observation_id)
            else:
                for weight, rule, cand_introduced, signals in selected:
                    per_rule[rule.id].append(observation_id)
                    per_rule_introduced[rule.id] |= cand_introduced
                    per_rule_signals[rule.id] |= signals
                    per_rule_weight[rule.id] += weight

    def _impact_file(rule: Rule) -> str:
        line = rule.source_line if rule.source_line is not None else rule.line_no
        if rule.source_file:
            return f"{rule.source_file}:{line}" if line else rule.source_file
        return f"line {line}" if line else ""

    impacts = [
        RuleImpact(
            rule=rule_by_id[rule_id],
            broke=tuple(_collapse_reps(tuple(per_rule_broke[rule_id]))),
            fixed=tuple(_collapse_reps(tuple(per_rule_fixed[rule_id]))),
            introduced=tuple(sorted(per_rule_introduced[rule_id])),
            signals=tuple(sorted(per_rule_signals[rule_id])),
            file=_impact_file(rule_by_id[rule_id]),
            source_file=rule_by_id[rule_id].source_file,
        )
        for rule_id in per_rule_broke
        if per_rule_broke[rule_id] or per_rule_fixed[rule_id]
    ]
    impacts.sort(
        key=lambda i: (
            -len(i.broke),
            len(i.fixed) if i.broke else -len(i.fixed),
            -per_rule_weight[i.rule.id],
            i.rule.line_no,
        )
    )

    return AttributionReport(
        impacts=tuple(impacts),
        unattributed_broke=tuple(_collapse_reps(tuple(unattributed_broke))),
        unattributed_fixed=tuple(_collapse_reps(tuple(unattributed_fixed))),
        n_rules=len(rules),
        n_broke=len(_collapse_reps(effective_broke_ids)),
        n_fixed=len(_collapse_reps(effective_fixed_ids)),
        n_rule_lines_without_identifier=n_rule_lines_without_identifier,
    )
