# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Evaluation, scoring, ablation, round, classes, bisect, climb, lint, and triage commands."""

import argparse
import csv
import dataclasses
import datetime as dt
import json
import os
import pathlib
import shutil
import sys

from ..confirm import confirm_paid
from ..ablate import ablate, climb, pool
from ..attribute import attribute, count_rule_lines_without_identifier, parse_rules
from ..backends import CredentialsMissing, estimate_cost_usd, price_table
from ..backends_db import (is_bigquery, make_executor, parse_db_spec)
from ..gate import gate
from ..generate import estimate_run, generate_predictions, write_predictions
from ..harness import (subset, evaluate, load_report, rows_needing_judge,
                      save_report)
from ..leakage import check_leakage, split_golds
from ..routing import (evaluate_routing, evaluate_routing_sets)
from ..triage import triage

from .common import (
    format_gate_report,
    format_routing_report,
    format_score_report,
    spend_line,
    _catalog_store,
    _check_sheet_budget,
    _checkpoint_ids,
    _cli_argv,
    _conclusion_caveats,
    _cost_before_sql,
    _emit_json,
    _executor_for,
    _format_estimate,
    _golds_ran_at,
    _holdout_gate,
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
    _make_runner,
    _open_gold_cache,
    _output_tokens_per_call,
    _paid_gate,
    _print_judged_note,
    _print_not_found_fix,
    _read_context_rules,
    _read_spent,
    _record_confirmation,
    _record_judge_spend,
    _record_sql_spend,
    _refuse_unheld_ids,
    _require_file,
    _resolve_workers,
    _room_mapping,
    _score_for_cli,
    _spec_for,
    _split_from_files,
    _sqls_of_predictions,
    _to_json,
    _unread_holdout_arm_count,
    _workspace_db_spec,
    _workspace_reserved_ids,
)



def _cmd_score(args: argparse.Namespace) -> int:
    executor = _executor_for(args, args.row_cap)
    workers = _resolve_workers(args)
    predictions, err_classes, err_details = _load_predictions_with_meta(args.predictions)
    # A resumed run skips what the checkpoint holds, so the estimate does too.
    # The judge is the exception: the checkpoint holds verdicts, not result
    # rows, so an unjudged disagreement has its gold and its prediction run
    # again. Those rows used to be priced at $0 and --budget passed at $0
    # while the run went on to execute them.
    done = _checkpoint_ids(getattr(args, "checkpoint", None))
    for_judge = (rows_needing_judge(args.checkpoint)
                 if args.judge_gemini and getattr(args, "checkpoint", None) else [])
    done -= set(for_judge)
    to_run = [row for row in predictions if row[0] not in done]
    notes = ([f"{len(predictions) - len(to_run)} questions already in the checkpoint, not priced"]
             if len(to_run) < len(predictions) else [])
    # said before the estimate, so --estimate-only shows it and --budget
    # decides with these queries and these calls counted
    if args.judge_gemini:
        if for_judge:
            print(f"judge: {len(for_judge)} checkpointed disagreements will be re-executed "
                  "for the judge (the checkpoint holds verdicts, not result rows); their "
                  "SQL is in the estimate below")
        print(f"judge: up to {len(to_run)} calls to {args.judge_model}, one per answer the "
              "comparator marks wrong; the model's own price is not in the estimate below")
    # the cache is opened before pricing: an answer it holds is neither
    # dry-run nor counted, and the estimate says how many those were
    gold_cache, save_gold_cache = _open_gold_cache(
        getattr(args, "gold_cache", None),
        getattr(args, "db", None),
        hash_only=bool(getattr(args, "hash_only_cache", False)),
        json_mode=bool(getattr(args, "json", False)),
    )
    sqls_to_price = []
    labels_to_price = []
    unit_sqls = []
    for row in to_run:
        sqls_to_price.append(row[2])
        labels_to_price.append(f"{row[0]} gold")
        is_refused = str(err_classes.get(row[0]) or "").upper() == "REFUSED"
        if not is_refused and row[3] is not None:
            sqls_to_price.append(row[3])
            labels_to_price.append(f"{row[0]} prediction")
            unit_sqls.append(row[3])
    stop = _cost_before_sql(args, executor, sqls_to_price,
                            labels=labels_to_price,
                            reused=frozenset(gold_cache or ()), workers=workers, notes=notes,
                            unit_sqls=unit_sqls,
                            unit=("predictions", "a gold or to another prediction"))
    if stop is not None:
        return stop
    pred_base_ids = list(dict.fromkeys(str(r[0]).split("#rep")[0] for r in predictions if r[0]))
    reserved = _workspace_reserved_ids(args)
    touched_reserved = (
        [qid for qid in pred_base_ids if qid in reserved]
        if reserved
        else (pred_base_ids if getattr(args, "holdout_ledger", None) else [])
    )
    extra_reads = 0
    if (
        touched_reserved
        and not getattr(args, "holdout_ledger", None)
        and set(pred_base_ids) <= reserved
        and _unread_holdout_arm_count(getattr(args, "workspace", None)) >= 2
    ):
        extra_reads = 1
    h_stop, ledger_path, holdout_ledger, _reads_before, _forced = _holdout_gate(
        args, "score", touched_reserved, extra_prior_reads=extra_reads,
    )
    if h_stop is not None:
        return h_stop
    backend = None
    if args.judge_gemini:
        # Imported lazily so the default (no-judge) path never needs the extra.
        from ..backends import gemini_backend

        backend = gemini_backend(model=args.judge_model, project=args.judge_project)
        backend.allow_rows = bool(getattr(args, "judge_allow_rows", False))
        if args.budget is not None:
            backend.budget_usd = args.budget
    if backend is not None:
        stop = _paid_gate(args, "the judge")
        if stop is not None:
            return stop
    report = evaluate(
        executor, predictions, judge_backend=backend, confidence=args.confidence,
        extra_columns=args.extra_columns, gold_cache=gold_cache,
        checkpoint=getattr(args, "checkpoint", None), workers=workers,
        error_classes=err_classes or None, error_details=err_details or None,
    )
    save_gold_cache()
    if getattr(args, "holdout_ledger", None) and ledger_path is not None and touched_reserved:
        scored_ids = [
            qid for qid in dict.fromkeys(str(r.id).split("#rep")[0] for r in report.results)
            if qid in set(touched_reserved)
        ]
        if scored_ids:
            from ..ledger import record_reads
            record_reads(ledger_path, scored_ids, holdout_ledger, scored=True)
    if args.extra_columns == "tolerate":
        tolerated = sum(1 for r in report.results if r.verdict == "MATCH_EXTRA_COLUMNS")
        strict = sum(1 for r in report.results if r.execution_correct) - tolerated
        print(f"extra columns tolerated: {tolerated} question(s) matched only after "
              f"ignoring extra columns; strict count {strict} of {report.n_scored}")
    if not _emit_json(args, report):
        print(format_score_report(report, args.confidence))
        if report.n_scored >= 5 and report.execution.point == 0:
            # three consecutive arms at 0 of 18 on one estate read as a finding
            # about the agent; they were an environment variable in the runner
            print(f"  0 correct of {report.n_scored}: usually a setup fault (dialect, the model's "
                  "settings, the wrong dataset), not a score; read one prediction beside its "
                  "gold before comparing arms")
    _record_sql_spend(args, executor)
    if backend is not None:
        # after the warehouse line: _record_sql_spend replaces args.telemetry,
        # and the judge entry merges into whatever it left
        _record_judge_spend(args, backend)
    return 0


def _cmd_routing_gate(args: argparse.Namespace) -> int:
    """Audit a routing answer key before anything is spent routing against it."""
    from ..routing import format_routing_gate, load_routing_golds, routing_gate
    golds = load_routing_golds(args.golds)
    catalog = _load_catalog(args.catalog) if args.catalog else None
    report = routing_gate(golds, catalog)
    if args.json:
        print(json.dumps(report, indent=1))
    else:
        print(format_routing_gate(report))
    # non-zero on a defect so CI stops; concentration is a lead, not a defect
    return 0 if report["clean"] else 1


def _cmd_score_routing(args: argparse.Namespace) -> int:
    rows = _load_routing_predictions(args.predictions)
    catalog = _load_catalog(args.catalog) if args.catalog else None
    if args.multi:
        # The same two options the single-table path honours. They used to be
        # parsed and dropped here, so a multi-table run printed no snap count
        # and wrote no report while saying nothing about either.
        report = evaluate_routing_sets(rows, confidence=args.confidence,
                                       catalog=catalog)
        if getattr(args, "save_report", None):
            from ..routing import as_eval_report_sets
            save_report(as_eval_report_sets(report), args.save_report)
            print(f"report -> {args.save_report}",
                  file=sys.stderr if args.json else sys.stdout)
        print(_to_json(report) if args.json else report.summary())
        return 0
    report = evaluate_routing(rows, catalog=catalog, confidence=args.confidence)
    if getattr(args, "save_report", None):
        # the shape ablate/pool/climb read, so two routing arms compare with the
        # same paired test as two SQL arms
        from ..routing import as_eval_report
        save_report(as_eval_report(report), args.save_report)
        print(f"report -> {args.save_report}", file=sys.stderr if args.json else sys.stdout)
    # not _emit_json: it would write the raw routing report over the bridge
    # file, and nulling the flag to stop it hid the file from the workspace
    # recorder, so no routing report was ever listed as its run's output
    if args.json:
        print(_to_json(report))
        return 0
    print(format_routing_report(report, args.confidence, catalog_used=catalog is not None))
    from ..routing import format_routing_triage
    shapes = format_routing_triage(report, catalog)
    if shapes:
        print()
        print(shapes)
    return 0


