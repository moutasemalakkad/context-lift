"""Packaged diagnostic and repository utility commands."""
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>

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

from . import common as _common
from .common import *  # noqa: F401,F403
from .common import (
    _UNSET,
    _across,
    _add_dataset_scope_flags,
    _add_run_flags,
    _add_warehouse_flags,
    _arm_paths,
    _byte_size,
    _catalog_store,
    _check_sheet_budget,
    _checkpoint_ids,
    _cli_argv,
    _conclusion_caveats,
    _cost_before_sql,
    _emit_json,
    _executor_for,
    _exit_on_signals,
    _format_estimate,
    _format_reconciliation,
    _format_sql_estimate,
    _format_sql_time,
    _golds_ran_at,
    _holdout_gate,
    _holdout_rows_for,
    _ids_from_report_or_csv,
    _ids_in,
    _is_saved_report,
    _load_canary_baseline,
    _load_catalog,
    _load_golds,
    _load_predictions,
    _load_predictions_with_meta,
    _load_question_rows,
    _load_questions,
    _load_routing_predictions,
    _make_ca_runner,
    _make_runner,
    _manifest_of,
    _mark,
    _metadata_scope,
    _no_spend,
    _open_gold_cache,
    _output_tokens_per_call,
    _paid_gate,
    _print_ceiling,
    _print_judged_note,
    _print_not_found_fix,
    _progress_printer,
    _push_counts,
    _push_lock_path,
    _question_ids_of,
    _read_context_rules,
    _read_spent,
    _read_table_list,
    _reconcile,
    _record_confirmation,
    _record_judge_spend,
    _record_sql_spend,
    _refuse_unheld_ids,
    _repaint,
    _report_demand,
    _report_stopped,
    _require_columns,
    _require_file,
    _resolve_workers,
    _retry_note,
    _room_mapping,
    _routing_mark,
    _score_for_cli,
    _scored_against,
    _service_account_line,
    _short_entry,
    _spec_for,
    _split_from_files,
    _split_ids,
    _sqls_of_predictions,
    _stderr_line,
    _tables_scope,
    _to_json,
    _unread_holdout_arm_count,
    _watching,
    _workspace_db_spec,
    _workspace_reserved_ids,
    _write_provenance,
)



def _cmd_scan(args: argparse.Namespace) -> int:
    """Scan git diffs, history, or tracked files against customer secret patterns."""
    from ..secret_scan import default_patterns_path, run_scan

    repo = pathlib.Path(args.repo).resolve() if args.repo else pathlib.Path.cwd()
    patterns = (
        pathlib.Path(args.patterns)
        if args.patterns
        else default_patterns_path(repo)
    )
    return run_scan(
        repo,
        patterns,
        scan_all=bool(args.all),
        since=args.since,
        tree=bool(args.tree),
    )

def _cmd_estate_shape(args: argparse.Namespace) -> int:
    """Report question/table redundancy and split shared-ground over gold/candidate CSVs."""
    from ..packaged_tools import estate_shape_main

    return estate_shape_main(list(args.csv_files))


def _cmd_doc_coverage(args: argparse.Namespace) -> int:
    """Count how many candidate or gold rows read a documented dataset."""
    from ..packaged_tools import DOC_MANIFEST_ENV, doc_coverage_main

    if not getattr(args, "manifest", None):
        print(
            f"error: a catalog manifest is required: pass --manifest PATH or set {DOC_MANIFEST_ENV}",
            file=sys.stderr,
        )
        return 2
    argv = ["--manifest", str(args.manifest), *list(args.csv_files)]
    try:
        return doc_coverage_main(argv)
    except SystemExit as exc:
        code = int(exc.code) if isinstance(exc.code, int) else 2
        if isinstance(exc.code, str) and exc.code:
            print(exc.code, file=sys.stderr)
        return code


def _cmd_resolvable_lift(args: argparse.Namespace) -> int:
    """Compute exact McNemar resolvable lift floors and sample-size planning."""
    from ..packaged_tools import resolvable_lift_main

    argv: list[str] = []
    if getattr(args, "n", None) is not None:
        argv.extend(["--n", str(args.n)])
    if getattr(args, "no_plan", False):
        argv.append("--no-plan")
    return resolvable_lift_main(argv)


def _cmd_spec_schema(args: argparse.Namespace) -> int:
    """Write one spec/schema YAML file per table from BigQuery INFORMATION_SCHEMA."""
    from ..packaged_tools import spec_schema_main

    argv = ["--project", args.project, "--out", args.out]
    if getattr(args, "tables_file", None):
        argv.extend(["--tables-file", args.tables_file])
    if getattr(args, "tables", None):
        argv.extend(["--tables", args.tables])
    if getattr(args, "search_projects", None):
        argv.extend(["--search-projects", args.search_projects])
    return spec_schema_main(argv)



def _cmd_pr_summary(args: argparse.Namespace) -> int:
    """One pull-request comment from the saved outputs of a run: the verdict,
    safety, strict against tolerant accuracy, the Conflict Radar, cost per
    correct answer and the rules behind the change. Free: it reads files the
    other commands already wrote and runs nothing."""
    from ..pr_summary import format_pr_summary, load_pr_summary_inputs, read_stdin_report

    for flag, value in (("--report", args.report), ("--tolerate-report", args.tolerate_report),
                        ("--lint", args.lint), ("--attribution", args.attribution),
                        ("--cost", args.cost), ("--safety", args.safety)):
        if flag == "--report" and value == "-":
            continue
        if value and not pathlib.Path(value).is_file():
            print(f"pr-summary: {flag} {value} does not exist", file=sys.stderr)
            return 2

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
    fmt = "json" if getattr(args, "json", False) else args.fmt
    rendered = format_pr_summary(summary, fmt=fmt)
    if args.out:
        pathlib.Path(args.out).write_text(rendered, encoding="utf-8")
        print(f"pr summary -> {args.out}", file=sys.stderr if fmt == "json" else sys.stdout)
        if fmt == "json":
            sys.stdout.write(rendered if rendered.endswith("\n") else rendered + "\n")
        return 0
    sys.stdout.write(rendered if rendered.endswith("\n") else rendered + "\n")
    return 0
