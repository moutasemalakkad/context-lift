# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Shared CLI helpers, loaders, formatters, cost/budget guards, and builders."""

import argparse
import contextlib
import csv
import dataclasses
import datetime as dt
import json
import os
import pathlib
import shutil
import sys
import time

from ..confirm import confirm_paid
from ..ablate import ablate, climb, pool
from ..attribute import attribute, count_rule_lines_without_identifier, parse_rules
from ..backends import CredentialsMissing, estimate_cost_usd, price_table
from ..backends_db import (DEFAULT_MAX_BYTES, NEEDS_DATASET, dataset_names, datasets_to_read,
                          demand_sql, is_bigquery, make_executor, parse_db_spec, query_log_sql,
                          describe_tables, schema_text, write_demand, write_query_log)
from ..executor import (BIGQUERY_PRICE_AS_OF, BIGQUERY_USD_PER_TIB,
                       CREDENTIAL_REFUSAL_ADVICE, PLATFORM_REFUSAL_ADVICE,
                       bigquery_usd, is_read_only, not_found_in, parse_bytes)
from ..examples import build_example_bank, save_bank
from ..gate import gate, summarize, summarize_warnings
from ..generate import estimate_run, generate_predictions, write_predictions
from ..harness import (VERDICT_MEANINGS, subset, EvalReport, evaluate, load_report, rows_needing_judge,
                      save_report)
from ..leakage import SPLIT_SEED, check_leakage, split_golds
from .. import identity
from ..mine import MinedQuery, PromptQuestionWriter, mine_candidates
from ..mine import summarize as summarize_candidates
from ..mine import write_candidates
from ..mine import CANDIDATE_COLUMNS, candidate_row
from ..routing import (RoutingReport, evaluate_routing, evaluate_routing_sets,
                      normalize_table_name)
from ..triage import triage


def _cli_override(name: str, current_fn):
    cli_mod = sys.modules.get('context_lift.cli')
    if cli_mod is not None:
        candidate = cli_mod.__dict__.get(name)
        if candidate is not None and candidate is not current_fn:
            return candidate
    return None



def spend_line(usage: dict, spent: float | None, label: str = "spent") -> str:
    """One spend line, for every command that pays a model.

    There were five copies of this format string and a cached-token count
    belonged in all of them, which is how a patch lands in the wrong one.

    `cached_tokens` is a SUBSET of `prompt_tokens` and is priced at the full
    rate in the figure shown, because the reference says only that cost
    savings are passed on and gives no multiplier. Reporting a discount this
    tool cannot verify would let it under-state a real invoice; reporting the
    COUNT makes the saving measurable.

    Why it earns a line at all: implicit caching needs 2,048 prompt tokens on
    Gemini 2.5 Flash, so an arm that sends one shared context to every
    question sits above the floor while an arm that sends a short
    per-question snippet sits below it. The cache favours the bigger arm, and
    a cost comparison between the two is wrong without this number.
    """
    price = f"${spent:.4f}" if spent is not None else "cost unknown (no price)"
    line = (f"{label}: {usage['calls']} calls, {usage['prompt_tokens']:,} prompt "
            f"+ {usage['output_tokens']:,} output "
            f"+ {usage.get('thought_tokens', 0):,} thinking tokens, {price}")
    cached = usage.get("cached_tokens") or 0
    if cached:
        share = cached / max(usage["prompt_tokens"], 1)
        line += (f"\n  of those, {cached:,} prompt tokens ({share:.0%}) came "
                 f"from the model's implicit cache and are billed below the "
                 f"rate used above")
    return line


def _require_file(path: str, what: str) -> None:
    """A missing input is a one-line message, never a traceback.

    The common cause is a path typed for a file that lives under another
    name (rules.md vs context_r2.md); the message names both the role and
    the path so the fix is obvious.
    """
    if not pathlib.Path(path).is_file():
        raise SystemExit(f"{what} not found: {path}")


def _require_columns(path: str, reader: csv.DictReader, needed: tuple[str, ...],
                     hint: str) -> None:
    """Fail with a sentence, not a KeyError traceback, on the wrong file shape.

    The mistakes this catches are file-swap mistakes (a golds file where
    predictions belong), and the fix is always "point at the other file" -
    so the message says what was found, what was needed, and the likely mix-up.
    """
    found = tuple(reader.fieldnames or ())
    missing = [c for c in needed if c not in found]
    if missing:
        raise SystemExit(
            f"{path}: missing column(s) {', '.join(missing)} "
            f"(found: {', '.join(found) or 'none'}). {hint}"
        )


def _load_predictions_with_meta(
    path: str,
) -> tuple[list[tuple[str, str, str, str]], dict[str, str], dict[str, str]]:
    """Read predictions CSV plus optional `error_class` and `note` metadata."""
    with open(path, newline="") as handle:
        reader = csv.DictReader(handle)
        _require_columns(path, reader, ("id", "question", "gold_sql", "pred_sql"),
                         "This looks like a golds/questions file - predictions "
                         "come from `contextlift generate`.")
        rows: list[tuple[str, str, str, str]] = []
        error_classes: dict[str, str] = {}
        error_details: dict[str, str] = {}
        for row in reader:
            qid = row["id"]
            rows.append((qid, row["question"], row["gold_sql"], row["pred_sql"]))
            err = (row.get("error_class") or "").strip()
            if err:
                error_classes[qid] = err
            note = (row.get("note") or "").strip()
            if note:
                error_details[qid] = note
        return rows, error_classes, error_details


def _load_predictions(path: str) -> list[tuple[str, str, str, str]]:
    """Read a predictions CSV into (id, question, gold_sql, pred_sql) tuples."""
    rows, _, _ = _load_predictions_with_meta(path)
    return rows


def _load_questions(path: str) -> dict[str, str]:
    """Gold id to question text, for the golds CSV that carries one.

    Empty when the file has no `question` column. The gate's MISSING_LITERAL
    warning needs it and silently cannot run without it.
    """
    with open(path, newline="") as handle:
        reader = csv.DictReader(handle)
        if "question" not in (reader.fieldnames or []):
            return {}
        return {row["id"]: row.get("question") or "" for row in reader}


def _load_golds(path: str) -> list[tuple[str, str]]:
    """Read a golds CSV into (id, gold_sql) tuples."""
    with open(path, newline="") as handle:
        return [(row["id"], row["gold_sql"]) for row in csv.DictReader(handle)]


def _load_routing_predictions(path: str) -> list[tuple[str, str, str, str]]:
    """Read a routing CSV into (id, question, gold_table, pred_table) tuples.

    A gold_table column wins; without one the gold is the primary table of
    gold_sql, so a gate's clean output routes without a hand-added column."""
    from ..mine import tables_named
    with open(path, newline="") as handle:
        rows = list(csv.DictReader(handle))

    def gold_of(row: dict) -> str:
        if row.get("gold_table"):
            return row["gold_table"]
        named = tables_named(row.get("gold_sql", "")) if row.get("gold_sql") else []
        return named[0] if named else ""

    return [(row["id"], row.get("question", ""), gold_of(row), row.get("pred_table", ""))
            for row in rows]


def _load_catalog(path: str) -> set[str]:
    """Read a catalog file: one valid dataset.table per line.

    Blank lines and #-comments are skipped; each entry is normalized the same
    way as the predictions, so a 3-part or quoted catalog still matches.
    """
    with open(path) as handle:
        return {
            normalize_table_name(line)
            for line in handle
            if line.strip() and not line.lstrip().startswith("#")
        }


def _read_table_list(path: str) -> list[str]:
    """A `--tables-file`: one `dataset.table` per line, the file catalog-list
    writes; blank lines and #-comments skipped. Names are kept as written,
    in order, because BigQuery table names are case-sensitive and the
    datasets are read in the order the file names them."""
    _require_file(path, "--tables-file")
    with open(path) as handle:
        return [line.strip().strip("`") for line in handle
                if line.strip() and not line.lstrip().startswith("#")]


def _tables_scope(args: argparse.Namespace) -> tuple[list[str], list[str] | None]:
    """What `--tables`, `--tables-file` and `--datasets` ask a metadata read
    for: the table names (bare or `dataset.table`) and the datasets in order.
    A tables file with no `--datasets` sets the datasets from its own
    prefixes, so the file catalog-list writes is the whole scope by itself."""
    tables = [t.strip() for t in (getattr(args, "tables", None) or "").split(",") if t.strip()]
    listed: list[str] = []
    if getattr(args, "tables_file", None):
        listed = _read_table_list(args.tables_file)
        tables += listed
    datasets = [d.strip() for d in (args.datasets or "").split(",") if d.strip()]
    if not datasets:
        datasets = list(dict.fromkeys(t.rpartition(".")[0] for t in listed if "." in t))
    return tables, datasets or None


def _metadata_scope(args: argparse.Namespace, executor, command: str,
                    views: int) -> tuple[list[str], list[str] | None, int] | int:
    """The scope of a metadata command and, on a warehouse, the cost line
    before the first query: how many INFORMATION_SCHEMA views over how many
    datasets. A project-only `--db` with no scope is refused here in one
    line, before any client is made to wait. Returns an exit code instead
    of the scope when the command must stop."""
    tables, datasets = _tables_scope(args)
    if not is_bigquery(args.db):
        if getattr(args, "estimate_only", False):
            print("no estimate: a local database run costs nothing")
            return 0
        return tables, datasets, 1
    if not parse_db_spec(args.db).dataset and not datasets:
        print(NEEDS_DATASET.format(command=command))
        return 2
    read = datasets_to_read(executor, tables, datasets, command=command)
    n_queries = views * len(read)
    # BigQuery on-demand bills at least 10 MB per metadata query.
    est_bytes = n_queries * 10_000_000
    est_usd = round(bigquery_usd(est_bytes), 6)
    print(f"reading {views} INFORMATION_SCHEMA views x {len(read)} datasets = "
          f"{n_queries} metadata queries (~${est_usd:.4f} on-demand minimum)")
    if getattr(args, "estimate_only", False):
        return 0
    budget = getattr(args, "budget", None)
    if budget is not None:
        from ..confirm import validate_budget
        try:
            clean_budget = validate_budget(budget)
        except ValueError as exc:
            print(exc)
            return 2
        if est_usd > clean_budget + 1e-12:
            print(f"refusing to start {command}: minimum metadata estimate "
                  f"${est_usd:.4f} is above the budget ${clean_budget:.4f}")
            return 2
    stop = _paid_gate(args, f"{command} on BigQuery", estimated_usd=est_usd)
    if stop is not None:
        return stop
    return tables, datasets, len(read)


def _across(n_datasets: int) -> str:
    return f" across {n_datasets} datasets" if n_datasets > 1 else ""


def _mark(result) -> str:
    """One-word correctness tag for a per-question line."""
    if result.execution_correct is None:
        return "excluded"
    if result.execution_correct:
        return "correct"
    if result.adjusted_correct:
        return "wrong -> upgraded"  # judge overrode the exact comparator
    return "wrong"


def format_score_report(report: EvalReport, confidence: float = 0.95) -> str:
    """Render an EvalReport as text: both rates with CIs, then a per-question list."""
    pct = round(confidence * 100)
    execution = report.execution
    adjusted = report.adjusted
    lines = [
        f"execution accuracy: {execution.point:.3f}  "
        f"{pct}% CI [{execution.low:.3f}, {execution.high:.3f}]  "
        f"({execution.k}/{execution.n})",
        # both terms are the first jargon anyone meets, on the first line of
        # the first report. An analyst sitting beside the engineer knows
        # neither, and nothing else in the report explains them
        f"  execution accuracy: the share of questions whose answer returned the "
        f"same rows as the answer key ({execution.k} of {execution.n})",
        f"  {pct}% CI: the range the true share is probably in, given how few "
        f"questions there are. It narrows as the answer key grows",
    ]
    # only meaningful when a judge reviewed disagreements; printing an
    # identical judge-adjusted line with no judge configured reads as if
    # one ran and agreed with everything
    judged = [r for r in report.results if r.judged]
    wrong = [r for r in report.results if r.execution_correct is False]
    if judged:
        upgraded = sum(1 for r in judged if r.adjusted_correct and not r.execution_correct)
        lines.append(
        f"judge-adjusted:     {adjusted.point:.3f}  "
        f"{pct}% CI [{adjusted.low:.3f}, {adjusted.high:.3f}]  "
        f"({adjusted.k}/{adjusted.n})")
        lines.append(f"judge: reviewed {len(judged)} disagreements, upgraded {upgraded}")
    else:
        # said in prose because a field engineer read "wrong" as exact
        # result-set mismatch with nothing unreviewed, and reported 0 of 18
        # where a judge would have read 7
        lines.append(f"judge: not run; {len(wrong)} wrong answers were not reviewed "
                     "(score --judge-gemini reviews them; it can only raise the score)")
    lines += [
        f"scored {report.n_scored} of {report.n_total}  "
        f"({report.n_excluded} excluded)",
        "",
        "per-question:",
    ]
    id_width = max((len(r.id) for r in report.results), default=2)
    verdict_width = max((len(r.verdict) for r in report.results), default=10)
    for result in report.results:
        lines.append(f"  {result.id:<{id_width}}  {result.verdict:<{verdict_width}}  "
                     f"{_mark(result):<8}  {VERDICT_MEANINGS.get(result.verdict, '')}")
    return "\n".join(lines)


