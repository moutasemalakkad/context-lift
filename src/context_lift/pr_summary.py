# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Format GitHub pull-request summaries for contextlift evaluation gates.

Pure Python 3.10+ stdlib. Produces either a GitHub-flavored Markdown PR comment
(with an HTML marker for idempotent comment updates) or structured JSON for
downstream automation. Reports six sections in a consistent layout:

1. Verdict (ruling, lift with confidence interval, fixed/broke counts, caveats)
2. Safety (lint refusals/warnings, leakage status, holdout looks, gate count)
3. Accuracy comparison (strict vs `--extra-columns tolerate`)
4. Conflict Radar findings (same-domain and cross-domain collisions)
5. Cost efficiency (`$/correct answer` baseline, candidate, and delta)
6. AST-attributed rule diffs (changed rules, fixed/broke IDs, referenced schema)
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import pathlib
import re
import sys
from typing import Any, Mapping, Sequence

PR_COMMENT_MARKER = "<!-- contextlift-pr-summary -->"
_AT_MENTION_RE = re.compile(r"@(?=[A-Za-z0-9_])")


def _to_plain(obj: Any) -> Any:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    return obj


def _pct(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value * 100:.1f}%"


def _signed_pts(value: float | None) -> str:
    if value is None:
        return "n/a"
    pts = value * 100
    sign = "+" if pts >= 0 else ""
    return f"{sign}{pts:.1f} pts"


def _usd(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"${value:.4f}"


def _signed_usd(value: float | None) -> str:
    if value is None:
        return "n/a"
    if value < 0:
        return f"-${abs(value):.4f}"
    return f"+${value:.4f}"


_HTML_TAG_OR_COMMENT_RE = re.compile(r"<!--|-->|<[A-Za-z/!?]")
_BACKTICK_SPAN_RE = re.compile(r"`([^`\n]+)`")
_SQL_NUM_PATTERN = r"-?\$?\d+(?:,\d{3})*(?:\.\d+)?%?"
_SQL_RHS_PATTERN = (
    r"(?:'(?:''|[^'])*'|\\'(?:[^'\\]|\\\\.)*\\'|"
    + _SQL_NUM_PATTERN
    + r"|"
    r"[A-Za-z_][A-Za-z0-9_.]*(?:\([^()<>]*\))?)"
    r"(?:\s*[+-]\s*\d+(?:\.\d+)?)?"
)
_SQL_COMPARISON_SNIPPET_RE = re.compile(
    r"(?:"
    r"(?P<lhs>[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*){0,2}(?:\([^()<>]*\))?)"
    r"(?P<sep>\s*)(?P<op>>=|<=|<>|!=|(?<=\s)[<>](?=\s+(?:-?\d|'[^']*'|[A-Za-z_])))"
    r"(?P<rhs_sep>\s*)(?P<rhs>" + _SQL_RHS_PATTERN + r")"
    r"|"
    r"(?P<bare_op>>=|<=|<>|!=)(?:(?P<bare_rhs_sep>\s*)(?P<bare_rhs>" + _SQL_RHS_PATTERN + r"))?"
    r")"
)
_SQL_PROSE_WORDS = frozenset({
    "a", "an", "the", "this", "that", "these", "those", "it", "its",
    "is", "are", "was", "were", "be", "been", "being", "am",
    "do", "does", "did", "done", "have", "has", "had", "having",
    "can", "could", "will", "would", "shall", "should", "may", "might", "must",
    "and", "or", "nor", "but", "not", "no", "yes", "if", "then", "else",
    "when", "where", "while", "whereas", "although", "though", "because",
    "since", "unless", "until", "before", "after", "during", "for", "of",
    "in", "on", "at", "to", "from", "by", "with", "without", "into", "onto",
    "over", "under", "between", "among", "through", "across", "about", "around",
    "above", "below", "up", "down", "out", "off", "per", "via", "vs", "versus",
    "all", "any", "each", "every", "both", "either", "neither", "some",
    "many", "most", "more", "less", "few", "fewer", "least", "other", "another",
    "same", "such", "only", "just", "also", "always", "never", "often",
    "usually", "sometimes", "still", "already", "yet", "ever", "even",
    "what", "which", "who", "whom", "whose", "how", "why", "than",
    "instead", "rather", "however", "therefore", "within", "upon",
    "use", "uses", "using", "used", "require", "requires", "requiring", "required",
    "need", "needs", "needing", "needed", "filter", "filters", "filtering",
    "exclude", "excludes", "excluding", "include", "includes", "including",
    "define", "defines", "defined", "means", "mean", "meaning",
    "approx", "approximately", "greater", "exceeding", "equals", "equal",
})
_SQL_SCALAR_RHS_RE = re.compile(
    r"^(?:'(?:''|[^'])*'|\\'(?:[^'\\]|\\\\.)*\\'|" + _SQL_NUM_PATTERN + r")$"
)
_BARE_LINE_REF_RE = re.compile(r"^line\s+(\d+)$", re.IGNORECASE)
_VALID_IDENT_SEG_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_GENERIC_VOCAB_NAMES = frozenset({
    "terms", "glossary", "vocabulary", "domain", "org", "common", "shared",
    "default", "index", "definitions", "rules",
})
_NON_SCHEMA_PROSE_WORDS = frozenset({
    # Articles, conjunctions, prepositions, pronouns, auxiliaries
    "a", "an", "the", "this", "that", "these", "those", "it", "its",
    "is", "are", "was", "were", "be", "been", "being", "am",
    "do", "does", "did", "done", "have", "has", "had",
    "can", "could", "will", "would", "shall", "should", "may", "might", "must",
    "and", "or", "nor", "but", "not", "no", "yes", "if", "then", "else",
    "when", "where", "while", "whereas", "although", "though", "because",
    "since", "unless", "until", "before", "after", "during", "for", "of",
    "in", "on", "at", "to", "from", "by", "with", "without", "into", "onto",
    "over", "under", "between", "among", "through", "across", "about",
    "above", "below", "up", "down", "out", "off", "per", "via", "vs",
    "etc", "eg", "ie", "all", "any", "each", "every", "both", "either",
    "neither", "some", "many", "most", "more", "less", "few", "other",
    "another", "same", "such", "only", "just", "also", "always", "never",
    "often", "usually", "sometimes", "still", "already", "yet", "ever",
    "here", "there", "now", "what", "which", "who", "how", "why", "than",
    "instead", "rather", "however", "therefore", "within", "upon",
    # Rule-prose verbs and generic meta-words
    "use", "uses", "using", "used", "filter", "filters", "filtering", "filtered",
    "exclude", "excludes", "excluding", "excluded", "include", "includes",
    "including", "included", "require", "requires", "requiring", "required",
    "define", "defines", "defined", "means", "mean", "meaning", "refers",
    "refer", "apply", "applies", "applied", "compute", "computed", "computing",
    "calculate", "calculated", "calculating", "convert", "converted", "converting",
    "conversion", "join", "joins", "joined", "joining", "select", "selects",
    "group", "order", "having", "limit", "offset", "distinct", "case", "end",
    "as", "null", "true", "false", "like", "ilike", "exists", "cast",
    "extract", "union", "intersect", "except", "inner", "left", "right",
    "outer", "cross", "sum", "avg", "count", "min", "max", "coalesce",
    "nullif", "round", "lower", "upper", "trim", "substr", "substring",
    "countif", "row", "rows", "record", "records", "table", "tables",
    "column", "columns", "field", "fields", "value", "values", "data",
    "query", "queries", "report", "reports", "reporting", "metric", "metrics",
    "rule", "rules", "term", "terms", "definition", "definitions", "default",
    "standard", "general", "business", "example", "examples", "note", "notes",
    "usd", "eur", "gbp", "cents", "dollars", "percent", "percentage",
    # Common file extensions
    "md", "csv", "json", "yaml", "yml", "sql", "txt", "py", "html",
})


_MD_LINK_OR_IMG_RE = re.compile(r"(!?)\[([^\]]*)\]\(([^)\n]*)\)")


def _escape_md_links_and_brackets(raw: str) -> str:
    """Neutralize Markdown image/link injections (`![alt](url)`, `[text](url)`, `[ref]`)."""
    def _esc_link(m: re.Match[str]) -> str:
        bang, label, target = m.group(1), m.group(2), m.group(3)
        esc_bang = "\\!" if bang else ""
        esc_target = target.replace("(", "\\(").replace(")", "\\)")
        return f"{esc_bang}\\[{label}\\]\\({esc_target}\\)"

    out = _MD_LINK_OR_IMG_RE.sub(_esc_link, raw)
    # Also escape any remaining standalone `![`, `[`, `]` (e.g. reference links or unbalanced brackets)
    out = out.replace("![", "\\!\\[").replace("[", "\\[").replace("]", "\\]")
    # Avoid double-escaping already-escaped brackets produced by _esc_link
    out = out.replace("\\\\!", "\\!").replace("\\\\[", "\\[").replace("\\\\]", "\\]")
    return out


def _escape_markdown(text: Any) -> str:
    """Escape HTML tags/comments, Markdown links/images, backticks, GitHub @mentions, and line breaks."""
    raw = str(text or "")
    raw = raw.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    raw = raw.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    raw = raw.replace("`", "\\`")
    raw = _escape_md_links_and_brackets(raw)
    raw = _AT_MENTION_RE.sub("@\u200b", raw)
    return raw.strip()


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _escape_cell(text: Any) -> str:
    """Escape a Markdown table cell against HTML, comments, links/images, @mentions, and pipes."""
    return _escape_markdown(text).replace("|", "\\|")


_PROSE_ARROW_RE = re.compile(r"(?<!-)\s+->\s+")


def _escape_cell_fragment(text: str) -> str:
    """Escape a table-cell fragment without stripping boundary whitespace."""
    # Render rule mapping arrows cleanly instead of raw `-&gt;` while leaving
    # HTML comment closers (`-->`) and HTML tags strictly escaped.
    raw = _PROSE_ARROW_RE.sub(" \u2192 ", text)
    raw = raw.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    raw = _escape_md_links_and_brackets(raw)
    raw = _AT_MENTION_RE.sub("@\u200b", raw)
    return raw.replace("|", "\\|")


def _escape_sql_cell(text: Any) -> str:
    """Escape a Markdown table cell while rendering SQL comparisons in clean backticks.

    Wraps SQL comparison snippets (`>=`, `<=`, `!=`, `<>`, `col > 0`, `col < 10`)
    in inline backticks so GitHub renders them readably instead of `&gt;=`/`&lt;=`
    walls, while unconditionally neutralizing HTML tags (`<script>`, `<img`, etc.),
    HTML comment markers (`<!--`, `-->`), GitHub `@mentions`, newlines, and table
    pipes (`|`).
    """
    raw = str(text or "")
    raw = raw.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").strip()
    if not raw:
        return ""

    def _is_prose_token(token: str) -> bool:
        if not token:
            return True
        if any(ch in token for ch in (".", "(", "_", "'", "\\")):
            return False
        if token[0].isdigit() or token[0] == "-":
            return False
        if token.isupper():
            return False
        return token.lower() in _SQL_PROSE_WORDS

    def _format_plain_segment(segment: str) -> str:
        out: list[str] = []
        last = 0
        for match in _SQL_COMPARISON_SNIPPET_RE.finditer(segment):
            start, end = match.span()
            lhs = match.group("lhs")
            if lhs is not None:
                op = match.group("op")
                rhs = match.group("rhs") or ""
                op_start = match.start("op")
                rhs_end = match.end("rhs")
                drop_lhs = _is_prose_token(lhs)
                drop_rhs = _is_prose_token(rhs)
                if drop_lhs:
                    if op in ("<", ">") and (drop_rhs or not _SQL_SCALAR_RHS_RE.match(rhs)):
                        continue
                    code_start = op_start
                    code_end = match.end("op") if drop_rhs else rhs_end
                else:
                    if op in ("<", ">") and drop_rhs:
                        continue
                    code_start = start
                    code_end = match.end("op") if drop_rhs else rhs_end
            else:
                bare_rhs = match.group("bare_rhs") or ""
                code_start = match.start("bare_op")
                if bare_rhs and not _is_prose_token(bare_rhs):
                    code_end = match.end("bare_rhs")
                else:
                    code_end = match.end("bare_op")

            snippet = segment[code_start:code_end]
            if not snippet or _HTML_TAG_OR_COMMENT_RE.search(snippet):
                continue
            if code_start > last:
                out.append(_escape_cell_fragment(segment[last:code_start]))
            safe_code = _AT_MENTION_RE.sub("@\u200b", snippet).replace("|", "\\|")
            out.append(f"`{safe_code}`")
            last = code_end
        if last < len(segment):
            out.append(_escape_cell_fragment(segment[last:]))
        return "".join(out)

    parts: list[str] = []
    pos = 0
    for span in _BACKTICK_SPAN_RE.finditer(raw):
        start, end = span.span()
        inner = span.group(1)
        if start > pos:
            parts.append(_format_plain_segment(raw[pos:start]))
        if _HTML_TAG_OR_COMMENT_RE.search(inner):
            # Never emit raw HTML tags or comment markers even inside backticks.
            parts.append(_escape_cell_fragment(span.group(0)))
        else:
            safe_inner = _AT_MENTION_RE.sub("@\u200b", inner).replace("|", "\\|")
            parts.append(f"`{safe_inner}`")
        pos = end
    if pos < len(raw):
        parts.append(_format_plain_segment(raw[pos:]))
    return "".join(parts).strip()


def _extract_rate(value: Any) -> float | None:
    if isinstance(value, Mapping) and value.get("point") is not None:
        return float(value["point"])
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _first_rate(mapping: Mapping[str, Any], keys: Sequence[str]) -> float | None:
    for key in keys:
        if key in mapping:
            rate = _extract_rate(mapping[key])
            if rate is not None:
                return rate
    return None


def _stdin_is_tty(stream: Any) -> bool:
    isatty = getattr(stream, "isatty", None)
    if not callable(isatty):
        return True
    try:
        return bool(isatty())
    except (OSError, ValueError):
        return True


def read_stdin_report(*, explicit: bool = False) -> dict[str, Any] | None:
    """Read a JSON report object from sys.stdin when piped or requested via '-'.

    When `explicit` is False (no `--report` flag given), returns None if stdin
    is a TTY, unavailable/captured, or empty so no-arg and CI invocations stay
    backward-compatible. Raises ValueError on malformed JSON or empty explicit
    `--report -` input.
    """
    stream = sys.stdin
    if stream is None:
        if explicit:
            raise ValueError("--report - requested stdin, but stdin is unavailable")
        return None
    if not explicit and _stdin_is_tty(stream):
        return None
    try:
        raw = stream.read()
    except (OSError, ValueError) as exc:
        if explicit:
            raise ValueError(f"could not read --report from stdin: {exc}") from exc
        return None
    text = raw.strip() if isinstance(raw, str) else ""
    if not text:
        if explicit:
            raise ValueError("--report - received empty input on stdin")
        return None
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"failed to parse JSON report from stdin: {exc}") from exc
    if not isinstance(parsed, Mapping):
        raise ValueError("JSON report from stdin must be a JSON object")
    return dict(parsed)