def _cmd_gate(args: argparse.Namespace) -> int:
    # Before the executor, because the cross-project check reads this and the
    # first gold is audited as soon as the pool starts. Parsed-but-ignored is
    # how this flag shipped once: the argument existed, the gate still
    # flagged 191 of 400 golds, and only reading the defect counts caught it.
    if getattr(args, "data_projects", None):
        from ..gate import set_data_projects
        set_data_projects(args.data_projects.split(","))

    # the stability check wants two real runs, so the warehouse's result
    # cache is off for it; a plain gate keeps it on like every other command
    executor = _executor_for(args, args.row_cap, use_query_cache=not args.check_stability)
    workers = _resolve_workers(args)
    golds = _load_golds(args.golds)
    # the gate runs every gold against the live database (that is its job)
    # and keeps the rows for score, which would otherwise fetch them again;
    # opened before pricing so the estimate can say what the cache holds
    gold_cache, save_gold_cache = _open_gold_cache(
        getattr(args, "gold_cache", None),
        getattr(args, "db", None),
        reads=False,
        hash_only=bool(getattr(args, "hash_only_cache", False)),
        json_mode=bool(getattr(args, "json", False)),
    )
    held = sum(1 for _, sql in golds if sql in (gold_cache or {}))
    notes = ([f"the gold cache holds {held} of these answers; gate runs them anyway "
              "(it is the check that they run)"] if held else [])
    stop = _cost_before_sql(args, executor, [sql for _, sql in golds],
                            labels=[gold_id for gold_id, _ in golds],
                            repeat=2 if args.check_stability else 1, workers=workers,
                            notes=notes, rejected_note="a rejected gold is flagged EXEC_FAIL")
    if stop is not None:
        return stop
    if is_bigquery(args.db):
        stop = _paid_gate(
            args,
            "gate on BigQuery",
            estimated_usd=(getattr(args, "sql_estimate", None) or {}).get("usd"),
        )
        if stop is not None:
            return stop
    # The context the agent will be handed, when the caller says where it is.
    # Only the MISSING_LITERAL warning reads it, and only to tell a documented
    # business code from a question parameter nobody can guess.
    spec_context = ""
    prose_stream = sys.stderr if getattr(args, "json", False) else sys.stdout
    if getattr(args, "spec", None):
        from ..export import read_spec
        spec_context = read_spec(args.spec).context_text()
        print(f"reading context from {args.spec}: {len(spec_context)} "
              "characters. A value it documents is answerable, so it is not "
              "reported as missing", file=prose_stream)
    # What moved under the gold set. Both paths read metadata only and both
    # happen BEFORE any gold SQL is executed, because the whole point of
    # --since is to execute less of it.
    if getattr(args, "write_manifest", None) or getattr(args, "since", None):
        from .. import drift as drift_mod
        shapes = drift_mod.live_shapes(executor)
        if args.write_manifest:
            rows = [{"id": gold[0], "gold_sql": gold[1]} for gold in golds]
            manifest = drift_mod.build_manifest(rows, shapes)
            drift_mod.save(manifest, args.write_manifest)
            print(f"manifest -> {args.write_manifest}  "
                  f"({len(manifest['golds'])} gold(s), "
                  f"{len(shapes.shapes)} table shape(s))", file=prose_stream)
            for note in shapes.skipped:
                print(f"  SKIPPED {note}", file=prose_stream)
        if args.since:
            drifts, unchanged, _ = drift_mod.compare(
                drift_mod.load(args.since), shapes)
            print("\n".join(drift_mod.lines(drifts, unchanged, len(golds),
                                            shapes.skipped)), file=prose_stream)
            moved = set(drift_mod.to_regate(drifts))
            if not moved:
                print("\nnothing to re-gate, so no gold SQL was executed and "
                      "nothing was billed.", file=prose_stream)
                save_gold_cache()
                return 0
            golds = [gold for gold in golds if gold[0] in moved]
            print(f"\nre-gating {len(golds)} gold(s) that drifted:", file=prose_stream)

    findings = gate(golds, executor, check_stability=args.check_stability,
                    workers=workers, gold_cache=gold_cache,
                    questions=_load_questions(args.golds),
                    context=spec_context)
    save_gold_cache()
    if not _emit_json(args, findings):
        print(format_gate_report(findings))
        _print_not_found_fix(args.db, [f.detail for f in findings if not f.ok], "golds")
    # The filtered answer keys, so no caller re-derives them from the report.
    flagged_ids = {f.gold_id for f in findings if not f.ok}
    # pass through every input column: dropping `question` here broke the
    # gate -> generate handoff and every user rewrote the same join script
    with open(args.golds, newline="") as handle:
        original_reader = csv.DictReader(handle)
        original_columns = list(original_reader.fieldnames or ["id", "gold_sql"])
        original_rows = list(original_reader)
    # the flagged file is what a reviewer opens after `next` tells them 112
    # golds were dropped. It held id, question and gold_sql and no reason at
    # all, so the reasons lived only in the run's stdout and report.json and
    # the file the tool named was the one place they were not
    by_id = {f.gold_id: f for f in findings}
    for path, wanted, with_reason in (
            (args.clean_out, lambda i: i not in flagged_ids, False),
            (args.flagged_out, lambda i: i in flagged_ids, True)):
        if not path:
            continue
        columns = original_columns + (
            [c for c in ("gate_defects", "gate_reason") if c not in original_columns]
            if with_reason else [])
        from ..csv_safe import csv_safe_row

        with open(path, "w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns)
            writer.writeheader()
            for row in original_rows:
                if not wanted(row["id"]):
                    continue
                if with_reason:
                    finding = by_id.get(row["id"])
                    row = {**row,
                           "gate_defects": "+".join(finding.defects) if finding else "",
                           "gate_reason": finding.detail if finding else ""}
                writer.writerow(csv_safe_row(row, skip_columns=("gold_sql", "pred_sql", "sql")))
    if args.clean_out:
        print(f"clean golds -> {args.clean_out} "
              f"({len(golds) - len(flagged_ids)} of {len(golds)})",
              file=prose_stream)
    if args.flagged_out:
        print(f"flagged golds -> {args.flagged_out} ({len(flagged_ids)})",
              file=prose_stream)
    if getattr(args, "junit_out", None):
        from ..ci_formats import gate_to_junit_xml, write_junit_xml
        write_junit_xml(args.junit_out, gate_to_junit_xml(findings))
        print(f"junit xml -> {args.junit_out}", file=prose_stream)
    _record_sql_spend(args, executor)
    # Non-zero so a CI step fails when the answer key has defects.
    # non-zero on a defect is deliberate, so a CI step can guard on it. It also
    # breaks a plain `gate && next` chain, which is how a cold run met it, so
    # the caller can ask for the exit code without giving up the report
    if getattr(args, "exit_zero_on_defects", False):
        return 0
    return 0 if all(f.ok for f in findings) else 1


def _cmd_audit_golds(args: argparse.Namespace) -> int:
    """Does the answer key contradict what this warehouse's own queries agree
    on? Free: no model call, no warehouse query."""
    from ..conventions import (fiscal_columns_in, golds_asking_the_same_question,
                              golds_using_a_calendar_grain,
                              golds_using_half_a_formula, metric_formulas)
    _require_file(args.golds, "the gold set")
    _require_file(args.queries, "the query log")
    with open(args.golds, newline="") as handle:
        golds = [(r["id"], r.get("question", ""), r.get("gold_sql", ""))
                 for r in csv.DictReader(handle)]
    with open(args.queries, newline="") as handle:
        sqls = [r.get("sql") or "" for r in csv.DictReader(handle)]

    fiscal = fiscal_columns_in(sqls)
    formulas = metric_formulas(sqls, args.min_times)
    calendar = golds_using_a_calendar_grain(golds, fiscal)
    half = golds_using_half_a_formula(golds, formulas)
    duplicates = golds_asking_the_same_question(golds)

    print(f"{len(golds)} golds against {len(sqls)} statements of this "
          f"warehouse's own history")
    print(f"  fiscal grain columns it uses: {', '.join(sorted(fiscal)) or 'none'}")
    print(f"  metric conventions seen {args.min_times}+ times: {len(formulas)}")
    print("")

    flagged: set[str] = set()
    if calendar:
        print(f"{len(calendar)} gold(s) compute a time grain with a calendar "
              "function while this warehouse keeps a fiscal column for it:")
        for gid, grain, column in calendar:
            print(f"    {gid}   uses {grain}, the warehouse has {column}")
            flagged.add(gid)
        print("    An agent told to use the fiscal column will disagree with "
              "these keys BY FOLLOWING THE CONVENTION, and score wrong for it.")
    if half:
        print(f"\n{len(half)} gold(s) use one side of a formula this warehouse "
              "repeats:")
        for gid, column, formula, times in half:
            print(f"    {gid}   sums {column} alone; {times} query shapes "
                  f"compute {formula}")
            flagged.add(gid)
        print("    A gross figure where the business reports a net one.")
    if duplicates:
        print(f"\n{len(duplicates)} group(s) of golds asking the same question "
              "with different SQL:")
        for group in duplicates:
            print(f"    {', '.join(group)}")
            flagged.update(group[1:])
        print("    One question cannot have two right answers. Keep one.")
    if not flagged:
        print("nothing disagrees with a convention, and no question is asked twice.")
        print("  That is not proof the key is right. It is the absence of the "
              "three disagreements this can see.")
        return 0

    print(f"\n{len(flagged)} of {len(golds)} golds disagree with a convention "
          f"or repeat a question ({len(flagged) / len(golds):.0%}).")
    print("  This says they DISAGREE. It does not say which one is right, and "
          "it cannot: a pattern in the query log is evidence, not an "
          "authority.")
    print("  The case that decides it is the question's own wording. If most "
          "queries use a fiscal column and this question asks for a CALENDAR "
          "period, the key is right and this row is a false alarm. Read the "
          "question, then the SQL, before dropping a gold.")
    if args.out:
        with open(args.golds, newline="") as handle:
            rows = list(csv.DictReader(handle))
            columns = list(rows[0].keys()) if rows else []
        kept = [r for r in rows if r["id"] not in flagged]
        from ..csv_safe import csv_safe_row

        with open(args.out, "w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns)
            writer.writeheader()
            writer.writerows(
                csv_safe_row(r, skip_columns=("gold_sql", "pred_sql", "sql"))
                for r in kept
            )
        print(f"\nwrote {args.out}: {len(kept)} golds, {len(flagged)} left out")
        print("  Re-run `split` on this file: the halves change when the key does")
    return 0


def _cmd_arms(args: argparse.Namespace) -> int:
    from ..export import build_arms
    from ..runners.ca_api import build_inline_context

    spec = _spec_for(args)
    print(spec.summary())
    mapping = _room_mapping(args, spec)
    if mapping:
        from ..export import rename_tables
        spec = rename_tables(spec, mapping)
        print(f"  about {len(mapping)} evaluation view(s) instead of the "
              "production tables")
    control, treatment = build_arms(spec, args.tables, args.model)
    print()
    print(f"  control   {control.arm_id}  {control.label}")
    print(f"  treatment {treatment.arm_id}  {treatment.label}")
    if control.arm_id == treatment.arm_id:
        print("\n  the two arms are identical: there is nothing authored to measure.")
        return 1
    if args.out:
        out = pathlib.Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        for arm in (control, treatment):
            path = out / f"arm_{arm.arm_id}.json"
            path.write_text(json.dumps(build_inline_context(arm), indent=1))
            print(f"  wrote {path}")
    return 0


def _cmd_semantic(args: argparse.Namespace) -> int:
    if getattr(args, "dbt", None):
        from ..semantic import read_dbt
        model = read_dbt(args.dbt)
    elif getattr(args, "snowflake_semantic", None):
        from ..semantic import read_snowflake_semantic
        model = read_snowflake_semantic(args.snowflake_semantic)
    elif args.ossie:
        from ..ossie import read_ossie
        model = read_ossie(args.ossie, args.allow_untested_version)
    else:
        from ..semantic import read_lookml
        model = read_lookml(args.lookml)
    print(model.summary())
    if model.accepted_values:
        print(f"  {len(model.accepted_values)} column(s) carry accepted_values enum contracts")
    if model.verified_queries:
        print(f"  {len(model.verified_queries)} verified SQL query candidate(s) extracted")
    if model.stated_questions:
        print(f"  {len(model.stated_questions)} questions a person already wrote "
              "in the model; they carry no SQL, so they are candidates")
    if args.context_out:
        pathlib.Path(args.context_out).write_text(model.to_context())
        print(f"\n  wrote {args.context_out} — the with-context arm of an ablation")
    if args.candidates_out:
        from ..csv_safe import csv_safe_cell

        with open(args.candidates_out, "w", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["id", "question", "from_metric", "gold_sql"])
            idx = 0
            for question, sql in model.verified_queries:
                writer.writerow([f"v{idx:03d}", csv_safe_cell(question), "verified_query", sql])
                idx += 1
            for index, (question, metric) in enumerate(model.to_candidates()):
                writer.writerow([f"s{index:03d}", csv_safe_cell(question), csv_safe_cell(metric), ""])
        print(f"  wrote {args.candidates_out} — questions for a human to review")
    return 0


def _round_model_label(args: argparse.Namespace, runner=None) -> str:
    """Resolve the recorded model label for a `round` invocation.

    Avoids stamping Vertex CA API's `LATEST_GA_MODEL` alias onto offline CSV,
    echo, DuckDB/SQLite, or custom command runner manifests when no `ca-api`
    run took place and `--model` was not explicitly supplied.
    """
    if runner is not None:
        raw_runner = getattr(runner, "name", None)
    elif getattr(args, "predictions_control", None) or getattr(args, "predictions_treatment", None):
        raw_runner = "csv"
    else:
        raw_runner = getattr(args, "backend", None) or getattr(args, "runner", None) or "ca-api"
    runner_norm = str(raw_runner or "ca-api").strip().lower()

    explicit_model = getattr(args, "model", None)
    if explicit_model:
        if runner_norm == "gemini" and explicit_model == "LATEST_GA_MODEL":
            return "gemini-2.5-flash"
        return str(explicit_model)

    if runner_norm in ("ca-api", "ca_api"):
        return "LATEST_GA_MODEL"
    if runner_norm == "gemini":
        return "gemini-2.5-flash"
    if runner_norm in ("csv", "echo"):
        return "custom / offline predictions"
    return str(raw_runner or runner_norm)


def _record_round_workspace_artifacts(
    ws: pathlib.Path,
    args: argparse.Namespace,
    control,
    treatment,
    result,
    runner,
    golds: list,
) -> None:
    """Write standard workspace arms/, reports/, and runs/*/manifest.json from `round`.

    Makes `next`, `bundle`, `history`, `climb`, and `triage` read `round --workspace`
    outputs natively, identically to Track A (`generate` + `score` + `ablate`).
    """
    import io

    from ..ablate import ablate, pool
    from ..harness import QuestionResult, _report_from_results, save_report
    from ..io_atomic import atomic_write_text
    from ..round import REPEAT_MARKER
    from ..workspace import (
        SCHEMA_VERSION,
        arm_id as ws_arm_id,
        chmod_600,
        db_input_record,
        new_run_id,
        sha256_of_file,
        write_manifest,
    )

    runs_dir = ws / "runs"
    arms_dir = ws / "arms"
    reports_dir = ws / "reports"
    runs_dir.mkdir(parents=True, exist_ok=True)
    arms_dir.mkdir(parents=True, exist_ok=True)
    reports_dir.mkdir(parents=True, exist_ok=True)

    clock = dt.datetime.now(dt.timezone.utc)

    def _stamp() -> str:
        nonlocal clock
        clock = clock + dt.timedelta(milliseconds=15)
        return clock.isoformat(timespec="milliseconds")

    def _next_id(cmd: str) -> str:
        nonlocal clock
        clock = clock + dt.timedelta(milliseconds=15)
        return new_run_id(runs_dir, cmd, now=clock)

    def _write_csv(dest: pathlib.Path, fieldnames: list[str], rows_data: list[dict]) -> pathlib.Path:
        from ..csv_safe import csv_safe_row

        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        writer.writerows(
            csv_safe_row(r, skip_columns=("gold_sql", "pred_sql", "sql"))
            for r in rows_data
        )
        atomic_write_text(dest, buf.getvalue(), mode=0o600)
        return dest

    def _record_file(src: pathlib.Path, copy_dir: pathlib.Path | None) -> dict:
        rec = {
            "path": str(src),
            "sha256": sha256_of_file(src),
            "bytes": src.stat().st_size,
            "copy": None,
        }
        if copy_dir is not None:
            copy_dir.mkdir(parents=True, exist_ok=True)
            dst = copy_dir / src.name
            if dst.exists():
                dst = copy_dir / f"{src.stem}_{rec['sha256'][:6]}{src.suffix}"
            shutil.copyfile(src, dst)
            chmod_600(dst)
            rec["copy"] = str(dst.relative_to(copy_dir.parent))
        return rec

    by_id = {g.id: g for g in golds}
    curate_golds = [by_id[gid] for gid in result.curate_ids if gid in by_id]
    holdout_golds = [by_id[gid] for gid in result.holdout_ids if gid in by_id]

    curate_csv = arms_dir / "curate.csv"
    holdout_csv = arms_dir / "holdout.csv"
    curate_ids_txt = arms_dir / "curate_ids.txt"
    holdout_ids_txt = arms_dir / "holdout_ids.txt"
    _write_csv(
        curate_csv,
        ["id", "question", "gold_sql"],
        [{"id": g.id, "question": g.question, "gold_sql": g.gold_sql} for g in curate_golds],
    )
    _write_csv(
        holdout_csv,
        ["id", "question", "gold_sql"],
        [{"id": g.id, "question": g.question, "gold_sql": g.gold_sql} for g in holdout_golds],
    )
    atomic_write_text(
        curate_ids_txt,
        "".join(f"{gid}\n" for gid in result.curate_ids),
        mode=0o600,
    )
    atomic_write_text(
        holdout_ids_txt,
        "".join(f"{gid}\n" for gid in result.holdout_ids),
        mode=0o600,
    )

    # Record a split manifest if the workspace has none yet so rebuild_index
    # distinguishes holdout sets from curate sets accurately.
    has_split = False
    for mp in runs_dir.glob("*/manifest.json"):
        try:
            m = json.loads(mp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if m.get("command") == "split" and m.get("exit_code") == 0:
            has_split = True
            break
    if not has_split:
        s_id = _next_id("split")
        s_dir = runs_dir / s_id
        s_out = s_dir / "outputs"
        s_in = s_dir / "inputs"
        s_out.mkdir(parents=True, exist_ok=True)
        g_src = pathlib.Path(args.golds)
        g_rec = _record_file(g_src, s_in) if g_src.is_file() else {"path": str(args.golds), "sha256": None, "bytes": None, "copy": None}
        ts = _stamp()
        write_manifest(s_dir, {
            "schema_version": SCHEMA_VERSION,
            "run_id": s_id,
            "command": "split",
            "argv": ["split", "--golds", str(args.golds)],
            "cwd": os.getcwd(),
            "started_at": ts,
            "ended_at": ts,
            "duration_seconds": 0.0,
            "exit_code": 0,
            "options": {"holdout_fraction": args.holdout_share, "seed": args.seed},
            "inputs": {"golds": g_rec},
            "outputs": {
                "out_curate": [_record_file(curate_ids_txt, s_out)],
                "out_holdout": [_record_file(holdout_ids_txt, s_out)],
                "out_curate_csv": [_record_file(curate_csv, s_out)],
                "out_holdout_csv": [_record_file(holdout_csv, s_out)],
            },
        })

    # Render context rules file for treatment attribution & index tracking.
    ctx_parts: list[str] = []
    if getattr(args, "spec", None):
        spec_root = pathlib.Path(args.spec)
        domain = getattr(args, "domain", None)
        if domain:
            from ..lint import load_domain_rules
            for _rule_name, body in load_domain_rules(spec_root, domain=domain):
                txt = body.strip()
                if txt:
                    ctx_parts.append(txt)
        else:
            spec_rules_dir = spec_root / "rules"
            if spec_rules_dir.is_dir():
                for md in sorted(spec_rules_dir.glob("*.md")):
                    txt = md.read_text(encoding="utf-8").strip()
                    if txt:
                        ctx_parts.append(txt)
    if not ctx_parts and getattr(treatment, "system_instruction", ""):
        ctx_parts.append(treatment.system_instruction.strip())
    if not ctx_parts:
        from ..runners.prompt import render_arm_schema_and_context
        _, fallback_ctx = render_arm_schema_and_context(treatment)
        if fallback_ctx.strip():
            ctx_parts.append(fallback_ctx.strip())
    ctx_text = "\n\n".join(ctx_parts) if ctx_parts else f"# {treatment.label}\n"

    tag = result.treatment_arm_id[:8] or "round"
    ctx_file = arms_dir / f"round_{tag}_context.md"
    atomic_write_text(ctx_file, ctx_text + "\n", mode=0o600)
    ctx_sha = sha256_of_file(ctx_file)

    db_spec = str(getattr(args, "db", "") or "")
    db_rec = db_input_record(db_spec)

    runner_name = getattr(runner, "name", None) or getattr(args, "backend", None) or getattr(args, "runner", None) or "ca_api"
    runner_version = getattr(args, "runner_version", None)
    model_name = _round_model_label(args, runner)
    k_reps = max(1, int(getattr(args, "k", 1) or 1))

    report_map = {
        ("curate", "control"): result.curate_control_report,
        ("curate", "treatment"): result.treatment_report,
        ("holdout", "control"): result.holdout_control_report,
        ("holdout", "treatment"): result.holdout_treatment_report,
    }

    holdout_report_paths: dict[str, list[pathlib.Path]] = {"control": [], "treatment": []}

    for split_name, q_csv in (("curate", curate_csv), ("holdout", holdout_csv)):
        split_rows = [r for r in result.rows if r.get("split") == split_name]
        if not split_rows:
            continue
        for role, is_treatment in (("control", False), ("treatment", True)):
            arm_rows = [r for r in split_rows if r.get("arm") == role]
            if not arm_rows:
                continue
            eval_report = report_map.get((split_name, role))
            res_by_id = {res.id: res for res in eval_report.results} if eval_report else {}

            pred_files: list[pathlib.Path] = []
            rep_reports: list[tuple[pathlib.Path, pathlib.Path]] = []
            for rep_idx in range(k_reps):
                suffix = f"_rep{rep_idx + 1}" if k_reps > 1 else ""
                pred_path = arms_dir / f"round_{tag}_{split_name}_{role}{suffix}.csv"
                rep_report_path = reports_dir / f"round_{tag}_{split_name}_{role}{suffix}.json"
                rep_marker = f"{REPEAT_MARKER}{rep_idx}"

                csv_rows: list[dict] = []
                qresults: list[QuestionResult] = []
                for row in arm_rows:
                    sid = str(row.get("id") or "")
                    if not sid.endswith(rep_marker):
                        continue
                    base_id = sid[: -len(rep_marker)]
                    csv_rows.append({
                        "id": base_id,
                        "question": row.get("question") or "",
                        "gold_sql": row.get("gold_sql") or "",
                        "pred_sql": row.get("pred_sql") or "",
                        "error_class": row.get("error_class") or "",
                        "note": row.get("note") or "",
                    })
                    existing_qr = res_by_id.get(sid)
                    if existing_qr is not None:
                        qresults.append(dataclasses.replace(existing_qr, id=base_id))
                    elif row.get("verdict") is not None:
                        qresults.append(QuestionResult(
                            id=base_id,
                            question=row.get("question") or "",
                            verdict=str(row["verdict"]),
                            execution_correct=row.get("correct"),
                            adjusted_correct=row.get("correct"),
                            judged=False,
                            judge_verdict="",
                            detail=str(row.get("note") or ""),
                            answer=row.get("pred_sql") or "",
                        ))

                if not csv_rows:
                    continue
                _write_csv(
                    pred_path,
                    ["id", "question", "gold_sql", "pred_sql", "error_class", "note"],
                    csv_rows,
                )
                pred_files.append(pred_path)
                save_report(_report_from_results(qresults), rep_report_path)
                chmod_600(rep_report_path)
                rep_reports.append((pred_path, rep_report_path))
                if split_name == "holdout":
                    holdout_report_paths[role].append(rep_report_path)

            if not pred_files:
                continue

            g_id = _next_id("generate")
            g_dir = runs_dir / g_id
            g_in = g_dir / "inputs"
            g_out = g_dir / "outputs"
            g_ts = _stamp()
            arm_ctx_sha = ctx_sha if is_treatment else None
            resolved_arm_id = ws_arm_id(arm_ctx_sha, None, None, runner_version)
            arm_label = (pathlib.Path(args.spec).name if getattr(args, "spec", None) else treatment.label) if is_treatment else "no context"
            if runner_version:
                arm_label = f"{arm_label} ({runner_version})"
            gen_inputs: dict = {"questions": _record_file(q_csv, g_in)}
            if is_treatment:
                gen_inputs["context"] = _record_file(ctx_file, g_in)
            write_manifest(g_dir, {
                "schema_version": SCHEMA_VERSION,
                "run_id": g_id,
                "command": "generate",
                "argv": ["generate", "--questions", str(q_csv)],
                "cwd": os.getcwd(),
                "started_at": g_ts,
                "ended_at": g_ts,
                "duration_seconds": 0.0,
                "exit_code": 0,
                "options": {
                    "model": model_name,
                    "backend": runner_name,
                    "runner_version": runner_version,
                    "reps": len(pred_files),
                    "source_round": True,
                },
                "inputs": gen_inputs,
                "outputs": {"out": [_record_file(pf, g_out) for pf in pred_files]},
                "arm": {
                    "arm_id": resolved_arm_id,
                    "context_sha256": arm_ctx_sha,
                    "examples_sha256": None,
                    "retrieved_sha256": None,
                    "runner_version": runner_version,
                    "label": arm_label,
                },
            })

            for pf, rf in rep_reports:
                sc_id = _next_id("score")
                sc_dir = runs_dir / sc_id
                sc_in = sc_dir / "inputs"
                sc_out = sc_dir / "outputs"
                sc_ts = _stamp()
                write_manifest(sc_dir, {
                    "schema_version": SCHEMA_VERSION,
                    "run_id": sc_id,
                    "command": "score",
                    "argv": ["score", "--db", db_spec, "--predictions", str(pf)],
                    "cwd": os.getcwd(),
                    "started_at": sc_ts,
                    "ended_at": sc_ts,
                    "duration_seconds": 0.0,
                    "exit_code": 0,
                    "options": {"confidence": 0.95, "extra_columns": args.extra_columns},
                    "inputs": {
                        "db": db_rec,
                        "predictions": _record_file(pf, sc_in),
                    },
                    "outputs": {
                        "save_report": [_record_file(rf, sc_out)],
                    },
                })

    if holdout_report_paths["control"] and holdout_report_paths["treatment"]:
        base_loaded = [load_report(p) for p in holdout_report_paths["control"]]
        cand_loaded = [load_report(p) for p in holdout_report_paths["treatment"]]
        holdout_ablation = ablate(pool(base_loaded), pool(cand_loaded))
        if result.verdict.word == "INVALID" or any(not g.passed for g in (result.gates or [])):
            holdout_ablation = dataclasses.replace(
                holdout_ablation,
                gates=tuple(g.as_tuple() for g in (result.gates or [])),
            )
        ab_path = reports_dir / f"round_{tag}_holdout_ablate.json"
        atomic_write_text(ab_path, _to_json(holdout_ablation), mode=0o600)
        ab_id = _next_id("ablate")
        ab_dir = runs_dir / ab_id
        ab_in = ab_dir / "inputs"
        ab_out = ab_dir / "outputs"
        ab_ts = _stamp()
        write_manifest(ab_dir, {
            "schema_version": SCHEMA_VERSION,
            "run_id": ab_id,
            "command": "ablate",
            "argv": ["ablate"],
            "cwd": os.getcwd(),
            "started_at": ab_ts,
            "ended_at": ab_ts,
            "duration_seconds": 0.0,
            "exit_code": 0,
            "options": {"confidence": 0.95},
            "inputs": {
                "without_report": [_record_file(p, ab_in) for p in holdout_report_paths["control"]],
                "with_report": [_record_file(p, ab_in) for p in holdout_report_paths["treatment"]],
            },
            "outputs": {
                "save_report": [_record_file(ab_path, ab_out)],
            },
        })
    return ctx_sha


def _cmd_round(args: argparse.Namespace) -> int:
    from ..export import build_arms
    from ..power import DEFAULT_TARGET_POINTS
    from ..round import Gold, free_gates, run

    # Validate project config and merge policy upfront before any paid calls.
    from ..attest import validate_policy_config
    from ..config import discover_config_search_dirs, load_project_config

    cfg_search_dirs = discover_config_search_dirs(
        workspace=getattr(args, "workspace", None),
        spec=getattr(args, "spec", None),
    )
    try:
        proj_cfg = load_project_config(search_dirs=cfg_search_dirs or None)
    except ValueError as exc:
        print(f"invalid contextlift.yaml: {exc}", file=sys.stderr)
        return 2
    policy_cfg = proj_cfg.get("policy") if isinstance(proj_cfg, dict) else None
    if policy_cfg is not None:
        try:
            validate_policy_config(policy_cfg)
        except ValueError as exc:
            print(f"invalid merge policy in contextlift.yaml: {exc}", file=sys.stderr)
            return 2

    if not getattr(args, "db", None):
        print("round needs --db (SQLite, DuckDB, bq://, postgresql://, snowflake://, or databricks://)", file=sys.stderr)
        return 2
    try:
        parse_db_spec(args.db)
    except ValueError as exc:
        from ..workspace import redact_uri_secrets
        print(f"invalid --db: {redact_uri_secrets(str(exc))}", file=sys.stderr)
        return 2

    # Project access is an intent guard, so it is set before any gate or
    # executor is constructed. An API key must not change this decision.
    if args.data_projects:
        from ..gate import set_data_projects
        set_data_projects(args.data_projects.split(","))

    _require_file(args.golds, "the gold set CSV (--golds)")
    with open(args.golds, newline="", encoding="utf-8") as _gold_handle:
        _gold_rows = list(csv.DictReader(_gold_handle))
    golds = [Gold(row["id"], row["question"], row["gold_sql"])
             for row in _gold_rows]
    trap_set_golds = sum(
        1 for row in _gold_rows
        if str(row.get("source") or "").strip().lower().startswith("xray-fork")
    )
    if not golds:
        print(f"{args.golds} has no rows")
        return 2
    # Read before anything is priced or asked, so a wrong file costs nothing.
    control_before = _load_canary_baseline(getattr(args, "canary_baseline", None))

    spec = _spec_for(args)
    print(spec.summary())
    # The served spec already names the room's views: its tables come from
    # the entries the bundles were read from. Mapping it again would send a
    # view through view_name a second time and produce a table nobody has.
    # So the mapping is built from whichever spec still names the business's
    # own tables, and applied only to that one.
    if not getattr(args, "served", False):
        mapping = _room_mapping(args, spec)
        if mapping:
            from ..export import rename_tables
            spec = rename_tables(spec, mapping)
            print(f"  about {len(mapping)} evaluation view(s) instead of the "
                  "production tables")
    else:
        mapping = {}
    arm_model = _round_model_label(args)
    if args.served and args.spec:
        # Arm 1 against Arm 1s: the SAME content, delivered two ways. The
        # ordinary control is Arm 0d, which would measure the served bundle
        # against bare and answer a question nobody asked. Here the control
        # is the spec delivered in the structured Context fields and the
        # treatment is the same spec after a round trip through the catalog,
        # so the only difference is the delivery and the difference is the
        # catalog's own contribution.
        from ..export import read_spec as _read_spec
        direct = _read_spec(args.spec)
        room = _room_mapping(args, direct)
        if room:
            from ..export import rename_tables as _rename
            direct = _rename(direct, room)
            print(f"  the direct arm is about {len(room)} evaluation view(s)")
        control = build_arms(direct, args.tables, arm_model)[1]
        control.label = "1 authored, delivered directly"
        treatment = build_arms(spec, args.tables, arm_model)[1]
        treatment.label = "1s served by the catalog"
        print("\n  measuring the catalog's own contribution: the same content "
              "in the structured fields, against the same content after a "
              "round trip through Knowledge Catalog")
    else:
        control, treatment = build_arms(spec, args.tables, arm_model)
    if control.arm_id == treatment.arm_id:
        print("\nthe two arms are identical: there is nothing authored to measure")
        return 2
    # A dropped table ends the whole round, so it is found before the first
    # paid call. One 404 in one gold stopped 136 calls on a customer estate:
    # the API answers the entire request with "404 Not found: Table ...", so
    # no question is answered at all. A warehouse always carries dead tables
    # in its query history and a log-mined set will always name some. Free:
    # `SELECT 1 FROM t WHERE FALSE` dry-run reads nothing.
    if args.db and is_bigquery(args.db):
        from ..runners import tables_that_are_gone, without_tables
        gone = tables_that_are_gone(sorted(set(control.tables) | set(treatment.tables)),
                                    _executor_for(args, None))
        if gone:
            print(f"\n  {len(gone)} table(s) named by the arms no longer exist and are "
                  "dropped from both:")
            for table in gone:
                print(f"    {table}")
            print("    The agent answers the whole request with a 404 when one table is "
                  "missing, so one dead table would end the round before its first answer. "
                  "Golds that need these tables will score wrong in BOTH arms, which is "
                  "fair but wastes the question: re-run gate to drop them.")
            control, treatment = without_tables(control, gone), without_tables(treatment, gone)
        if not treatment.tables:
            print("\n  every table the arms name is gone: there is nothing to ask about")
            return 2

    print(f"\n  control   {control.arm_id}  {control.label}"
          f"\n  treatment {treatment.arm_id}  {treatment.label}")

    # The free checks first, and printed, because a round that was going to be
    # INVALID should cost nothing. Split before checking: the leak gates defend
    # the held-out questions, and handing them every gold makes the tool refuse
    # a worked example built from a working question, which is the whole point
    # of curating one.
    # `split` writes two id files beside the gold set for a person to use,
    # and a round that ignores them and makes its own split is how a worked
    # example built from a "working" question turns out to be a reserved
    # answer. Found the hard way: `split` wrote 19 working and 20 reserved,
    # the round's own split of the same golds gave 21 and 18, and nine golds
    # treated as working were reserved here.
    #
    # So the files are looked for beside --golds and used when they are
    # there. Nothing to remember, and --curate-ids / --holdout-ids override.
    chosen_split = _split_from_files(args)
    if chosen_split is not None:
        _curate_ids, holdout_ids = chosen_split
    else:
        from ..leakage import split_golds
        # The same arguments the round will use. The dry run exists to show
        # the gates BEFORE anything is paid for, and a dry run that splits
        # differently checks the wrong questions -- it reported 30 held out
        # where the round would hold out 104.
        _curate_ids, holdout_ids = split_golds(
            [g.id for g in golds], args.holdout_share, args.seed,
            external_context=getattr(args, "external_context", ""))
    held_out = [g for g in golds if g.id in set(holdout_ids)]
    gates = free_gates(golds, treatment, allow_sql=args.allow_sql,
                       protect=held_out)

    # The catalog mines joins from query history with no scan, and the gold
    # gate's own statements are query history. Only checkable when there is a
    # catalog to read; in file mode the arm carries no catalog joins at all,
    # so there is nothing to check rather than a check being skipped.
    if getattr(args, "catalog", False) or getattr(args, "eval_room", None):
        from ..gates import join_links
        try:
            store = _catalog_store(args)
            links = []
            for table in (args.tables or spec.tables):
                entry = store.resolve(table)
                if entry:
                    links += store.entry_links(entry)
            gates.append(join_links(links, _golds_ran_at(args.golds)))
        except SystemExit:
            raise
        except Exception as unreadable:  # noqa: BLE001 - reported, never silent
            from ..gates import Gate
            gates.append(Gate(
                "join links", True,
                f"could not be read ({type(unreadable).__name__}), so a mined "
                "join cannot be ruled out. Printed rather than passed quietly"))
    from ..gates import summary as gate_summary
    # The free linter, fail closed: a context with a defect somebody could
    # have seen is refused here, before a single paid call, unless a person
    # waives it with --allow-lint-refusals (recorded in the run manifest and
    # the round's --out file). It reads the spec as authored, before any
    # evaluation-room renaming; a context served by the catalog is prose,
    # not a spec repo, so there is nothing for it to read.
    lint_report = None
    allow_lint = bool(getattr(args, "allow_lint_refusals", False))
    if args.spec and not getattr(args, "served", False) and not getattr(args, "catalog", False):
        from ..lint import lint as _lint, lint_with_db as _lint_with_db
        from ..round import lint_gate
        authored = _spec_for(args)
        # Sealed-holdout firewall: never pass reserved holdout gold SQL into
        # lint coverage checks, so holdout queries never enter pre-round
        # diagnostics.
        holdout_id_set = set(holdout_ids)
        curate_gold_sql = [g.gold_sql for g in golds if g.id not in holdout_id_set]
        if getattr(args, "db", None):
            try:
                lint_report = _lint_with_db(
                    authored,
                    gold_sql=curate_gold_sql,
                    db=args.db,
                    db_role=getattr(args, "db_role", None),
                )
            except (OSError, ValueError, RuntimeError, ModuleNotFoundError):
                lint_report = _lint(authored, curate_gold_sql)
                lint_report.skipped.append(
                    "invalid enum literal: database could not be reached for pre-round check"
                )
        else:
            lint_report = _lint(authored, curate_gold_sql)
        gates.append(lint_gate(lint_report, allow=allow_lint))
        if lint_report.refusals:
            print("")
            print(lint_report.summary())
    print("")
    print(gate_summary(gates))
    if any(not g.passed for g in gates):
        failed_gate = next(g for g in gates if not g.passed)
        if getattr(args, "json", False):
            args._json_extra = {
                "verdict": {
                    "word": "INVALID",
                    "reason": f"the {failed_gate.name} gate failed: {failed_gate.detail}",
                    "p_value": None,
                    "lift_points": None,
                    "ci_low_points": None,
                    "ci_high_points": None,
                    "safety": None,
                    "fixed": 0,
                    "broke": 0,
                    "broke_ids": [],
                    "n_curate": len(golds) - len(holdout_ids),
                    "n_holdout": len(holdout_ids),
                    "replayed_csv": bool(args.predictions_control and args.predictions_treatment),
                    "trap_set_golds": trap_set_golds,
                    "control_arm_id": control.arm_id,
                    "treatment_arm_id": treatment.arm_id,
                }
            }
        return 2

    replayed_csv = False
    if args.predictions_control or args.predictions_treatment:
        # Predictions somebody else's agent produced. Everything after this is
        # the same round: the same gates, the same sealed split, the same
        # paired test and the same verdict word. The guards are the product,
        # and they must not depend on who produced the SQL.
        if not (args.predictions_control and args.predictions_treatment):
            print("a paired lift needs BOTH --predictions-control and "
                  "--predictions-treatment. One file alone is a score, not a "
                  "comparison, and this command exists to compare")
            return 2
        from ..runners.csv_files import CsvRunner
        runner = CsvRunner.from_files(args.predictions_control,
                                      args.predictions_treatment)
        print("")
        print(runner.coverage([g.id for g in golds]))
        runner_kind = "csv"
        replayed_csv = True
    else:
        runner = _make_runner(args, "the round's chat calls")
        runner_kind = (
            (getattr(args, "backend", None) or getattr(args, "runner", None) or "ca-api")
            .strip()
            .lower()
        )
    sheet = runner.cost_sheet(n_questions=len(golds), n_arms=2, k=args.k)
    print("")
    print(sheet.line())
    if args.dry_run:
        print("\n--dry-run: nothing was asked and nothing was billed")
        return 0

    # Only the CA API runner requires a billing project; command, echo,
    # CSV, and custom runners supply or bill their own calls.
    if runner_kind in ("ca-api", "ca_api") and getattr(runner, "name", "ca_api") != "csv":
        if not args.project:
            print("round needs --project: the chat calls are billed to it")
            return 2
        from ..backends import refuse_forbidden_project
        refuse_forbidden_project(args.project, "the round's chat calls")

    offline_csv = (
        (getattr(runner, "name", None) in ("csv", "echo") or runner_kind in ("csv", "echo"))
        and not is_bigquery(args.db)
    )
    budget_stop = _check_sheet_budget(args, sheet, "round", is_offline=offline_csv)
    if budget_stop is not None:
        return budget_stop

    decision = confirm_paid(
        "",
        budget=args.budget,
        yes=args.yes,
        argv=_cli_argv(args),
        estimated_usd=0.0 if offline_csv else sheet.usd_estimate,
        offline_replay=offline_csv,
    )
    _record_confirmation(args, decision)
    print(decision.reason)
    if not decision.allowed:
        return 2

    # Resolve the split BEFORE reading the holdout ledger so default splits
    # never fall through with reserved_ids == [].
    if chosen_split is None:
        from ..leakage import split_golds
        chosen_split = split_golds(
            [g.id for g in golds],
            args.holdout_share,
            args.seed,
            external_context=args.external_context,
        )

    # How many times these reserved questions have been scored BEFORE this
    # round. The gate that uses it took a number nothing ever supplied, so it
    # saw 1 on every round and never fired. Reads the ledger before the round
    # and records this round's read ONLY once holdout predictions are scored.
    from ..ledger import record_reads
    reserved_ids = list(chosen_split[1]) if chosen_split else []
    h_stop, ledger_path, holdout_ledger, reads_before, force_holdout = _holdout_gate(
        args, "round", reserved_ids,
    )
    if h_stop is not None:
        return h_stop

    # One throttled line per arm, not one line per call. A round is 400 calls
    # and three hours on a real estate, and a line each buried the verdict
    # under 400 lines of "[control] asked 1/400 m001_ddabe452". The arm is in
    # the stage name because a round walks control then treatment, twice, and
    # which of the four you are in is the thing you want to know.
    from ..progress import Heartbeat, Progress
    seen: dict[str, dict] = {}
    beating: dict[str, object] = {}

    # What a heartbeat adds about the round's own calls. The runner counts
    # its retries; `0 retries` is printed too, because "this is slow" and
    # "this is being retried" are different problems and nothing on screen
    # could tell them apart.
    def call_note() -> str:
        tried = getattr(runner, "retries", 0)
        return f"{tried} call retr{'y' if tried == 1 else 'ies'}"

    def progress(arm_label, index, total, scored_id, reused):
        if arm_label == "resume":
            print(f"  resuming: {scored_id}", flush=True)
            return
        stage = f"round/{arm_label}"[:8]
        state = seen.get(stage)
        if state is None or state["total"] != total:
            state = seen[stage] = {"total": total, "asked": 0, "cached": 0,
                                   "p": Progress(stage, total)}
            # One heartbeat per arm, and the previous arm's is stopped: the
            # round walks four arms and only one of them is running.
            for old_beat in beating.values():
                old_beat.stop()
            beating.clear()
            beating[stage] = Heartbeat(
                state["p"], say=lambda text: print(text, flush=True),
                extra=call_note).start()
        beat = beating.get(stage)
        if beat is not None:
            beat.now_on(index, total)
        state["cached" if reused else "asked"] += 1
        counts = {"asked": state["asked"], "from disk": state["cached"]}
        text = (state["p"].done(index, counts=counts) if index >= total
                else state["p"].tick(index, counts=counts))
        if text:
            print(text, flush=True)
        if index >= total and beat is not None:
            beat.stop()

    gold_cache_path = args.gold_cache
    if gold_cache_path is None and getattr(args, "workspace", None):
        gold_cache_path = str(pathlib.Path(args.workspace) / "cache" / "golds.json")
    gold_cache, save_gold_cache = _open_gold_cache(
        gold_cache_path,
        args.db,
        hash_only=bool(getattr(args, "hash_only_cache", False)),
        json_mode=bool(getattr(args, "json", False)),
    )
    per_call_usd = (
        getattr(args, "usd_per_call", None)
        or (sheet.usd_estimate / sheet.calls
            if sheet.usd_estimate is not None and sheet.calls else None)
    )
    scored_holdout_ids: list[str] = []
    ledger_recorded = False

    def _on_holdout_scored(scored_ids: list[str]) -> None:
        nonlocal ledger_recorded
        scored_holdout_ids.extend(scored_ids)
        if ledger_path is not None and scored_ids and not ledger_recorded:
            record_reads(ledger_path, scored_ids, holdout_ledger, scored=True)
            ledger_recorded = True

    from ..round import BudgetExceeded
    explicit_keys = getattr(args, "_explicit_keys", set()) or set()
    if args.target_lift is not None and ("target_lift" in explicit_keys or args.target is None):
        effective_target_lift = args.target_lift
    elif args.target is not None:
        effective_target_lift = args.target
    else:
        effective_target_lift = DEFAULT_TARGET_POINTS
    effective_target_pp = (
        args.target
        if args.target is not None
        else (args.target_lift if args.target_lift is not None else 10.0)
    )
    round_executor = _executor_for(args, args.row_cap or None)
    try:
        result = run(golds, control, treatment, runner.answer,
                     round_executor, k=args.k,
                     holdout_reads_so_far=reads_before,
                     holdout_fraction=args.holdout_share, seed=args.seed,
                     target_pp=effective_target_pp, allow_sql=args.allow_sql,
                     progress=progress, checkpoint=args.checkpoint,
                     split=chosen_split,
                     extra_columns=args.extra_columns,
                     external_context=args.external_context,
                     gold_cache=gold_cache,
                     target_lift=effective_target_lift,
                     force_holdout=force_holdout,
                     budget_usd=(None if offline_csv else args.budget),
                     usd_per_call=(None if offline_csv else per_call_usd),
                     on_holdout_scored=_on_holdout_scored,
                     control_before=control_before,
                     allow_answer_key=bool(getattr(args, "positive_control", False)),
                     lint_report=lint_report,
                     allow_lint_refusals=allow_lint,
                     holdout_tracked=bool(ledger_path is not None),
                     replayed_csv=replayed_csv,
                     trap_set_golds=trap_set_golds)
    except BudgetExceeded as exc:
        print(f"round stopped: {exc}")
        return 2
    finally:
        # Scoring happens after the last answer and takes minutes of its own.
        # A heartbeat still ticking there would say "still on 18/18", which
        # is true and useless.
        for beat in beating.values():
            beat.stop()
        # Record ONLY when holdout predictions were actually scored; a 0-call
        # pre-flight refusal or INVALID gate failure never burns the ledger.
        if ledger_path is not None and scored_holdout_ids and not ledger_recorded:
            record_reads(ledger_path, scored_holdout_ids, holdout_ledger, scored=True)
            ledger_recorded = True
        # In the `finally`, not after it. A round already crashed once on its
        # final CSV write, after 74 minutes of paid calls, and only
        # --checkpoint saved the answers. The gold cache is worth about $4 a
        # run by `_open_gold_cache`'s own measurement, so losing it to an
        # exception costs more than the model spend it exists to protect.
        save_gold_cache()
        close_exec = getattr(round_executor, "close", None)
        if callable(close_exec):
            try:
                close_exec()
            except Exception:  # noqa: BLE001
                pass
    gold_error_ids = sorted({
        str(r.id).split("#")[0]
        for rep in (
            result.curate_control_report,
            result.treatment_report,
            result.holdout_control_report,
            result.holdout_treatment_report,
        )
        if rep is not None
        for r in rep.results
        if r.verdict in ("GOLD_ERROR", "ROW_CAP_HIT")
    })
    round_telemetry = {
        **(getattr(args, "telemetry", None) or {}),
        "verdict": result.verdict.word,
        "reason": result.verdict.reason,
        "gates": [
            {"name": g.name, "passed": bool(g.passed), "detail": g.detail}
            for g in (result.gates or [])
        ],
        "n_golds": len(golds),
        "n_curate": len(result.curate_ids),
        "n_holdout": len(result.holdout_ids),
        "gold_errors": len(gold_error_ids),
        "gold_error_ids": gold_error_ids,
        "control_arm_id": result.control_arm_id,
        "treatment_arm_id": result.treatment_arm_id,
    }
    if result.lint_refusals:
        # Into the run manifest, merged with whatever else the run recorded:
        # the waiver is part of what this run was.
        round_telemetry["allow_lint_refusals"] = result.allow_lint_refusals
        round_telemetry["lint_refusals"] = result.lint_refusals
    args.telemetry = round_telemetry
    if args.save_report and result.treatment_report is not None:
        save_report(result.treatment_report, args.save_report)
        print(f"report -> {args.save_report}")
    # A runner that makes no call has no retries. Asked for rather than
    # required on the protocol, because making every runner carry a field it
    # can never use is how a protocol grows fields nobody implements.
    retries = getattr(runner, "retries", 0)
    if retries:
        print(f"\n  {retries} call(s) had to be asked again after a "
              "transient failure")
    missing = getattr(runner, "missing", None)
    if missing:
        for arm_label, ids in sorted(missing.items()):
            unique = sorted(set(ids))
            print(f"\n  {arm_label}: {len(unique)} question(s) had no row in "
                  f"the predictions file and were not scored ({', '.join(unique[:5])}"
                  f"{'...' if len(unique) > 5 else ''}). A missing row is an "
                  "unanswered question, not a wrong one")

    # The query bill, read BEFORE the report prints, so the cost line sits
    # beside the verdict and the safety word rather than after them. A
    # metadata read: no gold SQL runs and no table is scanned, so recovering
    # what a round already spent costs nothing.
    #
    # The `spent:` lines above count MODEL calls and cannot count this. The
    # SQL the agent wrote does not exist until the run does and is billed to
    # the warehouse, which is how per-command totals reached about $74 while
    # the ledger held $149.61. Both lines print; neither is the whole bill.
    if getattr(args, "cost", False) and getattr(args, "project", None):
        from ..cost import ledger_bytes, per_arm, usd_for_bytes
        job_ids = [str(row.get("job_id") or "") for row in result.rows
                   if str(row.get("job_id") or "").strip()]
        billed = ledger_bytes(args.project, job_ids)
        result.cost = per_arm(result.rows, billed)
        # Onto the rows too, so a committed run carries its own cost and
        # nobody has to re-read a ledger that ages out after 180 days.
        for row in result.rows:
            job = str(row.get("job_id") or "").strip()
            if job in billed:
                row["bytes_billed"] = billed[job]
                row["query_cost_usd"] = round(usd_for_bytes(billed[job]), 6)

    print("")
    for line in result.lines():
        print(line)
    if result.checks:
        # Passed or failed, because "0 of 36 predictions match the gold
        # statement" is evidence and silence is not.
        print("")
        print("checks on what the arms returned:")
        for check in result.checks:
            print(f"  {check.line()}")
    if args.run_out:
        out = pathlib.Path(args.run_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        with open(out, "w", newline="", encoding="utf-8") as handle:
            # Built from the rows rather than typed out. A hand-written
            # list silently drifts from what `_run_rows` produces: adding
            # `error_class` for D67 crashed a 74-minute paid round at the
            # write, AFTER every answer was paid for, with
            # "dict contains fields not in fieldnames: 'error_class'". The
            # answers survived only because --checkpoint was passed. The
            # first keys are ordered for a person reading the file in a
            # spreadsheet; anything new lands after them instead of
            # raising.
            leading = ["id", "split", "arm", "arm_id", "question", "gold_sql",
                       "pred_sql", "verdict", "correct", "error_class",
                       "citations", "matched_example", "job_id",
                       "bytes_billed", "query_cost_usd",
                       "thought_chars", "retries"]
            seen = {key for row in result.rows for key in row}
            fields = ([k for k in leading if k in seen]
                      + sorted(seen - set(leading)))
            from ..csv_safe import csv_safe_row

            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerows(
                csv_safe_row(row, skip_columns=("gold_sql", "pred_sql"))
                for row in result.rows
            )
        print(f"  wrote {out} ({len(result.rows)} scored rows)")
    round_out_payload: dict | None = None
    if args.out:
        holdout_ci = (
            result.holdout.lift_interval()
            if result.holdout is not None and result.holdout.n_defended > 0
            else None
        )
        if result.holdout is None:
            holdout_fixed_ids: list[str] = []
            holdout_broke_ids: list[str] = []
        elif result.holdout.per_question:
            holdout_fixed_ids = [
                str(e["id"]) for e in result.holdout.per_question if e.get("status") == "fixed"
            ]
            holdout_broke_ids = [
                str(e["id"]) for e in result.holdout.per_question if e.get("status") == "broke"
            ]
        else:
            holdout_fixed_ids = list(result.holdout.fixed_ids)
            holdout_broke_ids = list(result.holdout.broke_ids)

        def _split_rates(ablation) -> dict | None:
            if ablation is None:
                return None
            return {
                "control_rate": ablation.without_context.point,
                "treatment_rate": ablation.with_context.point,
                "lift_pp": ablation.lift * 100,
                "n_scored": ablation.n_questions or ablation.n_paired,
                "without_correct": ablation.without_context.k,
                "with_correct": ablation.with_context.k,
            }

        round_pareto = (
            (result.holdout.pareto if result.holdout is not None else None)
            or (result.curate.pareto if result.curate is not None else None)
        )
        round_out_payload = {
            "round": {
                "verdict": result.verdict.word,
                "reason": result.verdict.reason,
                "without_rate": (None if result.holdout is None
                                 else result.holdout.without_context.point),
                "with_rate": (None if result.holdout is None
                              else result.holdout.with_context.point),
                "lift_pp": None if result.holdout is None else result.holdout.lift * 100,
                "ci_low_pp": None if holdout_ci is None else holdout_ci[0] * 100,
                "ci_high_pp": None if holdout_ci is None else holdout_ci[1] * 100,
                "p_value": result.verdict.p_value,
                "fixed_ids": holdout_fixed_ids,
                "broke_ids": holdout_broke_ids,
                "n_curate": len(result.curate_ids),
                "n_holdout": len(result.holdout_ids),
                # How many answers each set could actually be compared on,
                # and how many were stored-example lookups. A lift beside a
                # count of what was ASKED reads as that lift's sample size,
                # and on 2026-09-10 the two differed by a factor of 23.
                "n_scored_curate": (None if result.curate is None else
                                    result.curate.n_questions or result.curate.n_paired),
                "n_scored_holdout": (None if result.holdout is None else
                                     result.holdout.n_questions or result.holdout.n_paired),
                "holdout": _split_rates(result.holdout),
                "curate": _split_rates(result.curate),
                "pareto": round_pareto,
                "lookups_curate": len(result.lookups.get("curate") or []),
                "lookups_holdout": len(result.lookups.get("holdout") or []),
                "k_repeats": result.k_repeats,
                # The real count, or null when no ledger was given. Null is
                # "not tracked"; the literal 1 that used to sit here was a
                # made-up number that made a re-read look like a first read.
                "holdout_reads": (None if not args.holdout_ledger and ledger_path is None
                                  else (reads_before + 1 if scored_holdout_ids else reads_before)),
                # The working-set lift minus the held-out one, with the
                # interval of the difference. The one number that names a fit
                # to the questions the context was written from.
                "gap_pp": None if result.gap() is None else result.gap()[0],
                "gap_ci_low_pp": None if result.gap() is None else result.gap()[1],
                "gap_ci_high_pp": None if result.gap() is None else result.gap()[2],
                "resolution": result.verdict.resolution,
                "questions_needed": result.verdict.questions_needed,
                "target_pp": effective_target_pp,
                "model_alias": _round_model_label(args, runner),
                "arm_control_hash": result.control_arm_id,
                "arm_treatment_hash": result.treatment_arm_id,
                # The control arm's question-level rate, with a fingerprint
                # of the questions behind it. The next round's
                # --canary-baseline reads this to see whether the model moved.
                "control_rate": (None if result.control_rate is None
                                 else result.control_rate.as_dict()),
                # The lint refusals the round ran with, and whether a person
                # waived them. A number measured on a context that failed its
                # own checks says so in the file that carries it.
                "lint": {"allow_lint_refusals": result.allow_lint_refusals,
                         "refusals": result.lint_refusals},
                "replayed_csv": result.replayed_csv,
                "trap_set_golds": result.trap_set_golds,
            },
            "pareto": round_pareto,
            "gates": [list(g.as_tuple()) for g in result.gates],
        }
    if getattr(args, "workspace", None) and (result.curate is not None or result.holdout is not None):
        recorded_ctx_sha = _record_round_workspace_artifacts(
            pathlib.Path(args.workspace),
            args,
            control,
            treatment,
            result,
            runner,
            golds,
        )
        if recorded_ctx_sha:
            args.telemetry = {
                **(getattr(args, "telemetry", None) or {}),
                "context_sha256": recorded_ctx_sha,
            }

    # Emit signed/hash-chained attestation.json, evaluate declarative merge
    # policy from contextlift.yaml (fail-closed; never swallowed), and emit
    # optional OTLP JSON export (isolated best-effort telemetry).
    policy_failed = False
    pol: dict | None = None
    from ..attest import build_attestation, build_otel_export, write_attestation
    from ..ablate import safety as compute_safety
    from ..io_atomic import atomic_write_json

    att_out = getattr(args, "attestation_out", None)
    otel_out = getattr(args, "otel_out", None)
    ws_att = (
        pathlib.Path(args.workspace) / "attestation.json"
        if getattr(args, "workspace", None)
        else None
    )
    should_emit_att = bool(att_out or ws_att or otel_out or policy_cfg)
    if should_emit_att:
        prev_sha = None
        if ws_att is not None and ws_att.is_file():
            try:
                prev_sha = json.loads(ws_att.read_text(encoding="utf-8")).get("content_sha256")
            except (OSError, ValueError):
                prev_sha = None
        primary_ab = result.holdout if result.holdout is not None else result.curate
        h_safety = (
            compute_safety(primary_ab, half="reserved" if result.holdout is not None else "working")
            if primary_ab is not None
            else None
        )
        h_ci = (
            primary_ab.lift_interval()
            if primary_ab is not None and primary_ab.n_defended > 0
            else None
        )
        leak_gate_ok = all(g.passed for g in result.gates if g.name == "leak")
        primary_pareto = getattr(primary_ab, "pareto", None) if primary_ab is not None else None
        cost_delta_usd = (
            primary_pareto.get("cost_delta_usd")
            if isinstance(primary_pareto, dict)
            else None
        )
        latency_delta_ms = (
            primary_pareto.get("latency_delta_ms")
            if isinstance(primary_pareto, dict)
            else None
        )
        att_doc = build_attestation(
            verdict=result.verdict.word,
            safety=h_safety.word if h_safety is not None else "UNKNOWN",
            control_arm_id=result.control_arm_id,
            treatment_arm_id=result.treatment_arm_id,
            holdout_n=(
                (result.holdout.n_questions or result.holdout.n_paired)
                if result.holdout is not None
                else 0
            ),
            working_n=(
                (result.curate.n_questions or result.curate.n_paired)
                if result.curate is not None
                else 0
            ),
            holdout_reads=(
                (reads_before + 1)
                if result.holdout_scored_ids
                else (reads_before if result.holdout is not None else 0)
            ),
            holdout_forced=bool(force_holdout),
            lift_points=(primary_ab.lift * 100.0) if primary_ab is not None else None,
            lift_ci_points=(
                [h_ci[0] * 100.0, h_ci[1] * 100.0] if h_ci is not None else None
            ),
            mcnemar_p=result.verdict.p_value,
            fixed=h_safety.fixed if h_safety is not None else 0,
            broke=h_safety.broke if h_safety is not None else 0,
            gate_defects=len(gold_error_ids),
            leak_clean=leak_gate_ok,
            lint_clean=not result.lint_refusals,
            k_reps=result.k_repeats,
            cost_delta_usd=cost_delta_usd,
            latency_delta_ms=latency_delta_ms,
            spec_path=getattr(args, "spec", None),
            golds_path=getattr(args, "golds", None),
            holdout_ids=result.holdout_ids,
            runner_id=str(getattr(runner, "name", "") or ""),
            model_id=_round_model_label(args, runner),
            db_spec=getattr(args, "db", None),
            warehouse_dialect=(parse_db_spec(args.db).kind if getattr(args, "db", None) else ""),
            db_role=getattr(args, "db_role", None),
            db_role_enforced=bool(getattr(round_executor, "db_role_enforced", False)),
            policy=policy_cfg,
            prev_attestation_sha256=prev_sha,
            sign_key=getattr(args, "sign_key", None),
        )
        if ws_att is not None:
            write_attestation(att_doc, ws_att)
        if att_out:
            write_attestation(att_doc, att_out)
            print(f"  attestation -> {att_out} (sha256={att_doc['content_sha256'][:12]})")
        if not att_doc.get("signature") and (att_out or ws_att is not None):
            print(
                "  UNSIGNED: set CONTEXTLIFT_SIGN_KEY before round so serve-mcp/compile can certify",
                file=sys.stderr,
            )
        if otel_out:
            try:
                atomic_write_json(otel_out, build_otel_export(att_doc), indent=2)
                print(f"  otel export -> {otel_out}")
            except Exception as exc:  # noqa: BLE001 - optional telemetry export only
                print(f"  warning: otel export failed: {exc}", file=sys.stderr)
        pol = att_doc.get("policy") or {}
        if pol.get("enforced") and not pol.get("passed"):
            policy_failed = True
            print("\nmerge policy FAILED:")
            for v in pol.get("violations") or []:
                print(f"  - {v}")

    if args.out and round_out_payload is not None:
        if isinstance(pol, dict) and pol.get("enforced"):
            round_out_payload["policy"] = pol
        atomic_write_json(args.out, round_out_payload, indent=1)
        print(f"\n  wrote {args.out}")

    if getattr(args, "junit_out", None):
        from ..ci_formats import round_to_junit_xml, write_junit_xml
        write_junit_xml(args.junit_out, round_to_junit_xml(result, policy=pol))
        print(f"  junit xml -> {args.junit_out}")

    if getattr(args, "json", False):
        h_ci_extra = (
            result.holdout.lift_interval()
            if result.holdout is not None and result.holdout.n_defended > 0
            else None
        )
        s_extra = result.safety
        args._json_extra = {
            "verdict": {
                "word": result.verdict.word,
                "reason": result.verdict.reason,
                "p_value": result.verdict.p_value,
                "lift_points": (
                    round(result.holdout.lift * 100.0, 4)
                    if result.holdout is not None else None
                ),
                "ci_low_points": (
                    round(h_ci_extra[0] * 100.0, 4)
                    if h_ci_extra is not None else None
                ),
                "ci_high_points": (
                    round(h_ci_extra[1] * 100.0, 4)
                    if h_ci_extra is not None else None
                ),
                "safety": s_extra.word if s_extra is not None else None,
                "fixed": s_extra.fixed if s_extra is not None else 0,
                "broke": s_extra.broke if s_extra is not None else 0,
                "broke_ids": list(s_extra.broke_ids) if s_extra is not None else [],
                "n_curate": len(result.curate_ids),
                "n_holdout": len(result.holdout_ids),
                "replayed_csv": result.replayed_csv,
                "trap_set_golds": result.trap_set_golds,
                "control_arm_id": result.control_arm_id,
                "treatment_arm_id": result.treatment_arm_id,
            }
        }

    if result.verdict.word == "INVALID":
        return 2
    if policy_failed:
        return 1
    return 0


def _cmd_classes(args: argparse.Namespace) -> int:
    """What each class of context would cost to price, before anything is asked.

    A plan, not a run. Pricing four classes is four more paired comparisons
    over the working questions, and a person should see that number and the
    arms it would build before agreeing to it.
    """
    from ..classes import ladder, summary
    from ..export import build_arms

    spec = _spec_for(args)
    print(spec.summary())
    mapping = _room_mapping(args, spec)
    if mapping:
        from ..export import rename_tables
        spec = rename_tables(spec, mapping)
    _control, treatment = build_arms(spec, args.tables, args.model)

    def _resolve_working_ids(all_ids: list[str]) -> list[str]:
        curate_file = getattr(args, "curate_ids", None)
        if not curate_file and getattr(args, "workspace", None):
            ws_curate = pathlib.Path(args.workspace) / "curate_ids.txt"
            if ws_curate.is_file():
                curate_file = str(ws_curate)
        if curate_file:
            _require_file(curate_file, "the working id file (--curate-ids)")
            known = set(all_ids)
            loaded = [
                line.strip()
                for line in pathlib.Path(curate_file).read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.strip().startswith("#")
            ]
            return [qid for qid in loaded if qid in known]
        return split_golds(all_ids, args.holdout_share, args.seed)[0]

    working = args.working
    if working is None and args.golds:
        _require_file(args.golds, "the gold set CSV (--golds)")
        with open(args.golds, newline="", encoding="utf-8-sig") as _gh:
            ids = [row["id"] for row in csv.DictReader(_gh)]
        working = len(_resolve_working_ids(ids))
    if working is None:
        print("give --golds or --working N: the refusal below 100 working "
              "questions needs to know how many there are")
        return 2

    k_reps = max(1, int(getattr(args, "k", 1) or 1))
    removed = ladder(treatment)
    print("")
    print(f"  full arm {treatment.arm_id}")
    print(summary(removed, working))
    if removed:
        print("")
        print(f"  cost: {len(removed)} more arm(s) over {working} question(s), "
              f"which is {len(removed) * working} more model calls per repeat"
              + (f" ({len(removed) * working * k_reps} at K={k_reps})" if k_reps > 1 else ""))
    if not args.run or not removed:
        return 0

    # The working questions only. Each class costs one more arm over the same
    # questions, and the held-out set is read once per round; spending that
    # one read on a diagnostic is how a holdout becomes practice questions.
    from ..classes import price, priced_text
    from ..harness import evaluate
    from ..round import Gold, _ask_arm, _lookups, _read_checkpoint

    if getattr(args, "project", None):
        from ..backends import refuse_forbidden_project
        refuse_forbidden_project(args.project, "the classes chat calls")

    if not getattr(args, "db", None):
        print("classes --run needs --db (where gold and predicted SQL execute)")
        return 2
    executor = _executor_for(args, args.row_cap)

    _require_file(args.golds, "the gold set CSV (--golds)")
    with open(args.golds, newline="", encoding="utf-8-sig") as _gold_handle:
        _gold_rows = list(csv.DictReader(_gold_handle))
    golds = [Gold(row["id"], row["question"], row["gold_sql"])
             for row in _gold_rows]
    working_ids = _resolve_working_ids([g.id for g in golds])
    subset = [g for g in golds if g.id in set(working_ids)]

    runner = _make_runner(args, "the classes chat calls", allow_csv=False)
    sheet = runner.cost_sheet(n_questions=len(subset),
                              n_arms=len(removed) + 1, k=k_reps)
    print("")
    print(sheet.line())
    budget_stop = _check_sheet_budget(args, sheet, "classes")
    if budget_stop is not None:
        return budget_stop
    offline_echo = getattr(runner, "name", None) == "echo" and not is_bigquery(args.db)
    decision = confirm_paid(
        "",
        budget=args.budget,
        yes=args.yes,
        argv=_cli_argv(args),
        estimated_usd=0.0 if offline_echo else sheet.usd_estimate,
        offline_replay=offline_echo,
    )
    _record_confirmation(args, decision)
    print(decision.reason)
    if not decision.allowed:
        return 2
    done = _read_checkpoint(args.checkpoint)
    if done:
        print(f"  {len(done)} answer(s) already on disk; the full arm's are "
              "reused rather than paid for twice")
    answers, cache = {}, {}
    per_call_usd = (
        getattr(args, "usd_per_call", None)
        or (sheet.usd_estimate / sheet.calls
            if sheet.usd_estimate is not None and sheet.calls else None)
    )
    budget_state = (
        {"spent": 0.0, "limit": args.budget, "per_call": per_call_usd}
        if args.budget is not None and per_call_usd is not None
        else None
    )

    def progress(label, index, total, scored_id, reused):
        print(f"  [{label}] {'cached' if reused else 'asked '} "
              f"{index}/{total} {scored_id}", flush=True)

    from ..round import BudgetExceeded
    try:
        full_rows = _ask_arm(subset, treatment, runner.answer, k_reps, progress,
                             args.checkpoint, done, answers, budget_state)

        arm_rows_by_name = {}
        looked_up: set[str] = set()
        for item in removed:
            arm_rows = _ask_arm(subset, item.arm, runner.answer, k_reps, progress,
                                args.checkpoint, done, answers, budget_state)
            arm_rows_by_name[item.name] = arm_rows
            looked_up |= _lookups(full_rows, arm_rows, answers,
                                  treatment.arm_id, item.arm.arm_id)
    except BudgetExceeded as exc:
        print(f"classes stopped: {exc}")
        return 2

    # A CA API matchedQuery hit runs a stored example verbatim with pred_sql=None.
    # Dropping those ids from every arm via _lookups() keeps them from being
    # graded as PRED_ERROR and keeps every class on the same paired baseline.
    def _eval_arm(arm_id: str, arm_rows: list[tuple]):
        err_classes = {
            r[0]: str((answers.get((arm_id, r[0])) or {}).get("error_class") or "")
            for r in arm_rows
            if (answers.get((arm_id, r[0])) or {}).get("error_class")
        }
        err_details = {
            r[0]: str((answers.get((arm_id, r[0])) or {}).get("note") or "")
            for r in arm_rows
            if (answers.get((arm_id, r[0])) or {}).get("note")
        }
        return evaluate(
            executor,
            arm_rows,
            gold_cache=cache,
            error_classes=err_classes or None,
            error_details=err_details or None,
        )

    scored_full = [r for r in full_rows if r[0] not in looked_up]
    full = _eval_arm(treatment.arm_id, scored_full)

    reports = {}
    for item in removed:
        scored_arm = [r for r in arm_rows_by_name[item.name]
                      if r[0] not in looked_up]
        reports[item.name] = (_eval_arm(item.arm.arm_id, scored_arm),
                              item.held)

    print("")
    if looked_up:
        print(f"  {len(looked_up)} working answer(s) ran a stored example "
              f"instead of writing SQL, and are left out of the numbers below "
              f"({len(scored_full)} of {len(subset)} scored)")
    if not scored_full:
        print("  every working question was answered by a stored example, so "
              "there are no text-to-SQL answers left to price")
    else:
        priced = price(full, reports)
        print(priced_text(priced, len(scored_full)))
        if getattr(args, "save_report", None):
            # The same numbers as the prose, raw and Holm-adjusted p-values
            # both, so a pipeline reads the correction rather than redoing it.
            from ..classes import priced_report
            pathlib.Path(args.save_report).write_text(
                json.dumps(priced_report(priced, len(scored_full)), indent=2))
            print(f"report -> {args.save_report}")

    # THE SECOND AXIS, and it answers a different question from the accuracy
    # above. An agent without good context explores more: more schema reads,
    # a wider scan to reach the same row. So a class can pay for itself in
    # query bill even when its accuracy verdict reads NOT PROVEN.
    #
    # `answers` holds every Prediction this run produced, keyed by (arm id,
    # scored id), and each carries the job_id its SQL ran under. That is all
    # the ledger needs, so the cost comes back for a metadata read rather
    # than another paid round.
    if getattr(args, "cost", False) and args.project:
        from ..cost import ledger_bytes, per_arm
        # Correctness comes from the scored REPORTS, not from the answer
        # records. THE BUG THIS FIXES, found 2026-09-14 by an outside review:
        # the record built in round.py carries arm, id, pred_sql, citations,
        # matched_example, job_id, thought_chars, retries and error_class --
        # and no `correct`. So `record.get("correct") or "0"` was always "0",
        # every arm reported zero correct answers, and cost per CORRECT answer
        # could never produce a number at all.
        right: dict[tuple[str, str], bool] = {}
        for arm_id, report in [(treatment.arm_id, full)] + [
                (item.arm.arm_id, reports[item.name][0]) for item in removed]:
            for entry in report.results:
                right[(arm_id, entry.id)] = bool(entry.execution_correct)

        rows_for_cost = []
        for (arm_id, scored_id), record in answers.items():
            if scored_id in looked_up:
                continue
            job = str(record.get("job_id") or "").strip()
            if not job:
                continue
            rows_for_cost.append({
                "arm": _class_label(arm_id, treatment, removed),
                "job_id": job,
                "correct": "1" if right.get((arm_id, scored_id)) else "0"})
        billed = ledger_bytes(args.project, [r["job_id"] for r in rows_for_cost])
        print("")
        print(per_arm(rows_for_cost, billed).text())
        if not billed:
            print("    the ledger returned nothing for these job ids. That is "
                  "not a free round: the jobs may be outside the 180-day "
                  "window or have run under an identity this reader cannot see")
    return 0


def _class_label(arm_id: str, full_arm, removed) -> str:
    """Which class arm a hash belongs to, for the cost table.

    The checkpoint keys arms by hash, and a hash tells a reader nothing. The
    full arm is named first so it sorts above the classes it is compared
    against.
    """
    if arm_id == full_arm.arm_id:
        return "0 full arm"
    for item in removed:
        if item.arm.arm_id == arm_id:
            return f"minus {item.name}"
    return arm_id[:12]


def _bisect_runner(args: argparse.Namespace):
    """The Runner a bisect asks, by `--runner` / `--backend`."""
    backend_choice = (getattr(args, "backend", None) or "").strip()
    runner_choice = (getattr(args, "runner", None) or "").strip()
    choice = backend_choice or runner_choice or "ca-api"
    if choice in ("ca-api", "ca_api") and not getattr(args, "project", None):
        raise SystemExit("bisect needs --project with the CA API runner: "
                         "the chat calls are billed to it")
    return _make_runner(args, "the bisect chat calls", allow_csv=False)


def _cmd_bisect(args: argparse.Namespace) -> int:
    """Which rule broke that question. Halve the rule set; do not serialise.

    The arms are cheap because only the BROKEN questions are asked, and few
    because the set halves: `ceil(log2(R))` arms for R rules rather than R.
    What it costs instead is the questions themselves, which is why the trade
    is printed and consented to before anything is asked.

    Each arm asks every bisected question `--k` times (3 by default) and a
    strict majority decides, because one answer is a sample and a single
    flaky draw would convict whichever half it landed in. A culprit is only
    named after removing it from the full set fixes the break.
    """
    from ..bisect import (DEFAULT_REPS, arms_needed, bisect_question,
                         broke_in_run, record_spent, refusal,
                         report_pass_counts, rules_in, spend_note)
    from ..round import Gold

    _require_file(args.run, "the round's scored rows (--run)")
    rows = list(csv.DictReader(open(args.run, newline="")))
    if not rows:
        print(f"{args.run} has no scored rows")
        return 2
    k = getattr(args, "k", None)
    k = DEFAULT_REPS if k is None else k
    if k < 1:
        print(f"--k must be at least 1, got {k}")
        return 2

    # The safety word decides whether there is anything to do at all, and it
    # is derived from the rows rather than trusted from a flag: a SAFE round
    # that somebody typed REGRESSION for would pay for arms that find nothing.
    try:
        found = broke_in_run(rows,
                             control_arm=getattr(args, "control_arm", None),
                             treatment_arm=getattr(args, "treatment_arm", None))
    except ValueError as exc:
        print(f"  {exc}. Pass --control-arm and --treatment-arm")
        return 2
    stop = refusal("SAFE" if not found else "REGRESSION")
    if stop:
        print(f"  nothing to bisect: {stop}")
        return 0

    wanted = ([q.strip() for q in args.questions.split(",") if q.strip()]
              if args.questions else found)
    unknown = [q for q in wanted if q not in found]
    if unknown:
        print(f"  these were not broken by the context in {args.run}: "
              f"{', '.join(unknown)}")
        print("  bisecting a question the context did not break has nothing "
              "to find. Drop --questions to use the round's own list")
        return 2
    print(f"  the context broke {len(found)} reserved question(s): "
          f"{', '.join(found)}")

    spec = _spec_for(args)
    rules = rules_in(spec)
    if len(rules) < 2:
        print(f"  the spec carries {len(rules)} rule line(s); with fewer than "
              "two there is nothing to narrow and the round already names it")
        return 0
    per_question = arms_needed(len(rules))
    # Baseline empty-set check, halving, one arm to confirm a half found by
    # elimination, and one arm with the suspect removed to verify the fix.
    most_arms = per_question + 3
    print(f"  {len(rules)} rule line(s) -> at most {most_arms} arm(s) per "
          f"question (one baseline check, {per_question} halving, one to confirm, "
          f"one to check that removing the suspect fixes it), each asked {k} "
          "time(s) and decided by a strict majority")

    # The same marker the module strips, not a bare "#": two copies of the
    # repetition convention would disagree the day it changes, and the
    # symptom would be a reserved count that is three times too big.
    from ..round import REPEAT_MARKER
    reserved = len({str(r.get("id") or "").split(REPEAT_MARKER)[0] for r in rows
                    if str(r.get("split") or "").lower().startswith(("hold",
                                                                     "reserv"))})
    print("")
    print(spend_note(wanted, reserved))

    golds = {g.id: g for g in
             (Gold(row["id"], row["question"], row["gold_sql"])
              for row in csv.DictReader(open(args.golds, newline="")))}
    missing = [q for q in wanted if q not in golds]
    if missing:
        print(f"  not in {args.golds}: {', '.join(missing)}")
        return 2

    runner = _bisect_runner(args)
    sheet = runner.cost_sheet(n_questions=len(wanted), n_arms=most_arms, k=k)
    print("")
    print(sheet.line())
    if args.estimate_only:
        print("  --estimate-only: nothing was asked")
        return 0
    offline_echo = getattr(runner, "name", None) == "echo" and not is_bigquery(args.db)
    budget_stop = _check_sheet_budget(args, sheet, "bisect", is_offline=offline_echo)
    if budget_stop is not None:
        return budget_stop
    decision = confirm_paid(
        "",
        budget=args.budget,
        yes=args.yes,
        argv=_cli_argv(args),
        estimated_usd=0.0 if offline_echo else sheet.usd_estimate,
        offline_replay=offline_echo,
    )
    _record_confirmation(args, decision)
    print(decision.reason)
    if not decision.allowed:
        return 2

    executor = _executor_for(args, args.row_cap)
    asked = {"arms": 0}
    per_call_usd = (
        getattr(args, "usd_per_call", None)
        or (sheet.usd_estimate / sheet.calls
            if sheet.usd_estimate is not None and sheet.calls else None)
    )
    budget_state = (
        {"spent": 0.0, "limit": args.budget, "per_call": per_call_usd}
        if args.budget is not None and per_call_usd is not None
        else None
    )

    def on_step_for(question: str):
        """One line per arm. The score report is read through `.results`
        by `report_pass_counts`; `EvalReport` has no `per_question`, and
        reading that attribute is what crashed every paid bisect."""
        def on_step(subset, arm, scored, reproduced) -> None:
            asked["arms"] += 1
            passed, total = report_pass_counts(scored, question)
            print(f"  [{question}] arm {arm.arm_id} with {len(subset)} rule(s): "
                  f"right in {passed} of {total} -> "
                  f"{'in this half' if reproduced else 'not here'}", flush=True)
        return on_step

    print("")
    from ..round import BudgetExceeded
    try:
        results = [bisect_question(golds[question], spec, runner, executor,
                                   tables=args.tables, model=args.model, k=k,
                                   verify_removal=True,
                                   on_step=on_step_for(question),
                                   budget_state=budget_state)
                   for question in wanted]
    except BudgetExceeded as exc:
        print(f"bisect stopped: {exc}")
        return 2
    print("")
    for result in results:
        print(result.line())
    print(f"\n  {asked['arms']} arm(s) asked in total, {k} answer(s) each")

    # The spent file is written even when nothing was found. The questions
    # were read either way, and a holdout read that goes unrecorded is the
    # leak this flag exists to stop.
    # Record bisected holdout questions in the workspace holdout ledger and
    # spent registry so future rounds know these reserved questions were read.
    ws_dir = getattr(args, "workspace", None)
    if ws_dir:
        from ..ledger import record_holdout_read
        ws_root = pathlib.Path(ws_dir)
        ws_root.mkdir(parents=True, exist_ok=True)
        record_holdout_read(
            ws_root / "holdout_ledger.json",
            wanted,
            arm_id=f"bisect:{','.join(sorted(wanted)[:5])}",
            note=f"bisect read {len(wanted)} broken reserved question(s)",
        )
        ws_spent = ws_root / "spent_holdout.txt"
        record_spent(ws_spent, wanted, _read_spent(ws_spent))

    if args.spent_out:
        combined = record_spent(args.spent_out, wanted,
                                _read_spent(args.spent_out))
        print(f"  {len(combined)} spent id(s) -> {args.spent_out}")
        print("  pass it to `split --spent` so they are never reserved again")
    elif ws_dir:
        print(f"  recorded {len(wanted)} spent id(s) in workspace ledger and "
              f"{pathlib.Path(ws_dir) / 'spent_holdout.txt'}")
    else:
        print("  no --spent-out or --workspace given, so nothing recorded these as spent. "
              "They have still been read")
    return 0


def _cmd_leak(args: argparse.Namespace) -> int:
    if args.context:
        _require_file(args.context, "context file (--context)")
    if getattr(args, "context_per_question", None):
        _require_file(args.context_per_question, "retrieved context (--context-per-question)")
    if not (args.context or getattr(args, "context_per_question", None)):
        print("leak needs --context FILE, --context-per-question FILE.json, or both")
        return 2
    _require_file(args.predictions, "predictions/questions CSV (--predictions)")
    golds = [
        (row["id"], row.get("question", ""), row["gold_sql"])
        for row in csv.DictReader(open(args.predictions, newline=""))
    ]
    context = pathlib.Path(args.context).read_text() if args.context else ""
    retrieved = None
    if getattr(args, "context_per_question", None):
        from ..context import MappingContextSource
        retrieved = MappingContextSource.from_json(args.context_per_question).mapping
        served = sum(1 for gold_id, _, _ in golds if gold_id in retrieved)
        print(f"checking {served} of {len(golds)} questions against their own retrieved "
              f"context, and the rest against everything retrieved")
    report = check_leakage(golds, context, retrieved)
    print(report.summary())
    # Non-zero so CI fails: a leaked eval set makes every later number a lie.
    return 0 if report.clean else 1


def _cmd_ablate(args: argparse.Namespace) -> int:
    # Saved reports skip execution entirely: scoring ran once, the paired
    # analysis is free. Mixing files and reports in one arm is allowed.
    if (args.without_context or args.with_context) and not args.db:
        print("ablate needs --db when an arm is given as predictions CSVs "
              "(pass saved reports via --without-report/--with-report to "
              "skip execution)")
        return 2
    # Read before any SQL is priced or run, so a wrong file costs nothing.
    control_before = _load_canary_baseline(getattr(args, "canary_baseline", None))
    # before the dry run: an ablation over ids no arm answered measures nothing
    arm_paths = ((args.without_report or []) + (args.with_report or [])
                 + (args.without_context or []) + (args.with_context or []))
    unheld = _refuse_unheld_ids(args, arm_paths)
    if unheld is not None:
        return unheld
    only = _ids_in(args.ids) if getattr(args, "ids", None) else None
    reserved = _workspace_reserved_ids(args)
    if reserved:
        if only is not None:
            touched_reserved = sorted(set(only) & reserved)
        else:
            seen_ids = {qid for p in arm_paths for qid in _ids_from_report_or_csv(p)}
            touched_reserved = sorted(seen_ids & reserved)
    elif getattr(args, "holdout_ledger", None):
        if only is not None:
            touched_reserved = sorted(set(only))
        else:
            touched_reserved = sorted({qid for p in arm_paths for qid in _ids_from_report_or_csv(p)})
    else:
        touched_reserved = []
    h_stop, ledger_path, holdout_ledger, _reads_before, _forced = _holdout_gate(
        args, "ablate", touched_reserved,
    )
    if h_stop is not None:
        return h_stop
    cache: dict = {}
    save_cache = lambda: None  # noqa: E731
    executor = None
    workers = 1
    if args.without_context or args.with_context:
        executor = _executor_for(args, args.row_cap)
        workers = _resolve_workers(args)
        cache, save_cache = _open_gold_cache(
            getattr(args, "gold_cache", None),
            args.db,
            hash_only=bool(getattr(args, "hash_only_cache", False)),
            json_mode=bool(getattr(args, "json", False)),
        )
        cache = cache if cache is not None else {}
        stop = _cost_before_sql(args, executor, _sqls_of_predictions(
            (args.without_context or []) + (args.with_context or [])),
            reused=frozenset(cache), workers=workers)
        if stop is not None:
            return stop

    def _arm(paths: list[str] | None, reports: list[str] | None):
        scored = [load_report(p, args.confidence) for p in (reports or [])]
        scored += [_score_for_cli(executor, p, args.confidence, cache, workers)
                   for p in (paths or [])]
        if only is not None:
            scored = [subset(r, only, args.confidence) for r in scored]
        return pool(scored)

    def _pairs(paths: list[str] | None) -> list[tuple[str, str]]:
        """(predicted SQL, gold SQL) per row of an arm's predictions CSVs.
        A saved score report keeps the verdict and not the gold SQL, so an
        arm given only as reports has nothing for the answer-key check."""
        out = []
        for path in paths or []:
            for qid, _question, gold_sql, pred_sql in _load_predictions(path):
                if only is None or qid in only:
                    out.append((pred_sql, gold_sql))
        return out

    answer_pairs = {arm: pairs for arm, pairs in (
        ("without context", _pairs(args.without_context)),
        ("with context", _pairs(args.with_context))) if pairs}

    without = _arm(args.without_context, args.without_report)
    with_ = _arm(args.with_context, args.with_report)
    save_cache()
    report = ablate(without, with_, adjusted=args.adjusted,
                    answer_pairs=answer_pairs or None,
                    control_before=control_before,
                    allow_answer_key=bool(getattr(args, "positive_control", False)))
    if ledger_path is not None and touched_reserved and report.n_paired > 0:
        from ..ledger import record_reads
        record_reads(ledger_path, touched_reserved, holdout_ledger, scored=True)
    if only is not None:
        print(
            f"restricted to {len(only)} ids from {args.ids}: {without.n_scored} scored per arm\n",
            file=sys.stderr if args.json else sys.stdout,
        )
    if executor is not None:
        _record_sql_spend(args, executor)
    if _emit_json(args, report):
        return 0
    n_reps = len(args.without_context or []) + len(args.without_report or [])
    if n_reps > 1:
        print(f"pooled {n_reps} repetitions per arm\n")
    print(report.summary())
    _print_judged_note(args, [without, with_])
    for caveat in _conclusion_caveats(args):
        print(caveat)
    if args.show:
        print()
        print(report.flips_summary())
    return 0


def _cmd_attribute(args: argparse.Namespace) -> int:
    """Score both arms, find the flips, and name the context rules behind them.

    Saved reports skip the execution, like `ablate` and `triage`. The prediction
    CSVs are still needed - a report keeps the verdict, not the SQL, and the SQL
    is what a rule is credited against - but reading a CSV costs nothing. On one
    enterprise warehouse, re-executing to answer "which rule fixed which
    question" about a run scored minutes earlier was about $1.45.
    """
    # Read the context FIRST. It was read at the end, so a bad --context
    # raised after the executor had already run 286 statements and billed
    # them. Nothing here costs anything, and it fails in one line.
    context_text = _read_context_rules(args.context)
    for path in list(args.without_context) + list(args.with_context):
        _require_file(path, "a predictions CSV")

    cache: dict = {}
    save_cache = lambda: None  # noqa: E731
    reports = bool(args.without_report and args.with_report)
    if args.without_report and not args.with_report or args.with_report and not args.without_report:
        print("attribute needs a saved report for both arms or neither; one arm from "
              "reports and one from execution would compare two different scorings")
        return 2
    executor = None
    workers = 1
    if not reports:
        if not args.db:
            print("attribute needs --db to score the predictions (or pass saved reports "
                  "via --without-report/--with-report to skip execution)")
            return 2
        executor = _executor_for(args, args.row_cap)
        workers = _resolve_workers(args)
        cache, save_cache = _open_gold_cache(
            getattr(args, "gold_cache", None),
            args.db,
            hash_only=bool(getattr(args, "hash_only_cache", False)),
            json_mode=bool(getattr(args, "json", False)),
        )
        cache = cache if cache is not None else {}
        stop = _cost_before_sql(args, executor, _sqls_of_predictions(
            args.without_context + args.with_context),
            reused=frozenset(cache), workers=workers)
        if stop is not None:
            return stop

    only = _ids_in(args.ids) if getattr(args, "ids", None) else None

    def _arm(paths: list[str], saved: list[str] | None):
        if saved:
            scored = [load_report(p, args.confidence) for p in saved]
        else:
            scored = [_score_for_cli(executor, p, args.confidence, cache, workers)
                      for p in paths]
        if only is not None:
            scored = [subset(r, only, args.confidence) for r in scored]
        return pool(scored)

    without = _arm(args.without_context, args.without_report)
    with_ = _arm(args.with_context, args.with_report)
    save_cache()
    ablation = ablate(without, with_)
    if executor is not None:
        _record_sql_spend(args, executor)

    # Observation id -> that repetition's own SQL, so pooled reps are diffed
    # against themselves, never against another rep's SQL.
    def _sql_by_observation(paths: list[str]) -> dict[str, str]:
        table: dict[str, str] = {}
        for rep_index, path in enumerate(paths):
            for qid, _question, _gold, pred in _load_predictions(path):
                # pool() suffixes every id with #repN, single file included,
                # so the SQL keys must match that or no flip ever attributes
                table[f"{qid}#rep{rep_index}"] = pred
        return table

    ctx_path = pathlib.Path(args.context)
    source_file = ctx_path.name if ctx_path.is_file() else ""
    report = attribute(
        ablation,
        _sql_by_observation(args.without_context),
        _sql_by_observation(args.with_context),
        parse_rules(context_text, source_file=source_file),
        n_rule_lines_without_identifier=count_rule_lines_without_identifier(context_text),
    )
    if _emit_json(args, report):
        return 0
    print(ablation.summary())
    print()
    print(report.summary())
    return 0


def _cmd_generate(args: argparse.Namespace) -> int:
    rows = _load_question_rows(args.questions)
    if args.dialect is None:
        # two paid arms on one estate were generated as SQLite SQL because the
        # default never looked at the warehouse; the workspace already knows it
        spec = args.db or _workspace_db_spec(args)
        args.dialect = "BigQuery" if spec and is_bigquery(spec) else "SQLite"
        if args.dialect == "BigQuery":
            print(f"dialect: BigQuery (from {'--db' if args.db else 'the workspace'}; "
                  "--dialect overrides)", file=sys.stderr)
    if not args.schema and args.backend != "command":
        print("generate needs --schema (the CREATE TABLE text from `contextlift schema`); "
              "only --backend command may run without one, because the agent fetches its own")
        return 2
    schema = pathlib.Path(args.schema).read_text() if args.schema else ""
    context = pathlib.Path(args.context).read_text() if args.context else ""
    per_question = {}
    if args.examples:
        per_question = json.loads(pathlib.Path(args.examples).read_text())
    if getattr(args, "context_per_question", None):
        # A retriever's output: one question, the context retrieved for it.
        # Merged with --examples rather than replacing it, because a worked
        # example and a table's documentation are different things and an arm
        # may want both.
        from ..context import MappingContextSource, retrieved_fingerprint
        source = MappingContextSource.from_json(args.context_per_question)
        retrieved = {qid: source.for_question(qid, question) for qid, question, _ in rows}
        empty = [qid for qid, text in retrieved.items() if not text]
        if empty:
            shown = ", ".join(empty[:3]) + ("..." if len(empty) > 3 else "")
            print(f"{len(empty)} of {len(rows)} questions retrieved nothing ({shown}); "
                  f"they are answered without context", file=sys.stderr)
        for qid, text in retrieved.items():
            if text:
                per_question[qid] = (f"{per_question[qid]}\n\n{text}"
                                     if per_question.get(qid) else text)
        # The arm is what the model saw, so it is named after that and not after
        # the file: the same retriever over a source that changed overnight is a
        # different arm, and nothing else on disk would say so.
        args.retrieved_sha256 = retrieved_fingerprint(retrieved)

    if args.backend == "echo":
        from ..backends import echo_backend
        backend = echo_backend(args.echo_response)
    elif args.backend == "command":
        if not args.runner_command:
            print("--backend command needs --command 'PROGRAM' (JSON on stdin, SQL on stdout)")
            return 2
        from ..backends import command_backend
        backend = command_backend(
            args.runner_command,
            timeout=args.timeout,
            pass_env=getattr(args, "pass_env", None),
        )
    else:
        # Imported lazily: generation against a real model needs the extra,
        # the offline echo path never does.
        from ..backends import gemini_backend
        try:
            backend = gemini_backend(
                model=args.model, project=args.project, max_output_tokens=2048
            )
        except ImportError:
            print(f"the [gemini] extra is not installed in this Python "
                  f'({sys.executable}): pip install "contextlift[gemini]"')
            return 2

    # Cost before spending: the real prompts are counted, then priced.
    prices = price_table(args.model, args.input_price, args.output_price)
    if args.backend == "command":
        # the runner spends whatever it spends; the framework counts calls
        prices = None
        print(f"{len(rows)} questions x {args.reps} reps = {len(rows) * args.reps} runs of "
              f"{args.runner_command!r}; the runner's own cost is not known to contextlift")
        print("  the runner inherits this shell's credentials and environment; the read-only "
              "rail and the byte ceiling cover only what contextlift executes, not what the "
              "runner runs. Give it a read-only service account and its own byte ceiling.")
        if args.estimate_only:
            return 0
        if args.budget is not None:
            print("--budget has no meaning for --backend command; the runner's spend is its own")
            return 2
    backend.prices = prices
    backend.budget_usd = args.budget
    output_per_call, output_source = _output_tokens_per_call(args)
    # a progress note, on stderr so `--estimate-only --json` stays pure JSON
    if args.backend != "command":
        print(f"counting {len(rows)} prompts on {args.model} before spending "
              f"(free; a credentials lookup can take a few seconds)...",
              file=sys.stderr, flush=True)
    try:
        estimate = estimate_run(
            rows, schema, backend.count_tokens, context=context,
            per_question_context=per_question, dialect=args.dialect,
            reps=args.reps, output_tokens_per_call=output_per_call,
            workers=args.workers,
        )
    except CredentialsMissing as problem:
        print(problem)
        return 2
    estimate["output_tokens_source"] = output_source
    estimate["estimated_cost_usd"] = estimate_cost_usd(
        prices, estimate["prompt_tokens"], estimate["output_tokens"])
    estimate["price_table"] = prices
    if args.estimate_only and args.json:
        print(json.dumps(estimate, indent=2))
    elif args.backend != "command":
        print(_format_estimate(estimate, args.model))
    if args.estimate_only:
        return 0
    reserved = _workspace_reserved_ids(args)
    row_base_ids = list(dict.fromkeys(str(qid).split("#rep")[0] for qid, _, _ in rows if qid))
    touched_reserved = (
        [qid for qid in row_base_ids if qid in reserved]
        if reserved
        else (row_base_ids if getattr(args, "holdout_ledger", None) else [])
    )
    h_stop, _ledger_path, _holdout_ledger, _reads_before, _forced = _holdout_gate(
        args, "generate", touched_reserved,
    )
    if h_stop is not None:
        return h_stop
    if args.budget is not None:
        if estimate["estimated_cost_usd"] is None:
            print(f"--budget needs a price and {args.model} has none in the "
                  "table; pass --input-price and --output-price (USD per "
                  "million tokens)")
            return 2
        if estimate["estimated_cost_usd"] > args.budget:
            print(f"refusing to start: estimate ${estimate['estimated_cost_usd']:.4f}"
                  f" is above the budget ${args.budget:.4f}")
            return 2

    if args.backend not in ("echo", "command"):
        stop = _paid_gate(
            args,
            "generating answers",
            estimated_usd=estimate.get("estimated_cost_usd"),
        )
        if stop is not None:
            return stop

    retry_executor = None
    if args.retry:
        if not args.db:
            print("--retry needs --db (the SQL must run somewhere)")
            return 2
        from ..executor import DEFAULT_MAX_RESULT_BYTES
        retry_executor = make_executor(
            args.db, timeout_seconds=args.timeout, row_cap=5,
            maximum_bytes_billed=args.max_bytes,
            max_result_bytes=DEFAULT_MAX_RESULT_BYTES,
        )

    all_reps: list = []
    runner_config: dict = {}
    for rep in range(1, args.reps + 1):
        out = (
            args.out if args.reps == 1
            else str(pathlib.Path(args.out).with_suffix("")) + f"_rep{rep}.csv"
        )
        def report_progress(done: int, total: int, rep=rep) -> None:
            # every tenth answer and the last: a run log that moves, on
            # stderr so stdout stays what it was
            if done == total or done % max(1, total // 10) == 0:
                print(f"answered {done} of {total} (run {rep} of {args.reps})",
                      file=sys.stderr, flush=True)

        routed: dict[str, str] = {}
        notes: dict[str, str] = {}
        stats: dict = {}
        generated = generate_predictions(
            rows, schema, backend,
            context=context,
            per_question_context=per_question,
            dialect=args.dialect,
            retry_executor=retry_executor,
            workers=args.workers,
            progress=report_progress,
            rep=rep, routed=routed, notes=notes, stats=stats,
            checkpoint=getattr(args, "checkpoint", None),
        )
        write_predictions(generated, out, notes=notes or None)
        if stats.get("runner_config") and not runner_config:
            runner_config = stats["runner_config"]
        if retry_executor is not None:
            print(f"  --retry: {stats.get('retried', 0)} of {len(generated)} drafts failed the check "
                  "or returned nothing and got a second chance")
        all_reps.append(generated)
        abstained = sum(1 for n in notes.values() if n.startswith("abstained"))
        if abstained:
            print(f"  {abstained} abstained (the runner said no table fits; a note column says so)")
        if routed:
            # the runner said which table it picked: a routing CSV beside the
            # predictions, so score-routing grades the router on its own
            from ..csv_safe import csv_safe_row
            from ..mine import tables_named
            sidecar = str(pathlib.Path(out).with_suffix("")) + "_routing.csv"
            with open(sidecar, "w", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(["id", "question", "gold_table", "pred_table"])
                for qid, question, gold_sql, _ in generated:
                    named = tables_named(gold_sql) if gold_sql else []
                    writer.writerow(csv_safe_row([qid, question, named[0] if named else "", routed.get(qid, "")]))
            print(f"routing -> {sidecar}  (score-routing --predictions {sidecar} --catalog CATALOG)")
        empty = sum(1 for r in generated if not r[3])
        print(f"wrote {len(generated)} predictions -> {out}"
              f"{f'  ({empty} EMPTY)' if empty else ''}")

    if args.reps > 1:
        from ..generate import identical_across_reps
        same, total = identical_across_reps(all_reps)
        if same == total:
            print(f"  identical across repetitions: {same} of {total} questions; these are "
                  "copies, not samples, and a confidence interval over them means nothing")
        else:
            print(f"  identical across repetitions: {same} of {total} questions")
    usage = dict(backend.usage)
    spent = estimate_cost_usd(prices, usage["prompt_tokens"],
                              usage["output_tokens"], usage["thought_tokens"])
    args.telemetry = {**usage, "estimated_cost_usd": spent,
                      "estimate": estimate, "price_table": prices,
                      "runner_config": runner_config or None}
    if args.backend == "command":
        print(f"ran: {usage['calls']} calls, {usage.get('failures', 0)} failed, "
              f"{usage.get('timeouts', 0)} timed out; cost is the runner's own")
    else:
        print(spend_line(usage, spent, 'spent'))
    if usage["stopped_at_budget"]:
        print(f"STOPPED at the ${args.budget:.2f} budget: every answer after "
              "that point is EMPTY, so the files above are partial")
        return 3
    return 0


def _cmd_climb(args: argparse.Namespace) -> int:
    """Rounds are predictions CSVs (scored here) or saved reports (free);
    the same label may repeat with several reports, one per repetition."""
    labelled: dict[str, list[str]] = {}
    order: list[str] = []
    for spec in args.round:
        label, _, path = spec.partition("=")
        if not path:
            print(f"bad --round {spec!r}: expected LABEL=path/to/predictions.csv or a saved report")
            return 2
        if label not in labelled:
            order.append(label)
        labelled.setdefault(label, []).append(path)
    all_round_paths = [p for paths in labelled.values() for p in paths]
    csv_paths = [p for p in all_round_paths if not _is_saved_report(p)]
    unheld = _refuse_unheld_ids(args, all_round_paths)
    if unheld is not None:
        return unheld
    only = _ids_in(args.ids) if getattr(args, "ids", None) else None
    reserved = _workspace_reserved_ids(args)
    if reserved:
        if only is not None:
            touched_reserved = sorted(set(only) & reserved)
        else:
            seen_ids = {qid for p in all_round_paths for qid in _ids_from_report_or_csv(p)}
            touched_reserved = sorted(seen_ids & reserved)
    elif getattr(args, "holdout_ledger", None):
        if only is not None:
            touched_reserved = sorted(set(only))
        else:
            touched_reserved = sorted({qid for p in all_round_paths for qid in _ids_from_report_or_csv(p)})
    else:
        touched_reserved = []
    h_stop, ledger_path, holdout_ledger, _reads_before, _forced = _holdout_gate(
        args, "climb", touched_reserved,
    )
    if h_stop is not None:
        return h_stop
    executor = None
    cache: dict = {}
    save_cache = lambda: None  # noqa: E731
    workers = 1
    if csv_paths:
        if not args.db:
            print("climb needs --db when a round is given as a predictions CSV "
                  "(saved reports need no database)")
            return 2
        executor = _executor_for(args, args.row_cap)
        workers = _resolve_workers(args)
        cache, save_cache = _open_gold_cache(
            getattr(args, "gold_cache", None),
            args.db,
            hash_only=bool(getattr(args, "hash_only_cache", False)),
            json_mode=bool(getattr(args, "json", False)),
        )
        cache = cache if cache is not None else {}
        stop = _cost_before_sql(args, executor, _sqls_of_predictions(csv_paths),
                                reused=frozenset(cache), workers=workers)
        if stop is not None:
            return stop

    def _round(paths: list[str]):
        scored = [load_report(p, args.confidence) if _is_saved_report(p)
                  else _score_for_cli(executor, p, args.confidence, cache, workers)
                  for p in paths]
        if only is not None:
            scored = [subset(r, only, args.confidence) for r in scored]
        return pool(scored)

    rounds = [(label, _round(labelled[label])) for label in order]
    save_cache()
    report = climb(rounds, adjusted=args.adjusted, holdout_used=args.holdout)
    if ledger_path is not None and touched_reserved and any(r.n_scored > 0 for _, r in rounds):
        from ..ledger import record_reads
        record_reads(ledger_path, touched_reserved, holdout_ledger, scored=True)
    if executor is not None:
        _record_sql_spend(args, executor)
    if _emit_json(args, report):
        return 0
    print(report.summary())
    _print_judged_note(args, [r for _, r in rounds])
    for caveat in _conclusion_caveats(args):
        print(caveat)
    if args.show:
        print()
        print(report.flips_summary())
    return 0


def _cmd_lint(args: argparse.Namespace) -> int:
    """Refuse written context with a defect somebody could have seen.

    Free and offline. Supports `--spec` and/or semantic layer sources (`--dbt`,
    `--snowflake-semantic`, `--ossie`, `--lookml`), running the zero-LLM
    Cross-Layer Conflict Radar whenever multiple layers are supplied.
    """
    from ..lint import lint, lint_cross_layer, lint_with_db

    layers: list[tuple[str, object]] = []
    if getattr(args, "dbt", None):
        from ..semantic import read_dbt
        layers.append(("dbt", read_dbt(args.dbt)))
    if getattr(args, "snowflake_semantic", None):
        from ..semantic import read_snowflake_semantic
        layers.append(("snowflake-semantic", read_snowflake_semantic(args.snowflake_semantic)))
    if getattr(args, "ossie", None):
        from ..ossie import read_ossie
        layers.append(("ossie", read_ossie(args.ossie, getattr(args, "allow_untested_version", False))))
    if getattr(args, "lookml", None):
        from ..semantic import read_lookml
        layers.append(("lookml", read_lookml(args.lookml)))

    has_spec = bool(getattr(args, "spec", None))
    if not has_spec and not layers:
        raise SystemExit("lint requires --spec DIR and/or one of --dbt, --snowflake-semantic, --ossie, --lookml")

    spec = _spec_for(args) if has_spec else None
    gold_sql = None
    if args.golds:
        raw_argv = list(getattr(args, "_raw_argv", ()) or ())
        golds_explicit = any(
            tok == "--golds" or tok.startswith("--golds=") for tok in raw_argv
        )
        if golds_explicit or pathlib.Path(args.golds).is_file():
            _require_file(args.golds, "the gold set CSV (--golds)")
            gold_sql = [row["gold_sql"]
                        for row in csv.DictReader(open(args.golds, newline=""))]

    db_role = getattr(args, "db_role", None)
    db_arg = getattr(args, "db", None)
    auto_detected_db = False
    if not db_arg and not has_spec and getattr(args, "dbt", None):
        dbt_path = pathlib.Path(args.dbt)
        dbt_dir = dbt_path if dbt_path.is_dir() else dbt_path.parent
        if dbt_dir.is_dir():
            from ..init_cmd import _detect_local_db

            detected = _detect_local_db(dbt_dir)
            if detected:
                if detected.startswith("duckdb://"):
                    rel = detected[len("duckdb://"):]
                    db_arg = f"duckdb://{(dbt_dir / rel).resolve()}"
                elif detected.startswith("sqlite:///"):
                    rel = detected[len("sqlite:///"):]
                    db_arg = str((dbt_dir / rel).resolve())
                else:
                    db_arg = str((dbt_dir / detected).resolve())
                auto_detected_db = True
    try:
        if db_arg:
            from ..lint import _verify_lint_db_accessible
            _verify_lint_db_accessible(db_arg, None)
        if auto_detected_db:
            prev_db = getattr(args, "db", None)
            args.db = db_arg
            try:
                executor = _executor_for(args, None)
            except (ModuleNotFoundError, ImportError, SystemExit):
                executor = None
                db_arg = None
            finally:
                args.db = prev_db
        else:
            executor = _executor_for(args, None) if db_arg else None
        if layers:
            report = lint_cross_layer(
                layers,
                spec=spec,
                gold_sql=gold_sql,
                db=db_arg,
                db_role=db_role,
                executor=executor,
            )
        elif executor is not None:
            report = lint_with_db(
                spec,
                executor=executor,
                gold_sql=gold_sql,
                db=db_arg,
                db_role=db_role,
            )
        else:
            report = lint(spec, gold_sql)
        if executor is None:
            live_skip = (
                "invalid enum literal: no database (--db) was given, so rule "
                "enum literals were not checked against live column values"
            )
            if live_skip not in report.skipped:
                report.skipped.append(live_skip)
    except (FileNotFoundError, RuntimeError) as exc:
        from ..workspace import redact_uri_secrets
        print(f"lint refused: {redact_uri_secrets(str(exc))}", file=sys.stderr)
        return 2

    from ..workspace import redact_uri_secrets

    lint_fmt = getattr(args, "fmt", "text") or "text"
    if lint_fmt == "sarif":
        from ..ci_formats import dumps_sarif, lint_to_sarif
        sys.stdout.write(dumps_sarif(lint_to_sarif(report, domain=getattr(args, "domain", None))))
    elif getattr(args, "json", False):
        print(json.dumps({
            "passed": report.passed,
            "domain": getattr(args, "domain", None),
            "rules_seen": report.rules_seen,
            "columns_seen": report.columns_seen,
            "skipped": [redact_uri_secrets(s) for s in report.skipped],
            "findings": [{"check": f.check, "severity": f.severity,
                          "where": redact_uri_secrets(f.where),
                          "detail": redact_uri_secrets(f.detail),
                          "basis": redact_uri_secrets(f.basis)} for f in report.findings],
        }, indent=2))
    else:
        print(redact_uri_secrets(report.summary()))
    return 0 if report.passed else 1


def _cmd_triage(args: argparse.Namespace) -> int:
    # A saved score report already holds every field triage reads (verdict,
    # detail, judge reason), so the SQL never runs twice.
    if args.report:
        report = load_report(args.report, args.confidence)
    elif args.db and args.predictions:
        executor = _executor_for(args, args.row_cap)
        workers = _resolve_workers(args)
        cache, save_cache = _open_gold_cache(
            getattr(args, "gold_cache", None),
            args.db,
            hash_only=bool(getattr(args, "hash_only_cache", False)),
            json_mode=bool(getattr(args, "json", False)),
        )
        stop = _cost_before_sql(args, executor, _sqls_of_predictions([args.predictions]),
                                reused=frozenset(cache or ()), workers=workers)
        if stop is not None:
            return stop
        report = _score_for_cli(executor, args.predictions, args.confidence, cache, workers)
        save_cache()
        _record_sql_spend(args, executor)
    else:
        print("triage needs --report FILE (a saved score report) or both "
              "--db and --predictions")
        return 2
    result = triage(report, adjusted=not args.execution_only)
    if _emit_json(args, result):
        return 0
    print(result.summary())
    if args.show:
        print("\nfailing questions:")
        for item in result.classified:
            print(f"  [{item.bucket:<13}] {item.id}: {item.question[:70]}")
            print(f"      {item.evidence[:110]}")
    return 0
