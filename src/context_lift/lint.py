# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Refuse written context with a visible defect, before a round is paid for.

The absence this fills. The framework gates the GOLD SET, sixteen defect
classes, and it gates LEAKAGE, so no reserved answer reaches the agent. It
had no check at all on whether the written context is any good. So a person
wrote rules blind, paid for a round, and found out afterwards. On 2026-09-12
exactly that happened: 49 rule lines, a reserved lift of minus 6.9 points,
and three of the faults were visible in the file for free before anything
ran.

WHAT THIS IS NOT, and the boundary matters more than the checks. A file that
passes every check here can still be useless. Context quality is only
knowable by measurement, which is what the rest of this tool is for. The
linter's job is narrower: stop you paying for a round whose context has a
defect you could have seen. Passing is not a certificate.

BORROWED, not invented. dbt's Semantic Layer ships three validation layers
(parsing, semantic, and data platform), and its data-platform layer is this
module's `unknown_column` check almost exactly: "whether the semantic
definitions in your semantic graph exist in the underlying physical table"
(docs.getdbt.com/docs/build/validation). A published agentic data-quality
framework describes a Feasibility Validator that "evaluates rules before
execution, acting as a gating mechanism", verifying referenced attributes
exist, and is "constrained to assessment only, not allowed to invent or
modify rules" (arXiv 2606.13692). Both shapes are adopted here, including
that last constraint: this module reports and never edits.

Searched 2026-09-13 and not found: any linter aimed at text-to-SQL business
context specifically. So the shape is borrowed and the target is not.