def _to_json(report) -> str:
    """A report dataclass as JSON, for pipelines and UIs.

    Everything the human summary prints is derivable from this, so a tool
    reading --json output never parses the prose report.
    """
    if isinstance(report, list):
        payload = [dataclasses.asdict(item) for item in report]
    else:
        payload = dataclasses.asdict(report)
    return json.dumps(payload, indent=2, default=str)


def _emit_json(args: argparse.Namespace, report) -> bool:
    """Persist and/or print a report as JSON, per --save-report and --json.

    Returns True when JSON went to stdout, so the handler skips its prose.
    A score report is saved in the harness format (results only, rates
    recomputed on load); every other report is saved as its --json payload.
    """
    path = getattr(args, "save_report", None)
    if path:
        if isinstance(report, EvalReport):
            save_report(report, path)
        else:
            pathlib.Path(path).write_text(_to_json(report))
        # stdout must stay pure JSON under --json, so the note moves to stderr
        print(f"report -> {path}", file=sys.stderr if args.json else sys.stdout)
    if args.json:
        print(_to_json(report))
        return True
    return False


def format_gate_report(findings) -> str:
    """Render gate findings as text: a tally line, then the flagged golds."""
    clean = sum(1 for f in findings if f.ok)
    flagged = [f for f in findings if not f.ok]
    lines = [
        f"gate: {len(findings)} golds, {clean} clean, {len(flagged)} flagged"
    ]
    counts = summarize(findings)
    if counts:
        tally = "  ".join(f"{name}={n}" for name, n in sorted(counts.items()))
        lines.append(f"defects: {tally}")
    warned = [f for f in findings if f.warnings and f.ok]
    if warned:
        # only the kept ones: a gold flagged for a real defect carries its
        # warning in the detail, and counting it here would say two golds were
        # kept when one was not
        tally = "  ".join(f"{name}={n}" for name, n in sorted(
            summarize_warnings(warned).items()))
        lines.append(f"warnings: {tally}  (kept in the clean set; read them, "
                     "they do not drop a gold)")
    if flagged:
        # Pad the id to the widest flagged id so the defect column lines up.
        id_width = max(len(f.gold_id) for f in flagged)
        lines.append("")
        lines.append("flagged:")
        for finding in flagged:
            defects = ",".join(finding.defects)
            lines.append(
                f"  {finding.gold_id:<{id_width}}  {defects:<20}  {finding.detail}"
            )
    if warned:
        # a warning nobody reads is a warning that does nothing; the reason is
        # printed here for the same reason a defect's is
        id_width = max(len(f.gold_id) for f in warned)
        lines.append("")
        lines.append("kept, with a warning:")
        for finding in warned:
            names = ",".join(finding.warnings)
            lines.append(
                f"  {finding.gold_id:<{id_width}}  {names:<20}  {finding.detail}"
            )
    return "\n".join(lines)


def _routing_mark(result) -> str:
    """One-phrase correctness tag for a per-question routing line."""
    if result.table_correct:
        return "correct"
    if result.dataset_correct:
        return "dataset only"  # right dataset, wrong table
    return "wrong"


def format_routing_report(
    report: RoutingReport, confidence: float = 0.95, catalog_used: bool = False
) -> str:
    """Render a RoutingReport as text: both rates with CIs, then per-question.

    The snap line is printed whenever a catalog was in play — including
    "snapped 0" — and never without one, so its absence means snapping was
    off, not that nothing snapped.
    """
    pct = round(confidence * 100)
    dataset = report.dataset
    table = report.table
    lines = [
        f"dataset accuracy: {dataset.point:.3f}  "
        f"{pct}% CI [{dataset.low:.3f}, {dataset.high:.3f}]  "
        f"({dataset.k}/{dataset.n})",
        f"table accuracy:   {table.point:.3f}  "
        f"{pct}% CI [{table.low:.3f}, {table.high:.3f}]  "
        f"({table.k}/{table.n})",
    ]
    if catalog_used:
        lines.append(
            f"snapped {report.n_snapped} of {report.n_total} predictions "
            "to the catalog"
        )
    lines += ["", "per-question:"]
    for result in report.results:
        shown = result.pred_table or "(empty)"
        if result.snapped:
            shown = f"{normalize_table_name(result.raw_prediction)} -> {shown}"
        tag = _routing_mark(result)
        if result.snapped:
            tag = f"snapped, {tag}"
        lines.append(f"  {result.id}  {shown:<40}  {tag}")
    return "\n".join(lines)


BIGQUERY_DEFAULT_TIMEOUT = 60.0


# The same bound on a local database. Predicted SQL is untrusted model
# output there too: one generated cross join hung a scoring run of 12
# questions for ten minutes with nothing printed, and the run had to be
# killed. `--timeout 0` removes the bound for a query that is genuinely
# slow.
SQLITE_DEFAULT_TIMEOUT = 60.0


_UNSET = object()


def _default_executor_for(args: argparse.Namespace, row_cap: int | None | object = _UNSET,
                  use_query_cache: bool = True):
    """The executor `--db` names: SQLite for a path, DuckDB for duckdb://,
    or BigQuery for bq://.

    Enforces DEFAULT_ROW_CAP, timeout_seconds (60 s default unless --timeout 0),
    max_result_bytes (DEFAULT_MAX_RESULT_BYTES), and maximum_bytes_billed
    uniformly across every SQL-executing command.
    """
    from ..executor import DEFAULT_MAX_RESULT_BYTES

    if row_cap is _UNSET:
        raw_cap = getattr(args, "row_cap", DEFAULT_ROW_CAP)
        effective_row_cap = None if raw_cap == 0 else (DEFAULT_ROW_CAP if raw_cap is None else raw_cap)
    else:
        effective_row_cap = None if row_cap == 0 else row_cap

    timeout = getattr(args, "timeout", None)
    if timeout == 0:
        timeout = None            # asked for, on purpose: no bound
        if hasattr(args, "timeout"):
            args.timeout = None
    elif timeout is None:
        on_warehouse = is_bigquery(args.db)
        timeout = BIGQUERY_DEFAULT_TIMEOUT if on_warehouse else SQLITE_DEFAULT_TIMEOUT
        if hasattr(args, "timeout"):
            args.timeout = timeout
            where = ("BigQuery (job_timeout_ms is set too)" if on_warehouse
                     else "this database")
            print(f"--timeout unset: each statement is bounded at {timeout:g} s on {where}; "
                  "pass --timeout to change it, or --timeout 0 for no bound", file=sys.stderr)
    max_bytes = (
        getattr(args, "max_bytes", None)
        or getattr(args, "max_billed_bytes", None)
        or DEFAULT_MAX_BYTES
    )
    db_role = getattr(args, "db_role", None)
    try:
        return make_executor(
            args.db, timeout_seconds=timeout, row_cap=effective_row_cap,
            maximum_bytes_billed=max_bytes,
            use_query_cache=use_query_cache,
            max_result_bytes=DEFAULT_MAX_RESULT_BYTES,
            db_role=db_role)
    except ImportError:
        from ..workspace import redact_uri_secrets
        kind = parse_db_spec(args.db).kind
        extra = kind if kind in ("bigquery", "duckdb", "postgres", "snowflake", "databricks") else "bigquery"
        raise SystemExit(f"--db {redact_uri_secrets(args.db)}: the [{extra}] extra is not installed in "
                         f"this Python ({sys.executable}): pip install 'contextlift[{extra}]'")


def _executor_for(args: argparse.Namespace, *pos_args, **kwargs):
    override = _cli_override('_executor_for', _executor_for)
    if override is not None:
        return override(args, *pos_args, **kwargs)
    return _default_executor_for(args, *pos_args, **kwargs)


def _resolve_workers(args: argparse.Namespace) -> int:
    """--workers as given, else 1 on SQLite and 4 on BigQuery. Written back
    to args so telemetry records what ran, not the unset flag.

    Four, not more: each BigQuery call is mostly network wait (about 3 s
    through a proxy for 0.2 s of server time), so four threads cut a run
    by about four; past that the warehouse's per-project concurrency and
    the proxy start to push back, and a scoring run should not be the
    thing that finds that limit."""
    workers = getattr(args, "workers", None)
    if workers is None:
        workers = 4 if is_bigquery(getattr(args, "db", None)) else 1
    args.workers = max(1, int(workers))
    return args.workers


def _format_sql_estimate(estimate: dict) -> str:
    # a query the engine could not parse and a call an org policy refused are
    # two different problems for two different people, counted apart
    refused = estimate.get("refused") or 0
    at_dry_run = (estimate.get("failed") or 0) - refused
    failed = f", {at_dry_run} rejected at dry-run" if at_dry_run else ""
    if refused:
        failed += f", {refused} refused by the platform"
    if estimate.get("not_found"):
        failed += f", {estimate['not_found']} not found in the billing project"
    # the GB is what the dry-runs measured; the price leaves out what the
    # ceiling turns away, so the line says so or the two figures disagree
    over = estimate.get("over_ceiling") or {}
    held_back = (f"; {over['count']} over the {estimate['ceiling_bytes'] / 1e9:g} GB "
                 "ceiling, not priced" if over.get("count") else "")
    reused = (f"; {estimate['reused']} answers reused from the gold cache, not dry-run"
              if estimate.get("reused") else "")
    return (f"estimated: {estimate['queries']} queries, "
            f"{estimate['bytes'] / 1e9:.3f} GB (dry-run{failed}{held_back}), "
            f"~${estimate['usd']:.4f} on-demand "
            f"(BigQuery ${BIGQUERY_USD_PER_TIB}/TiB as of {BIGQUERY_PRICE_AS_OF}, "
            f"10 MB minimum per query){reused}")


def _print_not_found_fix(db: str, errors: list[str], what: str) -> None:
    """When the billing project is not the data project, a 2-part table name
    resolves in the billing project and fails there with "not found". Said
    once with the fix, instead of N EXEC_FAIL rows to decode: on one estate
    every gold failed this way and the SQL was fine."""
    if not is_bigquery(db):
        return
    spec = parse_db_spec(db)
    data_project = (spec.dataset or "").partition(".")[0]
    if not data_project or data_project == spec.project:
        return
    n = sum(1 for error in errors if not_found_in(error, spec.project))
    if n:
        print(f"  {n} {what} failed with 'not found' in project {spec.project}: a 2-part name "
              f"resolves there, not in {data_project}; write {data_project}.dataset.table, "
              f"or run with --db bq://{data_project}/...")


# One model call, measured. Stated as a range because it is not a constant
# and a single number would be read as one: about 2 s on a laptop, 5.8 s
# behind a corporate proxy, and 11.1 s on the run that measured it end to end
# (593 calls in 109.8 minutes, mine --write-questions on an enterprise
# warehouse). The top of the range is that measurement and not a guess; the
# first version of this said 2 to 6 and was wrong by half.
MODEL_CALL_SECONDS = (2.0, 12.0)


def _format_sql_time(estimate: dict, model_calls: int = 0) -> str:
    """The second line of an estimate: how long. On one estate a 164-question
    three-rep arm took about 50 minutes to score and nothing had said so
    beforehand.

    `model_calls` is how many model calls the stage also makes, and it is not
    a detail. `mine --write-questions` drafts one question per shape, and on
    one estate that was 437 calls and 42 minutes while the queries took under
    four: the line printed "about 2.4 minutes", the run took 42, and the plan
    built on 2.4 was wrong by a factor of seventeen.
    """
    if not estimate.get("calls") and not model_calls:
        return ("time: nothing to run; every statement is reused from the gold cache, "
                "rejected at dry-run, or over the ceiling")
    if estimate.get("calls"):
        text = (f"time: {estimate['calls']} queries at {estimate['seconds_per_call']:.1f} s "
                f"each, about {estimate['expected_minutes']:.1f} minutes at --workers "
                f"{estimate['workers']} (dry-runs went through the same proxy; a real run "
                "adds the server's own time)")
    else:
        text = "time: no query to run"
    if model_calls:
        low, high = (model_calls * MODEL_CALL_SECONDS[0] / 60,
                     model_calls * MODEL_CALL_SECONDS[1] / 60)
        text += (
            f"\n      plus {model_calls} model calls to draft the questions, one per shape, "
            f"and THOSE are the wall clock here: at {MODEL_CALL_SECONDS[0]:g} to "
            f"{MODEL_CALL_SECONDS[1]:g} s each that is {low:.0f} to {high:.0f} minutes, "
            "and a question whose draft leaves out a value its gold filters on is drafted "
            "again. They run one at a time. Measured end to end: 593 calls took 110 "
            "minutes while the 283 queries took under 4")
    return text


