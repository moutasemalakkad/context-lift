# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Workspace navigation, bundle, history, doctor, demo, index, and artifact commands."""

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



def _cmd_demo(args: argparse.Namespace) -> int:
    from ..demo import run
    return run()


def _cmd_doctor(args: argparse.Namespace) -> int:
    from ..doctor import EXTRAS, explain, format_report, preflight
    if args.explain:
        for line in explain(args.explain):
            print(line)
        return 0
    unknown = [extra for extra in (args.needs or []) if extra not in EXTRAS]
    if unknown:
        print(f"unknown extra(s): {', '.join(unknown)}; known: {', '.join(sorted(EXTRAS))}")
        return 2
    text, code = format_report(preflight(
        project=args.project, workspace=args.workspace, needs=tuple(args.needs or ())))
    print(text)
    return code


def _cmd_next(args: argparse.Namespace) -> int:
    """Where the loop stands, and the one command to run next.

    The whole answer in one screen: the rail, why this step, what it will run,
    what stops it, and what it costs. `--json` for anything that wants to read
    it rather than look at it."""
    if not args.workspace:
        print("next needs --workspace DIR (or $CONTEXTLIFT_WORKSPACE)")
        return 2
    from ..loop import api_next, shell_line
    nxt = api_next(
        pathlib.Path(args.workspace),
        allow_manifest_commands=bool(getattr(args, "allow_manifest_commands", False)),
    )
    if args.json:
        print(json.dumps(nxt, indent=1))
        return 0
    action = nxt["action"]
    # every path absolute, the workspace too: the line runs from any directory
    prefix = ["contextlift", "--workspace", str(pathlib.Path(args.workspace).resolve())]
    print(nxt["loop"]["rail"])
    print()
    print(action["label"])
    print(f"  {nxt['why']}")
    for line in nxt["blockers"]:
        print(f"  ! {line}")
    if action["label_note"] and not nxt["blockers"]:
        print(f"  ! {action['label_note']}")
    print()
    if action["argvs"]:
        for argv in action["argvs_absolute"]:
            print("  $ " + shell_line([*prefix, *argv]))
        tags = []
        if action["cost_note"]:
            tags.append(action["cost_note"])
        if not action["runnable"]:
            tags.append("not ready to run yet")
        for tag in tags:
            print(f"  ({tag})")
    elif action["kind"] == "human":
        # a cold run reached round 2 only because the analyst went reading
        # --help. The step that says "yours" has to name the commands, or the
        # loop's own story - each round builds on the last - is unreachable
        print("  this step is yours: read the draft, then install it. Two commands do it:")
        print("    contextlift draft-rules --report REPORT --predictions ARM --ids curate_ids.txt \\")
        print("        --out context/rules_draft.md      # one failure bucket at a time")
        print("    contextlift context-write --source-file context/rules_draft.md \\")
        print("        --to context/rules.md --add        # --add keeps what the last round wrote")
        print("  then run the leak check. Editing context/rules.md by hand works too, and is")
        print("  the one step nobody else can repeat for you.")
    for other in nxt["also"]:
        print()
        print(f"or: {other['label']}")
        if other["label_note"]:
            print(f"  {other['label_note']}")
        for argv in other["argvs_absolute"]:
            print("  $ " + shell_line([*prefix, *argv]))
        if other["cost_note"]:
            print(f"  ({other['cost_note']})")
    return 0


def _cmd_bundle(args: argparse.Namespace) -> int:
    """One static verdict.html (no script) for the pinned comparison."""
    if not args.workspace:
        print("bundle needs --workspace DIR (or $CONTEXTLIFT_WORKSPACE)")
        return 2
    from ..bundle import bundle_inventory, write_bundle
    html_path, json_path = write_bundle(args.workspace, args.out,
                                        args.baseline, args.candidate,
                                        include_rows=not args.no_rows,
                                        sign_key=getattr(args, "sign_key", None))
    print(f"verdict -> {html_path}  (data: {json_path})")
    # counted from the file just written, so the sentence and the file agree
    held = bundle_inventory(json.loads(json_path.read_text(encoding="utf-8")))
    previews = ("0 row previews (--no-rows)" if args.no_rows
                else f"{held['row_previews']} row previews ({held['rows']} rows)")
    where = (f"the bq:// spec with the billing project ({held['bq_spec']})"
             if held["bq_spec"] else "the database path")
    print(f"  verdict.html holds {held['questions']} questions, {held['sql_statements']} SQL "
          f"statements (the answer key's and the model's), {previews}, {held['context']}; "
          f"verdict.json also holds {where}. Review both before sending outside the "
          "customer; --no-rows drops the previews.")
    if held["rounds"]:
        print("  what each round used: " + "; ".join(held["rounds"]))
    return 0


