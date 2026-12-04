# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Knowledge Catalog and evaluation room management commands."""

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



def _cmd_catalog_list(args: argparse.Namespace) -> int:
    """The tables a catalog entry group holds, one dataset.table per line:
    the file routing-gate, score-routing and catalog-route read, so nobody
    types 127 names by hand. Free."""
    from ..catalog import KnowledgeCatalogStore, transport_for
    store = KnowledgeCatalogStore(transport_for(args.project, args.location))
    datasets = [d.strip() for d in (args.datasets or "").split(",") if d.strip()] or None
    keys, counts = store.list_tables(args.entry_group, datasets=datasets)
    out = pathlib.Path(args.out or "catalog.txt")
    header = (f"# contextlift catalog-list: project {args.project}, location {args.location}, "
              f"entry group {args.entry_group}\n"
              f"# listed {counts['listed']} entries; kept {counts['kept']} with a parent entry; dropped "
              f"{counts['no_parent']} without one, {counts['not_table_shaped']} not table-shaped, "
              f"{counts['transient']} transient (dbt tmp/backup), "
              f"{counts['outside_datasets']} outside --datasets\n")
    if not keys:
        print(header.rstrip())
        print(f"nothing kept: the entry group {args.entry_group!r} at {args.location} may not exist, "
              "the location may be the wrong one (a BigQuery dataset's own region), or the account "
              "lacks dataplex.entries.list on it")
        return 2
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(header + "\n".join(keys) + "\n")
    print(header.rstrip())
    print(f"catalog -> {out}  ({len(keys)} tables; give it to routing-gate --catalog, "
          "score-routing --catalog, catalog-route --catalog, draft-context --tables-file)")
    return 0


def _stored_overview_of(store, table: str) -> tuple[str, str]:
    """(the overview aspect as the catalog stores it, or ""; why it is empty).
    A lookup of a stale entry answers 0 characters; get_entry on it raises,
    which killed one dry run with a traceback. Here it is a note on the
    table's line and the pull goes on."""
    entry = store.resolve(table)
    if not entry:
        return "", "no entry"
    try:
        return store.stored_overview(entry) or "", "no overview aspect"
    except Exception as error:  # noqa: BLE001 - one table's read, reported on its line
        from ..catalog import _is_not_found
        if _is_not_found(error):
            return "", "no entry at its built name"
        return "", f"overview read failed: {type(error).__name__}: {str(error)[:80]}"