def _reconcile(estimate: dict, sqls: list[str], to_price: list[str], reused: frozenset,
               unit_sqls: list[str], noun: str, shared_as: str) -> dict:
    """Split the run's own units into what becomes of each of them.

    A reader could not get from "118 predictions" to the estimate's numbers:
    117 statements dry-run, 116 queries, 3 rejected, 117 answers reused, 113
    calls. These four counts add up to the unit total, and `to_run` plus
    `beside` is the call count the time line prints.
    """
    will_run = {sql for sql, record in zip(to_price, estimate["statements"])
                if not record["failed"] and not record["over_ceiling"]}
    refused = {sql for sql, record in zip(to_price, estimate["statements"]) if record["refused"]}
    # the other statement of each unit (a prediction's gold) runs anyway, and
    # so does nothing the gold cache already answered, so a unit whose SQL is
    # one of those is not a call of its own
    counted = (set(sqls) - set(unit_sqls)) | set(reused)
    counts = {"unit": noun, "shared_as": shared_as, "total": len(unit_sqls),
              "not_read_only": 0, "rejected": 0, "refused": 0, "shared": 0, "to_run": 0}
    for sql in unit_sqls:
        if not is_read_only(sql):
            counts["not_read_only"] += 1
        elif sql in counted:
            counts["shared"] += 1
        elif sql in will_run:
            counts["to_run"] += 1
            counted.add(sql)
        elif sql in refused:
            # the platform turned the call away; the SQL was never read
            counts["refused"] += 1
        else:
            counts["rejected"] += 1
    counts["beside"] = len(will_run) - counts["to_run"]
    return counts


def _format_reconciliation(counts: dict) -> str:
    beside = (f"; {counts['beside']} more statement{'s' if counts['beside'] != 1 else ''} "
              "to run beside them" if counts["beside"] else "")
    # a 403 is not a parse error, here as everywhere else
    refused = (f"{counts['refused']} refused by the platform, " if counts.get("refused") else "")
    return (f"{counts['total']} {counts['unit']}: {counts['not_read_only']} not read-only, "
            f"{counts['rejected']} rejected at dry-run, {refused}{counts['shared']} identical to "
            f"{counts['shared_as']}, {counts['to_run']} to run{beside}")


def _cost_before_sql(args: argparse.Namespace, executor, sqls: list[str],
                     repeat: int = 1, reused: frozenset = frozenset(),
                     workers: int = 1, labels: list[str] | None = None,
                     notes: list[str] = (), rejected_note: str = "",
                     unit_sqls: list[str] | None = None,
                     unit: tuple[str, str] = ("statements", "another statement")) -> int | None:
    """Cost before spending, on a warehouse: dry-run every distinct statement,
    print the estimate, honor --budget and --estimate-only. Returns an exit
    code when the command must stop here, None to go on. SQLite prints
    nothing (a local run is free), so its output stays exactly as before.

    The price covers only what will run. On one estate the estimate said
    $0.39 for 25 golds when the 1 GB ceiling then rejected 14 of them for
    free, and --budget refused an arm at $2.20 whose own ceiling capped
    it at $1.12.

    `reused` is the SQL the run will answer from the gold cache: not
    dry-run, not priced, not timed. `repeat` is how many times each
    statement runs (gate --check-stability runs each gold twice).
    `labels` name the statements in `sqls`, one per entry (a gold id, a
    question id), for the line that lists what the dry-run rejected;
    without them the SQL's first 60 characters stand in. `notes` are
    lines the caller adds under the estimate (what a checkpoint or the
    gold cache already holds); they go into the JSON too. `rejected_note`
    ends the over-ceiling line (gate says what becomes of a rejected gold).
    `unit_sqls` is one statement per thing the command was given (one per
    prediction row) and `unit` names them, for the line that adds up from
    that total to the calls the time line prints."""
    estimate_fn = getattr(executor, "estimate", None)
    if estimate_fn is None:
        if getattr(args, "estimate_only", False):
            print("no estimate: a SQLite run costs nothing")
            return 0
        return None
    distinct = list(dict.fromkeys(sqls))
    to_price = [sql for sql in distinct if sql not in reused]
    print(f"dry-running {len(to_price)} statements before spending (free)...",
          file=sys.stderr, flush=True)
    started = time.monotonic()
    estimate = estimate_fn(to_price, workers=workers)
    elapsed = time.monotonic() - started
    if repeat > 1:
        for key in ("bytes", "billable_bytes"):
            estimate[key] *= repeat
        estimate["usd"] = round(bigquery_usd(estimate["billable_bytes"]), 6)
        estimate["repeat"] = repeat
    estimate["reused"] = len(distinct) - len(to_price)
    estimate["notes"] = list(notes)
    over = estimate["over_ceiling"]
    if unit_sqls is not None:
        estimate["reconciliation"] = _reconcile(estimate, sqls, to_price, reused,
                                                unit_sqls, *unit)
    # per call: the dry-runs ran `workers` at a time, so the wall time
    # covers about queries / workers calls in sequence; a statement the
    # ceiling or the dry-run rejects is no call at all
    dry_runs = estimate["queries"]
    seconds_per_call = elapsed * min(workers, dry_runs) / dry_runs if dry_runs else 0.0
    estimate["calls"] = (dry_runs - estimate["failed"] - over["count"]) * repeat
    estimate["seconds_per_call"] = round(seconds_per_call, 2)
    estimate["workers"] = workers
    estimate["expected_minutes"] = round(
        estimate["calls"] * seconds_per_call / workers / 60, 2)
    # the cost sheet reads these two, the same keys as generate's
    estimate["estimated_cost_usd"] = estimate["usd"]
    estimate["price_table"] = {"model": "BigQuery on-demand",
                               "usd_per_tib": BIGQUERY_USD_PER_TIB,
                               "as_of": BIGQUERY_PRICE_AS_OF}
    args.sql_estimate = estimate
    if getattr(args, "estimate_only", False) and getattr(args, "json", False):
        print(json.dumps(estimate, indent=2))
    else:
        print(_format_sql_estimate(estimate))
        if estimate.get("reconciliation"):
            print(_format_reconciliation(estimate["reconciliation"]))
        # `mine --write-questions` drafts one per ranked shape, which is what
        # was dry-run here. Any other stage passes none and the line is
        # exactly what it was.
        print(_format_sql_time(
            estimate,
            model_calls=dry_runs if getattr(args, "write_questions", False) else 0))
        if estimate["calls"]:
            # the dry run is not a promise. On one gate run it passed 45
            # statements under the 10 GB ceiling, 41 ran and BigQuery killed
            # 4 at the cap; someone who read "45" sized a key at 45 and got 41
            print(f"up to {estimate['calls']} statements will run: the dry run measures what "
                  "each one reads now, and BigQuery still kills a job at --max-bytes when "
                  "the real scan comes in over it (the killed jobs are free). The spend "
                  "line at the end says how many ran")
        if over["count"]:
            print(f"{over['count']} of {dry_runs} statements are over the --max-bytes ceiling "
                  f"({estimate['ceiling_bytes'] / 1e9:g} GB) and will be rejected without "
                  f"running (largest {over['largest_bytes'] / 1e9:.2f} GB); raise --max-bytes "
                  "or narrow them" + (f"; {rejected_note}" if rejected_note else ""))
        label_of: dict[str, str] = {}
        for sql, label in zip(sqls, labels or ()):
            label_of.setdefault(sql, label)
        # three reasons a statement will not run, and they need three
        # different people: not read-only is turned away here before any
        # dry-run, a parse error is the query's author's, and a platform
        # refusal (a 403 from VPC Service Controls) is the security team's
        rejected = [((label_of.get(sql) or " ".join(sql.split())[:60])
                     + ("" if is_read_only(sql) else " (not read-only)")
                     + (" (the platform refused the call)" if record["refused"] else ""))
                    for sql, record in zip(to_price, estimate["statements"])
                    if record["failed"]]
        if rejected:
            not_read_only = sum(1 for name in rejected if name.endswith(" (not read-only)"))
            platform = estimate.get("refused") or 0
            no_cred = estimate.get("no_credential") or 0
            at_dry_run = len(rejected) - not_read_only - platform - no_cred
            counts = [f"{at_dry_run} the SQL does not parse",
                      f"{platform} the platform refused the call",
                      f"{not_read_only} not read-only"]
            # Only when it happened: a zero here reads as a category the
            # reader has to rule out, and the other two are always relevant.
            if no_cred:
                counts.insert(0, f"{no_cred} could not authenticate")
            print(f"{len(rejected)} statements will not run and cost nothing "
                  f"({', '.join(counts)}):")
            for name in rejected[:5]:
                print(f"  {name}")
            if len(rejected) > 5:
                print(f"  and {len(rejected) - 5} more")
            if no_cred:
                # Printed FIRST and before the 403 note. When no credential
                # could be minted, nothing else in this list is the reason,
                # and 285 of 286 statements once printed as unparseable SQL
                # on queries that had run correctly two days earlier.
                print("  " + CREDENTIAL_REFUSAL_ADVICE)
            if platform:
                print("  a refused call is not a query defect: a 403 from VPC Service Controls "
                      "or a missing permission stops the call whatever the SQL says; "
                      + PLATFORM_REFUSAL_ADVICE
                      + ". The other statements in this run went through")
        for note in notes:
            print(note)
    if getattr(args, "estimate_only", False):
        return 0
    budget = getattr(args, "budget", None)
    if budget is not None and estimate["usd"] > budget:
        print(f"refusing to start: estimate ${estimate['usd']:.4f} is above the "
              f"budget ${budget:.4f}")
        return 2
    return None


def _record_sql_spend(args: argparse.Namespace, executor) -> None:
    """What the warehouse billed and how long it took, printed and kept for
    the run manifest.

    With the slip beside it: the pre-pass counts statements the dry run
    passed, and BigQuery still kills a job at the byte cap when the real
    scan comes in above it. One gate run expected 45, ran 41 and lost 4 that
    way; the person who read 45 sized an answer key at 45."""
    usage = getattr(executor, "usage", None)
    if usage is None:
        return
    spent = round(bigquery_usd(usage["bytes_billed"]), 6)
    elapsed = float(usage.get("elapsed_seconds") or 0.0)
    args.telemetry = {**usage, "usd": spent, "elapsed_seconds": elapsed,
                      "workers": getattr(args, "workers", None) or 1,
                      "estimate": getattr(args, "sql_estimate", None)}
    print(f"spent: {usage['queries']} queries, {usage['bytes_billed'] / 1e9:.3f} GB "
          f"billed, ~${spent:.4f} on-demand, {elapsed / 60:.1f} minutes")
    expected = (getattr(args, "sql_estimate", None) or {}).get("calls")
    if expected is not None:
        cap = getattr(executor, "maximum_bytes_billed", None)
        ceiling = f" {cap / 1e9:g} GB" if cap else ""
        print(f"pre-pass: up to {expected} statements were expected to run, "
              f"{usage['queries']} ran, {int(usage.get('ceiling_kills') or 0)} killed at "
              f"the{ceiling} --max-bytes ceiling (killed jobs are free)")


def _checkpoint_ids(path: str | None) -> set[str]:
    """Question ids a checkpoint already holds; not executed, not priced."""
    if not path or not pathlib.Path(path).is_file():
        return set()
    from ..io_atomic import JsonlCheckpoint

    return set(JsonlCheckpoint(path).load_map("id"))


def _record_judge_spend(args: argparse.Namespace, backend) -> None:
    """What the judge's model calls cost, printed and kept under "judge" in
    the run manifest, beside the warehouse figures _record_sql_spend set.
    A field run's manifest had the BigQuery bill only; twelve judge calls
    were nowhere."""
    usage = dict(backend.usage)
    spent = estimate_cost_usd(backend.prices, usage["prompt_tokens"],
                              usage["output_tokens"], usage["thought_tokens"])
    args.telemetry = {**(getattr(args, "telemetry", None) or {}),
                      "judge": {**usage, "estimated_cost_usd": spent,
                                "price_table": backend.prices}}
    print(spend_line(usage, spent, "judge spent"))


def _sqls_of_predictions(paths: list[str]) -> list[str]:
    return [sql for path in paths for row in _load_predictions(path)
            for sql in (row[2], row[3])]