def _cmd_import(args: argparse.Namespace) -> int:
    """Give predictions made elsewhere a recorded arm in the workspace.

    The file is copied byte for byte, so the hash a later `score` run
    records is the one this run produced and the index links the two.
    """
    if not args.workspace:
        print("import needs --workspace DIR: it exists to record outside "
              "predictions as an arm")
        return 2
    rows = _load_predictions(args.predictions)
    shutil.copyfile(args.predictions, args.out)
    print(f"imported {len(rows)} predictions -> {args.out}")
    return 0


def _cmd_history(args: argparse.Namespace) -> int:
    """One question across every round. Free: it reads files already on disk.

    The verb a thousand-question gold set needs and thirty questions do not.
    Per-round pages say "5 fixed, 0 broke". None of them says whether this
    question has been broken once, three rounds running, or never, and that
    is the difference between a rule to fix and a wobble to ignore.
    """
    from ..history import build, lines, write_csv

    if not getattr(args, "workspace", None):
        print("history needs --workspace DIR (or $CONTEXTLIFT_WORKSPACE)")
        return 2
    workspace = pathlib.Path(args.workspace)
    if not workspace.is_dir():
        raise SystemExit(f"no workspace at {workspace}")
    history = build(workspace)
    for line in lines(history, show=args.show):
        print(line)
    if args.out and history["rows"]:
        written = write_csv(history, pathlib.Path(args.out))
        print("")
        print(f"  {written} rows -> {args.out}")
        print("  one row per question, one column per round. Sort by "
              "times_broken in a spreadsheet")
    return 0


