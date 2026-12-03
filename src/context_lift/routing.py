# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Routing accuracy: did the system pick the right table for the question?

In a warehouse with many tables, a text-to-SQL pipeline usually has a first
stage that routes the question to one table (`dataset.table`), and a second
stage that writes SQL against it. A routing miss guarantees a generation miss,
so routing is scored on its own — the report should say WHICH stage failed.

`evaluate_routing` grades predicted tables against gold tables and returns a
RoutingReport with two rates, each with a Wilson confidence interval:

- dataset accuracy — the predicted table is in the right dataset (the first
  dot-separated part matches). Reported because most routing misses land in
  the right dataset but the wrong table; one exact-match number hides that.
- table accuracy   — the full `dataset.table` string matches exactly.

Unlike the SQL harness, nothing is ever excluded from the denominator: an
empty or unparseable prediction is a real wrong answer, not missing data. The
harness's exclusions (GOLD_ERROR, EMPTY_BOTH) exist because a broken gold
can't grade anything — here a broken gold raises instead, since a routing gold
is a single table name and cheap to fix.

Optional catalog snapping: a model that generates the table name freely can
blend two real names into one that does not exist. When a catalog (the set of
valid `dataset.table` names) is given, a near-miss prediction is snapped onto
the closest valid name before scoring, and the report carries `n_snapped` so
the correction is never invisible. Two runs are only comparable when they
agree on whether a catalog was used.
"""
from __future__ import annotations

from dataclasses import dataclass
import difflib
import re

from .metrics import Proportion, proportion, wilson_interval_rate

# A routing row: (id, question, gold_table, predicted_table).
RoutingRow = tuple[str, str, str, str]

# Snap threshold for difflib similarity (0..1). 0.8 is tight enough that a
# blend of two real names snaps to the nearer one, while a table that simply
# is not in the catalog stays unmatched instead of snapping to a random entry.
SNAP_CUTOFF = 0.8


@dataclass(frozen=True)
class RoutingResult:
    """The outcome of scoring one routing prediction.

    `pred_table` is the normalized (and possibly snapped) name that was
    actually scored; `raw_prediction` keeps the input as given, so a report
    can show what the snap or normalization changed.
    """

    id: str
    question: str
    gold_table: str
    pred_table: str
    raw_prediction: str
    snapped: bool
    dataset_correct: bool
    table_correct: bool


@dataclass(frozen=True)
class RoutingReport:
    """All per-question results plus the two headline rates with CIs.

    There is no n_scored/n_excluded pair here on purpose: routing has no
    exclusions, so the denominator of both rates is always `n_total`.
    `n_snapped` says how many predictions the catalog snap corrected — a
    reader comparing two runs needs it to know the rates are comparable.
    """

    results: list[RoutingResult]
    n_total: int
    n_snapped: int
    dataset: Proportion
    table: Proportion

    def correctness_vector(self, dataset: bool = False) -> list[bool]:
        """Per-question correctness in input order, for McNemar comparisons.

        Run the same questions in the same order through two routers and the
        two vectors line up by position, as metrics.mcnemar_from_vectors
        requires. Pass dataset=True to compare on the dataset tier instead of
        exact table.
        """
        field = "dataset_correct" if dataset else "table_correct"
        return [getattr(r, field) for r in self.results]


def normalize_table_name(name: str) -> str:
    """Reduce a fully-qualified table name to the canonical lowercase
    `dataset.table`.

    Model output arrives with decoration that should not count as a miss:
    surrounding whitespace, quotes or backticks, a `bigquery:` prefix, a
    3-part `project.dataset.table`, or mixed SQL identifier casing. Quotes
    and backticks are stripped from each dot-separated part, so
    `` `p`.`d`.`t` `` reduces the same way as `p.d.t`. Lowercasing unifies
    case handling across single-table routing, multi-table routing, catalog
    snapping, and SQL table extraction (`mine.tables_named`).
    """
    name = name.strip().strip("'\"`")
    if name.lower().startswith("bigquery:"):
        name = name[len("bigquery:"):]
    parts = [part.strip().strip("'\"`").lower() for part in name.split(".")]
    if len(parts) == 3:
        parts = parts[1:]
    return ".".join(parts)


def snap_to_catalog(name: str, catalog: set[str]) -> tuple[str, bool]:
    """Snap a near-miss table name onto the closest catalog entry.

    Returns (name, snapped). An empty name or an exact catalog member passes
    through untouched. Both `name` and `catalog` are normalized case-
    insensitively, and the catalog is sorted before matching so a similarity
    tie always resolves the same way across runs.
    """
    norm_name = normalize_table_name(name)
    norm_catalog = {normalize_table_name(entry) for entry in catalog if entry}
    if not norm_name or norm_name in norm_catalog:
        return norm_name, False
    close = difflib.get_close_matches(norm_name, sorted(norm_catalog), n=1, cutoff=SNAP_CUTOFF)
    return (close[0], True) if close else (norm_name, False)


def _score_one(
    row: RoutingRow, catalog: set[str] | None
) -> RoutingResult:
    """Normalize, optionally snap, then score both tiers for one row."""
    id_, question, raw_gold, raw_pred = row

    gold_table = normalize_table_name(raw_gold)
    if not gold_table:
        raise ValueError(f"row {id_!r}: empty gold_table — fix the answer key")

    pred_table = normalize_table_name(raw_pred)
    snapped = False
    if catalog is not None:
        pred_table, snapped = snap_to_catalog(pred_table, catalog)

    gold_dataset = gold_table.split(".")[0]
    pred_dataset = pred_table.split(".")[0] if pred_table else ""

    return RoutingResult(
        id=id_,
        question=question,
        gold_table=gold_table,
        pred_table=pred_table,
        raw_prediction=raw_pred,
        snapped=snapped,
        dataset_correct=bool(pred_dataset) and pred_dataset == gold_dataset,
        table_correct=pred_table == gold_table,
    )


def evaluate_routing(
    rows: list[RoutingRow],
    catalog: set[str] | None = None,
    confidence: float = 0.95,
) -> RoutingReport:
    """Score every routing prediction and return a RoutingReport.

    Args:
        rows: list of (id, question, gold_table, predicted_table).
        catalog: optional set of valid `dataset.table` names. When given,
            near-miss predictions snap to the closest entry before scoring
            (and the snap count is reported). When None, no snapping.
        confidence: confidence level for both Wilson intervals (default 0.95).

    Raises:
        ValueError: a row's gold_table is empty after normalization. A broken
            answer key fails loudly instead of skewing the rates.
    """
    norm_catalog = (
        {normalize_table_name(entry) for entry in catalog if entry}
        if catalog is not None else None
    )
    results = [_score_one(row, norm_catalog) for row in rows]

    n_total = len(results)
    k_dataset = sum(1 for r in results if r.dataset_correct)
    k_table = sum(1 for r in results if r.table_correct)

    return RoutingReport(
        results=results,
        n_total=n_total,
        n_snapped=sum(1 for r in results if r.snapped),
        dataset=proportion(k_dataset, n_total, confidence),
        table=proportion(k_table, n_total, confidence),
    )


def _clustered_proportion(
    hits_per_question: list[int],
    sizes_per_question: list[int],
    confidence: float = 0.95,
) -> Proportion:
    """Ratio-estimator proportion with a question-level clustered Wilson CI.

    Tables within the same question are correlated (clustered by question), so
    a pooled Wilson interval over total table mentions treats them as
    independent Bernoulli trials and understates CI width by up to sqrt(m).
    Computes Cochran's cluster-robust ratio variance to obtain a Rao-Scott
    effective sample size `n_eff <= n_total_tables`, then builds a Wilson
    interval at `n_eff` (strictly in [0, 1], defaulting to `n_questions`
    effective trials when the rate sits on the boundary 0 or 1).
    """
    active = [(h, m) for h, m in zip(hits_per_question, sizes_per_question) if m > 0]
    total_hits = sum(h for h, _ in active)
    total_size = sum(m for _, m in active)
    if total_size == 0 or not active:
        return Proportion(k=0, n=0, point=0.0, low=0.0, high=1.0)
    p_hat = total_hits / total_size
    n_clusters = len(active)
    if n_clusters == 1:
        n_eff = 1.0
    else:
        v_srs = p_hat * (1.0 - p_hat) / total_size
        if v_srs <= 0.0:
            # Boundary rate (0 or 1): worst-case rho = 1 gives 1 effective
            # trial per question rather than per table mention.
            n_eff = float(n_clusters)
        else:
            sum_sq = sum((h - p_hat * m) ** 2 for h, m in active)
            v_cluster = (n_clusters / ((n_clusters - 1) * total_size * total_size)) * sum_sq
            deff = max(1.0, v_cluster / v_srs)
            n_eff = min(float(total_size), total_size / deff)
    low, high = wilson_interval_rate(p_hat, n_eff, confidence)
    return Proportion(k=total_hits, n=total_size, point=p_hat, low=low, high=high)


@dataclass(frozen=True)
class RoutingSetResult:
    """Scoring one multi-table routing prediction against a gold table SET.

    Enterprise questions rarely route to one table: measured on BEAVER DW,
    120 of 121 questions need 2-7 tables. `covered` is true when every gold
    table was predicted (retrieval recall at the question level), while
    `precision` and `f1` penalize over-prediction (so dumping every table in
    the warehouse cannot look like 100%).
    """

    id: str
    question: str
    gold_tables: tuple[str, ...]
    pred_tables: tuple[str, ...]
    covered: bool          # every gold table predicted
    exact: bool            # predicted set == gold set
    n_gold_hit: int        # gold tables that were predicted
    precision: float = 0.0
    recall: float = 0.0
    f1: float = 0.0


@dataclass(frozen=True)
class RoutingSetReport:
    """Multi-table routing rates with question-level confidence intervals.

    `coverage` is the per-question rate of full gold coverage; `exact` is the
    stricter set-equality rate; `table_recall` and `table_precision` carry
    question-level clustered CIs (accounting for intra-question correlation);
    `table_f1` is the micro harmonic mean of table precision and recall, and
    `macro_precision` / `macro_recall` / `macro_f1` average across questions.
    """

    results: list[RoutingSetResult]
    n_total: int
    coverage: Proportion
    exact: Proportion
    table_recall: Proportion
    table_precision: Proportion = Proportion(0, 0, 0.0, 0.0, 1.0)
    table_f1: float = 0.0
    macro_precision: float = 0.0
    macro_recall: float = 0.0
    macro_f1: float = 0.0
    # How many predicted table names the catalog snap corrected, and whether
    # a catalog was given at all. Two runs are comparable only when both
    # snapped or neither did, so the count travels with the rates.
    n_snapped: int = 0
    catalog_used: bool = False

    def summary(self) -> str:
        lines = [
            f"multi-table routing over {self.n_total} questions",
            f"  full coverage  : {self.coverage.point:6.1%}  "
            f"[{self.coverage.low:.1%}, {self.coverage.high:.1%}]"
            "   every gold table predicted",
            f"  exact set      : {self.exact.point:6.1%}  "
            f"[{self.exact.low:.1%}, {self.exact.high:.1%}]",
            f"  table recall   : {self.table_recall.point:6.1%}  "
            f"[{self.table_recall.low:.1%}, {self.table_recall.high:.1%}]"
            "   clustered by question",
            f"  table precision: {self.table_precision.point:6.1%}  "
            f"[{self.table_precision.low:.1%}, {self.table_precision.high:.1%}]"
            "   clustered by question",
            f"  table F1       : {self.table_f1:6.1%}   "
            f"(macro P={self.macro_precision:.1%}, R={self.macro_recall:.1%}, F1={self.macro_f1:.1%})",
            "  recall alone rewards naming every table; precision and F1 are "
            "the numbers that charge for it",
        ]
        if self.catalog_used:
            lines.append(f"  catalog snap   : {self.n_snapped} predicted name(s) "
                         "moved to the nearest catalog entry")
        lines += [
            "",
            "questions missing gold tables:",
        ]
        misses = [r for r in self.results if not r.covered]
        for r in misses[:30]:
            missing = sorted(set(r.gold_tables) - set(r.pred_tables))
            lines.append(f"  {r.id}  missing {', '.join(missing)}")
        if len(misses) > 30:
            lines.append(f"  ... and {len(misses) - 30} more")
        if not misses:
            lines.append("  (none)")
        return "\n".join(lines)


def evaluate_routing_sets(
    rows: list[tuple[str, str, str, str]],
    separator: str = "|",
    confidence: float = 0.95,
    catalog: set[str] | None = None,
) -> RoutingSetReport:
    """Grade table-SET predictions against gold table sets.

    Each row is (id, question, gold_tables, pred_tables), both table fields
    separator-joined. Names are normalized case-insensitively to canonical
    lowercase via `normalize_table_name`, matching single-table routing and
    SQL table extraction. With a `catalog`, each predicted name snaps to the
    nearest catalog entry first, exactly as single-table routing does, and
    the report counts how many moved.
    """
    norm_catalog = (
        {normalize_table_name(entry) for entry in catalog if entry}
        if catalog is not None else None
    )
    results: list[RoutingSetResult] = []
    hits_per_q: list[int] = []
    gold_sizes: list[int] = []
    pred_sizes: list[int] = []
    n_snapped = 0
    for id_, question, raw_gold, raw_pred in rows:
        gold = tuple(sorted({
            normalize_table_name(t)
            for t in raw_gold.split(separator) if t.strip()
        }))
        if not gold:
            raise ValueError(f"row {id_!r}: empty gold_tables — fix the answer key")
        predicted = []
        for t in raw_pred.split(separator):
            if not t.strip():
                continue
            name = normalize_table_name(t)
            if norm_catalog is not None:
                name, moved = snap_to_catalog(name, norm_catalog)
                n_snapped += int(moved)
            predicted.append(name)
        pred = tuple(sorted(set(predicted)))
        hit = sum(1 for t in gold if t in pred)
        rec = hit / len(gold)
        prec = (hit / len(pred)) if pred else 0.0
        f1 = (2.0 * prec * rec / (prec + rec)) if (prec + rec) > 0.0 else 0.0
        hits_per_q.append(hit)
        gold_sizes.append(len(gold))
        pred_sizes.append(len(pred))
        results.append(RoutingSetResult(
            id=id_, question=question, gold_tables=gold, pred_tables=pred,
            covered=hit == len(gold), exact=gold == pred, n_gold_hit=hit,
            precision=prec, recall=rec, f1=f1,
        ))
    n = len(results)
    table_recall = _clustered_proportion(hits_per_q, gold_sizes, confidence)
    table_precision = _clustered_proportion(hits_per_q, pred_sizes, confidence)
    p_pt, r_pt = table_precision.point, table_recall.point
    table_f1 = (2.0 * p_pt * r_pt / (p_pt + r_pt)) if (p_pt + r_pt) > 0.0 else 0.0
    macro_p = (sum(r.precision for r in results) / n) if n else 0.0
    macro_r = (sum(r.recall for r in results) / n) if n else 0.0
    macro_f1 = (sum(r.f1 for r in results) / n) if n else 0.0
    return RoutingSetReport(
        results=results,
        n_total=n,
        coverage=proportion(sum(1 for r in results if r.covered), n, confidence),
        exact=proportion(sum(1 for r in results if r.exact), n, confidence),
        table_recall=table_recall,
        table_precision=table_precision,
        table_f1=table_f1,
        macro_precision=macro_p,
        macro_recall=macro_r,
        macro_f1=macro_f1,
        n_snapped=n_snapped,
        catalog_used=norm_catalog is not None,
    )


def as_eval_report_sets(report: RoutingSetReport):
    """A multi-table routing report in the shape `ablate`, `pool` and `climb`
    consume, so two multi-table routers compare with the same paired test.

    A question counts as correct only when the predicted set EQUALS the gold
    set. Full coverage would be the friendlier rule and the wrong one here:
    a router that names every table in the warehouse covers every gold set,
    and a paired test on coverage would score that dump as a perfect arm.
    Precision, recall and F1 ride along in each row's detail.
    """
    from .harness import EvalReport, QuestionResult
    results = [
        QuestionResult(
            id=r.id, question=r.question,
            verdict="MATCH" if r.exact else "MISMATCH",
            execution_correct=r.exact, adjusted_correct=r.exact,
            judged=False, judge_verdict="",
            detail=(f"gold {'|'.join(r.gold_tables)}; predicted "
                    f"{'|'.join(r.pred_tables) or '(none)'}; precision "
                    f"{r.precision:.3f}, recall {r.recall:.3f}, F1 {r.f1:.3f}"),
            answer="|".join(r.pred_tables),
        )
        for r in report.results
    ]
    return EvalReport(results=results, n_total=report.n_total, n_scored=report.n_total,
                      n_excluded=0, execution=report.exact, adjusted=report.exact)


# The shapes a routing failure takes, in the order a person has to decide about
# them: no documents to route to at all, a near miss the snap explains, the
# retriever in the wrong place, or the right place and the wrong table. The
# first and the third used to be one number, and they are the first decision a
# customer makes - write documents, or fix the retriever.
ROUTING_BUCKET_MEANINGS = {
    "NO_PREDICTION": "the router named nothing at all",
    "GOLD_NOT_IN_CATALOG": "the right table is not in the catalog, so nothing could route to it "
                           "- a coverage problem, fixed by writing documents",
    "SNAPPED_TO_SIBLING": "the router named a table that does not exist and the catalog snap "
                          "moved it to the nearest real one - a near miss",
    "WRONG_DATASET": "the router went to a different dataset - a retrieval problem",
    "WRONG_TABLE_SAME_DATASET": "right dataset, wrong table - the documents do not separate "
                                "neighbours",
}


def triage_routing(report: RoutingReport, catalog: set[str] | None = None) -> list[tuple[str, list[str]]]:
    """Every wrong routing, grouped by what kind of wrong, most common first.

    Without a catalog the coverage bucket cannot be told from a wrong dataset,
    and the report says so rather than guessing.
    """
    norm_catalog = (
        {normalize_table_name(entry) for entry in catalog if entry}
        if catalog is not None else None
    )
    buckets: dict[str, list[str]] = {}
    for result in report.results:
        if result.table_correct:
            continue
        if not result.raw_prediction.strip():
            kind = "NO_PREDICTION"
        elif norm_catalog is not None and normalize_table_name(result.gold_table) not in norm_catalog:
            kind = "GOLD_NOT_IN_CATALOG"
        elif result.snapped:
            kind = "SNAPPED_TO_SIBLING"
        elif not result.dataset_correct:
            kind = "WRONG_DATASET"
        else:
            kind = "WRONG_TABLE_SAME_DATASET"
        buckets.setdefault(kind, []).append(result.id)
    return sorted(buckets.items(), key=lambda item: (-len(item[1]), item[0]))


def format_routing_triage(report: RoutingReport, catalog: set[str] | None = None) -> str:
    wrong = [r for r in report.results if not r.table_correct]
    if not wrong:
        return ""
    lines = [f"{len(wrong)} wrong routings by shape:"]
    for kind, ids in triage_routing(report, catalog):
        share = len(ids) / len(wrong)
        lines.append(f"  {kind:26} {len(ids):4} {share:5.0%}  {ROUTING_BUCKET_MEANINGS[kind]}")
    if catalog is None:
        lines.append("  (no --catalog: a table missing from the catalog counts as a wrong "
                     "dataset here; pass the catalog to tell coverage from retrieval)")
    return "\n".join(lines)


def as_eval_report(report: RoutingReport):
    """A routing report in the shape `ablate`, `pool` and `climb` consume.

    Routing is per-question correct-or-not with a different definition of
    correct, and that is all the paired test needs. `score-routing
    --save-report` writes this, so two routing arms compare with the same
    command, the same clustered line and the same fixed/broke count as two SQL
    arms - the arithmetic a field engineer had been doing by hand.
    """
    from .harness import EvalReport, QuestionResult
    results = [
        QuestionResult(
            id=r.id, question=r.question,
            verdict="MATCH" if r.table_correct else "MISMATCH",
            execution_correct=r.table_correct, adjusted_correct=r.table_correct,
            judged=False, judge_verdict="",
            detail=f"gold {r.gold_table}; predicted {r.pred_table}"
                   + (" (snapped)" if r.snapped else ""),
            answer=r.pred_table,
        )
        for r in report.results
    ]
    return EvalReport(results=results, n_total=report.n_total, n_scored=report.n_total,
                      n_excluded=0, execution=report.table, adjusted=report.table)


# --- the answer key itself, before any routing is scored -----------------------

_CTE_DEF = re.compile(r"(?:\bWITH\b|,)\s*(?:RECURSIVE\s+)?([A-Za-z_]\w*)\s+AS\s*\(", re.I)


def _tables_from_gold_sql(sql: str) -> list[str]:
    """Extract ALL distinct referenced tables (FROM and JOIN) from `sql`,
    excluding CTE aliases, in normalized lowercase order."""
    from .mine import tables_named
    text = sql or ""
    ctes = {m.group(1).lower() for m in _CTE_DEF.finditer(text)}
    out: list[str] = []
    for raw in tables_named(text):
        norm = normalize_table_name(raw)
        if not norm or norm in ctes:
            continue
        if norm not in out:
            out.append(norm)
    return out


def load_routing_golds(path: str, separator: str = "|") -> list[tuple[str, str]]:
    """(id, gold_tables) from a CSV that has at least those two columns.

    The predictions file works as-is; so does a golds file with no
    pred_table column, because the point is to check the key before a router
    has been run against it.

    When deriving golds from `gold_sql`, extracts ALL distinct joined tables
    (excluding CTE aliases), normalized lowercase and joined by `separator`
    (so single-table queries still return `"dataset.table"` and multi-table
    JOIN queries return `"a.t1|a.t2"`).
    """
    import csv
    with open(path, newline="") as handle:
        reader = csv.DictReader(handle)
        fields = list(reader.fieldnames or [])
        # mine writes the primary table as `table`; the gate reads it as the
        # gold so a review file goes straight in without a renamed column; a
        # gate's clean output has neither, and its gold_sql names the tables
        if "gold_table" in fields:
            table_column = "gold_table"
        elif "table" in fields:
            table_column = "table"
        else:
            table_column = "gold_sql"
        missing = [c for c in ("id", table_column) if c not in fields]
        if missing:
            raise SystemExit(f"{path}: missing column(s) {', '.join(missing)} "
                             f"(found: {', '.join(reader.fieldnames or [])})")
        if table_column == "gold_sql":
            return [
                (row["id"], separator.join(_tables_from_gold_sql(row["gold_sql"] or "")))
                for row in reader
            ]
        out: list[tuple[str, str]] = []
        for row in reader:
            raw = row[table_column] or ""
            parts = [normalize_table_name(p) for p in raw.split(separator) if p.strip()]
            dedup = list(dict.fromkeys(p for p in parts if p))
            out.append((row["id"], separator.join(dedup)))
        return out


def routing_gate(golds: list[tuple[str, str]], catalog: set[str] | None = None,
                 separator: str = "|") -> dict:
    """What a routing answer key looks like before money is spent on it.

    Supports both single-table golds (`"dataset.table"`) and multi-table
    separator-joined golds (`"dataset.t1|dataset.t2"`). Every referenced
    table is normalized case-insensitively and checked against the catalog.
    """
    from collections import Counter
    n = len(golds)
    counts: Counter[str] = Counter()
    ids = Counter(i for i, _ in golds)
    empty: list[str] = []
    parsed_per_row: list[list[str]] = []
    for qid, raw in golds:
        tables = list(dict.fromkeys(
            normalize_table_name(t) for t in (raw or "").split(separator) if t.strip()
        ))
        tables = [t for t in tables if t]
        if not tables:
            empty.append(qid)
        else:
            for t in tables:
                counts[t] += 1
        parsed_per_row.append(tables)
    duplicates = sorted(i for i, k in ids.items() if k > 1)
    singletons = sorted(g for g, k in counts.items() if k == 1)
    uncatalogued = None
    if catalog is not None:
        norm_catalog = {normalize_table_name(entry) for entry in catalog if entry}
        missing = {g for g in counts if g not in norm_catalog}
        uncat_questions = sum(
            1 for tables in parsed_per_row
            if tables and any(t in missing for t in tables)
        )
        uncatalogued = {"golds": sorted(missing),
                        "questions": uncat_questions,
                        "catalog_size": len(norm_catalog)}
    return {
        "n_questions": n, "n_golds": len(counts),
        "largest": [{"gold": g, "questions": k, "share": (k / n if n else 0.0)}
                    for g, k in counts.most_common(3)],
        "singleton_golds": singletons,
        "uncatalogued": uncatalogued,
        "empty_gold_ids": empty, "duplicate_ids": duplicates,
        "clean": not empty and not duplicates,
    }


def format_routing_gate(report: dict) -> str:
    lines = [f"routing answer key: {report['n_questions']} questions, {report['n_golds']} golds"]
    largest = ", ".join(f"{e['gold']} {e['questions']} ({e['share']:.0%})" for e in report["largest"])
    # the even share is the comparison, not a threshold: a sentence that
    # printed on every key, including a clean one, was not a warning
    even = f"; an even key would put {1 / report['n_golds']:.0%} on each" if report["n_golds"] else ""
    lines.append(f"  largest golds: {largest or '(none)'}{even}")
    # with the denominator: 5 of 11 on a 23-question key is arithmetic, not a
    # defect, and a bare 5 read as one
    lines.append(f"  golds with a single question: {len(report['singleton_golds'])} "
                 f"of {report['n_golds']}")
    unc = report["uncatalogued"]
    if unc is None:
        lines.append("  golds not in the catalog: pass --catalog to count them (coverage, not retrieval)")
    else:
        # "0 questions on 0 golds" is a template that did not collapse; the
        # catalog size stays because it is what proves the check looked
        count = (f"{unc['questions']} questions on {len(unc['golds'])} golds"
                 if unc["golds"] else "none")
        lines.append(f"  golds not in the catalog: {count}   (coverage, not retrieval; "
                     f"the catalog read holds {unc['catalog_size']} tables)")
    lines.append(f"  empty gold: {len(report['empty_gold_ids'])}    "
                 f"duplicate ids: {len(report['duplicate_ids'])}")
    if not report["clean"]:
        lines.append("  a key with empty golds or duplicate ids cannot be scored honestly; fix it first")
    return "\n".join(lines)