def _open_gold_cache(path: str | None, db: str | None,
                     reads: bool = True,
                     hash_only: bool = False) -> tuple[dict | None, object]:
    """A gold cache that survives between commands, and a function to save it.

    The answer key runs unchanged in every arm and every repetition, so on a
    two-arm three-rep ablation five of every six gold executions are waste. On
    one enterprise warehouse that was about $4, against $2.65 of model spend for
    the same run.

    Two rules keep it honest. A cached answer belongs to one database, so the
    file records which one and a mismatch starts empty rather than scoring
    against another warehouse's rows. And it is opt-in outside a workspace:
    the underlying data can change between sessions, and only the caller
    knows whether it did. Under a workspace it defaults to one shared file,
    because a workspace has one database.

    `reads=False` is for a command that only adds to the file (gate runs
    every gold regardless), so the "reused" line is not printed for it.
    `hash_only=True` writes canonical SHA-256 row digests, row counts, and
    column names instead of raw result rows so no PII rows persist on disk.
    """
    if not path:
        return None, (lambda: None)
    from ..workspace import load_gold_cache, write_gold_cache

    cache, hash_entries, mismatch, stored_db = load_gold_cache(path, db)
    if mismatch:
        print(f"gold cache {path}: recorded for a different database "
              f"({stored_db!r}), starting empty")
    if cache and reads:
        print(f"gold cache {path}: {len(cache)} answer(s) reused, not executed")

    def save() -> None:
        write_gold_cache(
            path,
            db,
            cache,
            hash_only=hash_only,
            prior_hashes=hash_entries if hash_only else None,
        )
        if hash_only:
            print(f"gold cache -> {path}  ({len(cache)} answer hash(es), hash-only)")
        else:
            print(f"gold cache -> {path}  ({len(cache)} answer(s))")

    return cache, save


def _score_for_cli(executor, predictions_path: str, confidence: float,
                   gold_cache: dict | None = None, workers: int = 1) -> EvalReport:
    """Score one predictions file — the shared step behind ablate/climb/triage."""
    rows, err_classes, err_details = _load_predictions_with_meta(predictions_path)
    return evaluate(executor, rows,
                    confidence=confidence, gold_cache=gold_cache, workers=workers,
                    error_classes=err_classes or None,
                    error_details=err_details or None)


def _print_ceiling(args: argparse.Namespace, queries: int, what: str) -> None:
    """The worst case before mine ranks the log: its statements are not known
    until then, so each query stops at --max-bytes and the ceiling is count
    times the cap. It was 30 to 60 times the outcome on one estate, which
    is why the measured estimate follows once the shapes are chosen."""
    if not is_bigquery(args.db):
        return
    cap = args.max_bytes or DEFAULT_MAX_BYTES
    print(f"ceiling before ranking: up to {queries} {what} x {cap / 1e9:g} GB each = "
          f"{queries * cap / 1e9:g} GB, ~${bigquery_usd(queries * cap):.4f} on-demand "
          f"(each query is dry-run and refused above --max-bytes); the measured "
          f"estimate follows once the shapes are chosen")


def _cli_argv(args: argparse.Namespace) -> list[str]:
    raw = getattr(args, "_raw_argv", None)
    return list(raw) if raw is not None else list(sys.argv[1:])


def _record_confirmation(args: argparse.Namespace, decision) -> None:
    """Attach a Decision.manifest_entry() onto args so record_run persists it."""
    entries = getattr(args, "confirmations", None)
    if entries is None:
        entries = []
        args.confirmations = entries
    entries.append(decision.manifest_entry())


def _paid_gate(
    args: argparse.Namespace,
    what: str,
    *,
    estimated_usd: float | None = None,
    free: bool = False,
    offline_replay: bool = False,
) -> int | None:
    """The confirmation, right before a verb spends. None means go ahead.

    One helper rather than six copies. Every paid verb asks the same question
    and a copy per verb is how five of them stay right and the sixth drifts.

    Called after the verb has printed its own cost, so a person sees the price
    and then answers. It reads the controlling terminal, never stdin, so a
    host agent on auto-approve cannot answer on the caller's behalf.
    """
    from ..confirm import confirm_paid
    decision = confirm_paid(
        "",
        budget=getattr(args, "budget", None),
        yes=getattr(args, "yes", False),
        argv=_cli_argv(args),
        estimated_usd=estimated_usd,
        free=free,
        offline_replay=offline_replay,
    )
    _record_confirmation(args, decision)
    print(f"{what}: {decision.reason}")
    return None if decision.allowed else 2


def _check_sheet_budget(
    args: argparse.Namespace,
    sheet,
    what: str,
    *,
    is_offline: bool = False,
) -> int | None:
    """Validate and enforce --budget against a runner's CostSheet before spending."""
    budget = getattr(args, "budget", None)
    if budget is None:
        return None
    from ..confirm import _validate_non_negative_usd, validate_budget
    if is_offline:
        try:
            _validate_non_negative_usd(budget, "--budget")
        except ValueError as exc:
            print(exc)
            return 2
        return None
    try:
        clean_budget = validate_budget(budget)
    except ValueError as exc:
        print(exc)
        return 2
    est = getattr(sheet, "usd_estimate", None)
    calls = int(getattr(sheet, "calls", 0) or 0)
    if est is not None:
        if est > clean_budget + 1e-12:
            print(f"refusing to start {what}: estimate ${est:.4f} is above "
                  f"the budget ${clean_budget:.4f}")
            return 2
    elif calls > 0:
        print(f"refusing to start {what}: --budget requires a per-call price "
              f"(--usd-per-call) to enforce a ceiling on {calls} call(s)")
        return 2
    return None


def _load_canary_baseline(path: str | None):
    """An earlier control-arm rate for the model canary, or None.

    Reads an earlier `round --out` file (its `control_rate`) or a saved score
    report of the earlier control arm. Both become a question-level rate with
    a fingerprint of the questions it was measured on, so a canary never
    compares two different question sets and calls the difference a model.
    """
    if not path:
        return None
    from ..ablate import ControlRate, eval_report_rate
    _require_file(path, "the earlier control run (--canary-baseline)")
    try:
        data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"--canary-baseline {path}: not readable JSON ({exc})") from exc
    if isinstance(data, dict) and isinstance(data.get("round"), dict):
        stored = data["round"].get("control_rate")
        if not stored:
            raise SystemExit(
                f"--canary-baseline {path} carries no control_rate: it was written "
                "before the canary existed. Pass the --out file of a round run with "
                "this version, or the earlier control arm's saved score report")
        return ControlRate.from_dict(stored)
    if isinstance(data, dict) and isinstance(data.get("results"), list):
        rate = eval_report_rate(load_report(path))
        if rate is None:
            raise SystemExit(f"--canary-baseline {path} scored no answers, so it "
                             "has no control rate to compare against")
        return rate
    raise SystemExit(f"--canary-baseline {path} is neither a round --out file nor "
                     "a saved score report")


def _make_ca_runner(runner_cls, args: argparse.Namespace, what: str):
    """Construct CaApiRunner with forbidden-project check and uniform limits."""
    import inspect

    if getattr(args, "project", None):
        from ..backends import refuse_forbidden_project
        refuse_forbidden_project(args.project, what)
    params = set(inspect.signature(runner_cls.__init__).parameters)
    kwargs: dict[str, object] = {
        "project": getattr(args, "project", None),
        "location": getattr(args, "location", "global"),
    }
    max_billed = getattr(args, "max_billed_bytes", None) or getattr(args, "max_bytes", None)
    if "max_billed_bytes" in params and max_billed is not None:
        kwargs["max_billed_bytes"] = max_billed
    usd_per_call = getattr(args, "usd_per_call", None)
    if "usd_per_call" in params and usd_per_call is not None:
        kwargs["usd_per_call"] = usd_per_call
    return runner_cls(**kwargs)


def _make_runner(
    args: argparse.Namespace,
    what: str,
    *,
    allow_csv: bool = False,
):
    """Resolve and instantiate any `Runner` from `--backend`, `--runner`, or CSV flags.

    Supports `ca-api`, `command` (`CommandRunner`), `echo`/`gemini`/`prompt`
    (`PromptRunner`), `MODULE:ATTR` dynamic factories/classes/instances, and
    (when `allow_csv=True`) `CsvRunner`.
    """
    from ..runners import CommandRunner, PromptRunner, Runner

    if getattr(args, "project", None):
        from ..backends import refuse_forbidden_project
        refuse_forbidden_project(args.project, what)

    backend_choice = (getattr(args, "backend", None) or "").strip()
    runner_choice = (getattr(args, "runner", None) or "").strip()
    choice = backend_choice or runner_choice or "ca-api"

    if choice in ("ca-api", "ca_api"):
        from ..runners.ca_api import CaApiRunner
        return _make_ca_runner(CaApiRunner, args, what)

    if choice == "csv":
        if not allow_csv:
            raise SystemExit(
                f"{what}: cannot use the replayed-CSV runner here; name a runner that answers live"
            )
        from ..runners.csv_files import CsvRunner
        ctrl = getattr(args, "predictions_control", None)
        treat = getattr(args, "predictions_treatment", None)
        if not (ctrl and treat):
            raise SystemExit("csv runner needs --predictions-control and --predictions-treatment")
        return CsvRunner.from_files(ctrl, treat)

    if choice == "command":
        cmd = getattr(args, "runner_command", None) or getattr(args, "command", None)
        if not cmd or cmd in ("round", "classes", "bisect"):
            raise SystemExit("--backend command / --runner command needs --command 'PROGRAM'")
        return CommandRunner(
            cmd,
            timeout=getattr(args, "timeout", None) or 120.0,
            usd_per_call=getattr(args, "usd_per_call", None),
            max_turns=int(getattr(args, "max_turns", 1) or 1),
            clarifier_cmd=getattr(args, "clarifier_cmd", None),
            pass_env=getattr(args, "pass_env", None),
        )

    if choice.startswith("openai:") or choice == "openai":
        from ..runners.openai_compat import OpenAICompatRunner

        _, _, model_name = choice.partition(":")
        resolved_model = (
            model_name.strip()
            or (getattr(args, "model", None) if getattr(args, "model", None) != "LATEST_GA_MODEL" else None)
            or "gpt-4o-mini"
        )
        spec_db = getattr(args, "db", None) or _workspace_db_spec(args)
        dialect = getattr(args, "dialect", None) or (
            parse_db_spec(spec_db).kind if spec_db else "SQLite"
        )
        schema_path = getattr(args, "schema", None)
        schema_txt = pathlib.Path(schema_path).read_text(encoding="utf-8") if schema_path else ""
        try:
            return OpenAICompatRunner(
                model=resolved_model,
                base_url=getattr(args, "base_url", None),
                dialect=dialect,
                schema=schema_txt,
                timeout=getattr(args, "timeout", None) or 120.0,
                budget_usd=getattr(args, "budget", None),
                usd_per_call=getattr(args, "usd_per_call", None),
                allow_private_endpoint=bool(getattr(args, "allow_private_endpoint", False)),
            )
        except ValueError as exc:
            msg = str(exc)
            if "OPENAI_API_KEY" in msg or "api key" in msg.lower():
                print(
                    f"missing OPENAI_API_KEY: set OPENAI_API_KEY before running --runner {choice}, "
                    "or score offline with --predictions-control and --predictions-treatment",
                    file=sys.stderr,
                )
            else:
                print(f"invalid --runner {choice} configuration: {msg}", file=sys.stderr)
            raise SystemExit(2) from None

    if choice.startswith("anthropic:") or choice == "anthropic":
        from ..runners.openai_compat import AnthropicRunner

        _, _, model_name = choice.partition(":")
        resolved_model = (
            model_name.strip()
            or (getattr(args, "model", None) if getattr(args, "model", None) != "LATEST_GA_MODEL" else None)
            or "claude-sonnet-4-20250514"
        )
        spec_db = getattr(args, "db", None) or _workspace_db_spec(args)
        dialect = getattr(args, "dialect", None) or (
            parse_db_spec(spec_db).kind if spec_db else "SQLite"
        )
        schema_path = getattr(args, "schema", None)
        schema_txt = pathlib.Path(schema_path).read_text(encoding="utf-8") if schema_path else ""
        try:
            return AnthropicRunner(
                model=resolved_model,
                base_url=getattr(args, "base_url", None),
                dialect=dialect,
                schema=schema_txt,
                timeout=getattr(args, "timeout", None) or 120.0,
                budget_usd=getattr(args, "budget", None),
                usd_per_call=getattr(args, "usd_per_call", None),
                allow_private_endpoint=bool(getattr(args, "allow_private_endpoint", False)),
            )
        except ValueError as exc:
            msg = str(exc)
            if "ANTHROPIC_API_KEY" in msg or "api key" in msg.lower():
                print(
                    f"missing ANTHROPIC_API_KEY: set ANTHROPIC_API_KEY before running --runner {choice}, "
                    "or score offline with --predictions-control and --predictions-treatment",
                    file=sys.stderr,
                )
            else:
                print(f"invalid --runner {choice} configuration: {msg}", file=sys.stderr)
            raise SystemExit(2) from None

    if choice in ("echo", "gemini", "prompt"):
        dialect = getattr(args, "dialect", None)
        if not dialect:
            spec_db = getattr(args, "db", None) or _workspace_db_spec(args)
            dialect = "BigQuery" if spec_db and is_bigquery(spec_db) else "SQLite"
        schema_path = getattr(args, "schema", None)
        schema_txt = pathlib.Path(schema_path).read_text(encoding="utf-8") if schema_path else ""
        if choice == "echo":
            from ..backends import echo_backend
            backend = echo_backend(getattr(args, "echo_response", "") or "")
        elif choice == "gemini":
            from ..backends import gemini_backend
            chosen_model = getattr(args, "model", None) or "gemini-2.5-flash"
            if chosen_model == "LATEST_GA_MODEL":
                chosen_model = "gemini-2.5-flash"
            backend = gemini_backend(
                model=chosen_model,
                project=getattr(args, "project", None),
            )
        else:
            raise SystemExit(
                "--runner prompt requires MODULE:ATTR or --backend echo|gemini"
            )
        return PromptRunner(
            backend,
            dialect=dialect,
            schema=schema_txt,
            name=choice,
            usd_per_call=getattr(args, "usd_per_call", None),
        )

    if ":" not in choice:
        raise SystemExit(
            f"--runner takes ca-api, command, echo, gemini, or MODULE:ATTR, got {choice!r}"
        )
    explicit = getattr(args, "_explicit_keys", None)
    if (
        isinstance(explicit, set)
        and not ({"runner", "backend"} & explicit)
        and not getattr(args, "trust_config", False)
    ):
        raise SystemExit(
            f"refusing to import untrusted runner plugin {choice!r} from contextlift.yaml; "
            "pass --trust-config or pass --runner MODULE:ATTR explicitly on the command line"
        )
    import importlib
    module_name, _, attr = choice.partition(":")
    try:
        target = getattr(importlib.import_module(module_name), attr)
    except (ImportError, AttributeError) as exc:
        raise SystemExit(f"--runner {choice}: cannot load it ({exc})") from exc
    if isinstance(target, type):
        runner = target()
    elif hasattr(target, "answer"):
        runner = target
    elif callable(target):
        runner = target(args)
    else:
        raise SystemExit(f"--runner {choice} is neither a Runner nor a factory for one")
    missing = [name for name in ("answer", "cost_sheet") if not hasattr(runner, name)]
    if missing and not isinstance(runner, Runner):
        raise SystemExit(f"--runner {choice} does not implement the Runner protocol: "
                         f"no {', '.join(missing)}")
    return runner