def _format_flip_ref(item: Any) -> str:
    if isinstance(item, (list, tuple)) and item:
        qid = str(item[0])
        if len(item) >= 2:
            try:
                reps = int(item[1])
                if reps > 1:
                    return f"{qid} x{reps}"
            except (TypeError, ValueError):
                pass
        return qid
    return str(item)


def _normalize_accuracy_pair(data: Mapping[str, Any] | None) -> dict[str, float | None] | None:
    if not data or not isinstance(data, Mapping):
        return None

    # Native `round --out` schema: {"round": {...}, "gates": [...]}
    if isinstance(data.get("round"), Mapping):
        rd = data["round"]
        holdout_section = rd.get("holdout") if isinstance(rd.get("holdout"), Mapping) else {}
        without = _first_rate(
            rd,
            ("without_rate", "without", "holdout_without_rate", "holdout_control_rate", "baseline_rate"),
        )
        if without is None and holdout_section:
            without = _first_rate(
                holdout_section,
                ("without_rate", "control_rate", "without_context", "without", "baseline"),
            )
        with_ = _first_rate(
            rd,
            ("with_rate", "with", "holdout_with_rate", "holdout_treatment_rate", "candidate_rate"),
        )
        if with_ is None and holdout_section:
            with_ = _first_rate(
                holdout_section,
                ("with_rate", "treatment_rate", "with_context", "with", "candidate"),
            )
        lift: float | None = None
        if rd.get("lift_pp") is not None:
            lift = float(rd["lift_pp"]) / 100.0
        elif rd.get("lift") is not None:
            lift = float(rd["lift"])
        elif holdout_section.get("lift_pp") is not None:
            lift = float(holdout_section["lift_pp"]) / 100.0
        elif holdout_section.get("lift") is not None:
            lift = float(holdout_section["lift"])
        if (
            without is None
            and rd.get("n_curate") == 0
            and isinstance(rd.get("control_rate"), Mapping)
        ):
            without = _extract_rate(rd["control_rate"])
            if without is not None and lift is not None and with_ is None:
                with_ = without + lift
        if lift is None and without is not None and with_ is not None:
            lift = with_ - without
        if without is None and with_ is None and lift is None:
            return None
        return {"without": without, "with": with_, "lift": lift}

    # Native `ablate --json` schema: {"without_context": {"point": ...}, "with_context": ...}
    if "without_context" in data or "with_context" in data:
        without = _extract_rate(data.get("without_context"))
        with_ = _extract_rate(data.get("with_context"))
        lift_raw = data.get("lift")
        lift = float(lift_raw) if lift_raw is not None else None
        if lift is None and without is not None and with_ is not None:
            lift = with_ - without
        if without is None and with_ is None and lift is None:
            return None
        return {"without": without, "with": with_, "lift": lift}

    without = _first_rate(data, ("without", "without_rate", "control_rate", "baseline"))
    with_ = _first_rate(data, ("with", "with_rate", "treatment_rate", "candidate"))
    lift_raw = data.get("lift")
    if lift_raw is not None:
        lift = float(lift_raw)
    elif data.get("lift_pp") is not None:
        lift = float(data["lift_pp"]) / 100.0
    else:
        lift = None
    if lift is None and without is not None and with_ is not None:
        lift = with_ - without
    if without is None and with_ is None and lift is None:
        return None
    return {
        "without": without,
        "with": with_,
        "lift": lift,
    }


def _normalize_cost(cost: Mapping[str, Any] | None) -> dict[str, float | int | None]:
    if not cost:
        return {
            "without_usd": None,
            "with_usd": None,
            "without_correct": None,
            "with_correct": None,
            "without_usd_per_correct": None,
            "with_usd_per_correct": None,
            "delta_usd_per_correct": None,
        }
    without_usd = cost.get("without_usd")
    with_usd = cost.get("with_usd")
    without_correct = cost.get("without_correct")
    with_correct = cost.get("with_correct")

    without_cpc = cost.get("without_usd_per_correct")
    if without_cpc is None and without_usd is not None and without_correct:
        without_cpc = float(without_usd) / int(without_correct)

    with_cpc = cost.get("with_usd_per_correct")
    if with_cpc is None and with_usd is not None and with_correct:
        with_cpc = float(with_usd) / int(with_correct)

    delta_cpc = cost.get("delta_usd_per_correct")
    if delta_cpc is None and without_cpc is not None and with_cpc is not None:
        delta_cpc = float(with_cpc) - float(without_cpc)

    return {
        "without_usd": float(without_usd) if without_usd is not None else None,
        "with_usd": float(with_usd) if with_usd is not None else None,
        "without_correct": int(without_correct) if without_correct is not None else None,
        "with_correct": int(with_correct) if with_correct is not None else None,
        "without_usd_per_correct": float(without_cpc) if without_cpc is not None else None,
        "with_usd_per_correct": float(with_cpc) if with_cpc is not None else None,
        "delta_usd_per_correct": float(delta_cpc) if delta_cpc is not None else None,
    }