WHAT IS ACTUALLY OURS: the ORDER. dbt's validations are all equally errors.
Every severity below comes from a measured effect on a real round, and the
number travels with the check so a reader can disagree with the evidence
rather than with the author.
"""
from __future__ import annotations

import pathlib
import re
from dataclasses import dataclass, field

# Severity is earned, not asserted. Each REFUSE cites the measurement that
# earned it; a check with no number is a WARN until it has one.
REFUSE = "REFUSE"
WARN = "WARN"

DOMAINS_DIR = "domains"

# Printed on every pass, refusals or not. It used to print only on a
# completely empty report, which almost never happens because nearly every real
# rules file raises at least one warning, so the one sentence that stops
# this being read as a clean bill of health was the one nobody saw.
NOT_A_CERTIFICATE = (
    "  Passing is not a certificate: a file with no visible defect can still "
    "be useless. Only a round can tell you that.")


@dataclass(frozen=True)
class Finding:
    """One defect, where it is, and why it is at this severity."""

    check: str
    severity: str
    where: str
    detail: str
    # The measurement that put this check at this severity. A REFUSE with an
    # empty basis is a bug, and `lint` asserts that.
    basis: str = ""

    def line(self) -> str:
        return f"  [{self.severity:6s}] {self.check}: {self.where}\n      {self.detail}"


@dataclass
class LintReport:
    findings: list[Finding] = field(default_factory=list)
    rules_seen: int = 0
    columns_seen: int = 0

    @property
    def refusals(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == REFUSE]

    @property
    def passed(self) -> bool:
        return not self.refusals

    # Checks that could not run, with why. A skipped check is not a passed
    # check, and a report that does not distinguish them is a report that
    # reads as a certificate.
    skipped: list[str] = field(default_factory=list)

    def summary(self) -> str:
        head = (f"lint: {self.rules_seen} rule line(s) against "
                f"{self.columns_seen} column(s) the arm carries")
        lines = [head]
        for note in self.skipped:
            lines.append(f"  SKIPPED {note}")
        if not self.findings:
            lines.append("  nothing to report.")
            lines.append(NOT_A_CERTIFICATE)
            return "\n".join(lines)
        # Grouped by check, not listed one per line. An early version printed
        # "no identifier" twelve times for one rules file, and a linter that
        # repeats itself is a linter people switch off. The count is the
        # finding; the first few locations are enough to start.
        for severity in (REFUSE, WARN):
            group = [f for f in self.findings if f.severity == severity]
            if not group:
                continue
            lines.append("")
            by_check: dict[str, list[Finding]] = {}
            for finding in group:
                by_check.setdefault(finding.check, []).append(finding)
            for check, hits in by_check.items():
                first = hits[0]
                count = f" x{len(hits)}" if len(hits) > 1 else ""
                lines.append(f"  [{severity:6s}] {check}{count}: "
                             f"{', '.join(h.where for h in hits[:3])}"
                             + (f" and {len(hits) - 3} more" if len(hits) > 3 else ""))
                lines.append(f"      {first.detail}")
                if first.basis:
                    lines.append(f"      why {severity}: {first.basis}")
        lines.append("")
        if self.refusals:
            lines.append(f"{len(self.refusals)} refusal(s). Fix these before "
                         "paying for a round: each check catches a zero-cost "
                         "drift or literal defect.")
        else:
            lines.append("no refusals. The warnings are judgement calls; read "
                         "them and decide.")
            lines.append(NOT_A_CERTIFICATE)
        return "\n".join(lines)


# A bullet line in a rules file. Everything else is prose and is not linted:
# a rules file is allowed to explain itself.
_BULLET = re.compile(r"^\s*[-*]\s+(?P<text>\S.*)$")

# An identifier a rule names. Backticked first, because that is an author
# saying "this is a column" out loud, then qualified table.column references,
# then bare snake_case, which is the warehouse convention and carries almost
# no false positives in English.
_BACKTICKED = re.compile(r"`([A-Za-z_][\w.]*)`")
_DOTTED_BARE = re.compile(
    r"(?<![A-Za-z0-9_/.-])([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+)(?![A-Za-z0-9_/.-])"
)
_SNAKE = re.compile(r"\b([a-z][a-z0-9]*(?:_[a-z0-9]+)+)\b")

# Common file extensions and TLDs that must not be parsed as table.column refs.
_NON_COLUMN_SUFFIXES = frozenset({
    "md", "yaml", "yml", "json", "jsonl", "csv", "tsv", "sql", "py", "txt",
    "sh", "parquet", "com", "org", "net", "io", "gov", "edu",
})

# A rule with no subject. The fault is not the verb, it is the OBJECT: an
# imperative whose object is a pronoun with nothing to refer to.
#
#   BAD    Compute it as `sum(count_of_eligible_days) - sum(count_of_oos_days)`.
#   GOOD   Exclude cancelled orders from any revenue number.
#   GOOD   Compute revenue as the sum of `sale_price`.
_SUBJECTLESS = re.compile(
    r"^(?:compute|calculate|use|take|apply|filter|exclude|include|derive|set)"
    r"\s+(?:it|this|that|these|those|them|the\s+value|the\s+result)\b",
    re.IGNORECASE)

# SQL and prose literal patterns used by live DB enum validation and conflict detection.
_EQ_LITERAL = re.compile(
    r"(?:`([A-Za-z_][\w.]*)`|\b([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*))"
    r"\s*(=|!=|<>)\s*'([^']+)'"
)
_IN_LITERAL = re.compile(
    r"(?:`([A-Za-z_][\w.]*)`|\b([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*))"
    r"\s+(NOT\s+)?IN\s*\(([^)]+)\)",
    re.IGNORECASE,
)
_PROSE_LITERAL = re.compile(
    r"(?:`([A-Za-z_][\w.]*)`|\b([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*))"
    r"\s+(?:is|equals|exactly)\s+'([^']+)'",
    re.IGNORECASE,
)
_NEG_SQL_LITERAL = re.compile(
    r"(?:`([A-Za-z_][\w.]*)`|\b([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*))"
    r"\s+(?:IS\s+NOT|NOT\s+LIKE)\s+'([^']+)'",
    re.IGNORECASE,
)
_SINGLE_QUOTED = re.compile(r"'([^']+)'")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T\s]\d{2}:\d{2}(?::\d{2})?)?$")
_PURE_NUMBER = re.compile(r"^-?\d+(?:\.\d+)?$")
_SAFE_IDENT_PART = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SAFE_TABLE_PART = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")

_LITERAL_STOP_REFS = frozenset({
    "where", "and", "or", "when", "then", "else", "not", "in", "is", "as",
    "like", "value", "values", "string", "text", "it", "this", "that",
    "equals", "exactly", "with", "from", "to", "by", "of",
})

# Patterns for parsing business term definitions in rule bullets.
_DEF_ARROW = re.compile(r'^"?(?P<term>[^"]+?)"?\s*->\s*(?P<defn>.+)$')
_DEF_QUOTED = re.compile(
    r'^"(?P<term>[^"]+)"\s*(?:means|refers\s+to|is\s+defined\s+as|maps\s+to|is|:)\s+(?P<defn>.+)$',
    re.IGNORECASE,
)
_DEF_BARE_EXPLICIT = re.compile(
    r"^(?P<term>[A-Za-z][A-Za-z0-9 _/-]{1,40}?)\s*(?:means|refers\s+to|is\s+defined\s+as|:)\s+(?P<defn>.+)$",
    re.IGNORECASE,
)
_DEF_BARE_IS = re.compile(
    r"^(?P<term>[A-Za-z][A-Za-z0-9 _/-]{1,35}?)\s+is\s+(?P<defn>.+)$",
    re.IGNORECASE,
)
_DEF_STOP_TERMS = frozenset({
    "note", "notes", "warning", "caution", "important", "tip", "hint",
    "example", "examples", "caveat", "reminder", "summary", "todo", "nb",
    "rule", "rules", "general", "this", "that", "it", "there", "here",
    "what", "which", "when", "if", "a question", "an order",
})
_INCLUDE_EXCLUDE = re.compile(
    r"^(?P<subject>[A-Za-z0-9 _\"'-]{2,40}?)\s+"
    r"(?P<verb>include|includes|require|requires|exclude|excludes)\s+"
    r"(?P<target>[A-Za-z0-9 _'-]{2,60}?)(?:[.,;]|$)",
    re.IGNORECASE,
)
_DEF_CONTENT_STOP = frozenset({
    "a", "an", "the", "of", "in", "on", "at", "to", "for", "with", "by",
    "from", "is", "are", "was", "were", "be", "that", "which", "who",
    "and", "or", "as", "into", "over", "per",
})


def references_in(text: str) -> tuple[list[tuple[str, str]], set[str]]:
    """Extract qualified (table_qualifier, column) pairs and unqualified column names.

    Qualified references such as `order_items.sale_price`, `orders.country_code`,
    or `proj.sales.order_items.sale_price` keep their table qualifier attached
    and are masked out before scanning for bare snake_case tokens, so the table
    prefix is never misclassified as an unknown column.
    """
    qualified: list[tuple[str, str]] = []
    seen_qualified: set[tuple[str, str]] = set()
    unqualified: set[str] = set()
    chars = list(text)

    def _mask(start: int, end: int) -> None:
        for idx in range(start, end):
            chars[idx] = " "

    for match in _BACKTICKED.finditer(text):
        raw = match.group(1)
        if "." in raw:
            qual, col = raw.rsplit(".", 1)
            if col.lower() not in _NON_COLUMN_SUFFIXES:
                pair = (qual.lower(), col.lower())
                if pair not in seen_qualified:
                    seen_qualified.add(pair)
                    qualified.append(pair)
            _mask(match.start(), match.end())
        else:
            unqualified.add(raw.lower())
            _mask(match.start(), match.end())

    remainder = "".join(chars)
    for match in _DOTTED_BARE.finditer(remainder):
        raw = match.group(1)
        qual, col = raw.rsplit(".", 1)
        if col.lower() in _NON_COLUMN_SUFFIXES:
            _mask(match.start(), match.end())
            continue
        pair = (qual.lower(), col.lower())
        if pair not in seen_qualified:
            seen_qualified.add(pair)
            qualified.append(pair)
        _mask(match.start(), match.end())

    remainder = "".join(chars)
    for name in _SNAKE.findall(remainder):
        unqualified.add(name.lower())

    return qualified, unqualified


def identifiers_in(text: str) -> set[str]:
    """Every column-ish name a rule line mentions.

    Backticked names, column portions of qualified `table.column` references,
    and bare snake_case tokens. A bare single word like "status" is NOT taken:
    it is as often the English word as the column, and a check that fires on
    English is a check people switch off. Table prefixes of qualified
    `table.column` references are excluded.
    """
    qualified, unqualified = references_in(text)
    return unqualified | {col for _qual, col in qualified}


def no_subject(text: str) -> bool:
    """True when a rule commands something and never says what it is about.

    The five lines that motivated this, from one estate's mined metrics file:

        Compute it as `sum(count_of_eligible_days) - sum(count_of_oos_days)`.

    Compute WHAT? The file that generated them admits that naming the metric
    "is a person's job", and no person came. An instruction an agent cannot
    attach to anything is not context.

    Kept narrow on purpose. The M18 spec asked whether this is detectable
    without a model or whether a regex would simply fit one file, so the
    tests run it over BOTH that file, where it must fire, and the committed
    thelook rules, which are well-formed prose and where it must stay
    silent. That is the over-fitting check.
    """
    return bool(_SUBJECTLESS.match(text.strip()))


def _bullets(spec) -> list[tuple[str, int, str]]:
    """Every bullet in every rules file, as (file, line number, text)."""
    out = []
    for name, body in spec.rules:
        for line_no, line in enumerate(body.splitlines(), start=1):
            match = _BULLET.match(line)
            if match:
                out.append((name, line_no, match.group("text").strip()))
    return out


def _columns_in_arm(spec) -> dict[str, set[str]]:
    """Column name -> the tables carrying it, lower case."""
    owners: dict[str, set[str]] = {}
    for table, schema in spec.schemas.items():
        for column in schema.columns:
            name = getattr(column, "name", column)
            owners.setdefault(str(name).lower(), set()).add(table)
    return owners


def _tables_in_arm(spec) -> dict[str, list[tuple[str, set[str]]]]:
    """Map full table name, dataset.table suffix, and bare table name to (full_name, columns)."""
    index: dict[str, list[tuple[str, set[str]]]] = {}
    for table, schema in spec.schemas.items():
        cols = {str(getattr(c, "name", c)).lower() for c in schema.columns}
        parts = table.lower().split(".")
        keys = {table.lower(), parts[-1]}
        if len(parts) >= 2:
            keys.add(".".join(parts[-2:]))
        entry = (table, cols)
        for key in keys:
            bucket = index.setdefault(key, [])
            if all(existing_tbl != table for existing_tbl, _ in bucket):
                bucket.append(entry)
    return index


def untiered_rule_files(spec) -> list[str]:
    """Rules files whose name declares no tier, read off disk.

    The tier is a leading two-digit number and it is the whole ordering
    mechanism: `read_spec` concatenates `sorted(rules_dir.glob("*.md"))`, and
    the precedence sentence at the end of the instruction says the more
    specific rule wins. So the file that sorts LAST wins every conflict.

    A name with no number does not fail, which is the problem. `overview.md`
    sorts after `30-tables.md` and quietly becomes the most specific tier. So
    does `3o-orders.md`, where the second character is the letter o.

    Read from the directory rather than from `spec.rules`, because a spec
    built by `read_catalog` carries synthetic names like "catalog overviews"
    that were never filenames and cannot carry a tier.
    """
    from .export import RULES_DIR, tier_of
    root = getattr(spec, "root", None)
    if not root:
        return []
    rules_dir = pathlib.Path(root) / RULES_DIR
    if not rules_dir.is_dir():
        return []
    return [path.name for path in sorted(rules_dir.glob("*.md"))
            if tier_of(path.stem) is None]


def golds_a_rule_could_change(named: list[str], gold_sql: list[str]) -> int:
    """How many answer keys a rule could possibly affect.

    A rule reaches a question only through the identifiers it names: if no
    part of a gold's SQL mentions any of them, obeying the rule cannot change
    that answer, so the round can neither credit nor blame it.

    THE COUNT MATTERS, not just whether it is zero. "Names a column no answer
    key touches" tells a reader the rule is unmeasurable. "0 of 43" tells them
    how big the sample was that failed to reach it, which is what decides
    whether the fix is a better rule or more questions. On a 5-question set a
    zero means almost nothing; on 43 it means the rule is about a part of the
    business nobody asked about.

    Counted per gold rather than over the concatenated text, because the same
    substring check over one joined string cannot say how many.

    This is a reach count and NOT a claim that the rule would change those
    answers. A rule naming `status` reaches every gold that mentions
    `status`; whether it moves any of them is what a round measures.
    """
    if not named or not gold_sql:
        return 0
    wanted = [n.lower() for n in named]
    return sum(1 for sql in gold_sql
               if any(n in (sql or "").lower() for n in wanted))


# ---------------------------------------------------------------------------
# Multi-domain enterprise scoping
# ---------------------------------------------------------------------------

def list_domains(root: str | pathlib.Path) -> list[str]:
    """Return sorted domain directory names under `<root>/domains/`."""
    domains_dir = pathlib.Path(root) / DOMAINS_DIR
    if not domains_dir.is_dir():
        return []
    return sorted(
        entry.name for entry in domains_dir.iterdir()
        if entry.is_dir() and not entry.name.startswith(".")
    )


def _read_domain_dir(domain_dir: pathlib.Path, domain_name: str):
    """Read rules, vocabulary, authored descriptions, and examples for one domain."""
    from .export import (
        AUTHORED_DIR,
        EXAMPLES_DIR,
        RULES_DIR,
        SCHEMA_DIR,
        VOCABULARY_DIR,
        Spec,
        _ensure_within_root,
        _read_examples,
        _read_schema,
        _read_vocabulary,
        _structured_files,
    )
    from .runners import Term

    domain_resolved = domain_dir.resolve()
    sub = Spec(root=domain_dir)
    rules_dir = domain_dir / RULES_DIR
    if rules_dir.is_dir():
        _ensure_within_root(rules_dir, domain_resolved)
        for path in sorted(rules_dir.glob("*.md")):
            _ensure_within_root(path, domain_resolved)
            sub.rules.append((f"{DOMAINS_DIR}/{domain_name}/{path.stem}",
                              path.read_text(encoding="utf-8")))
    for path in _structured_files(domain_dir / SCHEMA_DIR):
        _ensure_within_root(path, domain_resolved)
        _read_schema(path, sub, sub.schemas)
    for path in _structured_files(domain_dir / AUTHORED_DIR):
        _ensure_within_root(path, domain_resolved)
        _read_schema(path, sub, sub.authored)
    for path in _structured_files(domain_dir / VOCABULARY_DIR):
        _ensure_within_root(path, domain_resolved)
        _read_vocabulary(path, sub)
    tagged_terms = []
    for term in sub.terms:
        tier = domain_name if (not term.tier or term.tier in ("org", "domain")) else term.tier
        tagged_terms.append(Term(
            name=term.name,
            definition=term.definition,
            tier=tier,
            synonyms=term.synonyms,
            related=term.related,
        ))
    sub.terms = tagged_terms
    examples_dir = domain_dir / EXAMPLES_DIR
    if examples_dir.is_dir():
        _ensure_within_root(examples_dir, domain_resolved)
        for path in sorted(examples_dir.glob("*.jsonl")):
            _ensure_within_root(path, domain_resolved)
            _read_examples(path, sub)
    return sub


def load_domain_spec(
    root: str | pathlib.Path,
    domain: str | list[str] | tuple[str, ...] | None = None,
):
    """Load a spec repo scoped to one (or more) enterprise domains.

    Inherits root org-level rules (`spec/rules/00-org*.md` and any shared root
    rules), schemas, and relationships while isolating peer domains under
    `spec/domains/<domain>/`. Passing a single domain prevents alphabetical
    clobbering (such as `20-sales.md` silently overriding `20-finance.md`).
    Passing multiple domains loads them together and records `_loaded_domains`
    so `lint()` refuses colliding peer-domain term definitions.
    """
    from .export import read_spec

    root_path = pathlib.Path(root)
    spec = read_spec(root_path)
    if domain is None:
        spec._loaded_domains = ()
        return spec

    requested = [domain] if isinstance(domain, str) else list(domain)
    available = list_domains(root_path)
    available_set = set(available)
    domains_root = (root_path / DOMAINS_DIR).resolve()
    for name in requested:
        domain_dir = root_path / DOMAINS_DIR / name
        if (
            not name
            or name not in available_set
            or not domain_dir.is_dir()
            or not domain_dir.resolve().is_relative_to(domains_root)
        ):
            avail_text = ", ".join(available) if available else "(none)"
            raise ValueError(
                f"unknown domain {name!r} under {root_path / DOMAINS_DIR}; "
                f"available domains: {avail_text}"
            )

    single_domain = len(requested) == 1
    overridden_org_terms = []
    for name in requested:
        sub = _read_domain_dir(root_path / DOMAINS_DIR / name, name)
        spec.rules.extend(sub.rules)
        if single_domain:
            domain_term_names = {t.name.strip().lower() for t in sub.terms}
            kept_terms = []
            for t in spec.terms:
                if (
                    (not t.tier or t.tier == "org")
                    and t.name.strip().lower() in domain_term_names
                ):
                    overridden_org_terms.append(t)
                else:
                    kept_terms.append(t)
            spec.terms = kept_terms
        spec.terms.extend(sub.terms)
        spec.schemas.update(sub.schemas)
        spec.authored.update(sub.authored)
        spec.examples.extend(sub.examples)

    spec._loaded_domains = tuple(requested)
    spec._overridden_org_terms = tuple(overridden_org_terms)
    return spec


def load_domain_rules(
    root: str | pathlib.Path,
    domain: str | list[str] | tuple[str, ...] | None = None,
) -> list[tuple[str, str]]:
    """Load ordered (name, body) rule files for an optional domain scope."""
    return load_domain_spec(root, domain=domain).rules


# ---------------------------------------------------------------------------
# Cross-domain and same-domain conflict detection
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _TermDef:
    term_norm: str
    term_display: str
    defn_raw: str
    scope: str
    where: str
    source: str = "rule"  # "rule" or "vocabulary"


@dataclass(frozen=True)
class _FilterAssertion:
    col_key: str
    col_display: str
    literal: str
    polarity: int  # +1 required/included, -1 excluded/negated
    scope: str
    where: str
    subject: str = ""
    clause_idx: int = 0


def _scope_of_rule(rule_name: str) -> str:
    prefix = f"{DOMAINS_DIR}/"
    if rule_name.startswith(prefix):
        parts = rule_name.split("/", 2)
        if len(parts) >= 2 and parts[1]:
            return parts[1]
    return "org"


def _strip_term_suffixes(definition: str) -> str:
    text = re.sub(r"\s*Also called:.*$", "", definition or "", flags=re.IGNORECASE)
    text = re.sub(r"\s*Related:.*$", "", text, flags=re.IGNORECASE)
    return text.strip()


def _normalize_term_name(raw: str) -> str:
    cleaned = raw.strip().strip('"\'`').strip()
    return re.sub(r"\s+", " ", cleaned).lower()


def _light_singular(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


_SUBJECT_GENERIC_WORDS = frozenset({
    "a", "an", "the", "all", "any", "every", "each", "default", "standard",
    "general", "global", "always", "never", "only", "must", "should",
    "query", "queries", "report", "reports", "reporting", "metric", "metrics",
    "rule", "rules", "row", "rows", "record", "records", "data", "table",
    "tables", "value", "values", "filter", "filtering", "result", "results",
    "calculation", "calculations", "computation", "computations",
    "for", "of", "in", "on", "to", "with", "when", "computing", "calculating",
    "querying", "measuring", "counting", "summing",
})
_CLAUSE_EXCLUSION_PREFIX = re.compile(
    r"\b(?:exclude|excludes|excluding|omit|omits|omitting|ignore|ignores|"
    r"ignoring|drop|drops|dropping|filters?\s+out|filtering\s+out|"
    r"do\s+not\s+include|never\s+include|not\s+include)\b",
    re.IGNORECASE,
)
_CLAUSE_TERM_EQ = re.compile(
    r'^(?:"(?P<qterm>[^"]{1,60})"|\*\*(?P<bterm>[^*]{1,60})\*\*|'
    r"(?P<term>[A-Za-z][A-Za-z0-9 _/'-]{0,45}?))\s*(?<![!<>])=(?![=>])\s*(?P<rhs>.+)$"
)
_SQL_SCALAR_LITERAL_START = re.compile(
    r"^(?:'[^']*'|\"[^\"]*\"|-?\d+(?:\.\d+)?\b|(?:NULL|TRUE|FALSE)\b)",
    re.IGNORECASE,
)
_SQL_IDENT_BOOL_START = re.compile(
    r"^`?[A-Za-z_][\w.]*`?\s+(?:AND|OR)\b",
    re.IGNORECASE,
)
_SQL_PREDICATE_IN_RHS = re.compile(
    r"(?:=|!=|<>|<=|>=|<|>|\b(?:NOT\s+)?IN\s*\(|\bIS\s+(?:NOT\s+)?(?:NULL|'[^']*')|"
    r"\b(?:NOT\s+)?LIKE\b|\b(?:equals|exactly)\s+'[^']+')",
    re.IGNORECASE,
)
_TERM_EQ_FORBIDDEN_FIRST = frozenset({
    "select", "where", "and", "or", "when", "if", "for", "in", "use", "filter",
    "always", "never", "only", "exclude", "include", "require", "drop", "omit",
    "ignore", "set", "apply", "keep", "limit", "restrict", "default",
})
_CLAUSE_CONTRAST_SPLIT = re.compile(
    r",?\s+(?:whereas|while|however|but|except\s+for|except\s+when|"
    r"rather\s+than|instead\s+of)\b",
    re.IGNORECASE,
)
_CLAUSE_AND_CLAUSE_SPLIT = re.compile(
    r",\s+and\s+(?=(?:for|when|in|use|filter|require|exclude|include|set|"
    r"only|always|never)\b|[A-Za-z][A-Za-z0-9 _\"'/-]{1,35}\s+"
    r"(?:have|has|require|requires|use|uses|filter|filters|include|includes|"
    r"exclude|excludes)\b)",
    re.IGNORECASE,
)
_CLAUSE_PREFIX_SCOPE = re.compile(
    r"^(?:for|when\s+(?:computing|calculating|querying|measuring|reporting)|"
    r"to\s+(?:compute|calculate|measure|get)|in)\s+"
    r"(?P<subj>[A-Za-z0-9 _\"'/-]{2,45}?)"
    r"(?:,|\s+(?:use|filter|require|include|exclude|set|apply|keep|select|"
    r"check|where|always|only|must|should)\b)",
    re.IGNORECASE,
)
_CLAUSE_IMPERATIVE = re.compile(
    r"^(?:always|never|only|default\s+to|filter|use|require|include|exclude|"
    r"set|apply|restrict|limit|keep|select|where|omit|ignore|drop)\b",
    re.IGNORECASE,
)
_CLAUSE_TRAILING_SCOPE = re.compile(
    r"(?:\s+for|\s+when\s+(?:computing|calculating|querying|measuring))\s+"
    r"(?P<subj>[A-Za-z0-9 _\"'/-]{2,45}?)(?:[.,;]|$)",
    re.IGNORECASE,
)
_CLAUSE_DECL_SUBJECT = re.compile(
    r"^(?P<subj>[A-Za-z0-9 _\"'/-]{2,45}?)\s+"
    r"(?:have|has|require|requires|use|uses|filter|filters|include|includes|"
    r"exclude|excludes|must|should|need|needs|match|matches|equal|equals|are|is)\b",
    re.IGNORECASE,
)
_CLAUSE_PREDICATE_LABEL = re.compile(
    r"\b(?:are|is|represent|represents|count\s+as|mean|means|denote|denotes)\s+"
    r"(?P<subj>[A-Za-z0-9 _\"'/-]{2,40}?)(?:[.,;]|$)",
    re.IGNORECASE,
)
_PROSE_INCLUDE_PHRASE = re.compile(
    r"\b(?:include|includes|including)\s+([^.,;()]+)",
    re.IGNORECASE,
)
_PROSE_EXCLUDE_PHRASE = re.compile(
    r"\b(?:exclude|excludes|excluding|without|omit|omits|omitting|"
    r"neither|except(?:\s+for)?)\s+([^.,;()]+)",
    re.IGNORECASE,
)
_PROSE_WITH_PHRASE = re.compile(r"\bwith\s+([a-z][a-z0-9_-]{2,25})\b", re.IGNORECASE)
_PROSE_WITHOUT_PHRASE = re.compile(r"\bwithout\s+([a-z][a-z0-9_-]{2,25})\b", re.IGNORECASE)
_PROSE_POLARITY_STOP = frozenset({
    "a", "an", "the", "all", "any", "of", "in", "on", "at", "to", "for", "by",
    "from", "with", "and", "or", "nor", "that", "which", "are", "is", "be",
    "only", "also", "other", "order", "orders", "item", "items", "row", "rows",
    "record", "records", "account", "accounts", "customer", "customers",
    "line", "lines", "entry", "entries", "value", "values", "data",
})
_PAREN_PREDICATE_HINT = re.compile(
    r"(?:=|!=|<>|\bIN\s*\(|\binclude|\bexclude|\bwhereas\b|\bwhile\b)",
    re.IGNORECASE,
)


def _split_clauses(text: str) -> list[str]:
    """Split a multi-clause bullet into independent clauses outside quotes/backticks.

    Preserves dotted identifiers (`orders.status`), decimal numbers (`0.75`),
    and SQL `IN (...)` expressions while separating semicolon clauses, separate
    sentences, contrast clauses (`whereas`/`while`/`but`), and commentary
    parentheticals that carry their own filter predicates.
    """
    if not text or not text.strip():
        return []

    # Step 1: extract commentary parentheticals that contain their own predicate,
    # leaving SQL function calls (`SUM(...)`) and `IN (...)` intact.
    raw_segments: list[str] = []
    buf: list[str] = []
    in_sq = False
    in_dq = False
    in_bt = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_sq:
            buf.append(ch)
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if in_dq:
            buf.append(ch)
            if ch == '"':
                in_dq = False
            i += 1
            continue
        if in_bt:
            buf.append(ch)
            if ch == "`":
                in_bt = False
            i += 1
            continue
        if ch == "'":
            in_sq = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_dq = True
            buf.append(ch)
            i += 1
            continue
        if ch == "`":
            in_bt = True
            buf.append(ch)
            i += 1
            continue
        if ch == "(":
            prefix = "".join(buf)
            is_sql_paren = bool(
                re.search(r"(?:\bIN|\bNOT\s+IN|\bNOT|[A-Za-z0-9_=])\s*$", prefix, re.IGNORECASE)
                and not re.search(r"\b(?:and|or|where|with|for|of|in|on|to|is|are|have|has|use|filter)\s+$", prefix, re.IGNORECASE)
            )
            # Find matching ')'
            depth = 1
            j = i + 1
            p_sq = p_dq = p_bt = False
            while j < n and depth > 0:
                c2 = text[j]
                if p_sq:
                    if c2 == "'":
                        p_sq = False
                elif p_dq:
                    if c2 == '"':
                        p_dq = False
                elif p_bt:
                    if c2 == "`":
                        p_bt = False
                else:
                    if c2 == "'":
                        p_sq = True
                    elif c2 == '"':
                        p_dq = True
                    elif c2 == "`":
                        p_bt = True
                    elif c2 == "(":
                        depth += 1
                    elif c2 == ")":
                        depth -= 1
                j += 1
            inner = text[i + 1 : j - 1].strip() if depth == 0 else ""
            if depth == 0 and not is_sql_paren and inner and _PAREN_PREDICATE_HINT.search(inner):
                if "".join(buf).strip():
                    raw_segments.append("".join(buf).strip())
                buf = []
                raw_segments.append(inner)
                i = j
                continue
        if ch == ";":
            if "".join(buf).strip():
                raw_segments.append("".join(buf).strip())
            buf = []
            i += 1
            continue
        if ch == "." and i + 1 < n and text[i + 1].isspace():
            if "".join(buf).strip():
                raw_segments.append("".join(buf).strip())
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    if "".join(buf).strip():
        raw_segments.append("".join(buf).strip())

    # Step 2: split each segment on contrast conjunctions and clause-level
    # ", and ..." boundaries outside quotes/backticks.
    clauses: list[str] = []
    for seg in raw_segments:
        masked = list(seg)
        s_sq = s_dq = s_bt = False
        for idx, ch in enumerate(seg):
            if s_sq:
                masked[idx] = " "
                if ch == "'":
                    s_sq = False
            elif s_dq:
                masked[idx] = " "
                if ch == '"':
                    s_dq = False
            elif s_bt:
                masked[idx] = " "
                if ch == "`":
                    s_bt = False
            elif ch == "'":
                s_sq = True
                masked[idx] = " "
            elif ch == '"':
                s_dq = True
                masked[idx] = " "
            elif ch == "`":
                s_bt = True
                masked[idx] = " "
        masked_str = "".join(masked)
        split_spans = sorted(
            [(m.start(), m.end()) for m in _CLAUSE_CONTRAST_SPLIT.finditer(masked_str)]
            + [(m.start(), m.end()) for m in _CLAUSE_AND_CLAUSE_SPLIT.finditer(masked_str)]
        )
        last = 0
        for start, end in split_spans:
            if start < last:
                continue
            part = seg[last:start].strip(" ,.;")
            if part:
                clauses.append(part)
            last = end
        tail = seg[last:].strip(" ,.;")
        if tail:
            clauses.append(tail)
    return clauses


def _normalize_subject(raw: str, col_key: str = "") -> str:
    cleaned = re.sub(r"^\s*rule\s+\d+\s*:?\s*", "", raw or "", flags=re.IGNORECASE)
    cleaned = re.sub(r"[^a-z0-9_]+", " ", cleaned.lower()).strip()
    if not cleaned:
        return ""
    tokens = [
        _light_singular(tok)
        for tok in cleaned.split()
        if tok not in _SUBJECT_GENERIC_WORDS and not tok.isdigit()
    ]
    norm = " ".join(tokens)
    if not norm:
        return ""
    if col_key and not col_key.startswith("rule:"):
        parts = [_light_singular(p) for p in col_key.lower().split(".") if p]
        if norm in parts:
            return ""
    return norm


def _extract_term_eq_subject(stripped: str, col_key: str = "") -> str:
    """Extract subject from `Term = <SQL predicate>` without misparsing bare SQL."""
    match = _CLAUSE_TERM_EQ.match(stripped)
    if not match:
        return ""
    rhs = match.group("rhs").strip()
    if (
        not rhs
        or _SQL_SCALAR_LITERAL_START.match(rhs)
        or _SQL_IDENT_BOOL_START.match(rhs)
        or not _SQL_PREDICATE_IN_RHS.search(rhs)
    ):
        return ""
    is_quoted = bool(match.group("qterm"))
    raw_term = (match.group("qterm") or match.group("bterm") or match.group("term") or "").strip()
    term_norm = _normalize_term_name(raw_term)
    if not term_norm or term_norm in _DEF_STOP_TERMS:
        return ""
    words = raw_term.split()
    if not words or len(words) > 5:
        return ""
    if not is_quoted and words[0].lower() in _TERM_EQ_FORBIDDEN_FIRST:
        return ""
    return _normalize_subject(raw_term, col_key)


def _extract_clause_subject(clause: str, col_key: str = "") -> str:
    stripped = re.sub(r"^\s*[-*]\s+", "", clause.strip())
    stripped = re.sub(r"^\s*rule\s+\d+\s*:?\s*", "", stripped, flags=re.IGNORECASE)
    if not stripped:
        return ""
    # Explicit term definition at clause start
    term_def = _extract_term_def_from_bullet(stripped, "org", "")
    if term_def is not None:
        return _normalize_subject(term_def.term_display, col_key)
    # Scoped prefix: "For actuals, filter ...", "When computing revenue, ..."
    pref = _CLAUSE_PREFIX_SCOPE.match(stripped)
    if pref:
        return _normalize_subject(pref.group("subj"), col_key)
    # Blanket/imperative rule: check optional trailing scope ("for actuals"), else global ""
    if _CLAUSE_IMPERATIVE.match(stripped):
        trail = _CLAUSE_TRAILING_SCOPE.search(stripped)
        if trail:
            return _normalize_subject(trail.group("subj"), col_key)
        return ""
    # Direct SQL predicate at clause start ("status = 'AVG_MTH' ...")
    if col_key and not col_key.startswith("rule:"):
        bare_col = col_key.rsplit(".", 1)[-1]
        if re.match(
            rf"^`?(?:{re.escape(col_key)}|{re.escape(bare_col)})`?\b",
            stripped,
            re.IGNORECASE,
        ):
            trail = _CLAUSE_TRAILING_SCOPE.search(stripped)
            if trail:
                return _normalize_subject(trail.group("subj"), col_key)
            return ""
    # Named term equation: "Open pipeline = stage_cd NOT IN ('CW_WON', 'CL_LOST')"
    term_eq_subj = _extract_term_eq_subject(stripped, col_key)
    if term_eq_subj:
        return term_eq_subj
    # Declarative subject before verb ("Enterprise customers have ...")
    decl = _CLAUSE_DECL_SUBJECT.match(stripped)
    if decl:
        subj = _normalize_subject(decl.group("subj"), col_key)
        if subj:
            return subj
    # Predicate-first descriptive clause ("rows with status != 'Complete' are unfulfilled")
    label = _CLAUSE_PREDICATE_LABEL.search(stripped)
    if label:
        subj = _normalize_subject(label.group("subj"), col_key)
        if subj:
            return subj
    return ""


def _subjects_overlap(subj_a: str, subj_b: str) -> bool:
    if not subj_a or not subj_b:
        return True
    return subj_a == subj_b


def _prose_polarity_targets(text: str) -> tuple[set[str], set[str], set[str], set[str]]:
    """Extract (included_terms, excluded_terms, with_terms, without_terms) from prose."""
    def _tokens(fragment: str) -> set[str]:
        norm = re.sub(r"[^a-z0-9_]+", " ", fragment.lower()).strip()
        return {
            _light_singular(t)
            for t in norm.split()
            if len(t) > 2 and t not in _PROSE_POLARITY_STOP
        }

    included: set[str] = set()
    excluded: set[str] = set()
    with_terms: set[str] = set()
    without_terms: set[str] = set()
    for match in _PROSE_INCLUDE_PHRASE.finditer(text):
        included |= _tokens(match.group(1))
    for match in _PROSE_EXCLUDE_PHRASE.finditer(text):
        excluded |= _tokens(match.group(1))
    for match in _PROSE_WITH_PHRASE.finditer(text):
        with_terms |= _tokens(match.group(1))
    for match in _PROSE_WITHOUT_PHRASE.finditer(text):
        without_terms |= _tokens(match.group(1))
    return included, excluded, with_terms, without_terms


def _definitions_contradict(defn_a: str, defn_b: str) -> bool:
    """True when two definitions for the same term carry explicit contradictions."""
    clean_a = _strip_term_suffixes(defn_a)
    clean_b = _strip_term_suffixes(defn_b)

    # 1. Explicit SQL filter polarity or same-column literal contradictions
    filters_a = _extract_filter_assertions(clean_a, "org", "a")
    filters_b = _extract_filter_assertions(clean_b, "org", "b")

    def _same_col(col_a: str, col_b: str) -> bool:
        if col_a == col_b:
            return True
        if col_a.startswith("rule:") or col_b.startswith("rule:"):
            return False
        tbl_a, _, name_a = col_a.rpartition(".")
        tbl_b, _, name_b = col_b.rpartition(".")
        if name_a != name_b:
            return False
        return not (tbl_a and tbl_b and tbl_a != tbl_b)

    for fa in filters_a:
        for fb in filters_b:
            if not _same_col(fa.col_key, fb.col_key):
                continue
            if fa.literal == fb.literal and fa.polarity != fb.polarity:
                return True

    # Group positive column constraints by clause for each side
    pos_a: dict[tuple[str, int], set[str]] = {}
    for fa in filters_a:
        if fa.polarity > 0 and not fa.col_key.startswith("rule:"):
            pos_a.setdefault((fa.col_key, fa.clause_idx), set()).add(fa.literal)
    pos_b: dict[tuple[str, int], set[str]] = {}
    for fb in filters_b:
        if fb.polarity > 0 and not fb.col_key.startswith("rule:"):
            pos_b.setdefault((fb.col_key, fb.clause_idx), set()).add(fb.literal)
    for (col_a, _ca), lits_a in pos_a.items():
        for (col_b, _cb), lits_b in pos_b.items():
            if _same_col(col_a, col_b) and lits_a.isdisjoint(lits_b):
                return True

    # 2. Prose include-vs-exclude / with-vs-without inversion
    inc_a, exc_a, with_a, without_a = _prose_polarity_targets(clean_a)
    inc_b, exc_b, with_b, without_b = _prose_polarity_targets(clean_b)
    if (inc_a & exc_b) or (inc_b & exc_a) or (with_a & without_b) or (with_b & without_a):
        return True

    # 3. Conflicting numeric thresholds when both carry numbers and neither refines the other
    nums_a = set(re.findall(r"\b\d+(?:\.\d+)?\b", clean_a))
    nums_b = set(re.findall(r"\b\d+(?:\.\d+)?\b", clean_b))
    if nums_a and nums_b and not (nums_a <= nums_b or nums_b <= nums_a):
        return True

    # 4. Disjoint bare quoted literals when neither side had column-qualified SQL assertions
    if not filters_a and not filters_b:
        quoted_a = {m.lower() for m in _SINGLE_QUOTED.findall(clean_a)}
        quoted_b = {m.lower() for m in _SINGLE_QUOTED.findall(clean_b)}
        if quoted_a and quoted_b and quoted_a.isdisjoint(quoted_b):
            return True

    return False


def _definition_signature(defn: str) -> tuple[str, set[str], set[str]]:
    clean = _strip_term_suffixes(defn)
    norm = re.sub(r"[^a-z0-9_]+", " ", clean.lower()).strip()
    tokens = {
        tok for tok in norm.split()
        if tok not in _DEF_CONTENT_STOP and len(tok) > 1
    }
    numbers = set(re.findall(r"\b\d+(?:\.\d+)?\b", clean))
    quoted = {m.lower() for m in _SINGLE_QUOTED.findall(clean)}
    return norm, tokens, numbers | quoted


def _definitions_agree(
    defn_a: str,
    defn_b: str,
    *,
    allow_refinement: bool = False,
) -> bool:
    if _definitions_contradict(defn_a, defn_b):
        return False
    norm_a, tokens_a, anchors_a = _definition_signature(defn_a)
    norm_b, tokens_b, anchors_b = _definition_signature(defn_b)
    if norm_a == norm_b:
        return True
    if allow_refinement:
        return True
    if anchors_a != anchors_b:
        return False
    if not tokens_a or not tokens_b:
        return norm_a == norm_b
    overlap = len(tokens_a & tokens_b) / len(tokens_a | tokens_b)
    return overlap >= 0.75


def _extract_term_def_from_bullet(
    text: str, scope: str, where: str
) -> _TermDef | None:
    stripped = text.strip()
    for pattern in (_DEF_ARROW, _DEF_QUOTED, _DEF_BARE_EXPLICIT, _DEF_BARE_IS):
        match = pattern.match(stripped)
        if not match:
            continue
        raw_term = match.group("term").strip().strip('"\'`').strip()
        term_norm = _normalize_term_name(raw_term)
        if not term_norm or term_norm in _DEF_STOP_TERMS:
            return None
        if pattern in (_DEF_BARE_EXPLICIT, _DEF_BARE_IS) and len(term_norm.split()) > 4:
            return None
        defn = match.group("defn").strip().rstrip(".")
        if not defn:
            return None
        return _TermDef(
            term_norm=term_norm,
            term_display=raw_term,
            defn_raw=defn,
            scope=scope,
            where=where,
            source="rule",
        )
    return None


def _polarity_for(prefix: str, base: int) -> int:
    """Resolve effective filter polarity (+1 include, -1 exclude).

    An explicit SQL negative operator (`!=`, `<>`, `NOT IN`, `IS NOT`,
    `NOT LIKE`) already expresses exclusion (`base == -1`). Do not double-negate
    it back to +1 when the English clause also opens with an exclusion verb such
    as "Exclude ...: company_code != '00999'".
    """
    if base < 0:
        return -1
    return -1 if _CLAUSE_EXCLUSION_PREFIX.search(prefix) else base


def _extract_filter_assertions(
    text: str,
    scope: str,
    where: str,
    *,
    default_subject: str = "",
) -> list[_FilterAssertion]:
    found: list[_FilterAssertion] = []
    clauses = _split_clauses(text)
    for clause_idx, clause in enumerate(clauses):
        seen_in_clause: set[tuple[str, str, int]] = set()

        def _record(ref: str, literal: str, polarity: int) -> None:
            col_key = ref.lower()
            if not col_key or col_key in _LITERAL_STOP_REFS:
                return
            key = (col_key, literal, polarity)
            if key in seen_in_clause:
                return
            seen_in_clause.add(key)
            subj = _extract_clause_subject(clause, col_key) or _normalize_subject(default_subject, col_key)
            found.append(_FilterAssertion(
                col_key=col_key,
                col_display=ref,
                literal=literal,
                polarity=polarity,
                scope=scope,
                where=where,
                subject=subj,
                clause_idx=clause_idx,
            ))

        for match in _EQ_LITERAL.finditer(clause):
            ref = (match.group(1) or match.group(2) or "").strip()
            op = match.group(3)
            lit = match.group(4)
            base_pol = 1 if op == "=" else -1
            pol = _polarity_for(clause[: match.start()], base_pol)
            _record(ref, lit, pol)
        for match in _IN_LITERAL.finditer(clause):
            ref = (match.group(1) or match.group(2) or "").strip()
            negated = bool(match.group(3))
            body = match.group(4)
            base_pol = -1 if negated else 1
            pol = _polarity_for(clause[: match.start()], base_pol)
            for lit in _SINGLE_QUOTED.findall(body):
                _record(ref, lit, pol)
        for match in _NEG_SQL_LITERAL.finditer(clause):
            ref = (match.group(1) or match.group(2) or "").strip()
            lit = match.group(3)
            pol = _polarity_for(clause[: match.start()], -1)
            _record(ref, lit, pol)
        for match in _PROSE_LITERAL.finditer(clause):
            ref = (match.group(1) or match.group(2) or "").strip()
            lit = match.group(3)
            pol = _polarity_for(clause[: match.start()], 1)
            _record(ref, lit, pol)
        ie = _INCLUDE_EXCLUDE.match(clause.strip())
        if ie:
            subj = _normalize_term_name(ie.group("subject"))
            verb = ie.group("verb").lower()
            target = _normalize_term_name(ie.group("target"))
            if subj and target and subj not in _DEF_STOP_TERMS:
                polarity = -1 if verb.startswith("exclude") else 1
                found.append(_FilterAssertion(
                    col_key=f"rule:{subj}",
                    col_display=ie.group("subject").strip(),
                    literal=target,
                    polarity=polarity,
                    scope=scope,
                    where=where,
                    subject=_normalize_subject(subj),
                    clause_idx=clause_idx,
                ))
    return found


def _collect_spec_definitions(spec) -> tuple[list[_TermDef], list[_FilterAssertion]]:
    defs: list[_TermDef] = []
    filters: list[_FilterAssertion] = []
    for rule_name, line_no, text in _bullets(spec):
        scope = _scope_of_rule(rule_name)
        where = f"{rule_name}:{line_no}"
        term_def = _extract_term_def_from_bullet(text, scope, where)
        if term_def is not None:
            defs.append(term_def)
        filters.extend(_extract_filter_assertions(
            text,
            scope,
            where,
            default_subject=term_def.term_display if term_def is not None else "",
        ))
    for term in getattr(spec, "terms", []) or []:
        name = getattr(term, "name", "").strip()
        defn = getattr(term, "definition", "").strip()
        tier = (getattr(term, "tier", "") or "org").strip() or "org"
        if name and defn:
            where = f"vocabulary:{tier}/{name}"
            defs.append(_TermDef(
                term_norm=_normalize_term_name(name),
                term_display=name,
                defn_raw=defn,
                scope=tier,
                where=where,
                source="vocabulary",
            ))
            filters.extend(_extract_filter_assertions(
                _strip_term_suffixes(defn),
                tier,
                where,
                default_subject=name,
            ))
    return defs, filters


def _canonical_filter_col(
    col_key: str,
    owners: dict[str, set[str]],
    table_map: dict[str, list[tuple[str, set[str]]]],
) -> str:
    """Resolve unambiguous bare/short column refs to a canonical table.column key."""
    if col_key.startswith("rule:"):
        return col_key
    if "." in col_key:
        qual, col = col_key.rsplit(".", 1)
        matches = table_map.get(qual, [])
        carrying = [tbl.lower() for tbl, cols in matches if col in cols]
        if len(carrying) == 1:
            return f"{carrying[0]}.{col}"
        return col_key
    tbls = owners.get(col_key, set())
    if len(tbls) == 1:
        only_tbl = next(iter(tbls)).lower()
        return f"{only_tbl}.{col_key}"
    return col_key


def detect_conflicts(spec) -> list[Finding]:
    """Detect same-domain contradictions and cross-domain term collisions.

    Severity rules:
    - Same-scope term definition conflict or opposite filter polarity -> REFUSE
    - Same-scope contradicting positive literal assertions on the same column -> REFUSE
    - Two peer domains loaded together defining the same term differently -> REFUSE
    - Sibling domains on disk defining the same term differently (when not
      simultaneously loaded in the same arm) -> WARN for Conflict Radar visibility
    """
    findings: list[Finding] = []
    defs, filters = _collect_spec_definitions(spec)
    owners = _columns_in_arm(spec)
    table_map = _tables_in_arm(spec)

    # 1. Same-scope term contradictions (hard REFUSE)
    reported_where_pairs: set[frozenset[str]] = set()
    by_scope_term: dict[tuple[str, str], list[_TermDef]] = {}
    for item in defs:
        by_scope_term.setdefault((item.scope, item.term_norm), []).append(item)

    for (scope, _term_norm), group in sorted(by_scope_term.items()):
        if len(group) < 2:
            continue
        reported = False
        for i, first in enumerate(group):
            for other in group[i + 1 :]:
                # Same-scope vocabulary entry refining/summarizing a rule bullet
                # is allowed as long as it does not invert polarity or conflict
                # on explicit filters/numbers.
                allow_refinement = first.source != other.source
                if not _definitions_agree(
                    first.defn_raw,
                    other.defn_raw,
                    allow_refinement=allow_refinement,
                ):
                    reported_where_pairs.add(frozenset({first.where, other.where}))
                    findings.append(Finding(
                        "conflicting rule",
                        REFUSE,
                        f"{first.where} vs {other.where}",
                        f"in scope '{scope}', term '{first.term_display}' has conflicting "
                        f"definitions: {first.defn_raw!r} vs {other.defn_raw!r}.",
                        basis="2 conflicting definitions for the same term in one prompt; "
                              "contradictory rules cause non-deterministic SQL across repetitions",
                    ))
                    reported = True
                    break
            if reported:
                break

    # 2a. Same-scope filter polarity contradictions (hard REFUSE)
    # Multi-clause bullets are separated per clause, and assertions from the
    # same line never self-contradict (file:11 vs file:11).
    by_scope_pred: dict[tuple[str, str, str], list[_FilterAssertion]] = {}
    for assertion in filters:
        canon_col = _canonical_filter_col(assertion.col_key, owners, table_map)
        key = (assertion.scope, canon_col, assertion.literal)
        by_scope_pred.setdefault(key, []).append(assertion)

    for (scope, _col_key, literal), group in sorted(by_scope_pred.items()):
        positives = [a for a in group if a.polarity > 0]
        negatives = [a for a in group if a.polarity < 0]
        if positives and negatives:
            conflict_pair = None
            for pos in positives:
                for neg in negatives:
                    if pos.where == neg.where:
                        continue
                    if frozenset({pos.where, neg.where}) in reported_where_pairs:
                        continue
                    if _subjects_overlap(pos.subject, neg.subject):
                        conflict_pair = (pos, neg)
                        break
                if conflict_pair is not None:
                    break
            if conflict_pair is not None:
                pos, neg = conflict_pair
                reported_where_pairs.add(frozenset({pos.where, neg.where}))
                findings.append(Finding(
                    "conflicting rule",
                    REFUSE,
                    f"{pos.where} vs {neg.where}",
                    f"in scope '{scope}', contradictory filter on {pos.col_display} for "
                    f"'{literal}': {pos.where} requires it while {neg.where} excludes it.",
                    basis="2 contradictory constraints in the same scope produce 0-row "
                          "queries or unpredictable arm behavior",
                ))

    # 2b. Same-scope contradicting positive literal assertions on the same column
    # (for example, status = 'AVG_MTH' vs status = 'BUDGET' for the same metric/scope).
    clause_constraints: dict[tuple[str, str, str, int], dict] = {}
    for assertion in filters:
        if assertion.polarity <= 0 or assertion.col_key.startswith("rule:"):
            continue
        canon_col = _canonical_filter_col(assertion.col_key, owners, table_map)
        ckey = (assertion.scope, canon_col, assertion.where, assertion.clause_idx)
        slot = clause_constraints.setdefault(ckey, {
            "scope": assertion.scope,
            "canon_col": canon_col,
            "col_display": assertion.col_display,
            "where": assertion.where,
            "subject": assertion.subject,
            "literals": set(),
        })
        slot["literals"].add(assertion.literal)
        if not slot["subject"] and assertion.subject:
            slot["subject"] = assertion.subject

    by_scope_col: dict[tuple[str, str], list[dict]] = {}
    for slot in clause_constraints.values():
        by_scope_col.setdefault((slot["scope"], slot["canon_col"]), []).append(slot)

    for (scope, _canon_col), constraints in sorted(by_scope_col.items()):
        if len(constraints) < 2:
            continue
        reported_col = False
        for i, first_c in enumerate(constraints):
            for other_c in constraints[i + 1 :]:
                if first_c["where"] == other_c["where"]:
                    continue
                if frozenset({first_c["where"], other_c["where"]}) in reported_where_pairs:
                    continue
                if not _subjects_overlap(first_c["subject"], other_c["subject"]):
                    continue
                if first_c["literals"].isdisjoint(other_c["literals"]):
                    reported_where_pairs.add(frozenset({first_c["where"], other_c["where"]}))
                    lit_a = ", ".join(repr(v) for v in sorted(first_c["literals"]))
                    lit_b = ", ".join(repr(v) for v in sorted(other_c["literals"]))
                    findings.append(Finding(
                        "conflicting rule",
                        REFUSE,
                        f"{first_c['where']} vs {other_c['where']}",
                        f"in scope '{scope}', contradictory filter on {first_c['col_display']}: "
                        f"{first_c['where']} requires {lit_a} while {other_c['where']} requires {lit_b}.",
                        basis="2 contradictory column literal constraints in the same scope "
                              "produce 0-row queries or unpredictable arm behavior",
                    ))
                    reported_col = True
                    break
            if reported_col:
                break

    # 3. Unscoped multi-domain collisions among actively loaded peer domains (hard REFUSE)
    loaded_domains = set(getattr(spec, "_loaded_domains", ()) or ())
    loaded_domains |= {d.scope for d in defs if d.scope != "org"}
    refused_domain_terms: set[tuple[str, frozenset[str]]] = set()

    if len(loaded_domains) >= 2:
        by_term_domain: dict[str, dict[str, _TermDef]] = {}
        for item in defs:
            if item.scope in loaded_domains:
                by_term_domain.setdefault(item.term_norm, {}).setdefault(item.scope, item)
        for term_norm, domain_map in sorted(by_term_domain.items()):
            domains_sorted = sorted(domain_map)
            if len(domains_sorted) < 2:
                continue
            first_dom = domains_sorted[0]
            first_def = domain_map[first_dom]
            disagreeing = [
                dom for dom in domains_sorted[1:]
                if not _definitions_agree(first_def.defn_raw, domain_map[dom].defn_raw)
            ]
            if disagreeing:
                all_doms = [first_dom] + disagreeing
                refused_domain_terms.add((term_norm, frozenset(all_doms)))
                parts = [f"{dom} ({domain_map[dom].where}): {domain_map[dom].defn_raw!r}"
                         for dom in all_doms]
                findings.append(Finding(
                    "cross-domain conflict",
                    REFUSE,
                    f"{first_def.term_display} ({' vs '.join(all_doms)})",
                    f"peer domains {', '.join(all_doms)} are loaded in the same arm "
                    f"and define '{first_def.term_display}' differently ({'; '.join(parts)}). "
                    "Scope the run to a single domain with --domain <name>.",
                    basis="2 peer domains loaded together define the same term differently; "
                          "unscoped loading lets alphabetical filename order silently "
                          "clobber 1 domain's definition",
                ))

    # 4. Org vs domain overrides (WARN advisory so org vs domain collisions stay visible)
    org_defs_by_term: dict[str, _TermDef] = {}
    for item in defs:
        if item.scope == "org":
            org_defs_by_term.setdefault(item.term_norm, item)
    for term in getattr(spec, "_overridden_org_terms", ()) or ():
        name = getattr(term, "name", "").strip()
        defn = getattr(term, "definition", "").strip()
        if name and defn:
            org_defs_by_term.setdefault(
                _normalize_term_name(name),
                _TermDef(
                    term_norm=_normalize_term_name(name),
                    term_display=name,
                    defn_raw=defn,
                    scope="org",
                    where=f"vocabulary:org/{name}",
                ),
            )
    if org_defs_by_term and loaded_domains:
        seen_org_override: set[tuple[str, str]] = set()
        for item in defs:
            if item.scope == "org":
                continue
            org_def = org_defs_by_term.get(item.term_norm)
            if org_def is None:
                continue
            pair_key = (item.term_norm, item.scope)
            if pair_key in seen_org_override:
                continue
            if not _definitions_agree(org_def.defn_raw, item.defn_raw):
                seen_org_override.add(pair_key)
                findings.append(Finding(
                    "cross-domain divergence",
                    WARN,
                    f"{item.term_display} (org vs {item.scope})",
                    f"domain '{item.scope}' ({item.where}) overrides org definition "
                    f"({org_def.where}) for '{item.term_display}': "
                    f"org={org_def.defn_raw!r} vs {item.scope}={item.defn_raw!r}.",
                    basis="domain override of an org-level term is allowed when scoped, "
                          "and reported here so org vs domain collisions stay visible",
                ))

    # 5. Sibling domains on disk defining the same term differently (WARN advisory)
    root = getattr(spec, "root", None)
    if root and pathlib.Path(root).is_dir():
        root_path = pathlib.Path(root)
        disk_domains = list_domains(root_path)
        if len(disk_domains) >= 2:
            disk_by_term: dict[str, dict[str, _TermDef]] = {}
            for dom in disk_domains:
                sub = _read_domain_dir(root_path / DOMAINS_DIR / dom, dom)
                sub_defs, _ = _collect_spec_definitions(sub)
                for item in sub_defs:
                    disk_by_term.setdefault(item.term_norm, {}).setdefault(dom, item)
            for term_norm, domain_map in sorted(disk_by_term.items()):
                domains_sorted = sorted(domain_map)
                if len(domains_sorted) < 2:
                    continue
                first_dom = domains_sorted[0]
                first_def = domain_map[first_dom]
                disagreeing = [
                    dom for dom in domains_sorted[1:]
                    if not _definitions_agree(first_def.defn_raw, domain_map[dom].defn_raw)
                ]
                if not disagreeing:
                    continue
                all_doms = [first_dom] + disagreeing
                if (term_norm, frozenset(all_doms)) in refused_domain_terms:
                    continue
                # Also skip if every disagreeing pair was already refused above
                if any(
                    t == term_norm and set(all_doms).issubset(dset)
                    for t, dset in refused_domain_terms
                ):
                    continue
                parts = [f"{dom}: {domain_map[dom].defn_raw!r}" for dom in all_doms]
                findings.append(Finding(
                    "cross-domain divergence",
                    WARN,
                    f"{first_def.term_display} ({' vs '.join(all_doms)})",
                    f"peer domains define '{first_def.term_display}' differently "
                    f"({'; '.join(parts)}). Keep runs scoped with --domain <name>.",
                    basis="peer domains on disk define the same business term differently; "
                          "always run with --domain <name> so sibling domains stay isolated",
                ))

    return findings


# ---------------------------------------------------------------------------
# Live database literal / enum validation (--db)
# ---------------------------------------------------------------------------

def _extract_literal_checks(spec) -> list[tuple[str, str, str]]:
    """Extract (where, ref, literal) triples from rule bullets and vocabulary terms."""
    checks: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str, str]] = set()

    def _add(where: str, ref: str, literal: str) -> None:
        ref = ref.strip()
        if not ref or ref.lower() in _LITERAL_STOP_REFS:
            return
        if not literal or "%" in literal or _ISO_DATE.match(literal) or _PURE_NUMBER.match(literal):
            return
        key = (where, ref.lower(), literal)
        if key not in seen:
            seen.add(key)
            checks.append((where, ref, literal))

    sources: list[tuple[str, str]] = [
        (f"{rule_name}:{line_no}", text)
        for rule_name, line_no, text in _bullets(spec)
    ]
    for term in getattr(spec, "terms", []) or []:
        name = getattr(term, "name", "").strip()
        defn = getattr(term, "definition", "").strip()
        if name and defn:
            sources.append((f"vocabulary:{name}", defn))

    for where, text in sources:
        for match in _EQ_LITERAL.finditer(text):
            ref = match.group(1) or match.group(2) or ""
            _add(where, ref, match.group(4))
        for match in _IN_LITERAL.finditer(text):
            ref = match.group(1) or match.group(2) or ""
            for lit in _SINGLE_QUOTED.findall(match.group(4)):
                _add(where, ref, lit)
        for match in _PROSE_LITERAL.finditer(text):
            ref = match.group(1) or match.group(2) or ""
            _add(where, ref, match.group(3))

    return checks


def _candidate_table_sql_exprs(table: str) -> list[tuple[str, str]]:
    """Return safe (table_sql, quote_style) candidates to try against an executor.

    Handles both 3-part BigQuery names (`proj.ds.table`) and local SQLite/DuckDB
    tables (`table`) without ever allowing unsafe identifier characters.
    """
    parts = [p for p in table.split(".") if p]
    if not parts or not all(_SAFE_TABLE_PART.match(p) for p in parts):
        return []
    exprs: list[tuple[str, str]] = []
    if len(parts) >= 3 or any("-" in p for p in parts):
        exprs.append((f"`{'.'.join(parts)}`", "backtick"))
        if len(parts) >= 2 and all(_SAFE_IDENT_PART.match(p) for p in parts[-2:]):
            exprs.append((".".join(parts[-2:]), "bare"))
        if _SAFE_IDENT_PART.match(parts[-1]):
            exprs.append((parts[-1], "bare"))
    elif len(parts) == 2:
        exprs.append((".".join(parts), "bare"))
        exprs.append((parts[-1], "bare"))
    else:
        exprs.append((parts[0], "bare"))
        exprs.append((f'"{parts[0]}"', "double"))
    return exprs


def _quote_col(col: str, style: str) -> str | None:
    if not _SAFE_IDENT_PART.match(col):
        return None
    if style == "backtick":
        return f"`{col}`"
    if style == "double":
        return f'"{col}"'
    return col


def validate_literals_against_db(
    spec,
    executor,
    *,
    max_distinct: int = 200,
) -> tuple[list[Finding], list[str]]:
    """Verify quoted enum literals in rules against actual distinct DB values.

    Catches poisoned rules citing nonexistent enum values (for example
    `customers.tier = 'ENTERPRISE'` when the warehouse holds `'enterprise'`)
    before paying for an evaluation round.
    """
    owners = _columns_in_arm(spec)
    table_map = _tables_in_arm(spec)
    checks = _extract_literal_checks(spec)
    findings: list[Finding] = []
    skipped: list[str] = []

    if not checks:
        return findings, skipped

    # Cache per (table, col) -> (status, values_set, working_table_expr, working_col_expr)
    distinct_cache: dict[tuple[str, str], tuple[str, set[str], str, str]] = {}
    existence_cache: dict[tuple[str, str, str], bool] = {}

    def _fetch_distinct(table: str, col: str) -> tuple[str, set[str], str, str]:
        cache_key = (table, col)
        if cache_key in distinct_cache:
            return distinct_cache[cache_key]
        last_err = "invalid identifier"
        for table_expr, style in _candidate_table_sql_exprs(table):
            col_expr = _quote_col(col, style)
            if not col_expr:
                continue
            sql = (
                f"SELECT DISTINCT {col_expr} AS _val FROM {table_expr} "
                f"WHERE {col_expr} IS NOT NULL LIMIT {max_distinct + 1}"
            )
            res = executor.execute(sql)
            if res.ok:
                vals = {
                    str(next(iter(row.values())))
                    for row in res.rows
                    if row and next(iter(row.values())) is not None
                }
                status = "truncated" if len(res.rows) > max_distinct else "complete"
                result = (status, vals, table_expr, col_expr)
                distinct_cache[cache_key] = result
                return result
            last_err = res.error or "query failed"
        result = ("error", set(), "", last_err)
        distinct_cache[cache_key] = result
        return result

    def _literal_exists(table: str, col: str, literal: str) -> tuple[bool | None, set[str]]:
        status, vals, table_expr, col_expr = _fetch_distinct(table, col)
        if status == "error":
            return None, set()
        if literal in vals:
            return True, vals
        if status == "complete":
            return False, vals
        # High-cardinality column: run targeted existence check
        ex_key = (table, col, literal)
        if ex_key not in existence_cache:
            escaped = literal.replace("'", "''")
            sql = (
                f"SELECT 1 AS _hit FROM {table_expr} "
                f"WHERE {col_expr} = '{escaped}' LIMIT 1"
            )
            res = executor.execute(sql)
            if not res.ok:
                return None, set()
            existence_cache[ex_key] = bool(res.rows)
        return existence_cache[ex_key], vals

    for where, ref, literal in checks:
        candidates: list[tuple[str, str]] = []
        if "." in ref:
            qual, col = ref.rsplit(".", 1)
            matches = table_map.get(qual.lower(), [])
            if matches:
                candidates = [
                    (tbl, col.lower()) for tbl, cols in matches if col.lower() in cols
                ]
            elif not owners:
                candidates = [(qual, col.lower())]
        else:
            col_lower = ref.lower()
            if col_lower in owners:
                candidates = [(tbl, col_lower) for tbl in sorted(owners[col_lower])]

        if not candidates:
            continue

        any_queried = False
        matched = False
        observed_values: set[str] = set()
        for tbl, col in candidates:
            exists, sample_vals = _literal_exists(tbl, col, literal)
            if exists is None:
                continue
            any_queried = True
            observed_values |= sample_vals
            if exists:
                matched = True
                break

        if not any_queried:
            skipped.append(
                f"invalid enum literal ({ref}): could not query distinct values from database"
            )
            continue

        if not matched:
            sample = ", ".join(repr(v) for v in sorted(observed_values)[:8])
            case_matches = [v for v in sorted(observed_values) if v.lower() == literal.lower()]
            if case_matches:
                hint = f"case mismatch: database holds {case_matches[0]!r}"
                if sample:
                    hint += f"; actual values: {sample}"
            elif sample:
                hint = f"actual values: {sample}"
            else:
                hint = "column has no matching non-null values"
            findings.append(Finding(
                "invalid enum literal",
                REFUSE,
                where,
                f"cites {ref} = {literal!r}, which matches 0 rows in the database ({hint}).",
                basis="0 matching rows found in the live database for this literal; "
                      "a rule naming a nonexistent enum value produces 0-row answers "
                      "on every query that follows it",
            ))

    return findings, skipped


def _verify_lint_db_accessible(db: str | None, executor) -> None:
    """Fail closed when `--db` was explicitly supplied but does not exist or cannot open."""
    if not db:
        return
    import pathlib

    from .backends_db import normalize_duckdb_path, parse_db_spec
    from .workspace import redact_uri_secrets

    safe_db = redact_uri_secrets(db)
    parsed = parse_db_spec(db)
    if parsed.kind == "duckdb":
        local_path = normalize_duckdb_path(parsed.spec)
        if local_path != ":memory:" and not pathlib.Path(local_path).is_file():
            raise FileNotFoundError(f"database file not found for --db: {safe_db}")
    elif parsed.kind == "sqlite":
        spec_str = parsed.spec
        is_mem = (
            spec_str == ":memory:"
            or (spec_str.startswith("file:") and "mode=memory" in spec_str.lower())
        )
        if not is_mem:
            local_sqlite = spec_str
            if local_sqlite.startswith("sqlite:///"):
                local_sqlite = local_sqlite[len("sqlite:///"):]
            elif local_sqlite.startswith("file:"):
                local_sqlite = local_sqlite[len("file:"):].split("?", 1)[0]
            if not pathlib.Path(local_sqlite).is_file():
                raise FileNotFoundError(f"database file not found for --db: {safe_db}")
    if executor is not None:
        probe = executor.execute("SELECT 1")
        if not probe.ok:
            raise RuntimeError(f"could not query --db {safe_db}: {probe.error}")


def lint_with_db(
    spec,
    executor=None,
    gold_sql: list[str] | None = None,
    *,
    db: str | None = None,
    db_role: str | None = None,
    max_distinct: int = 200,
) -> LintReport:
    """Run free static `lint(spec, gold_sql)` plus live `--db` enum literal checks.

    Kept separate from `lint(spec, gold_sql)` so the default linter stays
    strictly free and offline with zero database or network arguments.
    """
    report = lint(spec, gold_sql)
    if executor is None and db:
        _verify_lint_db_accessible(db, None)
        from .backends_db import make_executor
        executor = make_executor(db, db_role=db_role)
    if db and executor is not None:
        _verify_lint_db_accessible(db, executor)
    if executor is None:
        report.skipped.append(
            "invalid enum literal: no database (--db) was given, so rule "
            "enum literals were not checked against live column values"
        )
        return report
    db_findings, db_skipped = validate_literals_against_db(
        spec, executor, max_distinct=max_distinct
    )
    report.findings.extend(db_findings)
    report.skipped.extend(db_skipped)
    return report


# ---------------------------------------------------------------------------
# Cross-Layer Conflict Radar (dbt / LookML / Ossie / Snowflake / Spec)
# ---------------------------------------------------------------------------

def _norm_metric_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(name or "").strip().lower()).strip("_")


def _strip_sql_qualifiers_outside_quotes(expr: str) -> str:
    """Normalize LookML `${TABLE}.col` and table/alias qualifiers (`o.col`, `orders.col`)
    to bare column names outside single-quoted string literals."""
    out: list[str] = []
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if ch == "'":
            out.append(ch)
            i += 1
            while i < n:
                out.append(expr[i])
                if expr[i] == "'" and i + 1 < n and expr[i + 1] == "'":
                    out.append("'")
                    i += 2
                    continue
                if expr[i] == "'":
                    i += 1
                    break
                i += 1
            continue
        # LookML `${TABLE}.col`
        if expr[i:].startswith("${table}."):
            i += len("${table}.")
            continue
        # Identifier chain `a.b` or `schema.table.col` (not decimals like `1.5`)
        prev_is_ident = bool(out) and (out[-1][-1].isalnum() or out[-1][-1] in ("_", "."))
        if not prev_is_ident and (ch.isalpha() or ch == "_"):
            m = re.match(r"([a-z_][a-z0-9_]*(?:\.[a-z_][a-z0-9_]*)+)", expr[i:])
            if m:
                chain = m.group(1)
                # Keep function/method calls intact only on last segment (`t.col` -> `col`)
                out.append(chain.rsplit(".", 1)[-1])
                i += len(chain)
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _split_top_level_char(expr: str, sep: str) -> list[str]:
    """Split `expr` by single-character `sep` outside parens and single-quoted strings."""
    parts: list[str] = []
    depth = 0
    in_single = False
    start = 0
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if in_single:
            if ch == "'" and i + 1 < n and expr[i + 1] == "'":
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if ch == "'":
            in_single = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and ch == sep:
            parts.append(expr[start:i])
            start = i + 1
        i += 1
    parts.append(expr[start:])
    return parts


def _unwrap_outer_parens_sql(s: str) -> str:
    while s.startswith("(") and s.endswith(")"):
        depth = 0
        in_single = False
        balanced = True
        for idx, ch in enumerate(s):
            if in_single:
                if ch == "'":
                    in_single = False
                continue
            if ch == "'":
                in_single = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and idx < len(s) - 1:
                    balanced = False
                    break
        if balanced and depth == 0:
            s = s[1:-1].strip()
        else:
            break
    return s


def _canonicalize_sql_expr(s: str) -> str:
    """Recursively unwrap redundant parens and flatten/sort commutative `+` and `*` trees."""
    s = _unwrap_outer_parens_sql(s.strip())
    if not s:
        return ""

    # Function call `fn(arg1, arg2, ...)`
    m_fn = re.match(r"^([a-z_][a-z0-9_]*)\((.*)\)$", s)
    if m_fn:
        fn_name, inner = m_fn.group(1), m_fn.group(2)
        # Verify the opening paren of fn_name matches the very last char
        depth = 0
        in_single = False
        matches_end = True
        open_pos = len(fn_name)
        for idx in range(open_pos, len(s)):
            ch = s[idx]
            if in_single:
                if ch == "'":
                    in_single = False
                continue
            if ch == "'":
                in_single = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and idx < len(s) - 1:
                    matches_end = False
                    break
        if matches_end and depth == 0:
            args = [_canonicalize_sql_expr(a) for a in _split_top_level_char(inner, ",")]
            return f"{fn_name}({','.join(args)})"

    # Skip boolean/comparison expressions from arithmetic flattening; canonicalize their operands
    if any(tok in s for tok in (" and ", " or ", "!=", "<=", ">=", "=", "<", ">")):
        # Still unwrap redundant inner parens around simple atoms `(col)` -> `col`
        s = re.sub(r"(?<![a-z0-9_])\(([a-z0-9_']+)\)", r"\1", s)
        return s

    # Top-level commutative `+` (only when no top-level `-` splits exist)
    minus_parts = _split_top_level_char(s, "-")
    plus_parts = _split_top_level_char(s, "+")
    if len(plus_parts) > 1 and len(minus_parts) == 1:
        flattened: list[str] = []
        for p in plus_parts:
            cp = _canonicalize_sql_expr(p)
            sub_minus = _split_top_level_char(cp, "-")
            sub_plus = _split_top_level_char(cp, "+")
            if len(sub_plus) > 1 and len(sub_minus) == 1:
                flattened.extend(sub_plus)
            else:
                flattened.append(cp)
        return "+".join(sorted(x for x in flattened if x))

    # Top-level commutative `*` (only when no top-level `/` or `+`/`-` splits exist)
    div_parts = _split_top_level_char(s, "/")
    mul_parts = _split_top_level_char(s, "*")
    if len(mul_parts) > 1 and len(div_parts) == 1 and len(plus_parts) == 1 and len(minus_parts) == 1:
        flattened = []
        for p in mul_parts:
            cp = _canonicalize_sql_expr(p)
            sub_div = _split_top_level_char(cp, "/")
            sub_mul = _split_top_level_char(cp, "*")
            sub_add = _split_top_level_char(cp, "+")
            sub_sub = _split_top_level_char(cp, "-")
            if len(sub_mul) > 1 and len(sub_div) == 1 and len(sub_add) == 1 and len(sub_sub) == 1:
                flattened.extend(sub_mul)
            else:
                flattened.append(cp)
        return "*".join(sorted(x for x in flattened if x))

    return s


def _norm_sql_piece(piece: str) -> str:
    """Normalize a SQL expression or predicate fragment for equivalence checks."""
    s = (piece or "").strip().lower()
    if not s:
        return ""
    # Normalize LookML filter syntax `col is not "val"` / `col is "val"` before stripping quotes
    s = re.sub(
        r"\b([a-z_][a-z0-9_.]*)\s+is\s+not\s+\"([^\"]*)\"",
        r"\1!='\2'",
        s,
    )
    s = re.sub(
        r"\b([a-z_][a-z0-9_.]*)\s+is\s+\"([^\"]*)\"",
        r"\1='\2'",
        s,
    )
    s = re.sub(
        r"\b([a-z_][a-z0-9_.]*)\s+is\s+not\s+'([^']*)'",
        r"\1!='\2'",
        s,
    )
    s = re.sub(
        r"\b([a-z_][a-z0-9_.]*)\s+is\s+'([^']*)'",
        r"\1='\2'",
        s,
    )
    s = s.replace("<>", "!=")
    # Remove identifier quotes while keeping single-quoted string literals intact.
    s = s.replace("`", "").replace('"', "")
    # Normalize table aliases / qualifiers (`o.amount`, `orders.amount`, `${TABLE}.amount`)
    s = _strip_sql_qualifiers_outside_quotes(s)
    # Canonicalize whitespace around operators and punctuation.
    s = re.sub(r"\s*([(),*/=<>!+-])\s*", r"\1", s)
    # Restore clean spacing around multi-char operators and SQL keywords.
    s = re.sub(r"([!=<>])=", r"\1=", s)
    s = re.sub(r"\s+", " ", s).strip()
    return _canonicalize_sql_expr(s)


def _norm_sql_signature(sql: str, restricted_to: str = "") -> str:
    """Canonical whitespace/quote/case/commutativity-normalized signature for formula comparison."""
    raw = (sql or "").strip()
    if "`" in raw:
        from .compiler import _compile_rule_expression

        raw = _compile_rule_expression(raw)

    # Split core expression and optional FILTER (WHERE ...) / WHERE ... / restricted_to predicates
    core = raw
    filter_parts: list[str] = []
    m_filt = re.search(r"\bFILTER\s*\(\s*WHERE\s+(.+)\)\s*$", core, re.I)
    if m_filt:
        filter_parts.append(m_filt.group(1).strip())
        core = core[: m_filt.start()].strip()
    else:
        m_where = re.search(r"\bWHERE\s+(.+)$", core, re.I)
        if m_where:
            filter_parts.append(m_where.group(1).strip())
            core = core[: m_where.start()].strip()

    if restricted_to and restricted_to.strip():
        filter_parts.append(re.sub(r"^\s*WHERE\s+", "", restricted_to.strip(), flags=re.I))

    norm_core = _norm_sql_piece(core)
    norm_preds: list[str] = []
    for fchunk in filter_parts:
        for pred in re.split(r"\bAND\b", fchunk, flags=re.I):
            np = _norm_sql_piece(pred)
            if np:
                norm_preds.append(np)
    norm_preds = sorted(set(norm_preds))
    if norm_preds:
        return f"{norm_core}|where:{'&'.join(norm_preds)}"
    return norm_core


def _norm_enum_col_key(col_key: str) -> str:
    """Key cross-layer enum checks preserving `schema.table.column` when qualified
    so same-named tables in distinct schemas never collide."""
    parts = [p.strip("`\"' ").lower() for p in str(col_key or "").split(".") if p.strip("`\"' ")]
    if len(parts) >= 3:
        return ".".join(parts[-3:])
    if len(parts) == 2:
        return f"{parts[0]}.{parts[1]}"
    return parts[0] if parts else ""


def lint_cross_layer(
    layers: list[tuple[str, object]],
    *,
    spec=None,
    gold_sql: list[str] | None = None,
    db: str | None = None,
    db_role: str | None = None,
    executor=None,
    max_distinct: int = 200,
) -> LintReport:
    """Run static lint + zero-LLM Cross-Layer Conflict Radar across multiple semantic layers.

    `layers` is a list of `(layer_name, SemanticModel)` pairs (from `--dbt`,
    `--snowflake-semantic`, `--ossie`, `--lookml`). When `spec` is also passed,
    its authored metric definitions participate in cross-layer conflict detection
    alongside the semantic models.
    """
    from .semantic import semantic_model_to_spec

    combined_report = LintReport()
    if spec is not None:
        base_rep = (
            lint_with_db(
                spec,
                executor=executor,
                gold_sql=gold_sql,
                db=db,
                db_role=db_role,
                max_distinct=max_distinct,
            )
            if (db or executor is not None)
            else lint(spec, gold_sql)
        )
        combined_report.findings.extend(base_rep.findings)
        combined_report.rules_seen += base_rep.rules_seen
        combined_report.columns_seen += base_rep.columns_seen
        combined_report.skipped.extend(base_rep.skipped)

    # Collect metric definitions and accepted_values enums across every layer.
    # key -> list of (layer_name, display_name, raw_expr, restricted, signature)
    metrics_by_key: dict[str, list[tuple[str, str, str, str, str]]] = {}
    enums_by_col: dict[str, list[tuple[str, set[str]]]] = {}

    if spec is not None:
        spec_defs, _ = _collect_spec_definitions(spec)
        for td in spec_defs:
            mkey = _norm_metric_key(td.term_display)
            if not mkey:
                continue
            sig = _norm_sql_signature(td.defn_raw)
            metrics_by_key.setdefault(mkey, []).append(
                ("spec", td.term_display, td.defn_raw, "", sig)
            )

    if executor is None and db:
        _verify_lint_db_accessible(db, None)
        from .backends_db import make_executor
        executor = make_executor(db, db_role=db_role)
    if db and executor is not None:
        _verify_lint_db_accessible(db, executor)
    if executor is None:
        live_skip = (
            "invalid enum literal: no database (--db) was given, so rule "
            "enum literals were not checked against live column values"
        )
        if live_skip not in combined_report.skipped:
            combined_report.skipped.append(live_skip)

    for layer_name, sem_model in layers:
        for bad_path, bad_err in (getattr(sem_model, "unreadable", ()) or ()):
            combined_report.findings.append(Finding(
                check="unreadable semantic file",
                severity=REFUSE,
                where=f"{layer_name}: {bad_path}",
                detail=f"failed to parse semantic layer file ({bad_err}); refusing rather than silently passing.",
                basis="unparseable semantic YAML/JSON files hide broken definitions and must fail closed",
            ))

        layer_spec = semantic_model_to_spec(sem_model, label=layer_name)
        combined_report.rules_seen += len(getattr(sem_model, "metrics", ()))
        combined_report.columns_seen += len(getattr(sem_model, "dimensions", ()))

        for met in getattr(sem_model, "metrics", ()):
            mkey = _norm_metric_key(met.name)
            if not mkey:
                continue
            sig = _norm_sql_signature(met.sql, met.restricted_to)
            metrics_by_key.setdefault(mkey, []).append(
                (layer_name, met.name, met.sql, met.restricted_to, sig)
            )

        for col_key, vals in (getattr(sem_model, "accepted_values", {}) or {}).items():
            norm_col = _norm_enum_col_key(col_key)
            val_set = {str(v).strip() for v in vals if str(v).strip()}
            if norm_col and val_set:
                enums_by_col.setdefault(norm_col, []).append((layer_name, val_set))

        if executor is not None:
            db_findings, db_skipped = validate_literals_against_db(
                layer_spec, executor, max_distinct=max_distinct
            )
            combined_report.findings.extend(db_findings)
            for s in db_skipped:
                if s not in combined_report.skipped:
                    combined_report.skipped.append(s)

    # Detect metric formula / filter contradictions across layers (zero LLM calls).
    for mkey, entries in sorted(metrics_by_key.items()):
        by_layer: dict[str, tuple[str, str, str, str]] = {}
        for lname, dname, expr, filt, sig in entries:
            by_layer.setdefault(lname, (dname, expr, filt, sig))
        if len(by_layer) < 2:
            continue
        sigs = {info[3] for info in by_layer.values() if info[3]}
        if len(sigs) > 1:
            layer_list = sorted(by_layer)
            summary_parts = []
            for lname in layer_list:
                dname, expr, filt, _ = by_layer[lname]
                shown = expr + (f" [filter: {filt}]" if filt else "")
                summary_parts.append(f'{lname}: "{shown}"')
            display = by_layer[layer_list[0]][0]
            combined_report.findings.append(Finding(
                check="cross-layer metric conflict",
                severity=REFUSE,
                where=f"{display} ({' vs '.join(layer_list)})",
                detail=(
                    f"semantic layers define '{display}' differently "
                    f"({'; '.join(summary_parts)}). Reconcile the metric before "
                    "shipping context to an agent."
                ),
                basis=(
                    "contradictory metric definitions across semantic layers "
                    "cause silent numerator/filter drift in generated SQL "
                    "(zero-LLM Cross-Layer Conflict Radar)"
                ),
            ))

    # Detect accepted_values / enum contradictions across layers.
    # Keep distinct `schema.table.col` keys completely separate so `finance.orders.status`
    # and `sales.orders.status` never collide; only match an unqualified `table.col`
    # against a single unambiguous `schema.table.col` when no other schema shares `table.col`.
    two_part_to_qualified: dict[str, set[str]] = {}
    for k in enums_by_col:
        parts = k.split(".")
        if len(parts) == 3:
            two_part_to_qualified.setdefault(f"{parts[1]}.{parts[2]}", set()).add(k)
    for k2 in list(enums_by_col):
        if len(k2.split(".")) == 2:
            matches = two_part_to_qualified.get(k2, set())
            if len(matches) == 1:
                target_k3 = next(iter(matches))
                enums_by_col[target_k3].extend(enums_by_col.pop(k2))

    for col_name, entries in sorted(enums_by_col.items()):
        by_layer_vals: dict[str, set[str]] = {}
        for lname, vset in entries:
            by_layer_vals.setdefault(lname, set()).update(vset)
        if len(by_layer_vals) < 2:
            continue
        unique_sets = {frozenset(vs) for vs in by_layer_vals.values()}
        if len(unique_sets) > 1:
            layer_list = sorted(by_layer_vals)
            parts = [f"{ln}: {sorted(by_layer_vals[ln])}" for ln in layer_list]
            combined_report.findings.append(Finding(
                check="cross-layer enum conflict",
                severity=REFUSE,
                where=f"{col_name} ({' vs '.join(layer_list)})",
                detail=(
                    f"allowed enum values for column '{col_name}' disagree across "
                    f"layers ({'; '.join(parts)})."
                ),
                basis=(
                    "divergent enum definitions across semantic layers produce "
                    "0-row filter mismatches when an agent cites the stale layer"
                ),
            ))

    return combined_report


# ---------------------------------------------------------------------------
# Free offline linter (strict 2-parameter signature)
# ---------------------------------------------------------------------------

def lint(spec, gold_sql: list[str] | None = None) -> LintReport:
    """Every check, ordered by what it was measured to cost.

    `gold_sql` is the answer keys, when there are any. Without them the
    checks that need to know what the questions touch are skipped rather
    than guessed at, and the report says which.
    """
    owners = _columns_in_arm(spec)
    table_map = _tables_in_arm(spec)
    bullets = _bullets(spec)
    report = LintReport(rules_seen=len(bullets), columns_seen=len(owners))
    if not owners:
        report.skipped.append(
            "unknown column and ambiguous column: the spec carries no column "
            "names, so there is nothing to check a rule against. Run "
            "`contextlift init` or `contextlift spec-schema` to write them")
    if not gold_sql:
        report.skipped.append(
            "no question would change: no answer keys were given (--golds), "
            "so how many questions a rule could reach is unknown")
    if gold_sql and not owners:
        # Found by the perturbation suite on 2026-09-13: with no column names
        # the reach check has nothing to count, so it silently never fired
        # and the report did not say so. A check that quietly does nothing is
        # indistinguishable from a check that passed.
        report.skipped.append(
            "no question would change: the spec carries no column names, so "
            "a rule names nothing whose reach could be counted")

    for filename in untiered_rule_files(spec):
        report.findings.append(Finding(
            "untiered rule file", WARN, filename,
            f"{filename} declares no tier. A rules filename starts with a "
            "two-digit number, broadest first, and that number is the whole "
            "ordering mechanism. Without one the file sorts by its first "
            "letter, which usually puts it AFTER every numbered file, so "
            "the precedence sentence makes it win every conflict, at a "
            "position nobody chose.",
            basis="mechanical, not measured: `read_spec` concatenates "
                  "sorted(rules_dir.glob('*.md')) and PRECEDENCE says the "
                  "more specific rule wins, so sort order decides precedence. "
                  "A WARN rather than a REFUSE because the file's content is "
                  "still worth sending"))

    for name, line_no, text in bullets:
        where = f"{name}:{line_no}"

        if no_subject(text):
            report.findings.append(Finding(
                "no subject", REFUSE, where,
                f'"{text[:78]}" commands something and never says what it is '
                "about. An agent cannot attach it to anything.",
                basis="5 of 49 rule lines on one estate; the file that "
                      "generated them says naming the metric is a person's "
                      "job, and no person came. Priced 2026-09-13: stripping "
                      "the subject from every evidence line cost -2.7 points "
                      "[-6.1, +0.8] on 450 BIRD questions, NOT PROVEN. Kept "
                      "at REFUSE because it is the worst of the four priced "
                      "defects after irrelevant context and because a "
                      "subjectless line is unfixable by the agent, not "
                      "because the loss was resolved"))

        qualified, unqualified = references_in(text)
        unknown: list[str] = []
        known: list[str] = []
        ambiguous: list[tuple[str, int]] = []

        if owners:
            for qual, col in qualified:
                matches = table_map.get(qual, [])
                if matches:
                    carrying = [tbl for tbl, cols in matches if col in cols]
                    if carrying:
                        known.append(col)
                        if len(carrying) > 1:
                            ambiguous.append((f"{qual}.{col}", len(carrying)))
                    else:
                        unknown.append(f"{qual}.{col}")
                else:
                    unknown.append(f"{qual}.{col}")

            for col in sorted(unqualified):
                if col in owners:
                    known.append(col)
                    if len(owners[col]) > 1:
                        ambiguous.append((col, len(owners[col])))
                elif col in table_map:
                    # Direct table reference (e.g. `order_items`), not an unknown column.
                    continue
                else:
                    unknown.append(col)

        if unknown and owners:
            report.findings.append(Finding(
                "unknown column", WARN, where,
                f"names {', '.join(unknown[:4])}, which no table in the arm "
                "carries. The agent cannot use a column it cannot see.",
                basis="DOWNGRADED FROM REFUSE TO WARN 2026-09-13, by "
                      "measurement rather than by intuition. Injected into "
                      "450 BIRD questions it cost -0.2 points [-3.2, +2.8], "
                      "NOT PROVEN and the tightest interval of the four "
                      "defects priced, so a rule naming a column that does "
                      "not exist is mostly IGNORED rather than obeyed. The "
                      "count that used to justify REFUSE (8 of 10 bare names "
                      "on one estate were on no table) says the defect is "
                      "COMMON, not that it is costly, and those are different "
                      "claims. dbt's Semantic Layer runs the same check as a "
                      "data-platform validation. See "
                      "docs/evidence/perturbation-bird.txt"))

        if ambiguous:
            amb_name, amb_count = ambiguous[0]
            report.findings.append(Finding(
                "ambiguous column", WARN, where,
                f"{amb_name} is on {amb_count} tables and "
                "the rule does not say which.",
                basis="observed once: a rule true of the estate moved the "
                      "agent off the table that already had the column"))

        if gold_sql and known:
            reach = golds_a_rule_could_change(known, gold_sql)
            if not reach:
                report.findings.append(Finding(
                    "no question would change", WARN, where,
                    f"names {', '.join(known[:3])}, which 0 of "
                    f"{len(gold_sql)} answer keys touch. Applied to every "
                    "gold it changes nothing about any of them, so this "
                    "round can neither credit nor blame it. It may still be "
                    "right about the business.",
                    basis="2 of 5 mined formulas on one estate named columns "
                          "no gold used. A gold set is a sample, so this "
                          "warns rather than refuses: a rule the questions "
                          "never reach is unmeasurable here, not wrong. "
                          "Priced 2026-09-13: adding five such lines cost "
                          "-2.9 points [-6.0, +0.2] on 450 BIRD questions, "
                          "NOT PROVEN, the largest of the four realistic "
                          "defects, which is the opposite of what practice "
                          "15 predicts and is worth another look"))

        if not qualified and not unqualified:
            report.findings.append(Finding(
                "no identifier", WARN, where,
                f'"{text[:70]}" names no table or column, so it can be '
                "measured as part of a class but never credited or blamed.",
                basis="hand-written rules measured +20.0 points held out "
                      "(p = 0.0312, docs/WALKTHROUGH.md) while 14 of 15 rule "
                      "lines named no table or column and could not be "
                      "attributed individually"))

    report.findings.extend(detect_conflicts(spec))

    if spec.examples and not _routing_declared(spec):
        report.findings.append(Finding(
            "examples without routing", REFUSE, f"{spec.root}/examples",
            f"{len(spec.examples)} worked example(s) ship with every question. "
            "Route them per question, or do not ship them.",
            basis="per-question routed worked examples measured +6.9 points on "
                  "the 596-question BEAVER holdout (p < 0.0001, "
                  "docs/CASE_STUDY.md) and +10.1 points per question on the "
                  "69-question seed-77 holdout; shipping an unrouted bank "
                  "attaches unrelated SQL to every prompt, which degrades LLM "
                  "reasoning (Shi et al., ICML 2023; Chroma Research, 2025)"))
    return report


def _routing_declared(spec) -> bool:
    """True when the spec says its examples are routed per question.

    A marker file rather than inference: whether examples are routed is a
    fact about how the round is run, and a linter must not guess it. Absent
    the marker the check refuses, because shipping an unrouted bank attaches
    unrelated SQL to every question instead of routing relevant examples.
    """
    return (spec.root / "examples" / "ROUTED").exists() or \
           (spec.root / "routing.yaml").exists()