def _workspace_reserved_ids(args: argparse.Namespace) -> set[str]:
    """Reserved holdout question ids known to the current workspace split."""
    if not getattr(args, "workspace", None):
        return set()
    ws = pathlib.Path(args.workspace)
    if not (ws / "runs").is_dir():
        return set()
    from ..loop import holdout_ids
    return holdout_ids(ws)


def _ids_from_report_or_csv(path: str) -> list[str]:
    """Base question ids in a score report JSON or predictions/questions CSV."""
    p = pathlib.Path(path)
    if not p.is_file():
        return []
    if _is_saved_report(path):
        try:
            loaded = load_report(path)
        except (OSError, ValueError, KeyError, TypeError):
            return []
        return list(dict.fromkeys(str(r.id).split("#rep")[0] for r in loaded.results if r.id))
    try:
        with p.open(newline="", encoding="utf-8") as handle:
            return list(dict.fromkeys(
                str(row["id"]).split("#rep")[0]
                for row in csv.DictReader(handle)
                if row.get("id")
            ))
    except (OSError, ValueError):
        return []


def _unread_holdout_arm_count(workspace: str | None) -> int:
    """Distinct arms that already have a finished exit-0 score run over holdout."""
    if not workspace:
        return 0
    ws = pathlib.Path(workspace)
    if not (ws / "runs").is_dir():
        return 0
    from ..workspace import rebuild_index
    index = rebuild_index(ws)
    by_id = {r["run_id"]: r for r in index.get("runs", [])}
    scored_arms = 0
    for arm in index.get("arms", []):
        for group in arm.get("sets") or []:
            if group.get("on_holdout") and any(
                by_id.get(rid, {}).get("exit_code") == 0
                for rid in (group.get("score_runs") or [])
            ):
                scored_arms += 1
                break
    return scored_arms


def _holdout_gate(
    args: argparse.Namespace,
    verb: str,
    touched_ids: list[str],
    *,
    extra_prior_reads: int = 0,
) -> tuple[int | None, pathlib.Path | None, dict[str, int], int, bool]:
    """Check holdout ledger and call confirm_holdout_read() before touching reserved ids.

    Returns `(stop_code, ledger_path, ledger_dict, reads_before, forced)`.
    """
    from ..confirm import confirm_holdout_read
    from ..ledger import prior_reads, read_ledger, reads_note, workspace_ledger_path

    ledger_path = workspace_ledger_path(
        getattr(args, "workspace", None),
        getattr(args, "holdout_ledger", None),
    )
    if not touched_ids:
        return None, ledger_path, {}, 0, False
    holdout_ledger = read_ledger(ledger_path)
    reads_before = max(prior_reads(holdout_ledger, touched_ids), extra_prior_reads)
    warning = reads_note(holdout_ledger, touched_ids)
    if warning:
        print(f"  holdout: {warning}")
    ws_label = (
        pathlib.Path(args.workspace).resolve().name
        if getattr(args, "workspace", None)
        else (ledger_path.stem if ledger_path is not None else "holdout")
    )
    decision = confirm_holdout_read(
        ws_label,
        reads_so_far=reads_before,
        force=bool(getattr(args, "force", False)),
        argv=_cli_argv(args),
    )
    _record_confirmation(args, decision)
    if reads_before > 0 or not decision.allowed:
        print(f"holdout ({verb}): {decision.reason}")
    if not decision.allowed:
        return 2, ledger_path, holdout_ledger, reads_before, False
    forced = bool(decision.waived or getattr(args, "force", False))
    return None, ledger_path, holdout_ledger, reads_before, forced


def _golds_ran_at(path):
    """When the gold file was last written, as a stand-in for when the golds
    last ran against the warehouse.

    Not exact. The gate needs a time to compare a link's creation against,
    and the gold file's modification time is the closest thing that is always
    there. It errs the safe way: a file written before the golds ran makes
    the gate suspicious of MORE links, not fewer.
    """
    import datetime
    import os
    try:
        return datetime.datetime.utcfromtimestamp(os.path.getmtime(path))
    except OSError:
        return None


def _catalog_store(args):
    """The store a round reads from, built once so two paths cannot drift."""
    override = _cli_override("_catalog_store", _catalog_store)
    if override is not None:
        return override(args)
    from ..catalog import KnowledgeCatalogStore, transport_for
    if not getattr(args, "project", None):
        raise SystemExit("this needs --project: the catalog entries live in it")
    location = getattr(args, "catalog_location", None) or "us"
    return KnowledgeCatalogStore(
        transport_for(args.project, location),
        entry_group=getattr(args, "entry_group", "@bigquery"),
        # The glossary goes in here rather than being a push-only argument,
        # because the READ needs it too: a round building a catalog arm has
        # to know where this estate's business terms live, and this is the
        # one place both paths build the store.
        glossary_id=getattr(args, "glossary", "") or "",
        search_pattern=getattr(args, "search_pattern", None) or "{question}")


def _default_spec_for(args: argparse.Namespace):
    """The spec a command was asked for: from files, or from the catalog.

    Both readers return the same Spec, and a test asserts the same content
    from either source builds a byte-identical request. So a command names its
    source once, here, and nothing downstream has to care which it was.
    """
    from ..export import read_catalog, read_spec

    # Arm 1s: whatever lookupContext serves, as prose in one instruction.
    # Its difference from Arm 1 is the catalog's own contribution, and that
    # is the one number in this framework the catalog team can act on.
    if getattr(args, "served", False):
        from ..export import read_served
        if not args.tables:
            raise SystemExit(
                "--served needs --tables: the bundle is fetched per entry, so "
                "there is no list to start from without one")
        return read_served(_catalog_store(args), args.tables)

    if not getattr(args, "catalog", False):
        if not args.spec:
            raise SystemExit("give --spec DIR, or --catalog to read the context "
                             "out of Knowledge Catalog")
        # --domain scopes a multi-domain spec repo: org rules plus one
        # domain's rules, with peer domains left out, so one team's "revenue"
        # cannot silently clobber another's.
        if getattr(args, "domain", None):
            from ..lint import load_domain_spec
            try:
                return load_domain_spec(args.spec, domain=args.domain)
            except ValueError as exc:
                raise SystemExit(str(exc)) from exc
        return read_spec(args.spec)

    if not args.tables:
        raise SystemExit(
            "--catalog needs --tables: reading a catalog starts from the list "
            "of tables to read, where a spec repo carries its own")
    return read_catalog(_catalog_store(args), args.tables)


def _spec_for(args: argparse.Namespace, *pos_args, **kwargs):
    override = _cli_override('_spec_for', _spec_for)
    if override is not None:
        return override(args, *pos_args, **kwargs)
    return _default_spec_for(args, *pos_args, **kwargs)


def _room_mapping(args, spec):
    """Production table name -> evaluation view name, or {} when no room.

    Built here rather than in the spec so a customer's own documentation
    keeps naming their own tables. Two copies of the truth drift; one copy
    and a mapping does not.
    """
    room = getattr(args, "eval_room", None)
    if not room:
        return {}
    if room.count(".") != 1:
        raise SystemExit("--eval-room takes PROJECT.DATASET, e.g. "
                         "my-eval-project.room")
    project, dataset = room.split(".")
    from ..evalproject import view_name
    return {table: view_name(project, dataset, table) for table in spec.tables}


def _write_provenance(store, tables, args, treatment):
    """One provenance record per entry, then read back and compared.

    Written after the read-back check, not before: a record of a write that
    did not land is worse than no record, because it looks like evidence.
    """
    import datetime

    from ..provenance import (ASPECT_TYPE, FIELDS, Provenance, content_hash,
                             normalise)

    project = args.project
    location = getattr(args, "catalog_location", None) or "us"
    try:
        type_name = store.transport.ensure_aspect_type(
            project, location, ASPECT_TYPE, list(FIELDS))
    except SystemExit as denied:
        print(f"\n  no provenance written: {denied}")
        return
    key = f"{project}.{location}.{ASPECT_TYPE}"
    stamped = datetime.datetime.now(datetime.timezone.utc).replace(
        microsecond=0).isoformat().replace("+00:00", "Z")

    written, stale = 0, []
    for table in sorted(tables):
        entry = store.resolve(table)
        if not entry:
            continue
        page = store.stored_overview(entry) or ""
        body = Provenance(
            round_id=args.round_id or f"push-{stamped[:10]}",
            measured_at=stamped,
            arm_control_hash="", arm_treatment_hash=treatment.arm_id,
            overview_hash=content_hash(page),
            model_alias=args.model,
        ).payload()
        store.transport.write_custom_aspect(entry, key, type_name, body)
        back = normalise(store.transport.read_custom_aspect(entry, ASPECT_TYPE))
        if back.get("overview_hash") != body["overview_hash"]:
            stale.append(table)
        else:
            written += 1
    print(f"\n  provenance: {written} record(s) written and read back with "
          "matching hashes")
    for table in stale:
        print(f"    {table}: read back a different hash than was written")


def _no_spend() -> dict:
    """Telemetry for a run that called no model: a refusal before the call,
    or the echo backend. A refusal used to record null, and a null reads as
    "not measured" where 0 is the fact."""
    return {"calls": 0, "prompt_tokens": 0, "output_tokens": 0, "thought_tokens": 0,
            "stopped_at_budget": False, "estimated_cost_usd": 0.0, "price_table": None}


def _holdout_rows_for(args: argparse.Namespace) -> tuple[list[tuple[str, str, str]], str | None]:
    """The reserved questions a push must not leak: --holdout, else the
    newest split's holdout copy in the workspace, else nothing."""
    path = getattr(args, "holdout", None)
    if not path and getattr(args, "workspace", None):
        from ..workspace import rebuild_index
        try:
            runs = rebuild_index(pathlib.Path(args.workspace))["runs"]
        except Exception:  # noqa: BLE001
            runs = []
        for run in reversed(runs):
            if run["command"] == "split" and run.get("finished"):
                copies = run.get("outputs", {}).get("out_holdout_csv") or []
                if copies and copies[0]:
                    path = str(pathlib.Path(args.workspace) / "runs" / run["run_id"] / copies[0])
                    break
    if not path:
        return [], None
    with open(path, newline="") as handle:
        rows = [(r["id"], r.get("question", ""), r["gold_sql"]) for r in csv.DictReader(handle)]
    return rows, path


def _stderr_line(line: str) -> None:
    """Progress for a terminal, flushed as it happens: stdout stays the
    summary. A 90-minute push once printed nothing until it ended."""
    print(line, file=sys.stderr, flush=True)