def _infer_domain_from_text(*texts: Any) -> str:
    """Infer a concrete domain label from paths or vocabulary references."""
    for raw in texts:
        text = str(raw or "")
        if not text:
            continue
        m = re.search(r"\bdomains/([A-Za-z0-9_-]+)(?:/|$|\b)", text)
        if m and m.group(1).lower() not in ("domain", "org"):
            return m.group(1)
        m = re.search(
            r"\bvocabulary/([A-Za-z0-9_-]+)\.(?:ya?ml|json)\b",
            text,
            re.IGNORECASE,
        )
        if m and m.group(1).lower() not in _GENERIC_VOCAB_NAMES:
            return m.group(1)
        m = re.search(r"\bvocabulary:([A-Za-z0-9_-]+)/", text)
        if m and m.group(1).lower() not in ("domain", "org"):
            return m.group(1)
    return ""


def _clean_literal_domain_label(text: str, inferred: str) -> str:
    """Replace confusing literal `domain 'domain'` labels with a concrete domain or clear tier name."""
    if not text:
        return ""
    out = text
    if inferred:
        out = re.sub(r"\bdomain\s+'domain'", f"domain '{inferred}'", out, flags=re.IGNORECASE)
        out = re.sub(r'\bdomain\s+"domain"', f'domain "{inferred}"', out, flags=re.IGNORECASE)
        out = re.sub(r"\bin\s+scope\s+'domain'", f"in scope '{inferred}'", out, flags=re.IGNORECASE)
        out = re.sub(r"\bvocabulary:domain/", f"vocabulary:{inferred}/", out, flags=re.IGNORECASE)
        out = re.sub(r"\(\s*org\s+vs\s+domain\s*\)", f"(org vs {inferred})", out, flags=re.IGNORECASE)
        out = re.sub(r"\(\s*domain\s+vs\s+", f"({inferred} vs ", out, flags=re.IGNORECASE)
        out = re.sub(r"\s+vs\s+domain\s*\)", f" vs {inferred})", out, flags=re.IGNORECASE)
        out = re.sub(r"\bvs\s+domain=", f"vs {inferred}=", out, flags=re.IGNORECASE)
        out = re.sub(r"\bpeer\s+domains\s+domain\b", f"peer domains {inferred}", out, flags=re.IGNORECASE)
        out = re.sub(r"\(\s*domain\s*\(", f"({inferred} (", out, flags=re.IGNORECASE)
    else:
        out = re.sub(r"\bdomain\s+'domain'", "domain-tier vocabulary", out, flags=re.IGNORECASE)
        out = re.sub(r'\bdomain\s+"domain"', "domain-tier vocabulary", out, flags=re.IGNORECASE)
        out = re.sub(r"\bin\s+scope\s+'domain'", "in domain-tier scope", out, flags=re.IGNORECASE)
        out = re.sub(r"\(\s*org\s+vs\s+domain\s*\)", "(org vs domain-tier)", out, flags=re.IGNORECASE)
    return out


def _normalize_conflicts(
    conflicts: Sequence[Any] | None,
    *,
    domain: str | None = None,
) -> list[dict[str, str]]:
    explicit_dom = str(domain or "").strip()
    if explicit_dom.lower() == "domain":
        explicit_dom = ""
    items: list[dict[str, str]] = []
    for raw in conflicts or []:
        plain = _to_plain(raw)
        if not isinstance(plain, Mapping):
            continue
        where = str(plain.get("where") or "")
        detail = str(plain.get("detail") or "")
        inferred = _infer_domain_from_text(
            where,
            detail,
            plain.get("file"),
            plain.get("path"),
            plain.get("source"),
            plain.get("domain"),
        ) or explicit_dom
        where = _clean_literal_domain_label(where, inferred)
        detail = _clean_literal_domain_label(detail, inferred)
        items.append({
            "check": str(plain.get("check") or "conflict"),
            "severity": str(plain.get("severity") or "WARN"),
            "where": where,
            "detail": detail,
            "basis": str(plain.get("basis") or ""),
        })
    return items


def _clean_rule_source_path(raw_path: Any) -> str:
    """Normalize a rule source path while preserving relative paths and `:line` suffixes."""
    val = str(raw_path or "").strip()
    if not val:
        return ""
    if val.startswith(("/", "~")) or re.match(r"^[A-Za-z]:[\\/]", val):
        match = re.match(r"^(.*?)(:\d+)$", val)
        if match:
            return pathlib.Path(match.group(1)).name + match.group(2)
        return pathlib.Path(val).name
    return val


def _resolve_rule_file(
    plain: Mapping[str, Any],
    raw_rule: Mapping[str, Any] | None,
    default_file: str = "",
) -> str:
    """Resolve `filename:line` from impact/rule metadata without dropping the filename."""
    candidates: list[Any] = [
        plain.get("file"),
        plain.get("source_file"),
        plain.get("path"),
        plain.get("source"),
        plain.get("where"),
    ]
    if raw_rule is not None:
        candidates.extend([
            raw_rule.get("file"),
            raw_rule.get("source_file"),
            raw_rule.get("path"),
            raw_rule.get("source"),
            raw_rule.get("where"),
        ])
    if default_file:
        candidates.append(default_file)

    src = ""
    bare_line_fallback: int | None = None
    for cand in candidates:
        cleaned = _clean_rule_source_path(cand)
        if not cleaned:
            continue
        bare_match = _BARE_LINE_REF_RE.match(cleaned)
        if bare_match:
            if bare_line_fallback is None:
                parsed_bare = int(bare_match.group(1))
                if parsed_bare > 0:
                    bare_line_fallback = parsed_bare
            continue
        src = cleaned
        break

    line_candidates: list[Any] = []
    if raw_rule is not None:
        line_candidates.extend([
            raw_rule.get("source_line"),
            plain.get("source_line"),
            plain.get("line_no"),
            plain.get("line"),
            raw_rule.get("line_no"),
            raw_rule.get("line"),
        ])
    else:
        line_candidates.extend([
            plain.get("source_line"),
            plain.get("line_no"),
            plain.get("line"),
        ])

    line_no: int | None = None
    for cand_line in line_candidates:
        if cand_line is None or isinstance(cand_line, bool) or str(cand_line).strip() == "":
            continue
        try:
            parsed = int(cand_line)
            if parsed > 0:
                line_no = parsed
                break
        except (TypeError, ValueError):
            continue
    if line_no is None and bare_line_fallback is not None:
        line_no = bare_line_fallback

    if src:
        if line_no is not None and not re.search(r":\d+$", src):
            return f"{src}:{line_no}"
        return src
    if line_no is not None:
        return f"line {line_no}"
    if raw_rule is not None and raw_rule.get("id"):
        return str(raw_rule.get("id"))
    return ""


def _is_valid_schema_token(token: str) -> bool:
    """True when `token` looks like a genuine SQL schema/table/column identifier."""
    cleaned = token.strip().strip("`\"'[]")
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return False
    parts = cleaned.split(".")
    if len(parts) > 3:
        return False
    for part in parts:
        if len(part) < 2:
            return False
        if not _VALID_IDENT_SEG_RE.match(part):
            return False
        if part.lower() in _NON_SCHEMA_PROSE_WORDS:
            return False
    return True


def _dedupe_schema_tokens(
    tokens: Sequence[Any],
    *,
    exclude_lower: set[str] | None = None,
) -> list[str]:
    """Filter non-schema prose words and deduplicate identifiers case-insensitively.

    Prefers lowercase/mixed-case spelling over ALL-CAPS when both appear
    (e.g., `fx_rates_daily` wins over `FX_RATES_DAILY` in either order).
    """
    out: list[str] = []
    idx_by_lower: dict[str, int] = {}
    skip = exclude_lower or set()
    for raw in tokens:
        tok = str(raw or "").strip().strip("`\"'[]")
        if not _is_valid_schema_token(tok):
            continue
        key = tok.lower()
        if key in skip:
            continue
        if key in idx_by_lower:
            prev_idx = idx_by_lower[key]
            if out[prev_idx].isupper() and not tok.isupper():
                out[prev_idx] = tok
            continue
        idx_by_lower[key] = len(out)
        out.append(tok)
    return out


def _flip_rep_count(refs: Sequence[str]) -> int:
    total = 0
    for ref in refs:
        match = re.search(r"\sx(\d+)$", str(ref))
        total += int(match.group(1)) if match else 1
    return total