def _cmd_catalog_pull(args: argparse.Namespace) -> int:
    """Read each table's document out of a live catalog into a directory, so
    the arm is a file anyone can re-run without credentials. `--out` gets
    the served bundle, byte-exact: YAML text with the overview inside it
    as a quoted scalar, what an agent reads and not a file a person can
    edit or push back. `--pages` gets the stored overview aspect with the
    push stamp removed, the file a person edits and `catalog-push --docs`
    sends back. Free: catalog reads are metadata calls, not billed queries.

    Every table is read twice, the served bundle and the stored aspect, and
    the two lengths are compared. A page longer than the budget is served as
    a few hundred characters of its opening with no error, so the served
    length on its own cannot say whether the entry is thin or the reader's
    budget is too low. The pull does not retry at a higher budget by itself:
    that would hide what this caller's readers are getting. It names the
    flag and a value that would work instead."""
    from ..catalog import (KnowledgeCatalogStore, ScopeCheckFailed, budget_that_serves,
                          short_serve_note, transport_for)
    from ..push import unstamped
    tables = [t.strip() for t in (args.tables or "").split(",") if t.strip()]
    if args.tables_file:
        tables += _read_table_list(args.tables_file)
    if not tables:
        print("catalog-pull needs --tables A.B,C.D or --tables-file FILE")
        return 2
    store = KnowledgeCatalogStore(
        transport_for(args.project, args.location), project=args.project, location=args.location,
        entry_group=args.entry_group, entry_id_template=args.entry_id,
        entry_id_pattern=args.entry_pattern, context_budget=args.budget)
    if store.entry_id_template is None:
        # the search path has to prove its scoping first; a built name is
        # checked by reading the first one instead
        try:
            store.check_scope(args.known_good_table or tables[0])
        except ScopeCheckFailed as failed:
            print(failed)
            return 2
    out = pathlib.Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    pages_dir = pathlib.Path(args.pages) if args.pages else None
    if pages_dir:
        pages_dir.mkdir(parents=True, exist_ok=True)
    joiner = "." if args.name_style == "dot" else "__"
    lengths = []
    pages_written = 0
    short_serves = []                   # (table, served characters, stored characters)
    nothing_at_all = []                 # served nothing and stores nothing either
    for table in tables:
        text = store.document_for(table)
        dataset, _, name = table.rpartition(".")
        filename = f"{dataset}{joiner}{name}.md" if dataset else f"{name}.md"
        if text:                      # no file for nothing: an empty file reads as a document
            (out / filename).write_text(text)
        lengths.append((table, len(text)))
        line = f"  {table}: {len(text)} chars" + ("   (nothing found)" if not text else "")
        # the stored aspect, through the same read the push verifies with, for
        # every table and not only for --pages: it is the only thing that says
        # whether a short served body is a thin entry or an unserved page
        overview, note = _stored_overview_of(store, table)
        if pages_dir:
            if overview:
                page = unstamped(overview)
                (pages_dir / filename).write_text(page if page.endswith("\n") else page + "\n")
                pages_written += 1
                line += f"   overview {len(overview)} chars -> {pages_dir / filename}"
            else:
                line += f"   ({note})"
        short = short_serve_note(len(text), len(overview), args.budget)
        if short:
            short_serves.append((table, len(text), len(overview)))
            line += f"   {short}"
        if not text and not overview:
            nothing_at_all.append(table)
        print(line)
    found = [n for _, n in lengths if n]
    print(f"pulled {len(found)} of {len(tables)} documents -> {out}   "
          f"(shortest {min(found) if found else 0}, longest {max(found) if found else 0} chars; "
          f"budget {args.budget})")
    print("the files under --out are the served bundle (YAML text, what an agent gets; kept "
          "byte-exact); --pages writes the editable overview")
    if pages_dir:
        print(f"pages -> {pages_dir} ({pages_written} of {len(tables)} tables carry an overview; "
              f"edit, review, then catalog-push --docs {pages_dir})")
    if short_serves:
        named = ", ".join(f"{table} {served} of {stored}" for table, served, stored in short_serves[:5])
        more = len(short_serves) - 5
        largest = max(stored for _, _, stored in short_serves)
        print(f"  {len(short_serves)} of {len(tables)} tables were served less than their entry "
              f"stores at budget {args.budget}: {named}"
              + (f", and {more} more" if more > 0 else ""))
        print(f"  the pages are in the catalog and a reader is not getting them; pull again with "
              f"--budget {budget_that_serves(largest)} to serve the largest of them")
        # a reader who checks the new lengths finds served above stored and
        # reads it as still broken; it is what a whole page looks like
        print("  once a page is served whole, its bundle is LARGER than the stored overview, "
              "because the bundle carries the schema too; that is not a defect")
    if len(found) < len(tables):
        # one table missing is one table; every built name missing is the
        # template, the project or the location, and then nothing was pulled
        mismatch = store.template_mismatch()
        if mismatch:
            print(mismatch)
            return 2
    # only for a table that served nothing AND stores nothing: one that served
    # nothing while its entry holds a page is on the short serve list above,
    # and this advice would send its reader after a spelling
    if nothing_at_all:
        if store.entry_id_template:
            print("  a table with nothing found has no entry at its built name in this group, or "
                  "no overview: check the dataset.table spelling; catalog-list --entry-group "
                  f"{store.entry_group} shows the group's tables")
        else:
            print("  a table with nothing found is not documented in the catalog, or the search "
                  "term does not match its entry: --entry-pattern sets the term")
    return 0