@contextlib.contextmanager
def _exit_on_signals():
    """SIGINT and SIGTERM raise SystemExit(130) and SystemExit(143) while a
    push runs, so its except path writes the manifest; a push killed with
    SIGTERM once wrote none. The previous handlers come back afterwards.
    Handlers can be set on the main thread only; elsewhere nothing changes."""
    import signal

    def raise_exit(signum, frame):
        raise SystemExit(130 if signum == signal.SIGINT else 143)

    previous = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            previous[sig] = signal.signal(sig, raise_exit)
        except ValueError:
            pass
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _short_entry(name: str) -> str:
    """An entry name a person can scan on one line: whole when short, else
    its last two segments."""
    return name if len(name) <= 60 else ".../" + "/".join(name.split("/")[-2:])


def _push_lock_path(args: argparse.Namespace) -> pathlib.Path:
    """Where the push lock lives: the workspace root, else beside the
    manifest, else the current directory."""
    if getattr(args, "workspace", None):
        return pathlib.Path(args.workspace) / "catalog-push.lock"
    if args.manifest_out:
        return pathlib.Path(args.manifest_out).parent / "catalog-push.lock"
    return pathlib.Path("catalog-push.lock")


def _report_stopped(stopped: BaseException, result, pages: dict, meta: dict,
                    args: argparse.Namespace) -> None:
    """The manifest with the counts so far, and one line saying where the
    push stopped and how to go on. Whatever was written before this is
    recorded; a push that dies without saying where it stopped is worse
    than one that failed."""
    from ..push import previous_records, tally, write_manifest
    interrupted = isinstance(stopped, KeyboardInterrupt) or (
        isinstance(stopped, SystemExit) and stopped.code in (130, 143))
    tally(result)
    detail = str(stopped)[:200]
    meta["stopped_by"] = type(stopped).__name__ + (f": {detail}" if detail else "")
    manifest = args.manifest_out or None
    if manifest:
        write_manifest(result, manifest, meta, status="interrupted" if interrupted else "stopped",
                       previous=previous_records(manifest))
    page_entries = [e for e in result.entries if e["kind"] == "page"]
    verified = sum(1 for e in page_entries if e["status"] == "written" and e["verify"] == "verified")
    unverified = sum(1 for e in page_entries if e["status"] == "written" and e["verify"] != "verified")
    untouched = len(pages) - sum(1 for e in page_entries if e["status"])
    where = f"the manifest is at {manifest}" if manifest else "no manifest (no --workspace or --manifest-out)"
    what = "interrupted" if interrupted else f"stopped by {meta['stopped_by']}"
    print(f"{what}: {verified} pages written and verified, {unverified} written and not verified, "
          f"{untouched} not touched; {where}; run the same command again to continue "
          "(stamped pages come back unchanged)")


def _service_account_line(args: argparse.Namespace, service_jobs: int | None = None,
                          window_jobs: int | None = None) -> str:
    """What became of the dashboards' own traffic, in one sentence.

    A service account runs on a timer, so it holds most of a window: on one
    estate 7 of them ran 169,789 of 184,301 jobs over 30 days, and 2,592 of
    the 3,000 shapes a `--limit 3000` pull returned. Excluded by default,
    counted either way. Plain `log` has no count to print (counting them
    would read the job-history view a second time and double what the pull
    scans), so it names the filter and points at `--demand`.
    """
    if getattr(args, "include_service_accounts", False):
        counted = (f"{service_jobs} of {window_jobs} jobs in the window "
                   if service_jobs is not None else "")
        return f"service accounts: {counted}kept by --include-service-accounts"
    if service_jobs is None:
        return ("service accounts: excluded (--include-service-accounts keeps them; "
                "log --demand counts how many jobs they ran)")
    return (f"service accounts: {service_jobs} of {window_jobs} jobs in the window "
            "(excluded; --include-service-accounts keeps them)")


def _report_demand(args: argparse.Namespace, rows: list[dict], listed: list[str]) -> None:
    """The demand table: which datasets get the jobs, shapes and accounts,
    so the scope is a decision with a source. The top 15 are printed in the
    SQL's order (most accounts first, then most jobs); every dataset is in
    the CSV. jobs_per_account_day is computed here, not in SQL, so the
    fast suite checks the arithmetic.

    Under the table, the three datasets whose busiest account holds the
    largest share of their jobs, as what that account ran: a fact, with
    --exclude-accounts named beside it. No line calls an account a robot."""
    days = max(int(args.days), 1)
    rows = [{**row, "jobs_per_account_day":
             round(int(row["jobs"]) / max(int(row["distinct_accounts"]), 1) / days, 1)}
            for row in rows]
    out = args.out or "demand.csv"
    n = write_demand(rows, out)
    all_jobs = int(rows[0]["all_jobs"]) if rows else 0
    attributed = int(rows[0]["attributed_jobs"]) if rows else 0
    unattributed = int(rows[0]["unattributed_jobs"]) if rows else 0
    top = rows[:15]
    width = max([len("dataset")] + [len(str(row["dataset"])) for row in top])
    # a job that read three tables of one dataset is one job in its row, not
    # three: counting referenced tables gave 24,245 where the job count was 14,512
    print("jobs counts a job once per dataset it touched, so a two-dataset job is in two "
          "rows and the column sums above the window's job count; the lines under the table "
          "count each job once")
    print(f"{'dataset':<{width}}  {'jobs':>8}  {'shapes':>7}  {'accounts':>8}  "
          f"{'jobs/acct/day':>13}  {'share':>6}")
    for row in top:
        share = int(row["jobs"]) / all_jobs if all_jobs else 0.0
        print(f"{row['dataset']:<{width}}  {int(row['jobs']):>8}  {int(row['distinct_shapes']):>7}  "
              f"{int(row['distinct_accounts']):>8}  {row['jobs_per_account_day']:>13.1f}  "
              f"{share:>6.1%}")
    if len(rows) > len(top):
        print(f"  and {len(rows) - len(top)} more datasets in the CSV")
    service_jobs = int(rows[0].get("service_jobs") or 0) if rows else 0
    window = all_jobs + (0 if getattr(args, "include_service_accounts", False) else service_jobs)
    print(_service_account_line(args, service_jobs, window))
    # what the busiest account of a dataset actually ran, from
    # top_account_share. The line here used to call anything over 50 jobs per
    # account per day machinery; that threshold came from a count since
    # retracted, and a real analyst on that estate runs about 70 a day
    concentrated = sorted(rows, key=lambda row: float(row.get("top_account_share") or 0),
                          reverse=True)[:3]
    concentrated = [row for row in concentrated if float(row.get("top_account_share") or 0)]
    for row in concentrated:
        share = float(row["top_account_share"])
        print(f"{row['dataset']}: one account ran {share * int(row['jobs']) / days:.1f} jobs "
              f"a day, {share:.0%} of its jobs")
    if concentrated:
        print("--exclude-accounts drops an account's jobs from the pull (log without --demand "
              "shows ran_by per shape)")
    if listed:
        # bare names, the way the SQL filter matched them
        names = dataset_names(listed)
        seen = {str(row["dataset"]).split(".")[-1] for row in rows}
        missing = [name for name in names if name not in seen]
        share = attributed / all_jobs if all_jobs else 0.0
        print(f"the {len(names)} listed datasets hold {attributed} of {all_jobs} jobs in the "
              f"window ({share:.1%})")
        print(f"{len(missing)} of {len(names)} listed datasets had no job in the window"
              + (": " + ", ".join(missing) if missing else ""))
    print(f"{unattributed} of {all_jobs} jobs carry no referenced table (cache hits) and are "
          "in no row")
    print("a dataset nobody queries needs no golds; a dataset with many shapes and few golds "
          "is where the answer key is thin")
    print(f"demand -> {out}  ({n} datasets over {args.days} days; distinct_accounts is a "
          "count, no account is stored)")


def _read_spent(path: str) -> set[str]:
    """Question ids that may never be reserved again, one per line.

    A missing file is an empty set rather than an error: the first bisect has
    not happened yet on most gold sets, and refusing to split until somebody
    creates an empty file would be a guard that only annoys.

    Blank lines and `#` comments are skipped, so a person can write down why a
    question was spent beside the id.
    """
    found = pathlib.Path(path)
    if not found.is_file():
        return set()
    return {line.strip() for line in found.read_text().splitlines()
            if line.strip() and not line.strip().startswith("#")}


def _ids_in(path: str) -> set[str]:
    """One id per line, the file split writes; blank lines and # comments skipped."""
    with open(path) as handle:
        return {line.strip() for line in handle if line.strip() and not line.startswith("#")}


def _question_ids_of(path: str) -> set[str]:
    """The question ids one arm file holds: a saved score report's results, or
    a predictions CSV's id column. Repetition suffixes are stripped, so the
    ids compare against the list `split` wrote."""
    if _is_saved_report(path):
        try:
            results = json.loads(pathlib.Path(path).read_text()).get("results") or []
        except ValueError:
            return set()
        return {str(row.get("id", "")).split("#rep")[0] for row in results}
    # a file that is not there raises here, so the run says "no such file"
    # rather than refusing over a report it never read
    return {row[0] for row in _load_predictions(path)}


def _refuse_unheld_ids(args: argparse.Namespace, files: list[str]) -> int | None:
    """Refuse an `--ids` reading whose ids none of the arms answered.

    An ablate over the whole-key reports restricted to a holdout id list the
    arms never saw used to run happily: "0 scored per arm", both rates 0.0%
    with a [0.0%, 100.0%] interval, exit 0, and the workspace counted it as
    the one look at the reserved questions. Nothing was measured, so this is
    a refusal, and a refusal is not a look.
    """
    if not getattr(args, "ids", None):
        return None
    wanted = _ids_in(args.ids)
    held: set[str] = set()
    for path in files:
        held |= _question_ids_of(path)
    if wanted & held:
        return None
    examples = sorted(held)[:3]
    shown = ", ".join(examples) + (", ..." if len(held) > len(examples) else "")
    print(f"none of the {len(wanted)} ids in {args.ids} is in these reports: they hold "
          f"{len(held)} questions ({shown or 'none'}), so the arms were answered over "
          "another file; read them with the ids file that matches, or answer these "
          "questions with a generate over the reserved rows")
    return 2