def _normalize_rule_diffs(
    rule_diffs: Sequence[Any] | None,
    *,
    default_file: str = "",
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for raw in rule_diffs or []:
        plain = _to_plain(raw)
        if not isinstance(plain, Mapping):
            continue
        fixed = [_format_flip_ref(x) for x in (plain.get("fixed") or [])]
        broke = [_format_flip_ref(x) for x in (plain.get("broke") or [])]
        raw_rule = plain.get("rule")

        if isinstance(raw_rule, Mapping):
            # Native `attribute --json` RuleImpact item
            rule_text = str(
                raw_rule.get("text")
                or raw_rule.get("phrase")
                or raw_rule.get("id")
                or ""
            )
            file_val = _resolve_rule_file(plain, raw_rule, default_file=default_file)
            if fixed and broke:
                default_action = f"mixed (fixed {len(fixed)}, broke {len(broke)})"
            elif broke:
                default_action = "regressed"
            elif fixed:
                default_action = "helped"
            else:
                default_action = "attributed"
            action_val = str(plain.get("action") or default_action)

            raw_tables = list(plain.get("tables") or [])
            raw_columns = list(plain.get("columns") or [])
            if not raw_tables and not raw_columns:
                raw_idents = list(raw_rule.get("identifiers") or []) + list(
                    plain.get("introduced") or []
                )
                for ident in raw_idents:
                    cleaned_ident = str(ident or "").strip().strip("`\"'[]")
                    parts = [p.strip().strip("`\"'[]") for p in cleaned_ident.split(".") if p.strip()]
                    if len(parts) >= 2:
                        tbl, col = parts[-2], parts[-1]
                        raw_tables.append(tbl)
                        raw_columns.append(col)
                    elif len(parts) == 1:
                        raw_tables.append(parts[0])
            tables = _dedupe_schema_tokens(raw_tables)
            columns = _dedupe_schema_tokens(raw_columns)
            # Drop single-token bare tables that only duplicate an extracted column
            # when introduced tokens echoed a table or column in uppercase.
            col_lowers = {c.lower() for c in columns}
            if raw_tables and not plain.get("tables"):
                tbl_lowers_from_pairs = {
                    str(ident or "").strip().strip("`\"'[]").split(".")[-2].lower()
                    for ident in (raw_rule.get("identifiers") or [])
                    if "." in str(ident or "")
                }
                tables = [
                    t for t in tables
                    if t.lower() not in col_lowers or t.lower() in tbl_lowers_from_pairs
                ]
            ast_impact = str(
                plain.get("ast_impact")
                or ", ".join(str(s) for s in (plain.get("signals") or []))
            )
        else:
            file_val = _resolve_rule_file(plain, None, default_file=default_file)
            action_val = str(plain.get("action") or "changed")
            rule_text = str(raw_rule or "")
            tables = _dedupe_schema_tokens(plain.get("tables") or [])
            columns = _dedupe_schema_tokens(plain.get("columns") or [])
            ast_impact = str(plain.get("ast_impact") or "")

        items.append({
            "file": file_val,
            "action": action_val,
            "rule": rule_text,
            "fixed": fixed,
            "broke": broke,
            "tables": tables,
            "columns": columns,
            "ast_impact": ast_impact,
        })

    items.sort(
        key=lambda item: (
            -len(item["broke"]),
            -_flip_rep_count(item["broke"]),
            -len(item["fixed"]),
            -_flip_rep_count(item["fixed"]),
            item["file"].lower(),
            item["action"].lower(),
            item["rule"].lower(),
        )
    )
    return items


def _extract_embedded_json_dict(text: str) -> dict[str, Any] | None:
    """Parse a JSON object embedded inside a workspace CLI string output."""
    if not text or "{" not in text:
        return None
    decoder = json.JSONDecoder()
    idx = text.find("{")
    while idx != -1:
        try:
            parsed, _end = decoder.raw_decode(text, idx)
        except ValueError:
            idx = text.find("{", idx + 1)
            continue
        if isinstance(parsed, dict):
            return parsed
        idx = text.find("{", idx + 1)
    return None


def _unwrap_workspace_envelope(obj: Any) -> Any:
    """Unwrap `--workspace`-wrapped CLI JSON (`{"command": ..., "output": ...}`),
    including envelopes where `output` is a string containing an embedded JSON object."""
    if isinstance(obj, Mapping) and "command" in obj and "output" in obj:
        inner = obj.get("output")
        if isinstance(inner, Mapping):
            return inner
        if isinstance(inner, str):
            parsed = _extract_embedded_json_dict(inner)
            if parsed is not None:
                return parsed
    return obj


def _normalize_policy_block(raw: Any) -> dict[str, Any] | None:
    """Normalize a merge policy evaluation block if present."""
    if not isinstance(raw, Mapping):
        return None
    if "passed" not in raw and "enforced" not in raw and "violations" not in raw:
        return None
    violations = [str(v) for v in (raw.get("violations") or []) if str(v).strip()]
    passed = bool(raw.get("passed", len(violations) == 0))
    enforced = bool(raw.get("enforced", True))
    return {
        "enforced": enforced,
        "passed": passed,
        "violations": violations,
    }


def _normalize_verdict_dict(verdict_dict: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize flat verdict dicts, `round --out` payloads, `ablate --json`
    payloads, workspace-wrapped envelopes, and bundle `verdict.json` payloads."""
    verdict_dict = _unwrap_workspace_envelope(verdict_dict)
    if not isinstance(verdict_dict, Mapping) or not verdict_dict:
        return {
            "ruling": "NOT RUN",
            "safety": None,
            "without_rate": None,
            "with_rate": None,
            "lift": None,
            "ci_low": None,
            "ci_high": None,
            "n_questions": None,
            "fixed_ids": [],
            "broke_ids": [],
            "fixed_count": None,
            "broke_count": None,
            "caveats": [],
        }

    # 0. Bundle `verdict.json` payload: {"verdict": {"word": ...}, "ablation": {...}, ...}
    if (
        isinstance(verdict_dict.get("verdict"), Mapping)
        and isinstance(verdict_dict.get("ablation"), Mapping)
    ):
        ab_norm = _normalize_verdict_dict(verdict_dict["ablation"])
        v_obj = verdict_dict["verdict"]
        rg = verdict_dict.get("round_gates") if isinstance(verdict_dict.get("round_gates"), Mapping) else {}
        ruling = str(v_obj.get("word") or rg.get("verdict") or ab_norm["ruling"] or "NOT RUN")
        safety_word = rg.get("safety") or v_obj.get("safety") or ab_norm.get("safety")
        caveats = list(ab_norm.get("caveats") or [])
        for w in verdict_dict.get("warnings") or []:
            ws = str(w).strip()
            if ws and ws not in caveats:
                caveats.append(ws)
        ab_norm["ruling"] = ruling
        ab_norm["safety"] = str(safety_word) if safety_word else ab_norm.get("safety")
        ab_norm["caveats"] = caveats
        return ab_norm

    # 1. Native `round --out` payload: {"round": {...}, "gates": [...]}
    if isinstance(verdict_dict.get("round"), Mapping):
        rd = verdict_dict["round"]
        holdout_section = rd.get("holdout") if isinstance(rd.get("holdout"), Mapping) else {}
        acc = _normalize_accuracy_pair(verdict_dict) or {}
        n_q = rd.get("n_scored_holdout")
        if n_q is None and holdout_section.get("n_scored") is not None:
            n_q = holdout_section.get("n_scored")
        if n_q is None:
            n_q = rd.get("n_holdout")
        if n_q is None:
            n_q = rd.get("n_questions")
        ci_low = rd.get("ci_low")
        if ci_low is None and rd.get("ci_low_pp") is not None:
            ci_low = float(rd["ci_low_pp"]) / 100.0
        ci_high = rd.get("ci_high")
        if ci_high is None and rd.get("ci_high_pp") is not None:
            ci_high = float(rd["ci_high_pp"]) / 100.0

        caveats = [str(x) for x in (rd.get("caveats") or [])]
        reason = str(rd.get("reason") or "").strip()
        if reason and reason not in caveats:
            caveats.append(reason)
        lint_meta = rd.get("lint")
        if isinstance(lint_meta, Mapping) and lint_meta.get("allow_lint_refusals"):
            n_ref = len(lint_meta.get("refusals") or [])
            if n_ref:
                caveats.append(f"{n_ref} lint refusal(s) waived via --allow-lint-refusals")
        lookups_h = rd.get("lookups_holdout")
        if lookups_h:
            caveats.append(f"{lookups_h} held-out answer(s) used a stored example lookup")

        fixed_ids = rd.get("fixed_ids")
        if fixed_ids is None:
            fixed_ids = holdout_section.get("fixed_ids")
        broke_ids = rd.get("broke_ids")
        if broke_ids is None:
            broke_ids = holdout_section.get("broke_ids")
        fixed_ids_list = [str(x) for x in (fixed_ids or [])]
        broke_ids_list = [str(x) for x in (broke_ids or [])]
        fixed_cnt = rd.get("fixed")
        if fixed_cnt is None:
            fixed_cnt = holdout_section.get("fixed")
        if fixed_cnt is None and fixed_ids_list:
            fixed_cnt = len(fixed_ids_list)
        broke_cnt = rd.get("broke")
        if broke_cnt is None:
            broke_cnt = holdout_section.get("broke")
        if broke_cnt is None and broke_ids_list:
            broke_cnt = len(broke_ids_list)

        safety_word = rd.get("safety") or holdout_section.get("safety")
        if not safety_word and (fixed_cnt is not None or broke_cnt is not None):
            from .ablate import safety_word as _compute_safety_word

            bc = _safe_int(broke_cnt, 0)
            fc = _safe_int(fixed_cnt, 0)
            safety_word = _compute_safety_word(fc, bc, None, _safe_int(n_q, fc + bc))[0]

        return {
            "ruling": str(rd.get("verdict") or rd.get("ruling") or "NOT RUN"),
            "safety": str(safety_word) if safety_word else None,
            "without_rate": acc.get("without"),
            "with_rate": acc.get("with"),
            "lift": acc.get("lift"),
            "ci_low": float(ci_low) if ci_low is not None else None,
            "ci_high": float(ci_high) if ci_high is not None else None,
            "n_questions": int(n_q) if n_q is not None else None,
            "fixed_ids": fixed_ids_list,
            "broke_ids": broke_ids_list,
            "fixed_count": int(fixed_cnt) if fixed_cnt is not None else None,
            "broke_count": int(broke_cnt) if broke_cnt is not None else None,
            "caveats": caveats,
        }

    # 2. Native `ablate --json` payload: {"without_context": {...}, "with_context": {...}, ...}
    if "without_context" in verdict_dict or "with_context" in verdict_dict:
        from .ablate import DEFAULT_TARGET_PP, questions_for_target
        from .metrics import cluster_paired_interval, paired_difference_interval

        without_rate = _extract_rate(verdict_dict.get("without_context"))
        with_rate = _extract_rate(verdict_dict.get("with_context"))
        lift_raw = verdict_dict.get("lift")
        if lift_raw is not None:
            lift: float | None = float(lift_raw)
        elif without_rate is not None and with_rate is not None:
            lift = with_rate - without_rate
        else:
            lift = None

        per_q = [e for e in (verdict_dict.get("per_question") or []) if isinstance(e, Mapping)]
        if per_q:
            fixed_ids = [str(e["id"]) for e in per_q if e.get("status") == "fixed"]
            broke_ids = [str(e["id"]) for e in per_q if e.get("status") == "broke"]
        else:
            fixed_ids = [str(x) for x in (verdict_dict.get("fixed_ids") or [])]
            broke_ids = [str(x) for x in (verdict_dict.get("broke_ids") or [])]

        n_q_raw = verdict_dict.get("n_questions")
        if n_q_raw is None:
            n_q_raw = len(per_q) if per_q else verdict_dict.get("n_paired")
        n_q = int(n_q_raw) if n_q_raw is not None else None
        n_reps = verdict_dict.get("n_reps")

        mc = verdict_dict.get("mcnemar") if isinstance(verdict_dict.get("mcnemar"), Mapping) else {}
        cl = verdict_dict.get("clustered") if isinstance(verdict_dict.get("clustered"), Mapping) else None
        defended = cl if cl is not None else mc
        n_defended = (
            (n_q or int(verdict_dict.get("n_paired") or 0))
            if cl is not None
            else int(verdict_dict.get("n_paired") or n_q or 0)
        )

        ci_low = (
            float(verdict_dict["ci_low"])
            if verdict_dict.get("ci_low") is not None
            else None
        )
        ci_high = (
            float(verdict_dict["ci_high"])
            if verdict_dict.get("ci_high") is not None
            else None
        )
        if ci_low is None or ci_high is None:
            if (n_reps or 1) > 1 and per_q:
                diffs: list[float] = []
                for entry in per_q:
                    base_vals = entry.get("base") or ()
                    ctx_vals = entry.get("ctx") or ()
                    if base_vals and ctx_vals:
                        diffs.append(
                            sum(1 for v in ctx_vals if v) / len(ctx_vals)
                            - sum(1 for v in base_vals if v) / len(base_vals)
                        )
                if diffs:
                    lo, hi = cluster_paired_interval(diffs)
                    ci_low, ci_high = lo, hi
            elif defended and n_defended > 0 and "b" in defended and "c" in defended:
                lo, hi = paired_difference_interval(
                    int(defended["b"]), int(defended["c"]), n_defended
                )
                ci_low, ci_high = lo, hi

        caveats = [str(x) for x in (verdict_dict.get("caveats") or [])]
        gates = verdict_dict.get("gates") or []
        failed_gates = [
            g for g in gates if isinstance(g, (list, tuple)) and len(g) >= 2 and not bool(g[1])
        ]
        ruling = verdict_dict.get("ruling") or verdict_dict.get("verdict")
        if not ruling:
            if failed_gates:
                ruling = "INVALID"
                for g in failed_gates:
                    detail = f": {g[2]}" if len(g) >= 3 and g[2] else ""
                    caveats.append(f"gate {g[0]} failed{detail}")
            else:
                mc_b = int(mc.get("b", 0))
                mc_c = int(mc.get("c", 0))
                p_val = defended.get("p_value")
                if (
                    mc_b + mc_c > 0
                    and p_val is not None
                    and float(p_val) < 0.05
                    and lift is not None
                    and lift != 0.0
                ):
                    ruling = "REAL GAIN" if lift > 0 else "REAL LOSS"
                else:
                    needed = questions_for_target(DEFAULT_TARGET_PP)
                    if needed and (n_q or 0) < needed:
                        ruling = "UNDERPOWERED"
                    elif mc_b + mc_c == 0:
                        ruling = "NO CHANGE"
                    else:
                        ruling = "NOT PROVEN"

        if verdict_dict.get("reps_identical") is True:
            caveats.append("repetitions are identical within each arm (copies, not samples)")
        unpaired = verdict_dict.get("unpaired_ids") or []
        if unpaired:
            caveats.append(f"{len(unpaired)} unpaired question(s) excluded")

        fixed_cnt = len(fixed_ids) if per_q else (len(fixed_ids) if fixed_ids else _safe_int(mc.get("c"), 0))
        broke_cnt = len(broke_ids) if per_q else (len(broke_ids) if broke_ids else _safe_int(mc.get("b"), 0))
        if verdict_dict.get("safety"):
            safety_word = str(verdict_dict.get("safety"))
        else:
            from .ablate import safety_word as _compute_safety_word

            safety_word = _compute_safety_word(fixed_cnt, broke_cnt, None, _safe_int(n_q, fixed_cnt + broke_cnt))[0]

        return {
            "ruling": str(ruling),
            "safety": safety_word,
            "without_rate": without_rate,
            "with_rate": with_rate,
            "lift": lift,
            "ci_low": ci_low,
            "ci_high": ci_high,
            "n_questions": n_q,
            "fixed_ids": fixed_ids,
            "broke_ids": broke_ids,
            "fixed_count": fixed_cnt,
            "broke_count": broke_cnt,
            "caveats": caveats,
        }

    # 3. Direct flat summary verdict dict
    flat_without = _first_rate(verdict_dict, ("without_rate", "without", "control_rate", "baseline"))
    flat_with = _first_rate(verdict_dict, ("with_rate", "with", "treatment_rate", "candidate"))
    flat_lift: float | None = None
    if verdict_dict.get("lift") is not None:
        flat_lift = float(verdict_dict["lift"])
    elif verdict_dict.get("lift_pp") is not None:
        flat_lift = float(verdict_dict["lift_pp"]) / 100.0
    elif flat_without is not None and flat_with is not None:
        flat_lift = flat_with - flat_without

    flat_fixed_ids = [str(x) for x in (verdict_dict.get("fixed_ids") or [])]
    flat_broke_ids = [str(x) for x in (verdict_dict.get("broke_ids") or [])]
    raw_v = verdict_dict.get("ruling") or verdict_dict.get("verdict") or verdict_dict.get("word")
    if isinstance(raw_v, Mapping):
        raw_v = raw_v.get("word") or raw_v.get("ruling")
    flat_safety = verdict_dict.get("safety")
    if isinstance(flat_safety, Mapping):
        flat_safety = flat_safety.get("word")

    return {
        "ruling": str(raw_v or "NOT RUN"),
        "safety": str(flat_safety) if flat_safety else None,
        "without_rate": flat_without,
        "with_rate": flat_with,
        "lift": flat_lift,
        "ci_low": (
            float(verdict_dict["ci_low"])
            if verdict_dict.get("ci_low") is not None
            else (
                float(verdict_dict["ci_low_pp"]) / 100.0
                if verdict_dict.get("ci_low_pp") is not None
                else None
            )
        ),
        "ci_high": (
            float(verdict_dict["ci_high"])
            if verdict_dict.get("ci_high") is not None
            else (
                float(verdict_dict["ci_high_pp"]) / 100.0
                if verdict_dict.get("ci_high_pp") is not None
                else None
            )
        ),
        "n_questions": (
            int(verdict_dict["n_questions"])
            if verdict_dict.get("n_questions") is not None
            else None
        ),
        "fixed_ids": flat_fixed_ids,
        "broke_ids": flat_broke_ids,
        "fixed_count": (
            int(verdict_dict["fixed"])
            if verdict_dict.get("fixed") is not None
            else (len(flat_fixed_ids) if flat_fixed_ids else None)
        ),
        "broke_count": (
            int(verdict_dict["broke"])
            if verdict_dict.get("broke") is not None
            else (len(flat_broke_ids) if flat_broke_ids else None)
        ),
        "caveats": [str(x) for x in (verdict_dict.get("caveats") or [])],
    }


def _is_gate_item_flagged(item: Any) -> bool:
    """Return True when a serialized `gate --json` row represents a flagged gold."""
    if not isinstance(item, Mapping):
        return False
    if "ok" in item:
        return not bool(item.get("ok"))
    return bool(item.get("defects"))


def _extract_gate_flagged(data: Any) -> int | None:
    """Count flagged answer-key golds from list-of-dicts or wrapper-dict gate payloads."""
    if isinstance(data, (list, tuple)):
        return sum(1 for item in data if _is_gate_item_flagged(item))
    if not isinstance(data, Mapping):
        return None
    if data.get("gate_flagged") is not None and not isinstance(data.get("gate_flagged"), bool):
        return int(data["gate_flagged"])

    gate_val = data.get("gate")
    if isinstance(gate_val, (list, tuple)):
        return sum(1 for item in gate_val if _is_gate_item_flagged(item))
    if isinstance(gate_val, Mapping):
        for key in ("gate_flagged", "flagged"):
            val = gate_val.get(key)
            if val is not None and not isinstance(val, bool):
                return int(val)
        for list_key in ("findings", "results", "golds", "rows"):
            rows = gate_val.get(list_key)
            if isinstance(rows, (list, tuple)):
                return sum(1 for item in rows if _is_gate_item_flagged(item))

    for list_key in ("gate_findings", "findings", "results", "golds", "rows"):
        rows = data.get(list_key)
        if not isinstance(rows, (list, tuple)):
            continue
        has_gate_row = any(
            isinstance(r, Mapping) and ("gold_id" in r or "defects" in r or "ok" in r)
            for r in rows
        )
        if list_key == "findings" and "passed" in data and not has_gate_row:
            continue
        if not rows or has_gate_row:
            return sum(1 for item in rows if _is_gate_item_flagged(item))

    if (
        isinstance(data.get("flagged"), int)
        and not isinstance(data.get("flagged"), bool)
        and any(k in data for k in ("n", "clean", "defects", "flagged_ids", "total"))
    ):
        return int(data["flagged"])
    if "gold_id" in data and ("defects" in data or "ok" in data):
        return 1 if _is_gate_item_flagged(data) else 0
    return None


def _extract_safety_from_report(report: Mapping[str, Any] | None) -> dict[str, Any]:
    """Pull lint, leakage, and holdout-read safety fields carried inside a round,
    ablate, workspace-wrapped, or bundle verdict.json report."""
    report = _unwrap_workspace_envelope(report)
    if not report or not isinstance(report, Mapping):
        return {}
    out: dict[str, Any] = {}
    rd = report.get("round")
    if not isinstance(rd, Mapping) and isinstance(report.get("round_gates"), Mapping):
        rd = report["round_gates"]
    if isinstance(rd, Mapping):
        if rd.get("holdout_reads") is not None:
            out["holdout_looks"] = int(rd["holdout_reads"])
        lint_meta = rd.get("lint")
        if isinstance(lint_meta, Mapping):
            refusals = lint_meta.get("refusals") or []
            out["lint_refusals"] = len(refusals)
            out["lint_passed"] = (len(refusals) == 0) or bool(lint_meta.get("allow_lint_refusals"))
    if report.get("holdout_looks") is not None and not isinstance(report.get("holdout_looks"), bool):
        out.setdefault("holdout_looks", int(report["holdout_looks"]))
    if isinstance(report.get("leak"), Mapping):
        lk = report["leak"]
        if lk.get("passed") is not None:
            out.setdefault("leakage_clean", bool(lk["passed"]))
        elif lk.get("flagged") is not None:
            out.setdefault("leakage_clean", int(lk["flagged"]) == 0)
    if isinstance(report.get("gate"), Mapping):
        gf = _extract_gate_flagged(report["gate"])
        if gf is not None:
            out.setdefault("gate_flagged", gf)
    for gate in report.get("gates") or []:
        if isinstance(gate, (list, tuple)) and len(gate) >= 2:
            gname = str(gate[0]).strip().lower()
            gpass = bool(gate[1])
            if gname == "leak":
                out.setdefault("leakage_clean", gpass)
            elif gname == "lint":
                out.setdefault("lint_passed", gpass)
    return out


def build_pr_summary(
    *,
    verdict: Mapping[str, Any] | str | None = None,
    safety: Mapping[str, Any] | Sequence[Any] | None = None,
    strict_accuracy: Mapping[str, Any] | None = None,
    tolerate_accuracy: Mapping[str, Any] | None = None,
    conflicts: Sequence[Any] | None = None,
    cost: Mapping[str, Any] | None = None,
    rule_diffs: Sequence[Any] | None = None,
    domain: str | None = None,
    title: str = "Context-Lift PR Summary",
) -> dict[str, Any]:
    """Build a canonical JSON-serializable PR summary payload."""
    verdict_plain = _unwrap_workspace_envelope(_to_plain(verdict))
    if isinstance(verdict_plain, str):
        verdict_dict: dict[str, Any] = {"ruling": verdict_plain}
    elif isinstance(verdict_plain, Mapping):
        verdict_dict = dict(verdict_plain)
    else:
        verdict_dict = {}

    normalized_verdict = _normalize_verdict_dict(verdict_dict)

    strict_pair = _normalize_accuracy_pair(strict_accuracy)
    if strict_pair is None and (
        normalized_verdict["without_rate"] is not None
        or normalized_verdict["with_rate"] is not None
        or normalized_verdict["lift"] is not None
    ):
        strict_pair = _normalize_accuracy_pair(normalized_verdict)
    tolerate_pair = _normalize_accuracy_pair(tolerate_accuracy)

    safety_unwrapped = _unwrap_workspace_envelope(safety)
    if isinstance(safety_unwrapped, (list, tuple)):
        safety_in: dict[str, Any] = {"gate_flagged": _extract_gate_flagged(safety_unwrapped)}
    elif isinstance(safety_unwrapped, Mapping):
        safety_in = dict(safety_unwrapped)
        if safety_in.get("gate_flagged") is None:
            derived_flagged = _extract_gate_flagged(safety_in)
            if derived_flagged is not None:
                safety_in["gate_flagged"] = derived_flagged
    else:
        safety_in = {}
    for key, val in _extract_safety_from_report(verdict_dict).items():
        safety_in.setdefault(key, val)
    raw_warn_cats = safety_in.get("lint_warning_categories")
    warn_cats: dict[str, int] = {}
    if isinstance(raw_warn_cats, Mapping):
        for k, v in raw_warn_cats.items():
            if k and isinstance(v, int) and not isinstance(v, bool) and v > 0:
                warn_cats[str(k)] = v
    def _safe_opt_int(val: Any) -> int | None:
        if val is None or isinstance(val, bool):
            return None
        try:
            return int(val)
        except (TypeError, ValueError):
            return None

    normalized_safety = {
        "lint_passed": safety_in.get("lint_passed"),
        "lint_refusals": _safe_opt_int(safety_in.get("lint_refusals", 0)) or 0,
        "lint_warnings": _safe_opt_int(safety_in.get("lint_warnings", 0)) or 0,
        "lint_warning_categories": warn_cats,
        "leakage_clean": safety_in.get("leakage_clean"),
        "leaked_ids": [str(x) for x in (safety_in.get("leaked_ids") or [])],
        "holdout_looks": _safe_opt_int(safety_in.get("holdout_looks")),
        "gate_flagged": _safe_opt_int(safety_in.get("gate_flagged")),
        "round_safety": normalized_verdict.get("safety"),
    }

    pareto_raw = verdict_dict.get("pareto") if isinstance(verdict_dict, Mapping) else None
    if not pareto_raw and isinstance(verdict_dict.get("ablation"), Mapping):
        pareto_raw = verdict_dict["ablation"].get("pareto")
    pareto_out = dict(pareto_raw) if isinstance(pareto_raw, Mapping) and pareto_raw else None

    policy_raw = verdict_dict.get("policy")
    if policy_raw is None and isinstance(verdict_dict.get("round"), Mapping):
        policy_raw = verdict_dict["round"].get("policy")
    if policy_raw is None and isinstance(verdict_dict.get("attestation"), Mapping):
        att_map = verdict_dict["attestation"]
        policy_raw = att_map.get("policy")
        if policy_raw is None and (
            att_map.get("policy_passed") is not None or att_map.get("policy_violations")
        ):
            pp = att_map.get("policy_passed")
            pv = list(att_map.get("policy_violations") or [])
            policy_raw = {
                "enforced": True,
                "passed": bool(pp) if pp is not None else (len(pv) == 0),
                "violations": pv,
            }
    if policy_raw is None and isinstance(verdict_dict.get("round_gates"), Mapping):
        policy_raw = verdict_dict["round_gates"].get("policy")
    policy_out = _normalize_policy_block(policy_raw)

    out: dict[str, Any] = {
        "title": title,
        "domain": domain,
        "verdict": normalized_verdict,
        "safety": normalized_safety,
        "accuracy": {
            "strict": strict_pair,
            "tolerate": tolerate_pair,
        },
        "conflicts": _normalize_conflicts(conflicts, domain=domain),
        "cost": _normalize_cost(cost),
        "rule_diffs": _normalize_rule_diffs(rule_diffs),
    }
    if pareto_out:
        out["pareto"] = pareto_out
    if policy_out is not None:
        out["policy"] = policy_out
    return out


def _render_markdown(payload: Mapping[str, Any]) -> str:
    title = _escape_markdown(payload.get("title") or "Context-Lift PR Summary")
    domain_raw = payload.get("domain")
    domain = _escape_markdown(domain_raw).replace("`", "\\`") if domain_raw else ""
    heading = f"## {title}" + (f" (domain: `{domain}`)" if domain else "")

    lines = [PR_COMMENT_MARKER, heading, ""]

    # 1. Verdict
    verdict = payload.get("verdict") or {}
    ruling_raw = str(verdict.get("ruling") or "NOT RUN")
    ruling = _escape_markdown(ruling_raw)
    is_invalid = ruling_raw.strip().upper() == "INVALID"
    lines.append("### Verdict")
    summary_parts = [f"**{ruling}**"]
    if not is_invalid and verdict.get("lift") is not None:
        lift_str = _signed_pts(verdict["lift"])
        if verdict.get("ci_low") is not None and verdict.get("ci_high") is not None:
            lift_str += (
                f" (95% CI: [{_signed_pts(verdict['ci_low'])}, "
                f"{_signed_pts(verdict['ci_high'])}])"
            )
        summary_parts.append(f"lift {lift_str}")
    if verdict.get("n_questions") is not None:
        summary_parts.append(f"over {verdict['n_questions']} question(s)")
    lines.append("- Result: " + ", ".join(summary_parts))

    fixed_ids = verdict.get("fixed_ids") or []
    broke_ids = verdict.get("broke_ids") or []
    fixed_cnt = verdict.get("fixed_count")
    if fixed_cnt is None:
        fixed_cnt = len(fixed_ids)
    broke_cnt = verdict.get("broke_count")
    if broke_cnt is None:
        broke_cnt = len(broke_ids)
    safety_word = verdict.get("safety") or (payload.get("safety") or {}).get("round_safety")
    if safety_word and not is_invalid:
        lines.append(
            f"- Safety verdict: **{_escape_markdown(str(safety_word))}** "
            f"(fixed {int(fixed_cnt)}, broke {int(broke_cnt)})"
        )
    if not is_invalid and (fixed_ids or broke_ids):
        safe_broke = [_escape_markdown(x) for x in broke_ids[:10]]
        broke_note = (
            f" ({', '.join(safe_broke)}"
            + (f" and {len(broke_ids) - 10} more" if len(broke_ids) > 10 else "")
            + ")"
            if broke_ids
            else ""
        )
        lines.append(
            f"- Question flips: fixed {len(fixed_ids)}, broke {len(broke_ids)}{broke_note}"
        )
    policy = payload.get("policy")
    if isinstance(policy, Mapping) and policy.get("enforced", True):
        pol_word = "PASSED" if policy.get("passed") else "FAILED"
        violations = [str(v) for v in (policy.get("violations") or []) if str(v).strip()]
        if violations:
            v_text = "; ".join(_escape_markdown(v) for v in violations)
            lines.append(f"- Merge policy: **{pol_word}** ({v_text})")
        else:
            lines.append(f"- Merge policy: **{pol_word}**")
    for caveat in verdict.get("caveats") or []:
        lines.append(f"- Caveat: {_escape_markdown(caveat)}")
    lines.append("")

    # 2. Safety
    safety = payload.get("safety") or {}
    lines.append("### Safety")
    lint_passed = safety.get("lint_passed")
    lint_status = (
        "not run"
        if lint_passed is None
        else ("PASS" if lint_passed else "REFUSED")
    )
    warn_cats = safety.get("lint_warning_categories") or {}
    warn_detail = ""
    if isinstance(warn_cats, Mapping) and warn_cats:
        ordered = sorted(warn_cats.items(), key=lambda kv: (-int(kv[1]), str(kv[0])))
        warn_detail = ": " + ", ".join(
            f"{int(cnt)} {_escape_markdown(cat)}" for cat, cnt in ordered
        )
    lines.append(
        f"- Context lint: {lint_status} "
        f"({safety.get('lint_refusals', 0)} refusal(s), {safety.get('lint_warnings', 0)} warning(s){warn_detail})"
    )
    leak_clean = safety.get("leakage_clean")
    if leak_clean is None:
        lines.append("- Leakage check: not run")
    elif leak_clean:
        lines.append("- Leakage check: PASS (0 leaked golds)")
    else:
        leaked = [_escape_markdown(x) for x in (safety.get("leaked_ids") or [])[:8]]
        if leaked:
            lines.append(
                f"- Leakage check: FAIL ({len(safety.get('leaked_ids') or [])} leaked: {', '.join(leaked)})"
            )
        else:
            lines.append("- Leakage check: FAIL")
    if safety.get("holdout_looks") is not None and not isinstance(safety.get("holdout_looks"), bool):
        try:
            hl_val: Any = int(safety["holdout_looks"])
        except (TypeError, ValueError):
            hl_val = _escape_markdown(safety["holdout_looks"])
        lines.append(f"- Holdout looks recorded: {hl_val}")
    if safety.get("gate_flagged") is not None and not isinstance(safety.get("gate_flagged"), bool):
        try:
            gf_val: Any = int(safety["gate_flagged"])
        except (TypeError, ValueError):
            gf_val = _escape_markdown(safety["gate_flagged"])
        lines.append(f"- Answer-key gate defects flagged: {gf_val}")
    lines.append("")

    # 3. Accuracy (Strict vs --extra-columns tolerate)
    accuracy = payload.get("accuracy") or {}
    strict_acc = accuracy.get("strict")
    tol_acc = accuracy.get("tolerate")
    lines.append("### Accuracy (Strict vs `--extra-columns tolerate`)")
    if is_invalid:
        lines.append("Accuracy and lift metrics are suppressed because this run verdict is **INVALID**.")
    elif strict_acc or tol_acc:
        lines.append("| Mode | Baseline | Candidate | Lift |")
        lines.append("| --- | ---: | ---: | ---: |")
        if strict_acc:
            lines.append(
                f"| Strict | {_pct(strict_acc.get('without'))} | "
                f"{_pct(strict_acc.get('with'))} | {_signed_pts(strict_acc.get('lift'))} |"
            )
        else:
            lines.append("| Strict | not measured | not measured | n/a |")
        if tol_acc:
            lines.append(
                f"| `--extra-columns tolerate` | {_pct(tol_acc.get('without'))} | "
                f"{_pct(tol_acc.get('with'))} | {_signed_pts(tol_acc.get('lift'))} |"
            )
        else:
            lines.append("| `--extra-columns tolerate` | not measured | not measured | n/a |")
        if (
            strict_acc
            and tol_acc
            and strict_acc.get("with") is not None
            and tol_acc.get("with") is not None
        ):
            gap = tol_acc["with"] - strict_acc["with"]
            lines.append(
                f"\nExtra-column formatting gap on candidate arm: {_signed_pts(gap)}."
            )
    else:
        lines.append("No accuracy comparison measured in this run.")
    lines.append("")

    # 4. Conflict Radar
    conflicts = payload.get("conflicts") or []
    lines.append("### Conflict Radar")
    if conflicts:
        n_refuse = sum(1 for c in conflicts if c.get("severity") == "REFUSE")
        n_warn = len(conflicts) - n_refuse
        lines.append(
            f"{len(conflicts)} conflict finding(s): {n_refuse} refusal(s), {n_warn} warning(s)."
        )
        lines.append("")
        lines.append("| Severity | Check | Scope / Location | Detail |")
        lines.append("| --- | --- | --- | --- |")
        for item in conflicts:
            lines.append(
                f"| {_escape_cell(item.get('severity'))} "
                f"| {_escape_cell(item.get('check'))} "
                f"| {_escape_sql_cell(item.get('where'))} "
                f"| {_escape_sql_cell(item.get('detail'))} |"
            )
    else:
        lines.append("No same-domain or cross-domain conflicts detected.")
    lines.append("")

    # 5. Cost Efficiency ($/correct answer)
    cost = payload.get("cost") or {}
    lines.append("### Cost Efficiency (`$/correct answer`)")
    if (
        cost.get("without_usd_per_correct") is not None
        or cost.get("with_usd_per_correct") is not None
    ):
        lines.append("| Arm | Spend (USD) | Correct | `$/correct answer` |")
        lines.append("| --- | ---: | ---: | ---: |")
        lines.append(
            f"| Baseline | {_usd(cost.get('without_usd'))} | "
            f"{cost.get('without_correct') if cost.get('without_correct') is not None else 'n/a'} | "
            f"{_usd(cost.get('without_usd_per_correct'))} |"
        )
        lines.append(
            f"| Candidate | {_usd(cost.get('with_usd'))} | "
            f"{cost.get('with_correct') if cost.get('with_correct') is not None else 'n/a'} | "
            f"{_usd(cost.get('with_usd_per_correct'))} |"
        )
        if cost.get("delta_usd_per_correct") is not None:
            lines.append(
                f"\nDelta: **{_signed_usd(cost['delta_usd_per_correct'])} per correct answer**."
            )
    else:
        lines.append("Cost per correct answer not measured in this run.")
    pareto = payload.get("pareto")
    if isinstance(pareto, Mapping) and any(
        pareto.get(k) is not None
        for k in ("latency_delta_ms", "cost_delta_usd", "turns_delta", "refusal_delta")
    ):
        p_bits = []
        if pareto.get("latency_delta_ms") is not None:
            p_bits.append(f"latency delta: {float(pareto['latency_delta_ms']):+.0f} ms")
        if pareto.get("turns_delta") is not None:
            p_bits.append(f"turns delta: {float(pareto['turns_delta']):+.2f}")
        if pareto.get("cost_delta_usd") is not None:
            p_bits.append(f"cost delta: {float(pareto['cost_delta_usd']):+.4f} USD")
        if pareto.get("refusal_delta") is not None:
            p_bits.append(f"refusal delta: {float(pareto['refusal_delta']):+.1%}")
        if p_bits:
            lines.append(f"\nPareto deltas (with vs without context): {', '.join(p_bits)}.")
    lines.append("")

    # 6. AST-Attributed Rule Diffs
    rule_diffs = payload.get("rule_diffs") or []
    lines.append("### AST-Attributed Rule Diffs")
    if rule_diffs:
        lines.append("| File | Action | Rule | Fixed / Broke | Referenced Schema |")
        lines.append("| --- | --- | --- | --- | --- |")
        for diff in rule_diffs:
            fixed_txt = ", ".join(diff.get("fixed") or []) or "none"
            broke_txt = ", ".join(diff.get("broke") or []) or "none"
            schema_bits = _dedupe_schema_tokens(
                list(diff.get("tables") or []) + list(diff.get("columns") or [])
            )
            schema_txt = ", ".join(schema_bits) if schema_bits else "none"
            lines.append(
                f"| {_escape_cell(diff.get('file'))} "
                f"| {_escape_cell(diff.get('action'))} "
                f"| {_escape_sql_cell(diff.get('rule'))} "
                f"| fixed: {_escape_cell(fixed_txt)}; broke: {_escape_cell(broke_txt)} "
                f"| {_escape_cell(schema_txt)} |"
            )
    else:
        lines.append("No AST-attributed rule diffs recorded.")

    lines.append("")
    lines.append("Measured with [contextlift](https://github.com/moutasemalakkad/context-lift)")
    return "\n".join(lines) + "\n"


def format_pr_summary(
    summary: Mapping[str, Any] | None = None,
    *,
    fmt: str = "markdown",
    verdict: Mapping[str, Any] | str | None = None,
    safety: Mapping[str, Any] | Sequence[Any] | None = None,
    strict_accuracy: Mapping[str, Any] | None = None,
    tolerate_accuracy: Mapping[str, Any] | None = None,
    conflicts: Sequence[Any] | None = None,
    cost: Mapping[str, Any] | None = None,
    rule_diffs: Sequence[Any] | None = None,
    domain: str | None = None,
    title: str = "Context-Lift PR Summary",
) -> str:
    """Render a PR summary as GitHub Markdown (`fmt='markdown'`) or JSON (`fmt='json'`)."""
    norm_fmt = (fmt or "markdown").strip().lower()
    if norm_fmt not in ("markdown", "json"):
        raise ValueError(f"unsupported PR summary format {fmt!r}: expected 'markdown' or 'json'")

    if summary is not None and all(
        arg is None
        for arg in (
            verdict,
            safety,
            strict_accuracy,
            tolerate_accuracy,
            conflicts,
            cost,
            rule_diffs,
            domain,
        )
    ):
        payload = build_pr_summary(
            verdict=summary.get("verdict"),
            safety=summary.get("safety"),
            strict_accuracy=(summary.get("accuracy") or {}).get("strict")
            if isinstance(summary.get("accuracy"), Mapping)
            else summary.get("strict_accuracy"),
            tolerate_accuracy=(summary.get("accuracy") or {}).get("tolerate")
            if isinstance(summary.get("accuracy"), Mapping)
            else summary.get("tolerate_accuracy"),
            conflicts=summary.get("conflicts"),
            cost=summary.get("cost"),
            rule_diffs=summary.get("rule_diffs"),
            domain=summary.get("domain"),
            title=str(summary.get("title") or title),
        )
    else:
        base = dict(summary or {})
        base_acc = base.get("accuracy") if isinstance(base.get("accuracy"), Mapping) else {}
        payload = build_pr_summary(
            verdict=verdict if verdict is not None else base.get("verdict"),
            safety=safety if safety is not None else base.get("safety"),
            strict_accuracy=(
                strict_accuracy
                if strict_accuracy is not None
                else base_acc.get("strict", base.get("strict_accuracy"))
            ),
            tolerate_accuracy=(
                tolerate_accuracy
                if tolerate_accuracy is not None
                else base_acc.get("tolerate", base.get("tolerate_accuracy"))
            ),
            conflicts=conflicts if conflicts is not None else base.get("conflicts"),
            cost=cost if cost is not None else base.get("cost"),
            rule_diffs=rule_diffs if rule_diffs is not None else base.get("rule_diffs"),
            domain=domain if domain is not None else base.get("domain"),
            title=str(title or base.get("title") or "Context-Lift PR Summary"),
        )

    if summary is not None and isinstance(summary.get("pareto"), Mapping) and not payload.get("pareto"):
        payload["pareto"] = dict(summary["pareto"])
    if summary is not None and isinstance(summary.get("policy"), Mapping) and not payload.get("policy"):
        payload["policy"] = dict(summary["policy"])

    if norm_fmt == "json":
        return json.dumps(payload, indent=2, sort_keys=True)
    return _render_markdown(payload)


def load_pr_summary_inputs(
    *,
    report_path: str | pathlib.Path | None = None,
    report_data: Mapping[str, Any] | None = None,
    tolerate_report_path: str | pathlib.Path | None = None,
    lint_path: str | pathlib.Path | None = None,
    attribution_path: str | pathlib.Path | None = None,
    cost_path: str | pathlib.Path | None = None,
    safety_path: str | pathlib.Path | None = None,
    domain: str | None = None,
) -> dict[str, Any]:
    """Load saved JSON outputs from `ablate`, `round`, `lint`, and `attribute` into a summary dict."""
    def _read_json(path: str | pathlib.Path | None) -> Any:
        if not path:
            return {}
        p = pathlib.Path(path)
        if not p.is_file():
            return {}
        return json.loads(p.read_text(encoding="utf-8"))

    if report_data is not None:
        report: Any = report_data
    elif report_path == "-":
        report = read_stdin_report(explicit=True)
    else:
        report = _read_json(report_path)
    tolerate = _read_json(tolerate_report_path)
    lint_data = _read_json(lint_path)
    attr_data = _read_json(attribution_path)
    cost_data = _read_json(cost_path)
    safety_raw = _read_json(safety_path)
    if isinstance(safety_raw, list):
        safety_data: dict[str, Any] = {
            "gate_flagged": _extract_gate_flagged(safety_raw)
        }
    elif isinstance(safety_raw, Mapping):
        safety_data = dict(safety_raw)
        if safety_data.get("gate_flagged") is None:
            derived_flagged = _extract_gate_flagged(safety_data)
            if derived_flagged is not None:
                safety_data["gate_flagged"] = derived_flagged
    else:
        safety_data = {}
    if not isinstance(report, Mapping):
        report = {}
    if not isinstance(tolerate, Mapping):
        tolerate = {}
    if not isinstance(lint_data, Mapping):
        lint_data = {}
    if not isinstance(attr_data, Mapping):
        attr_data = {}
    if not isinstance(cost_data, Mapping):
        cost_data = {}
    else:
        cost_data = dict(cost_data)

    findings = lint_data.get("findings") or []
    conflict_checks = {
        "conflicting rule",
        "cross-domain conflict",
        "cross-domain divergence",
        "cross-layer metric conflict",
        "cross-layer enum conflict",
    }
    conflicts = [
        f for f in findings
        if isinstance(f, Mapping) and f.get("check") in conflict_checks
    ]
    if lint_data:
        safety_data.setdefault("lint_passed", lint_data.get("passed"))
        safety_data.setdefault(
            "lint_refusals",
            sum(1 for f in findings if isinstance(f, Mapping) and f.get("severity") == "REFUSE"),
        )
        safety_data.setdefault(
            "lint_warnings",
            sum(1 for f in findings if isinstance(f, Mapping) and f.get("severity") == "WARN"),
        )
        warn_counts: dict[str, int] = {}
        for f in findings:
            if isinstance(f, Mapping) and f.get("severity") == "WARN":
                chk = str(f.get("check") or "other").strip() or "other"
                warn_counts[chk] = warn_counts.get(chk, 0) + 1
        if warn_counts:
            safety_data.setdefault("lint_warning_categories", warn_counts)
    for key, val in _extract_safety_from_report(report).items():
        safety_data.setdefault(key, val)

    if cost_data and isinstance(report, Mapping):
        wo = report.get("without_context")
        wi = report.get("with_context")
        if isinstance(wo, Mapping) and wo.get("k") is not None:
            cost_data.setdefault("without_correct", int(wo["k"]))
        if isinstance(wi, Mapping) and wi.get("k") is not None:
            cost_data.setdefault("with_correct", int(wi["k"]))
        rd = report.get("round")
        if isinstance(rd, Mapping) and isinstance(rd.get("holdout"), Mapping):
            ho = rd["holdout"]
            if ho.get("without_correct") is not None:
                cost_data.setdefault("without_correct", int(ho["without_correct"]))
            if ho.get("with_correct") is not None:
                cost_data.setdefault("with_correct", int(ho["with_correct"]))

    raw_rule_diffs = (
        attr_data.get("rule_diffs")
        or attr_data.get("impacts")
        or attr_data.get("rules")
        or attr_data.get("suspects")
        or []
    )
    default_rule_file = str(
        attr_data.get("context")
        or attr_data.get("context_file")
        or attr_data.get("source_file")
        or attr_data.get("file")
        or ""
    ).strip()
    if default_rule_file and isinstance(raw_rule_diffs, list):
        rule_diffs = _normalize_rule_diffs(raw_rule_diffs, default_file=default_rule_file)
    else:
        rule_diffs = raw_rule_diffs

    resolved_domain = domain
    if not resolved_domain:
        lint_dom = str(lint_data.get("domain") or "").strip()
        if lint_dom and lint_dom.lower() != "domain":
            resolved_domain = lint_dom
    if conflicts:
        conflicts = _normalize_conflicts(conflicts, domain=resolved_domain)

    return build_pr_summary(
        verdict=report or None,
        safety=safety_data or None,
        strict_accuracy=report or None,
        tolerate_accuracy=tolerate or None,
        conflicts=conflicts,
        cost=cost_data or None,
        rule_diffs=rule_diffs,
        domain=resolved_domain,
    )


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="contextlift pr-summary",
        description="Format evaluation and lint outputs as a GitHub PR comment or JSON.",
    )
    parser.add_argument("--format", dest="fmt", choices=("markdown", "json"), default="markdown")
    parser.add_argument(
        "--report",
        help="Saved ablate/round JSON report (strict mode); use '-' or pipe JSON on stdin",
    )
    parser.add_argument("--tolerate-report", help="Saved ablate/round JSON report (--extra-columns tolerate)")
    parser.add_argument("--lint", help="Saved `contextlift lint --json` output")
    parser.add_argument("--attribution", help="Saved `contextlift attribute --json` output")
    parser.add_argument("--cost", help="JSON file with baseline/candidate spend and correct counts")
    parser.add_argument("--safety", help="JSON file with leakage/gate/holdout safety metadata")
    parser.add_argument("--domain", help="Domain scope evaluated in this PR")
    parser.add_argument("--out", help="Write formatted summary to this file instead of stdout")
    args = parser.parse_args(argv)

    report_path = args.report
    report_data = None
    if report_path is None or report_path == "-":
        try:
            report_data = read_stdin_report(explicit=(report_path == "-"))
        except ValueError as exc:
            print(f"pr-summary: {exc}", file=sys.stderr)
            return 2
        report_path = None

    summary = load_pr_summary_inputs(
        report_path=report_path,
        report_data=report_data,
        tolerate_report_path=args.tolerate_report,
        lint_path=args.lint,
        attribution_path=args.attribution,
        cost_path=args.cost,
        safety_path=args.safety,
        domain=args.domain,
    )
    rendered = format_pr_summary(summary, fmt=args.fmt)
    if args.out:
        pathlib.Path(args.out).write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())