def _cmd_worklist(args: argparse.Namespace) -> int:
    from ..export import build_arms, read_spec
    from ..worklist import build

    _require_file(args.run, "the round's run CSV (--run)")
    with open(args.run, newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    spec = read_spec(args.spec)
    _control, treatment = build_arms(spec, args.tables)
    # Named by what a citation says, never by an index. An answer cites an
    # example by its question text - `example:revenue by month, 2023` - so an
    # invented `ex_q0` joins to nothing and every item reads "cited 0". That
    # is not a harmless miss: an uncited item is the cheapest thing the
    # worklist tells a person to delete, so a broken join sends them to
    # delete context that was working. The same mistake was fixed for terms
    # once already, where the id was `g_completed` on one run and
    # `g_completed_order` on the next.
    items: list[tuple[str, str, str]] = []
    for term in treatment.terms:
        items.append((term.name, "term", term.definition))
    for example in treatment.examples:
        items.append((example.question, "example",
                      f"{example.question}\n{example.sql}"))
    for name, body in spec.rules:
        items.append((name, "rules file", body))

    seen = [name for name, _kind, _text in items]
    clashes = sorted({name for name in seen if seen.count(name) > 1})
    if clashes:
        print(f"{len(clashes)} item name(s) appear more than once, so their "
              "counts are merged and cannot be told apart: "
              + ", ".join(clashes[:3]))

    print(build(rows, items).text())
    return 0


def _cmd_share(args: argparse.Namespace) -> int:
    from ..share import Pseudonyms, export, summary

    _require_file(args.verdict, "the round's verdict JSON (--verdict)")
    report = json.loads(pathlib.Path(args.verdict).read_text(encoding="utf-8"))
    round_report = report.get("round", report)
    tables = report.get("tables") or {}
    gates = [tuple(g) for g in (report.get("gates") or [])]

    names = Pseudonyms.load(args.map) if args.map else Pseudonyms()
    forbidden = list(args.forbid or [])
    if args.forbid_file:
        _require_file(args.forbid_file, "the forbidden-strings file (--forbid-file)")
        forbidden += [line.strip() for line in
                      pathlib.Path(args.forbid_file).read_text(encoding="utf-8").splitlines()
                      if line.strip() and not line.startswith("#")]

    payload = export(round_report, tables, gates, names, forbidden)
    pathlib.Path(args.out).write_text(json.dumps(payload, indent=1, sort_keys=True), encoding="utf-8")
    if args.map:
        names.save(args.map)
    print(summary(payload))
    print(f"\n  wrote {args.out}")
    if args.map:
        print(f"  the name map stays here: {args.map}")
    return 0


def _print_index(index: dict) -> None:
    """The arms table and the pins, so reading a workspace needs no JSON tool.

    An arm is one setup being measured; the table exists to make the one
    thing that must differ (context) and the things that must not
    (questions, model) visible side by side.
    """
    looks = index.get("holdout_looks", 0)
    print(f"holdout: {'SEALED' if not looks else 'OPENED'} "
          f"({looks} look{'' if looks == 1 else 's'})")
    arms = index.get("arms", [])
    if not arms:
        print("no arms yet: an arm appears when generate or import writes predictions")
        return
    pins = index.get("pins", {}) or {}
    explicit = pins.get("explicit", {}) or {}
    header = ("arm", "label", "context", "questions", "model", "score runs", "spent")
    rows = []
    for arm in arms:
        context = arm.get("context_sha256")
        note = ""
        for slot in ("baseline", "candidate"):
            if pins.get(slot) == arm["arm_id"]:
                note = f"  <- {slot} ({'pinned' if explicit.get(slot) else 'auto'})"
        rows.append(((arm["arm_id"], arm.get("label") or "", (context or "(none)")[:8],
                      (arm.get("questions_sha256") or "")[:8], arm.get("model") or "",
                      str(len(arm.get("score_runs") or [])),
                      f"${arm.get('cost_usd') or 0:.4f}"), note))
    widths = [max(len(header[i]), max(len(r[0][i]) for r in rows)) for i in range(len(header))]
    print()
    print("  ".join(h.ljust(w) for h, w in zip(header, widths)).rstrip())
    for cells, note in rows:
        print("  ".join(c.ljust(w) for c, w in zip(cells, widths)).rstrip() + note)
    for warning in index.get("warnings", []):
        print(f"warning: {warning}")


def _cmd_index(args: argparse.Namespace) -> int:
    if not args.workspace:
        print("index needs --workspace DIR (or $CONTEXTLIFT_WORKSPACE)")
        return 2
    from ..workspace import rebuild_index
    index = rebuild_index(args.workspace)
    print(f"index -> {pathlib.Path(args.workspace) / 'index.json'}  "
          f"({len(index['runs'])} runs, {len(index['arms'])} arms)")
    if getattr(args, "show", False):
        _print_index(index)
    return 0


def _cmd_pin(args: argparse.Namespace) -> int:
    """Name the baseline or candidate arm every comparison is against.

    Explicit on purpose: nothing ever compares "vs the previous run" by
    itself. A run id is accepted and resolved to its arm.
    """
    if not args.workspace:
        print("pin needs --workspace DIR (or $CONTEXTLIFT_WORKSPACE)")
        return 2
    from ..workspace import read_pins, rebuild_index, write_pins
    index = rebuild_index(args.workspace)
    arms = {arm["arm_id"] for arm in index["arms"]}
    runs = {run["run_id"]: run for run in index["runs"]}
    target = args.id
    if target in runs:
        target = runs[target]["arm_id"]
    if target not in arms:
        print(f"{args.id}: not a run id or arm id with predictions in this "
              f"workspace (see index.json 'arms')")
        return 2
    pins = read_pins(args.workspace)
    pins[args.slot] = target
    write_pins(args.workspace, pins)
    print(f"{args.slot} -> arm {target}")
    return 0