def _conclusion_caveats(args: argparse.Namespace) -> list[str]:
    """What the workspace knows that qualifies a verdict, printed beside it.

    The framework's guards fired on the step you ran - split says "score the
    holdout once", climb warns about a training score - and stayed silent at
    the comparison the skipped step invalidates. A field run never ran split,
    never saw its warning, and curated against the scoring set. So the check
    moves to the conclusion, where the manifests already know the answer.
    """
    if not getattr(args, "workspace", None):
        return []
    from ..workspace import rebuild_index
    try:
        runs = rebuild_index(pathlib.Path(args.workspace))["runs"]
    except Exception:  # noqa: BLE001 - a caveat must never take the verdict down with it
        return []
    caveats = []
    scored = [(label, *_scored_against(args.workspace, paths))
              for label, paths in _arm_paths(args)]
    by_id = {r["run_id"]: r for r in runs}
    splits = [r for r in runs if r["command"] == "split" and r.get("finished")]
    restricted = _ids_in(args.ids) if getattr(args, "ids", None) else None
    if not splits:
        caveats.append("  no split recorded in this workspace: these questions may have guided "
                       "the curation, so this is a training score")
    elif restricted is not None and restricted == _split_ids(args.workspace, splits[-1], "out_holdout"):
        pass                                # the holdout reading, by the split's own file
    elif restricted is not None and restricted == _split_ids(args.workspace, splits[-1], "out_curate"):
        caveats.append("  restricted to the curate half: this is a training score; the holdout "
                       "reading is the same command with the holdout ids")
    else:
        # a split exists, but was it this one? The index marks a run on_holdout
        # when its questions hash is a split's holdout; False means the arm was
        # scored on something else, None means the index cannot tell (routing
        # reports carry no questions file). Any split used to silence this.
        placement = {by_id.get(run_id, {}).get("on_holdout") for _, run_id, _, _ in scored}
        if False in placement:
            caveats.append("  a split is recorded, but these arms were not scored on its holdout: "
                           "this is a training score")
    # An agent's configuration is part of the arm. Four arms on one estate
    # carried the same --runner-version while an environment variable inside
    # the runner switched the model's reasoning off; the runner may report its
    # config on every call and the generate run records the first one.
    configs = []
    for label, run_id, _, _ in scored:
        if not run_id:                       # a report no run in this workspace wrote
            configs.append((label, None))
            continue
        entry = by_id.get(run_id) or {}
        generate_id = entry.get("produced_by", {}).get("predictions") or run_id
        manifest = _manifest_of(args.workspace, generate_id)
        configs.append((label, (manifest.get("telemetry") or {}).get("runner_config")))
    for (a_label, a_cfg), (b_label, b_cfg) in zip(configs, configs[1:]):
        if a_cfg and b_cfg and a_cfg != b_cfg:
            differing = sorted(k for k in set(a_cfg) | set(b_cfg) if a_cfg.get(k) != b_cfg.get(k))
            caveats.append(f"  the runner reported a different configuration between {a_label} "
                           f"and {b_label}: {', '.join(differing)}; a verdict here mixes context "
                           "with the agent's own settings")
    # A push into the catalog between two arms is a change of the catalog.
    # The push manifests know what was written; the arms know when they ran.
    pushes = [r for r in runs if r["command"] == "catalog-push" and r.get("finished")
              and r.get("exit_code") in (0, 1)]
    started = []
    for label, run_id, _, _ in scored:
        entry = by_id.get(run_id) or {}
        generate_id = entry.get("produced_by", {}).get("predictions") or run_id
        started.append((label, (by_id.get(generate_id) or {}).get("started_at") or ""))
    for (a_label, a_start), (b_label, b_start) in zip(started, started[1:]):
        between = [r for r in pushes if a_start and b_start and a_start < (r.get("started_at") or "") < b_start]
        wrote = [(r["run_id"], _push_counts(args.workspace, r["run_id"])["written"])
                 for r in between if _push_counts(args.workspace, r["run_id"]).get("written")]
        if not wrote:
            continue
        # one interrupted push resumed six times is one change of the catalog,
        # not six caveats
        times = "" if len(wrote) == 1 else f" {len(wrote)} times"
        where = (wrote[0][0] if len(wrote) == 1
                 else f"{wrote[0][0]} and {len(wrote) - 1} more")
        caveats.append(f"  the catalog was pushed to{times} between {a_label} and {b_label}: "
                       f"{sum(n for _, n in wrote)} entries written ({where}); if the arms "
                       "are meant to differ by one of them, the others are confounds")
    # Two arms are meant to differ only by context. A field run's round 1 also
    # dropped 28 junk tables from the catalog, and 1 of its 7 fixes came from
    # that, not from documentation; nothing said so because each round read
    # one catalog. The manifests behind the reports know both.
    for (a_label, _, a_catalog, a_db), (b_label, _, b_catalog, b_db) in zip(scored, scored[1:]):
        if a_catalog is not None and b_catalog is not None and a_catalog != b_catalog:
            caveats.append(
                f"  the catalog changed between {a_label} and {b_label}: "
                f"+{len(b_catalog - a_catalog)} tables, -{len(a_catalog - b_catalog)} tables; "
                "a verdict here mixes documentation with catalog membership")
        if a_db and b_db and a_db != b_db:
            caveats.append(
                f"  the database changed between {a_label} and {b_label}; "
                "a verdict here mixes context with whatever changed in the data")
    # Who accepted the golds. A model may draft the review on day one; the
    # verdict says so until a person re-reviews the rows, and names both
    # models when the reviewer and the agent are one family (a shared blind
    # spot then passes as correct). The generate runs know the agent's model;
    # under --backend command the model option is argparse's default and
    # names nothing.
    from ..review import answer_key_caveat
    from ..workspace import answer_key_review
    review = answer_key_review(runs)
    if review:
        agent_models = []
        for _, run_id, _, _ in scored:
            if not run_id:
                continue
            entry = by_id.get(run_id) or {}
            generate_id = entry.get("produced_by", {}).get("predictions") or run_id
            options = _manifest_of(args.workspace, generate_id).get("options") or {}
            if options.get("backend") != "command" and options.get("model"):
                agent_models.append(options["model"])
        sentence = answer_key_caveat(review["summary"], agent_models)
        if sentence:
            caveats.append(f"  {sentence}")
    return caveats


def _split_ids(workspace: str, split_entry: dict, flag: str) -> set[str] | None:
    """The ids a split run wrote for one half, from the copy the recorder kept."""
    manifest = _manifest_of(workspace, split_entry["run_id"])
    for record in (manifest.get("outputs", {}).get(flag) or []):
        copy = record.get("copy")
        if copy:
            try:
                return _ids_in(str(pathlib.Path(workspace) / "runs" / split_entry["run_id"] / copy))
            except OSError:
                return None
    return None


def _push_counts(workspace: str, run_id: str) -> dict:
    """What one catalog-push wrote, from its own push manifest.

    Read from the manifest the push writes as it goes, not from the run's
    telemetry: a push killed by an SDK error leaves the counts in that file
    and never reaches the line that sets telemetry. On one estate the first
    push wrote 15 entries and then raised NotFound; the last one found every
    page stamped and recorded written 0, so a caveat keyed on telemetry never
    fired although the catalog had changed between the two arms.
    """
    manifest = _manifest_of(workspace, run_id)
    record = (manifest.get("outputs", {}).get("manifest_out") or [{}])[0]
    if record.get("copy"):
        try:
            written = json.loads(
                (pathlib.Path(workspace) / "runs" / run_id / record["copy"]).read_text())
        except (OSError, ValueError):
            written = {}
        if isinstance(written.get("counts"), dict):
            return written["counts"]
    return manifest.get("telemetry") or {}


def _manifest_of(workspace: str, run_id: str) -> dict:
    path = pathlib.Path(workspace) / "runs" / run_id / "manifest.json"
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _arm_paths(args: argparse.Namespace) -> list[tuple[str, list[str]]]:
    """Each arm's label and the files behind it, in round order."""
    if args.command == "ablate":
        return [("without context", (args.without_report or []) + (args.without_context or [])),
                ("with context", (args.with_report or []) + (args.with_context or []))]
    if args.command == "climb":
        return [(spec.partition("=")[0], [spec.partition("=")[2]]) for spec in args.round]
    return []


def _scored_against(workspace: str, paths: list[str]
                    ) -> tuple[str | None, set[str] | None, str | None]:
    """The run behind these files and what it was scored against: its id, its
    catalog read back from the copy the recorder kept, and its database
    identity (a file hash, or the bq:// spec). None for whatever the manifest
    does not know."""
    from ..workspace import run_that_wrote
    for path in paths:
        found = run_that_wrote(workspace, path)
        if not found:
            continue
        run_dir, manifest = found
        inputs = manifest.get("inputs", {})
        catalog = None
        record = inputs.get("catalog")
        if isinstance(record, dict) and record.get("copy"):
            try:
                catalog = _load_catalog(str(run_dir / record["copy"]))
            except OSError:
                catalog = None
        db = inputs.get("db") or {}
        return manifest["run_id"], catalog, db.get("sha256") or db.get("path")
    return None, None, None


def _print_judged_note(args: argparse.Namespace, reports: list) -> None:
    """Judge upgrades reach a verdict only under --adjusted; say so when the
    reports carry judged rows and the raw reading is what printed."""
    judged = sum(1 for r in reports for q in r.results if q.judged)
    if judged and not getattr(args, "adjusted", False):
        print(f"  {judged} judged answers in these reports: this reading is raw execution; "
              "--adjusted reads the judge's upgrades instead")


def _read_context_rules(path: str) -> str:
    """The rule text `attribute` suspects, from a file or a spec directory.

    `--context` takes one rules FILE, while every other command on this CLI
    takes `--spec DIR`. So a directory is the natural thing to pass, and it
    used to raise `IsADirectoryError` as a traceback -- AFTER the run had
    spent $0.0356 executing 286 statements, because the read happens at the
    end. Validation belongs before the spend, and a directory should just
    work.

    A spec directory's rules live under `rules/`, in file-name order, which
    is how `arms` assembles them too. Concatenated with the file name above
    each block so a suspected line can be traced back to the file it came
    from.
    """
    target = pathlib.Path(path)
    if target.is_file():
        return target.read_text()
    if not target.is_dir():
        raise SystemExit(f"the context file (--context) not found: {path}")
    folder = target / "rules" if (target / "rules").is_dir() else target
    files = sorted(f for f in folder.iterdir()
                   if f.is_file() and f.suffix in (".md", ".txt"))
    if not files:
        raise SystemExit(
            f"--context {path} is a directory with no rules in it. Looked in "
            f"{folder} for .md or .txt. Pass the rules file itself, or a spec "
            "directory containing rules/")
    return "\n\n".join(f"<!-- {f.name} -->\n{f.read_text()}" for f in files)


def _load_question_rows(path: str) -> list[tuple[str, str, str]]:
    """Read an (id, question, gold_sql) CSV - the holdout/questions shape."""
    with open(path, newline="") as handle:
        reader = csv.DictReader(handle)
        _require_columns(path, reader, ("id", "question", "gold_sql"),
                         "gate --clean-out keeps all input columns, so its "
                         "output works here if the input had a question column.")
        return [
            (row["id"], row["question"], row["gold_sql"])
            for row in reader
        ]


def _output_tokens_per_call(args: argparse.Namespace) -> tuple[int, str]:
    """Output tokens to assume per call: measured from the newest recorded
    generate run in the workspace, else a stated default."""
    default = 80
    if not args.workspace:
        return default, "default; measured after the first recorded run"
    manifests = []
    for manifest_path in pathlib.Path(args.workspace).glob("runs/*-generate*/manifest.json"):
        try:
            manifests.append(json.loads(manifest_path.read_text()))
        except (OSError, ValueError):
            continue
    # newest by start time, not by folder name: same-second runs get a
    # "-2" suffix that sorts before the unsuffixed one
    manifests.sort(key=lambda m: m.get("started_at") or "")
    for manifest in reversed(manifests):
        telemetry = manifest.get("telemetry") or {}
        if telemetry.get("calls"):
            per_call = (telemetry["output_tokens"] + telemetry["thought_tokens"]) \
                / telemetry["calls"]
            return max(1, round(per_call)), f"measured on {manifest['run_id']}"
    return default, "default; measured after the first recorded run"


def _format_estimate(estimate: dict, model: str) -> str:
    cost = estimate["estimated_cost_usd"]
    prices = estimate["price_table"]
    cost_text = (
        f"~${cost:.2f} on {model} (prices as of {prices['as_of']})"
        if cost is not None else
        f"cost unknown: no price for {model}; pass --input-price/--output-price"
    )
    return (f"estimated: {estimate['questions']} questions x {estimate['reps']} "
            f"reps = {estimate['calls']} calls, "
            f"~{estimate['prompt_tokens_per_call']:,} prompt tokens per call "
            f"(counted), ~{estimate['output_tokens_per_call']} output tokens per "
            f"call ({estimate['output_tokens_source']}), {cost_text}"
            + (f"\n  {estimate['prompts_estimated']} prompt(s) could not be counted "
               "(the counter was unreachable); those are approximated at four characters "
               "a token, so this price is close rather than measured"
               if estimate.get("prompts_estimated") else "")
            # A cost sheet that omits its largest line is worse than no cost
            # sheet. Found 2026-09-12 by reading the job ledger instead of
            # this output: per-command totals came to about $74 for a day
            # the ledger put at $149.61. The gap was the predicted queries,
            # which nothing here priced and nothing here mentioned.
            #
            # It CANNOT be priced in advance -- the model has not written
            # that SQL yet -- so the honest move is to name the omission and
            # the command that recovers it afterwards.
            + "\n  model calls only. The SQL the agent writes is not priced "
              "here and cannot be: it does not exist until the run does. "
              "Afterwards, `make answer-cost RUN=<run>.csv PROJECT=<project>` "
              "reads the billed bytes from the job ids the run records. On one "
              "measured day that omitted line was larger than everything "
              "above it.")


def _workspace_db_spec(args: argparse.Namespace) -> str | None:
    """The bq:// spec (or SQLite path) a workspace's bigquery.txt names, if any."""
    workspace = getattr(args, "workspace", None)
    if not workspace:
        return None
    try:
        first = pathlib.Path(workspace, "bigquery.txt").read_text().splitlines()[0].strip()
    except (OSError, IndexError):
        return None
    return first or None


def _is_saved_report(path: str) -> bool:
    """A score report JSON, as save_report writes it, rather than a CSV."""
    try:
        with open(path) as handle:
            head = handle.read(2048)
    except OSError:
        return False
    return head.lstrip().startswith("{") and '"results"' in head