def _cmd_catalog_route(args: argparse.Namespace) -> int:
    """Route each question through the catalog's search and hand the model
    only those tables' documents. Three files: the routes, the per-question
    context generate reads, and a routing CSV score-routing grades. Free."""
    import json as _json
    from collections import Counter
    from ..catalog import KnowledgeCatalogStore, transport_for
    from ..context import DirectoryContextSource
    from ..mine import tables_named
    if "{question}" not in args.search_pattern:
        print("--search-pattern must contain {question}")
        return 2
    with open(args.questions, newline="") as handle:
        reader = csv.DictReader(handle)
        _require_columns(args.questions, reader, ("id", "question"),
                         "a golds or questions CSV; gold_sql is optional and fills gold_table")
        rows = list(reader)
    keep = _load_catalog(args.catalog) if args.catalog else None
    store = KnowledgeCatalogStore(transport_for(args.project, args.location),
                                  entry_group=args.entry_group, search_pattern=args.search_pattern)
    routes: dict[str, list[str]] = {}
    dropped_by_question: dict[str, list[str]] = {}
    outside_by_question: dict[str, list[str]] = {}
    for row in rows:
        dropped: list[str] = []
        outside: list[str] = []
        routes[row["id"]] = store.route(row["question"], top=args.top, within=args.within,
                                        keep=keep, dropped=dropped, outside_group=outside)
        if dropped:
            dropped_by_question[row["id"]] = dropped
        if outside:
            outside_by_question[row["id"]] = outside
    source = DirectoryContextSource(args.docs, routes)
    context = {row["id"]: source.for_question(row["id"], row["question"]) for row in rows}
    # under a workspace the recorder set these into the run directory
    args.routes_out = args.routes_out or "routes.json"
    args.context_out = args.context_out or "context_per_question.json"
    args.routing_out = args.routing_out or "routing.csv"
    pathlib.Path(args.routes_out).write_text(_json.dumps(routes, indent=1))
    pathlib.Path(args.context_out).write_text(_json.dumps(context, indent=1))
    from ..csv_safe import csv_safe_row

    with open(args.routing_out, "w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["id", "question", "gold_table", "pred_table"])
        for row in rows:
            named = tables_named(row.get("gold_sql", "")) if row.get("gold_sql") else []
            writer.writerow(csv_safe_row([row["id"], row["question"], named[0] if named else "",
                             (routes[row["id"]] or [""])[0]]))
    unrouted = sum(1 for r in routes.values() if not r)
    empty = sum(1 for text in context.values() if not text)
    chars = [len(t) for t in context.values() if t]
    print(f"routed {len(rows)} questions, top {args.top}: {unrouted} with no table found, "
          f"{empty} with no document for their tables; context "
          f"{min(chars) if chars else 0} to {max(chars) if chars else 0} chars, "
          f"mean {int(sum(chars) / len(chars)) if chars else 0}")
    if outside_by_question:
        by_table = Counter(t for found in outside_by_question.values() for t in found)
        named = ", ".join(f"{table} ({n})" for table, n in by_table.most_common(5))
        print(f"dropped {sum(by_table.values())} routed tables outside --entry-group "
              f"{args.entry_group}, {len(outside_by_question)} questions affected: {named}")
    if dropped_by_question:
        # what the search keeps returning that the routing cannot score:
        # a scratch dataset, a copy, a table the catalog list left out
        by_table = Counter(t for found in dropped_by_question.values() for t in found)
        named = ", ".join(f"{table} ({n})" for table, n in by_table.most_common(5))
        print(f"dropped {sum(by_table.values())} routed tables not in --catalog, "
              f"{len(dropped_by_question)} questions affected: {named}")
    print(f"  routes -> {args.routes_out}   context -> {args.context_out}   routing -> {args.routing_out}")
    print(f"  grade the router first: score-routing --predictions {args.routing_out} --catalog CATALOG")
    print(f"  the arm: generate ... --context-per-question {args.context_out}; then leak "
          f"--context-per-question {args.context_out}")
    return 0


def _cmd_catalog_push(args: argparse.Namespace) -> int:
    """Reviewed pages, rule lines and worked examples into the catalog, every
    write read back through the same call a reader uses. Free: metadata
    writes are not billed. Never deletes; --dry-run prints the plan. One
    push per workspace at a time (a lock file); a killed push leaves a
    manifest and is resumed by running it again."""
    from ..catalog import KnowledgeCatalogStore, ScopeCheckFailed, transport_for
    from ..push import (PushAlreadyRunning, examples_in_bank, format_summary, page_record, pages_in,
                       previous_records, push, stamp, take_push_lock, term_lines, verify_written,
                       write_manifest)
    tables = [t.strip() for t in (args.tables or "").split(",") if t.strip()] or None
    pages, bare_skipped = pages_in(args.docs, tables)
    if not pages and not args.rules and not args.examples:
        print(f"nothing to push: no <dataset>.<table>.md pages under {args.docs}"
              + (f" ({bare_skipped} bare <table>.md pages cannot be resolved in a catalog)" if bare_skipped else ""))
        return 2
    terms: list = []
    skipped_lines = 0
    if args.rules:
        terms, skipped_lines = term_lines(pathlib.Path(args.rules).read_text(), list(pages))
    examples: list = []
    if args.examples:
        examples = examples_in_bank(json.loads(pathlib.Path(args.examples).read_text()))
    holdout_rows, holdout_path = _holdout_rows_for(args)
    store = KnowledgeCatalogStore(transport_for(args.project, args.location),
                                  project=args.project, location=args.location,
                                  entry_group=args.entry_group, entry_id_template=args.entry_id,
                                  entry_id_pattern=args.entry_pattern, context_budget=args.budget)
    known = next(iter(pages), None) or (terms[0].get("table") if terms else None)
    if known and store.entry_id_template is None:
        # the search path has to prove its scoping first; a built name is
        # checked by reading the first one instead
        try:
            store.check_scope(known)
        except ScopeCheckFailed as failed:
            print(failed)
            return 2
    if args.verify_only:
        # what a reader sees now, for every page: the come-back-later command
        # when the index lagged at push time; the read-back phase alone. A
        # draft is skipped exactly as the push skips it, because reading back
        # a page that was never pushed reported every draft as failed
        from ..draft import DRAFT_MARK
        drafts = [key for key, text in pages.items()
                  if not args.allow_draft and DRAFT_MARK in text]
        pushed = {key: text for key, text in pages.items() if key not in drafts}
        pending, failed = [], 0
        for key, text in pushed.items():
            entry_name = store.resolve(key)
            if not entry_name:
                print(f"  {key}: no entry"); failed += 1; continue
            pending.append((page_record(key, text, entry_name), stamp(text)[1]))
        mismatch = store.template_mismatch()
        if mismatch:
            print(mismatch)
            return 2
        verify_written(store, pending, attempts=args.attempts, progress=_stderr_line)
        for entry, _ in pending:
            print(f"  {entry['key']}: {entry['verify']} after {entry['attempts']} read(s), "
                  f"chars seen {entry['readback_chars']}"
                  + (f"; {entry['cause']}" if entry.get("cause") else ""))
            failed += entry["verify"] != "verified"
        print(f"verified {len(pushed) - failed} of {len(pushed)} pages as a reader sees them now")
        if drafts:
            named, more = ", ".join(sorted(drafts)[:5]), len(drafts) - 5
            print(f"  {len(drafts)} not pushed (drafts): {named}"
                  + (f", and {more} more" if more > 0 else "")
                  + "; they still carry the draft-context marker (review them, or --allow-draft)")
        # the bundle adds the schema and the generic aspect around the page,
        # so a reader sees more than was written on every page of a real
        # estate (99 of 99 measured); the figure is reported, never judged
        overhead = sorted(e["served_minus_written"] for e, _ in pending
                          if e.get("served_minus_written") is not None)
        if overhead:
            print(f"  served minus written: min {overhead[0]:,}, median "
                  f"{overhead[len(overhead) // 2]:,}, max {overhead[-1]:,} characters over "
                  f"{len(overhead)} verified pages (the bundle around the page)")
        if args.manifest_out:
            from ..push import PushResult, tally, write_manifest
            result = PushResult(entries=[e for e, _ in pending], counts={})
            tally(result)
            write_manifest(result, args.manifest_out,
                           {"project": args.project, "location": args.location, "docs": args.docs,
                            "mode": "verify-only",
                            "started_at": dt.datetime.now().isoformat(timespec="seconds")},
                           status="verified")
            print(f"  manifest -> {args.manifest_out}")
        return 1 if failed else 0
    previous_out = pathlib.Path(args.previous_out) if args.previous_out else None
    from ..push import PushResult
    result = PushResult(entries=[], counts={})
    meta = {"project": args.project, "location": args.location, "docs": args.docs,
            "rules": args.rules, "examples": args.examples, "holdout": holdout_path,
            "mode": "dry-run" if args.dry_run else "push", "started_at": dt.datetime.now().isoformat(timespec="seconds"),
            "rule_lines_not_terms": skipped_lines}
    lock = None if args.dry_run else _push_lock_path(args)
    if lock:
        try:
            note = take_push_lock(lock, {"pid": os.getpid(), "started_at": meta["started_at"],
                                         "project": args.project, "location": args.location,
                                         "entry_group": args.entry_group})
        except PushAlreadyRunning as busy:
            print(busy)
            return 2
        if note:
            print(note)
    try:
        with _exit_on_signals():
            result = push(store, pages=pages, terms=terms, examples=examples, holdout_rows=holdout_rows,
                          glossary_id=args.glossary, query_group=args.query_group, attempts=args.attempts,
                          dry_run=args.dry_run, allow_draft=args.allow_draft, read_budget=args.budget,
                          previous_out=previous_out, bare_skipped=bare_skipped, result=result,
                          progress=_stderr_line)
    except BaseException as stopped:
        _report_stopped(stopped, result, pages, meta, args)
        raise
    finally:
        if lock:
            lock.unlink(missing_ok=True)
    if args.manifest_out:
        # a resumed push writes the same file: keep the records of the pages
        # the runs before it wrote, so the last manifest is the whole push. A
        # dry run's plan is not merged into what a real push recorded.
        write_manifest(result, args.manifest_out, meta, status="plan" if args.dry_run else "complete",
                       previous=[] if args.dry_run else previous_records(args.manifest_out))
    print(format_summary(result))
    if args.dry_run and not result.counts.get("refused"):
        # the targets, so a person checks where each page lands before a
        # real push: an earlier resolve put 12 pages on a sibling's entry
        print("  where each page would go:")
        for entry in result.entries:
            if entry["kind"] != "page":
                continue
            target = (f"{_short_entry(entry['entry_name'])}  {entry['status']}" if entry["entry_name"]
                      else entry["status"])
            print(f"  {entry['key']} -> {target} ({entry['chars']:,} chars)")
    if args.manifest_out:
        print(f"  {'plan' if args.dry_run else 'manifest'} -> {args.manifest_out}")
    if not args.dry_run and result.counts.get("written"):
        print("  next: catalog-pull --tables <the pushed keys> --out docs_served/ shows what a reader "
              "sees now; then catalog-route against that directory")
    if args.dry_run:
        # record_run skips dry runs; a person looking for the run under
        # runs/ afterwards should have been told
        print("dry run: nothing written; not recorded in the workspace (a real push is)")
    args.telemetry = {k: v for k, v in result.counts.items() if isinstance(v, (int, str, bool, type(None)))}
    if result.counts.get("refused"):
        return 2
    return 1 if result.counts.get("failed") else 0


def _cmd_catalog_rollback(args: argparse.Namespace) -> int:
    """Push back what a previous `spec-push` replaced.

    Not a catalog operation: Knowledge Catalog has no undo, so this writes the
    old bytes again. It only works because the push saved them.
    """
    from ..rollback import load, plan

    records = load(args.previous)
    store = _catalog_store(args)
    live = {}
    for record in records:
        entry = record.get("entry") or store.resolve(record["table"])
        if not entry:
            continue
        held = store.read_entry(entry)
        live[record["table"]] = {"overview": held.get("overview"),
                                 "queries": held.get("queries")}

    decided = plan(records, live)
    print(decided.text())
    if args.dry_run:
        print("\n--dry-run: nothing was written")
        return 0
    if not decided.restore:
        return 1 if decided.refused else 0

    from ..catalog import OVERVIEW_ASPECT_KEY, QUERIES_ASPECT_KEY
    by_table = {record["table"]: record for record in records}
    for table, content in decided.restore:
        entry = by_table[table].get("entry") or store.resolve(table)
        page = content.get("overview")
        if page:
            store.write_overview(entry, page)
        else:
            # There was no page before the push, so putting one back means
            # taking the aspect OFF. Writing an empty string instead leaves an
            # empty page, which is not the same thing and reads as curated.
            store.transport.remove_aspect(entry, OVERVIEW_ASPECT_KEY)

        # The worked examples, which this loop used to walk straight past. A
        # push writes them and a rollback left every one of them on the entry
        # for good. On an estate whose queries aspect was empty before the
        # push that is our content living in their catalog with nothing to
        # remove it, which is the opposite of what a rollback promises.
        #
        # Always remove first. write_queries MERGES by SQL text, so writing
        # the saved rows over the pushed ones adds to them and removes
        # nothing: the only way back to "no rows" is taking the aspect off,
        # and the only way back to "these rows" is taking it off and writing
        # them again.
        rows = content.get("queries")
        store.transport.remove_aspect(entry, QUERIES_ASPECT_KEY)
        if rows:
            store.transport.write_queries(entry, rows)
    removed = sum(1 for _t, c in decided.restore if not c.get("queries"))
    print(f"\nrestored {len(decided.restore)} entry/entries"
          + (f"; the queries aspect was taken off {removed} of them, because there "
             "were no worked examples on it before the push" if removed else ""))
    return 1 if decided.refused else 0


def _cmd_spec_push(args: argparse.Namespace) -> int:
    """A spec repo into Knowledge Catalog, then read back and compared.

    The write and the check are one command because a write nobody read back
    is the failure this tool exists to catch. The check is not a formality:
    the catalog cuts an over-long overview silently, and an aspect write that
    returns 200 can store something else.
    """
    from ..export import build_arms, read_catalog, read_spec, write_catalog

    from ..export import rename_tables

    spec = read_spec(args.spec)
    print(spec.summary())
    mapping = _room_mapping(args, spec)
    if mapping:
        spec = rename_tables(spec, mapping)
        print(f"  written about {len(mapping)} evaluation view(s) instead of "
              "the production tables")
    tables = args.tables or spec.tables
    if not tables:
        print("nothing to write: the spec names no tables and none were given")
        return 2

    store = _catalog_store(args)
    before = build_arms(spec, tables, args.model)[1]
    print(f"\nspec arm {before.arm_id}")

    report = write_catalog(store, spec, tables,
                           examples=not args.no_examples,
                           dry_run=args.dry_run,
                           prune_terms=args.prune_terms,
                           previous_out=args.previous_out)
    print("")
    print(report.text())
    if args.dry_run:
        print("--dry-run: nothing was written")
        return 0

    # What a READER gets, which is a different call from what the catalog
    # holds and does not agree with it: the aspect cuts silently past 100 KiB
    # and the bundle can be cut by a budget. A push that only checks what is
    # held reports success on a page nobody can read.
    if not args.no_served_check:
        from ..served import check, summary
        print("")
        print(summary(check(store, tables)))

    # Against what was WRITTEN, not against the input. Comparing to the input
    # would fail every time something was refused, and a check that always
    # fails is a check a person learns to ignore.
    expected = build_arms(report.stored, tables, args.model)[1]
    after = build_arms(read_catalog(store, tables), tables, args.model)[1]
    print(f"\nwritable part of the spec {expected.arm_id}, read back {after.arm_id}")
    if after.arm_id != expected.arm_id:
        print("  the catalog does NOT read back as what was written. A round "
              "in catalog mode would not be the same experiment as one in "
              "file mode, so it is refused rather than reported as a "
              "difference somebody has to notice.")
        return 1
    print("  the catalog reads back as what was written")
    if expected.arm_id != before.arm_id:
        print(f"  it is NOT the whole spec: the arm from files is "
              f"{before.arm_id}. Everything refused above is missing from "
              "the catalog arm, so a round in catalog mode measures less "
              "context than one in file mode")

    if args.provenance:
        _write_provenance(store, tables, args, expected)
    return 0


def _cmd_evalroom(args: argparse.Namespace) -> int:
    from ..evalproject import arm_tables, billing_warning, plan
    try:
        room = plan(args.eval_project, args.dataset, args.tables, location=args.location)
    except ValueError as error:
        print(str(error))
        return 2
    print(room.text())
    print("")
    print("the arms then reference these, never the production tables:")
    for name in arm_tables(args.eval_project, args.dataset, args.tables):
        print(f"  {name}")
    warning = billing_warning(args.eval_project, args.harness_project)
    if warning:
        print("")
        print(f"warning: {warning}")
    return 0


def _cmd_sentinel(args: argparse.Namespace) -> int:
    from ..sentinel import materials, plan, probe, report
    mats = materials(args.table, column=args.column, join_partner=args.join_partner)
    if not args.run:
        print(plan(mats, args.table))
        print("")
        print("nothing was written and nothing was asked. Add --run once the writes "
              "above are in place.")
        return 0
    if not args.project:
        print("sentinel --run needs --project: the chat calls are billed to it")
        return 2
    from ..backends import refuse_forbidden_project
    refuse_forbidden_project(args.project, "the sentinel's chat calls")
    from ..runners import Arm
    from ..runners.ca_api import CaApiRunner
    runner = _make_ca_runner(CaApiRunner, args, "the sentinel's chat calls")
    bare = Arm(label="bare", tables=[args.table], model_alias=args.model)
    if not bare.is_bare():
        raise AssertionError("the probe's arm must carry table references and nothing else")
    print(f"asking {len(mats)} question(s) against a bare arm over {args.table}")
    sheet = runner.cost_sheet(n_questions=len(mats), n_arms=1, k=1)
    print(sheet.line())
    budget_stop = _check_sheet_budget(args, sheet, "sentinel")
    if budget_stop is not None:
        return budget_stop
    stop = _paid_gate(args, "the sentinel probe", estimated_usd=sheet.usd_estimate)
    if stop is not None:
        return stop
    per_call_usd = (
        getattr(args, "usd_per_call", None)
        or (sheet.usd_estimate / sheet.calls
            if sheet.usd_estimate is not None and sheet.calls else None)
    )
    print("")
    print(report(probe(
        mats,
        lambda question: runner.ask(question, bare),
        budget_usd=args.budget,
        usd_per_call=per_call_usd,
    )))
    return 0