def _add_run_flags(command_parser: argparse.ArgumentParser) -> None:
    """Flags shared by every command that runs SQL or prints a report.

    --timeout bounds how long ONE statement may run. row_cap cannot do this:
    it limits rows fetched, and a query whose ORDER BY forces a full sort does
    all its work before the first row exists. Predicted SQL is untrusted model
    output, so an unbounded run is the default only for compatibility.

    --json prints the full report as JSON instead of prose, so pipelines read
    fields, never regexes over the human summary.
    """
    command_parser.add_argument(
        "--timeout", type=float, default=None, metavar="SECONDS",
        help="abort any single query that runs longer than this; it scores as "
             "an error instead of hanging the run (unset: 60 s; 0 for no bound)")
    command_parser.add_argument(
        "--workers", type=int, default=None, metavar="N",
        help="run this many queries at once (default 1 on SQLite, 4 on BigQuery); "
             "threads inside one command, not several commands")
    command_parser.add_argument(
        "--gold-cache", metavar="FILE",
        help="reuse the answer key's results between runs, keyed by gold SQL. The same "
             "golds run in every arm and every repetition; on a two-arm three-rep "
             "ablation five of every six gold executions are waste. The file records "
             "which database it belongs to and starts empty on a mismatch. Opt-in: only "
             "you know whether the data changed since it was written; under --workspace "
             "defaults to WORKSPACE/cache/golds.json")
    command_parser.add_argument(
        "--hash-only-cache", action="store_true",
        help="store canonical SHA-256 digests and column metadata instead of raw "
             "result rows in the gold cache so no PII rows persist on disk")
    command_parser.add_argument(
        "--json", action="store_true",
        help="print the report as JSON instead of prose")
    _add_warehouse_flags(command_parser)
    command_parser.add_argument(
        "--save-report", default=None, metavar="FILE",
        help="write the report as JSON to FILE (a score report can be reused "
             "by ablate/climb --*-report and triage --report instead of "
             "re-executing SQL); under --workspace it defaults into the run "
             "directory")


def _watching() -> bool:
    """True when a person is looking at this, rather than a file or a pipe.

    A host agent gets the plain lines too: it reads the output as text, and
    cursor-movement codes are noise to it.
    """
    if (os.environ.get("CONTEXTLIFT_PLAIN_PROGRESS") or "").strip():
        return False
    if identity.caller() != "terminal":
        return False
    try:
        return sys.stdout.isatty()
    except Exception:  # noqa: BLE001 - a replaced stdout is not an error
        return False


def _repaint(state: dict, block: str) -> str:
    """`block`, with the cursor moved back over whatever was printed last.

    Cursor-up then clear-to-end, rather than a screen wipe: wiping makes
    everything above the display flicker, and a person watching for twenty
    minutes notices.
    """
    printed = state.get("lines", 0)
    back = f"\033[{printed}A\033[J" if printed else ""
    state["lines"] = block.count("\n") + 1
    return back + block + "\n"


def _retry_note(writer):
    """What to add to a heartbeat line about a stage's model calls.

    Retries, and the seconds spent sleeping between them. This is the
    sentence that tells a waiting person whether to keep waiting: one stage
    sat idle for six minutes with no warehouse query and nothing on screen,
    and the answer was in a counter nobody printed. Returns a function
    because the numbers have to be read at the moment the line is written,
    from another thread.
    """
    if writer is None or getattr(writer, "backend", None) is None:
        return None

    def note() -> str:
        usage = getattr(writer.backend, "usage", None) or {}
        retries = usage.get("retries") or 0
        if not retries:
            # Worth saying out loud: "0 retries" turns "why is this slow"
            # from a guess into a different question.
            return f"{usage.get('calls', 0)} model calls, 0 retries"
        code = usage.get("last_retry_code") or 0
        waited = usage.get("retry_seconds") or 0
        return (f"{retries} model retries ({code}), "
                f"{duration_text(waited)} waiting")

    return note


def duration_text(seconds: float) -> str:
    from ..progress import duration
    return duration(seconds)


def _progress_printer(stage: str, usd=None, heartbeat_extra=None):
    """A `(done, total, counts)` callback that prints one throttled line.

    The stage passes its own funnel and this decides when to speak, so no
    stage carries a counter or a clock. Built lazily: the first call fixes
    the total, because a stage knows how many items it has only after its
    own filtering.

    `usd` is called with no arguments and returns dollars billed so far. It
    is worth a column of its own on every line: one mine was estimated at
    $8.89 and had billed $12.41 before anybody looked, because the only
    place spend appeared was the summary AFTER the run.
    """
    from ..progress import Heartbeat, Progress, screen
    state: dict = {}

    def say(done: int, total: int, counts: dict | None = None,
            last: str = "") -> None:
        tracker = state.get("p")
        if tracker is None or tracker.total != total:
            tracker = state["p"] = Progress(stage, total)
            # Started with the tracker, stopped when the process ends: a
            # daemon thread cannot outlive it. This is what makes silence
            # impossible, because it does not wait for the loop to come
            # back and ask the time.
            old_beat = state.get("beat")
            if old_beat is not None:
                old_beat.stop()
            state["beat"] = Heartbeat(
                tracker, say=lambda text: print(text, flush=True),
                extra=heartbeat_extra).start()
        beat = state.get("beat")
        if beat is not None:
            beat.now_on(done, total)
        # A broken spend reading must not take the progress line down with
        # it: the line is what a person watches to decide whether to wait.
        try:
            money = usd() if usd is not None else None
        except Exception:  # noqa: BLE001 - a missing usage dict, nothing more
            money = None
        # A person watching gets the live display, repainted in place, with
        # the funnel drawn as one bar. A file gets the appended line it has
        # always got: a repainting display written to a file is one
        # unreadable blob, and the log is what a stalled run is debugged
        # from.
        if _watching():
            block = screen(stage, done, total, tracker.elapsed, usd=money,
                           counts=counts, last=last)
            print(_repaint(state, block), end="", flush=True)
            if done >= total and beat is not None:
                beat.stop()
            return
        text = (tracker.done(done, usd=money, counts=counts) if done >= total
                else tracker.tick(done, usd=money, counts=counts))
        if text:
            print(text, flush=True)
        if done >= total and beat is not None:
            beat.stop()

    return say


def _workspace_split_files(
    workspace: pathlib.Path,
) -> tuple[pathlib.Path, pathlib.Path, str] | None:
    """Locate pre-existing split id files recorded in a workspace."""
    root_c, root_h = workspace / "curate_ids.txt", workspace / "holdout_ids.txt"
    if root_c.is_file() and root_h.is_file():
        return root_c, root_h, f"workspace ({root_c.name} and {root_h.name})"
    runs_dir = workspace / "runs"
    if runs_dir.is_dir():
        manifests: list[tuple[str, pathlib.Path, dict]] = []
        for mp in runs_dir.glob("*/manifest.json"):
            try:
                m = json.loads(mp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if m.get("command") == "split" and m.get("exit_code") == 0:
                manifests.append((str(m.get("started_at") or mp.parent.name), mp.parent, m))
        for _ts, run_dir, m in sorted(manifests, reverse=True):
            outputs = m.get("outputs") or {}
            c_recs = outputs.get("out_curate") or []
            h_recs = outputs.get("out_holdout") or []
            if isinstance(c_recs, dict):
                c_recs = [c_recs]
            if isinstance(h_recs, dict):
                h_recs = [h_recs]
            if not (c_recs and h_recs):
                continue
            c_rec, h_rec = c_recs[0], h_recs[0]
            c_path = (run_dir / c_rec["copy"]) if c_rec.get("copy") else pathlib.Path(c_rec.get("path") or "")
            h_path = (run_dir / h_rec["copy"]) if h_rec.get("copy") else pathlib.Path(h_rec.get("path") or "")
            if c_path.is_file() and h_path.is_file():
                return c_path, h_path, f"workspace split run {m.get('run_id', run_dir.name)}"
    arms_c = workspace / "arms" / "curate_ids.txt"
    arms_h = workspace / "arms" / "holdout_ids.txt"
    if arms_c.is_file() and arms_h.is_file():
        return arms_c, arms_h, "workspace arms/ (curate_ids.txt and holdout_ids.txt)"
    return None


def _split_from_files(args: argparse.Namespace) -> tuple[list[str], list[str]] | None:
    """The split `contextlift split` wrote, if it can be found.

    Looked for beside `--golds` and in `--workspace` (workspace root, recorded
    split run manifests, or `arms/`), because a step whose output nothing reads
    is a step people stop running. Printed either way: silently using a file
    somebody forgot about is as bad as silently ignoring one.
    """
    given_c = getattr(args, "curate_ids", None)
    given_h = getattr(args, "holdout_ids", None)
    if given_c or given_h:
        if not (given_c and given_h):
            raise SystemExit("--curate-ids and --holdout-ids go together: one "
                             "half alone cannot say where the other questions went")
        curate, holdout = pathlib.Path(given_c), pathlib.Path(given_h)
        _require_file(str(curate), "the working ids (--curate-ids)")
        _require_file(str(holdout), "the reserved ids (--holdout-ids)")
        source_desc = f"{curate.name} and {holdout.name}"
    else:
        beside = pathlib.Path(args.golds).parent
        curate, holdout = beside / "curate_ids.txt", beside / "holdout_ids.txt"
        if curate.is_file() and holdout.is_file():
            source_desc = f"{curate.name} and {holdout.name}"
        else:
            ws = getattr(args, "workspace", None)
            ws_found = _workspace_split_files(pathlib.Path(ws)) if ws else None
            if ws_found is not None:
                curate, holdout, source_desc = ws_found
            else:
                print(f"  no split files beside {args.golds}, so the round makes "
                      f"its own from --holdout-share and --seed. Run `split` first "
                      "if you built worked examples from one half")
                return None
    ids = ([l.strip() for l in curate.read_text(encoding="utf-8").splitlines() if l.strip()],
           [l.strip() for l in holdout.read_text(encoding="utf-8").splitlines() if l.strip()])
    print(f"  split read from {source_desc}: "
          f"{len(ids[0])} working, {len(ids[1])} reserved")
    return ids


def _byte_size(text: str) -> int:
    """`--max-bytes` as a person writes it. argparse prints the message of an
    ArgumentTypeError and swallows the message of a ValueError, so the
    sentence explaining that 50 means fifty bytes only reaches anybody
    through this wrapper."""
    try:
        return parse_bytes(text)
    except ValueError as problem:
        raise argparse.ArgumentTypeError(str(problem)) from problem


# Rows fetched per query in a round. A business question's answer is tens or
# hundreds of rows; all 39 golds on one estate returned under 10,000. The cap
# is not there for the golds, it is there for the PREDICTIONS: a round runs
# SQL the model wrote, and one prediction with no aggregation had the process
# at 6.5 GB and climbing 10 MB a second before it was killed. Generous enough
# that a real answer is never cut, small enough that a runaway is stopped.
DEFAULT_ROW_CAP = 10_000


# Shared with conventions.MIN_TIMES, named here so the help text can print it.
from ..conventions import MIN_TIMES as CONVENTION_MIN_TIMES


DB_HELP = (
    "database URI or path: SQLite path, .duckdb / duckdb://PATH, "
    "postgresql://..., snowflake://..., databricks://..., or bq://PROJECT[/DATASET]"
)


def _add_dataset_scope_flags(command_parser: argparse.ArgumentParser) -> None:
    """How a metadata command names the datasets it reads on BigQuery. One
    estate had 27 datasets and no flag for them: the command ran once per
    dataset and the outputs were joined by hand."""
    command_parser.add_argument(
        "--datasets", default=None, metavar="A,B",
        help="BigQuery: read these datasets, in this order, into one output; a bare name is "
             "the billing project's, `data-proj.sales` names another project's "
             "(default: the dataset in --db)")
    command_parser.add_argument(
        "--tables-file", default=None, metavar="FILE",
        help="only the tables listed in FILE, one dataset.table per line, #-comments "
             "skipped: what catalog-list writes. Its datasets are the ones read when "
             "--datasets is not given")


def _add_warehouse_flags(command_parser: argparse.ArgumentParser,
                         estimate: bool = True, live_stop: bool = False) -> None:
    """Cost control for a warehouse. Ignored on SQLite, where a run is free.

    `live_stop` says the command also watches what it has billed and stops
    at the ceiling. Only the commands that really do it say so: a flag named
    `--budget` that is compared to an estimate and then forgotten let one
    run pass $12.41 against an $8.89 estimate with nothing to halt it, and
    the help had promised a budget.
    """
    command_parser.add_argument(
        "--db-role", default=None, metavar="ROLE",
        help="Explicit warehouse caller role / identity for RLS & masking policy honoring "
             "(Postgres SET ROLE, Snowflake role=, Databricks caller header, BigQuery metadata)")
    command_parser.add_argument(
        "--max-bytes", type=_byte_size, default=DEFAULT_MAX_BYTES, metavar="SIZE",
        help="BigQuery: refuse any single query whose dry-run scans more than "
             "this (default 1 GB, about $0.006). A unit or plain bytes: 50GB, "
             "500MB, 2TiB, 50000000000. A plain number under 10 MB is refused, "
             "because `--max-bytes 50` means fifty bytes and refuses every "
             "query on the estate")
    if estimate:
        command_parser.add_argument(
            "--budget", type=float, default=None, metavar="USD",
            help=("BigQuery: refuse to start when the dry-run estimate is above "
                  "this, and stop mid-run once this much has actually been "
                  "billed (what is done by then is kept and written)"
                  if live_stop else
                  "BigQuery: refuse to start when the dry-run estimate is above "
                  "this. It does NOT stop a run already going: the real scan can "
                  "come in above the dry run"))
        command_parser.add_argument(
            "--estimate-only", action="store_true",
            help="BigQuery: dry-run every statement, print the estimate, run nothing")
