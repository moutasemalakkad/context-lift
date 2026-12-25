# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Top-level argument parser construction and CLI entrypoint."""

import argparse
import contextlib
import json
import os
import pathlib
import sys

from ..backends_db import (DEFAULT_MAX_BYTES)
from ..leakage import SPLIT_SEED
from .. import identity

import io
from .common import (
    CONVENTION_MIN_TIMES,
    DB_HELP,
    DEFAULT_ROW_CAP,
    _add_dataset_scope_flags,
    _add_run_flags,
    _add_warehouse_flags,
    _byte_size,
)
from .eval_cmds import (
    _cmd_ablate,
    _cmd_arms,
    _cmd_attribute,
    _cmd_audit_golds,
    _cmd_bisect,
    _cmd_classes,
    _cmd_climb,
    _cmd_gate,
    _cmd_generate,
    _cmd_leak,
    _cmd_lint,
    _cmd_round,
    _cmd_routing_gate,
    _cmd_score,
    _cmd_score_routing,
    _cmd_semantic,
    _cmd_triage,
)
from .curate_cmds import (
    _cmd_build_examples,
    _cmd_context_write,
    _cmd_curate_examples,
    _cmd_draft_context,
    _cmd_draft_rules,
    _cmd_log,
    _cmd_mine,
    _cmd_mine_context,
    _cmd_profile,
    _cmd_review,
    _cmd_rewrite_questions,
    _cmd_schema,
    _cmd_split,
)
from .catalog_cmds import (
    _cmd_catalog_list,
    _cmd_catalog_pull,
    _cmd_catalog_push,
    _cmd_catalog_rollback,
    _cmd_catalog_route,
    _cmd_evalroom,
    _cmd_sentinel,
    _cmd_spec_push,
)
from .workspace_cmds import (
    _cmd_bundle,
    _cmd_demo,
    _cmd_doctor,
    _cmd_history,
    _cmd_import,
    _cmd_index,
    _cmd_next,
    _cmd_pin,
    _cmd_share,
    _cmd_worklist,
)
from .tools_cmds import (
    _cmd_compile,
    _cmd_doc_coverage,
    _cmd_estate_shape,
    _cmd_export_otel,
    _cmd_ingest_failures,
    _cmd_init,
    _cmd_pr_summary,
    _cmd_resolvable_lift,
    _cmd_scan,
    _cmd_serve_mcp,
    _cmd_spec_schema,
    _cmd_suggest,
    _cmd_verify_attestation,
    _cmd_xray,
)



# The eight verbs that complete ONE measurement, in the order a person runs
# them. Everything else still works and still has its own --help; it is only
# left out of the default listing.
#
# Why this line and not another: these eight are what it takes to get from
# nothing to a verdict. `classes`, `attribute` and `history` are what you run
# AFTER you have a result, so they are a second step rather than a first one,
# and `next` points at them when the time comes. The epilog names them anyway,
# because a verb nobody can find is a verb nobody uses.
#
# Chosen over the M10 spec's "the rest under `advanced`". Moving forty verbs to
# `contextlift advanced <verb>` would rename every command in the docs and in
# every script already written against them, to fix a help page. Same benefit,
# no breakage: every verb keeps its name.
CORE_VERBS = ("demo", "doctor", "gate", "split", "lint", "round", "bundle", "next")


# WHY THERE ARE FORTY-EIGHT, answered by grouping rather than by deleting.
#
# The question "why do we have 48 commands" has a real answer -- they are eight
# stages plus six small families of tools -- and a flat braced list of 48 hides
# it completely. Measured 2026-09-14: 14 of the 48 are mentioned by NO
# document, test, script or example. The problem was never that they exist, it
# was that most of them are invisible.
#
# Deleting was considered and refused for now: a verb removed breaks every
# script already written against it, and a reference count cannot tell a tool
# somebody relies on from one nobody has needed yet. Grouping costs nothing and
# breaks nothing.
#
# THE TEST IS THE POINT. Every verb must appear in exactly one group below, so
# adding a forty-ninth forces a decision about where it belongs -- which is the
# only thing that stops 48 becoming 60.
VERB_GROUPS: dict[str, tuple[str, ...]] = {
    "the eight that complete one measurement": CORE_VERBS,
    "after you have a result": ("classes", "attribute", "history", "bisect",
                                "triage", "worklist", "climb", "suggest"),
    "build a question set": ("init", "xray", "log", "mine", "review", "ingest-failures",
                             "draft-context", "draft-rules", "rewrite-questions",
                             "audit-golds", "curate-examples", "build-examples",
                             "mine-context", "context-write", "estate-shape",
                             "doc-coverage", "resolvable-lift"),
    "ask and score by hand": ("generate", "score", "ablate", "arms", "leak",
                              "import"),
    "write context into a catalog and read it back": ("catalog-push", "catalog-pull", "catalog-list",
                          "catalog-route", "catalog-rollback", "spec-push",
                          "semantic", "compile", "serve-mcp", "eval-room"),
    "look at the warehouse": ("schema", "profile", "sentinel", "spec-schema"),
    "retrieval, when context is chosen per question": (
        "routing-gate", "score-routing"),
    "keep a record": ("index", "pin", "share", "scan", "pr-summary",
                      "verify-attestation", "export-otel"),
}


def grouped_verbs(choices) -> str:
    """The verb list as families, for `--help-all`.

    A verb in no group is printed under "not yet grouped" rather than dropped,
    because a help page that silently omits a command is worse than an untidy
    one. The test asserts that list is empty.
    """
    seen = set()
    lines = []
    for title, verbs in VERB_GROUPS.items():
        here = [v for v in verbs if v in choices]
        if not here:
            continue
        seen.update(here)
        lines.append(f"  {title}:")
        for i in range(0, len(here), 4):
            lines.append("    " + "  ".join(f"{v:<18}" for v in here[i:i + 4]).rstrip())
    missing = sorted(set(choices) - seen)
    if missing:
        lines.append("  not yet grouped:")
        lines.append("    " + "  ".join(missing))
    return "\n".join(lines)


HELP_EPILOG = """\
the eight above complete one measurement. start without writing golds:
  xray        find live SQL traps and disagreements read-only (0 LLM calls)

after you have a result:
  classes     what each KIND of context paid for, by leaving one out
  attribute   which written line moved which question
  history     what was fixed and what broke, across every round

every verb, all {total} of them:   contextlift --help-all
"""


def _cli_version() -> str:
    """Return the installed package version, falling back to context_lift.__version__."""
    from importlib.metadata import PackageNotFoundError, version as pkg_version
    from .. import __version__ as fallback_version

    try:
        return pkg_version("contextlift")
    except PackageNotFoundError:
        return fallback_version


def _build_parser(show_all: bool = False) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="contextlift",
        description="Measure whether curated context makes a data agent more "
        "accurate, and find what to fix next. Stages run in the order shown "
        "by `contextlift next`.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "-V", "--version",
        action="version",
        version=f"%(prog)s {_cli_version()}",
        help="print the contextlift version and exit")
    parser.add_argument(
        "--help-all", action="store_true",
        help="every verb, not just the eight that complete one measurement")
    parser.add_argument(
        "--workspace", default=os.environ.get("CONTEXTLIFT_WORKSPACE"),
        metavar="DIR",
        help="record this run (argv, input hashes, output copies, stdout) "
             "under DIR/runs/ and rebuild DIR/index.json; also read from "
             "$CONTEXTLIFT_WORKSPACE. The database is hashed, not copied.")
    parser.add_argument(
        "--trust-config", action="store_true", default=False,
        help=argparse.SUPPRESS)
    # `metavar` matters as much as the hiding does. Without it argparse prints
    # every choice in the usage line as one braced list, so the usage read
    # `{demo,next,eval-room,sentinel,doctor,index,...}` wrapped over two lines
    # before the description even started.
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    # Hiding is done here, once, rather than at forty-eight call sites. A
    # suppressed verb is left out of the LISTING and stays fully callable,
    # with its own --help; nothing is removed and nothing is renamed.
    _orig_add_parser = sub.add_parser

    def _wrapped_add_parser(name, **kw):
        if not show_all and name not in CORE_VERBS:
            # REMOVED, not set to argparse.SUPPRESS. argparse honours
            # SUPPRESS on a top-level action but not on a subcommand
            # choice: `add_parser` does `if 'help' in kwargs` and builds
            # the pseudo-action either way, so SUPPRESS printed as the
            # literal string `==SUPPRESS==` beside forty verbs.
            kw.pop("help", None)
        p = _orig_add_parser(name, **kw)
        p.add_argument(
            "--workspace",
            default=argparse.SUPPRESS,
            metavar="DIR",
            help=argparse.SUPPRESS,
        )
        p.add_argument(
            "--trust-config",
            action="store_true",
            default=argparse.SUPPRESS,
            help=argparse.SUPPRESS,
        )
        return p

    sub.add_parser = _wrapped_add_parser

    demo_p = sub.add_parser(
        "demo",
        help="what this tool does, in under a minute, with no key and no cloud")
    demo_p.set_defaults(func=_cmd_demo)

    next_p = sub.add_parser(
        "next", help="where the loop stands in --workspace, and the one command to run next")
    next_p.add_argument("--json", action="store_true", help="the whole state as JSON")
    next_p.add_argument(
        "--allow-manifest-commands", action="store_true",
        help="explicit opt-in to emit runner_command strings recorded in workspace manifests")
    next_p.set_defaults(func=_cmd_next)

    scan_p = sub.add_parser(
        "scan",
        help="scan git diffs, history, or tracked files against customer secret patterns")
    scan_p.add_argument("--repo", default=None, metavar="DIR",
                        help="git repository root to scan (default: current directory)")
    scan_p.add_argument("--patterns", default=None, metavar="FILE",
                        help="pattern file with one regex per line (default: _personal/secret_patterns.txt)")
    scan_p.add_argument("--tree", action="store_true",
                        help="scan every tracked file in the working tree")
    scan_p.add_argument("--all", action="store_true",
                        help="scan the entire git commit history")
    scan_p.add_argument("--since", default=None, metavar="REF",
                        help="scan commits reachable from HEAD since REF")
    scan_p.add_argument("--format", dest="fmt", choices=("text", "sarif"), default="text",
                        help="output format: text (default) or sarif (SARIF v2.1.0 JSON)")
    scan_p.set_defaults(func=_cmd_scan)

    room_p = sub.add_parser(
        "eval-room",
        help="the statements that stand up the evaluation project: a view per table, "
             "undocumented on purpose, so a bare arm really is bare")
    room_p.add_argument("--eval-project", required=True,
                        help="the project the views and the measurement writes live in")
    room_p.add_argument("--dataset", default="room",
                        help="the dataset inside it (default: room)")
    room_p.add_argument("--tables", required=True, nargs="+", metavar="PROJECT.DATASET.TABLE",
                        help="the production tables to stand views over")
    room_p.add_argument("--location", default="US",
                        help="the BigQuery location of the evaluation dataset (default: US)")
    room_p.add_argument("--harness-project", default=None,
                        help="the project the gold gate is billed to. Leave it out and "
                             "the plan says why that matters")
    room_p.set_defaults(func=_cmd_evalroom)

    sentinel_p = sub.add_parser(
        "sentinel",
        help="does the agent read the catalog? writes a fact no data carries, asks a "
             "question that needs it, and says where the fact turned up")
    sentinel_p.add_argument("--table", required=True, metavar="PROJECT.DATASET.TABLE",
                            help="the table to probe, in the evaluation project")
    sentinel_p.add_argument("--column", default="amount",
                            help="the column whose BigQuery description carries one "
                                 "of the markers (default: amount)")
    sentinel_p.add_argument("--join-partner", default=None, metavar="PROJECT.DATASET.TABLE",
                            help="a table the probed one is often queried with. Without "
                                 "it the join channel is left out rather than shipped as "
                                 "a check that can never fire")
    sentinel_p.add_argument("--run", action="store_true",
                            help="ask the questions. Without this the command only "
                                 "prints what it would write and ask, and costs nothing")
    sentinel_p.add_argument("--project", default=None,
                            help="the project the chat calls are billed to")
    sentinel_p.add_argument("--location", default="global",
                            help="the API location (default: global)")
    sentinel_p.add_argument("--model", default="LATEST_GA_MODEL",
                            help="the model alias; the preview alias moves under you")
    sentinel_p.add_argument("--max-billed-bytes", type=int, default=None,
                            help="a ceiling on the bytes any query the agent runs may scan")
    sentinel_p.add_argument("--usd-per-call", type=float, default=None, metavar="USD",
                            help="measured per-call rate so --budget can bound this probe")
    sentinel_p.add_argument("--budget", type=float, default=None, metavar="USD",
                            help="the ceiling this probe may spend; --yes needs it, "
                                 "because a yes with no ceiling is a blank cheque")
    sentinel_p.add_argument("--yes", action="store_true",
                         help="say yes in writing instead of typing RUN at a "
                              "terminal; needs --budget, and is recorded with "
                              "the argv that carried it")
    sentinel_p.set_defaults(func=_cmd_sentinel)

    doctor_p = sub.add_parser(
        "doctor",
        help="what a run needs before it spends anything, and what a refusal means")
    doctor_p.add_argument("--project", default=None,
                          help="the billing project a run would use, checked against "
                               "CONTEXTLIFT_FORBIDDEN_PROJECTS")
    doctor_p.add_argument("--needs", nargs="+", default=[], metavar="EXTRA",
                          help="the optional extras this run will use (duckdb, yaml, postgres, "
                               "snowflake, databricks, bigquery, gemini, catalog, ca, lookml); "
                               "each is checked for import, and cloud credentials are checked "
                               "when a cloud extra is named")
    doctor_p.add_argument("--explain", default=None, metavar="MESSAGE",
                          help="paste a permission-denied message; prints the role that "
                               "grants each permission it names, and where to grant it")
    doctor_p.set_defaults(func=_cmd_doctor)

    index_p = sub.add_parser(
        "index", help="rebuild index.json from the run folders in --workspace")
    index_p.add_argument("--show", action="store_true",
                         help="print the arms table, the pins, and the holdout state")
    index_p.set_defaults(func=_cmd_index)

    pin_p = sub.add_parser(
        "pin", help="pin the baseline or candidate arm in --workspace")
    pin_p.add_argument("slot", choices=["baseline", "candidate"])
    pin_p.add_argument("id", help="a run id or an arm id from index.json")
    pin_p.set_defaults(func=_cmd_pin)

    bundle_p = sub.add_parser(
        "bundle", help="write verdict.html for the pinned comparison: one static "
                       "file, no script, opens from file://")
    bundle_p.add_argument("--out", default=None, help="default: DIR/verdict.html")
    bundle_p.add_argument("--baseline", default=None, help="arm id; default: the pin")
    bundle_p.add_argument("--candidate", default=None, help="arm id; default: the pin")
    bundle_p.add_argument("--no-rows", action="store_true",
                          help="leave the row previews (the first rows of both result sets "
                               "per wrong answer) out of verdict.html and verdict.json")
    bundle_p.add_argument("--sign-key", default=None,
                          help="HMAC signing key to verify attestation.json (defaults to $CONTEXTLIFT_SIGN_KEY)")
    bundle_p.add_argument("--attestation", default=None, metavar="FILE",
                          help="path to attestation.json (default: DIR/attestation.json)")
    bundle_p.set_defaults(func=_cmd_bundle)

    write_p = sub.add_parser(
        "context-write", help="replace context/rules.md with a reviewed draft, "
                              "as a recorded run (the manifest keeps both)")
    write_p.add_argument("--source-file", required=True, metavar="DRAFT",
                         help="the reviewed draft to install")
    write_p.add_argument("--to", default="context/rules.md",
                         help="the working rules file (default: context/rules.md)")
    write_p.add_argument("--source", default="human",
                         help="who wrote the draft: human, or draft:<model>")
    write_p.add_argument("--note", default="", help="one line on why; kept in the manifest")
    write_p.add_argument("--previous-out", default=None, metavar="FILE",
                         help="where the replaced bytes go (default: the run directory)")
    write_p.add_argument("--diff-out", default=None, metavar="FILE",
                         help="unified diff previous -> new (default: the run directory)")
    write_p.add_argument("--version-out", default=None, metavar="FILE",
                         help="version.json with the sequential number (default: the run directory)")

    profile_p = sub.add_parser(
        "profile", help="write a value dictionary: the exact values each category "
                        "column holds, for the model to use instead of guessing")
    profile_p.add_argument("--db", required=True, help=DB_HELP)
    profile_p.add_argument("--out", default=None, help="context file to write (default: values.md)")
    profile_p.add_argument("--max-values", type=int, default=20,
                           help="skip columns with more distinct values than this")
    _add_dataset_scope_flags(profile_p)
    profile_p.add_argument("--timeout", type=float, default=60.0)
    _add_warehouse_flags(profile_p, estimate=True)
    profile_p.add_argument("--yes", action="store_true",
                           help="BigQuery: confirm billed metadata queries without a TTY; needs --budget")
    profile_p.set_defaults(func=_cmd_profile)

    schema_p = sub.add_parser(
        "schema", help="write the schema text the model sees: CREATE TABLE per table "
                       "(BigQuery: from INFORMATION_SCHEMA, descriptions as comments)")
    schema_p.add_argument("--db", required=True, help=DB_HELP)
    schema_p.add_argument("--out", default=None, help="text file to write (default: schema.txt)")
    schema_p.add_argument("--tables", default=None, metavar="A,B",
                          help="only these tables (comma-separated): `orders` in every dataset "
                               "read, or `dataset.orders` in that one")
    _add_dataset_scope_flags(schema_p)
    schema_p.add_argument("--timeout", type=float, default=60.0)
    _add_warehouse_flags(schema_p, estimate=True)
    schema_p.add_argument("--yes", action="store_true",
                          help="BigQuery: confirm billed metadata queries without a TTY; needs --budget")
    schema_p.set_defaults(func=_cmd_schema)

    draft_p = sub.add_parser(
        "draft-context", help="draft one document per table from the schema, into a "
                              "directory a routing context source reads; no model, no rows")
    draft_p.add_argument("--db", required=True, help=DB_HELP)
    draft_p.add_argument("--out", required=True, metavar="DIR",
                         help="directory for <dataset>.<table>.md, one per table")
    draft_p.add_argument("--tables", default=None, metavar="A,B",
                         help="only these tables (comma-separated): `orders` in every dataset "
                              "read, or `dataset.orders` in that one")
    _add_dataset_scope_flags(draft_p)
    draft_p.add_argument("--name-style", choices=("dot", "underscore"), default="dot",
                         help="dataset.table.md (default) or dataset__table.md, the entry "
                              "id shape a catalog push may need")
    draft_p.add_argument("--timeout", type=float, default=60.0)
    _add_warehouse_flags(draft_p, estimate=True)
    draft_p.add_argument("--yes", action="store_true",
                         help="BigQuery: confirm billed metadata queries without a TTY; needs --budget")
    draft_p.set_defaults(func=_cmd_draft_context)

    pull_p = sub.add_parser(
        "catalog-pull", help="read each table's document out of a live Knowledge Catalog "
                             "into a directory (free; needs the [catalog] extra)")
    pull_p.add_argument("--project", required=True, help="project id or number that owns the catalog")
    pull_p.add_argument("--entry-group", default="@bigquery",
                        help="the entry group the tables' entries live in (default @bigquery, BigQuery's own "
                             "entries; a custom group takes its id shape from --entry-id)")
    pull_p.add_argument("--entry-id", default=None, metavar="TEMPLATE",
                        help="the entry id inside the group as a template of {dataset}, {table} and {project}; "
                             "default for @bigquery is BigQuery's own shape; with it nothing is searched "
                             "(the custom groups measured: '{dataset}__{table}')")
    pull_p.add_argument("--location", required=True,
                        help="the dataset's location, e.g. us; one pull per region on a "
                             "multi-region estate")
    pull_p.add_argument("--tables", default=None, metavar="A.B,C.D",
                        help="dataset.table names to pull (comma-separated)")
    pull_p.add_argument("--tables-file", default=None, metavar="FILE",
                        help="dataset.table names to pull, one per line, #-comments skipped: "
                             "what catalog-list writes")
    pull_p.add_argument("--out", required=True, metavar="DIR",
                        help="directory for one file per table: the served bundle, YAML text, "
                             "kept byte-exact (the arm; not a file to edit)")
    pull_p.add_argument("--pages", default=None, metavar="DIR",
                        help="also write each table's stored overview, push stamp removed, as "
                             "<dataset>.<table>.md: the file a person edits, reviews, and "
                             "catalog-push --docs DIR sends back")
    pull_p.add_argument("--entry-pattern", default="name:{table} type=table",
                        help="the search term for a table, used only when no entry id shape is known "
                             "(a custom group without --entry-id); on the auto group "
                             "name:{dataset}.{table} returns nothing, use {table}")
    pull_p.add_argument("--known-good-table", default=None,
                        help="a table that must resolve, to prove the search is scoped "
                             "(search path only; default: the first of --tables)")
    pull_p.add_argument("--budget", type=int, default=60000,
                        help="context_budget passed to the lookup (default 60000, the shared read "
                             "budget); on one estate a page longer than the budget came back as a "
                             "few hundred characters of its opening with no error, so the pull "
                             "compares what is served against what the entry stores and says so")
    pull_p.add_argument("--name-style", choices=("dot", "underscore"), default="dot")
    pull_p.set_defaults(func=_cmd_catalog_pull)

    route_p = sub.add_parser(
        "catalog-route", help="route each question through Knowledge Catalog search and "
                              "write the per-question context generate reads (free)")
    route_p.add_argument("--project", required=True, help="project id or number that owns the catalog")
    route_p.add_argument("--entry-group", default=None,
                        help="keep only tables whose entry lives in this group (e.g. @bigquery, or a custom "
                             "group); the dropped ones are counted and named. The filter is on the entry "
                             "names the search returns: a group predicate inside the query answered zero "
                             "results in keyword mode on the estate measured. Without it every group counts")
    route_p.add_argument("--location", required=True,
                         help="the dataset's location, e.g. us; one route per region on a "
                              "multi-region estate")
    route_p.add_argument("--questions", required=True, help="CSV with id, question[, gold_sql]")
    route_p.add_argument("--docs", required=True, metavar="DIR",
                         help="documents from catalog-pull or draft-context, one per table")
    route_p.add_argument("--top", type=int, default=3, help="tables per question (default 3)")
    route_p.add_argument("--within", default=None, metavar="DATASET", nargs="+", action="extend",
                         help="keep only tables of these datasets; list them after one flag "
                              "or repeat the flag")
    route_p.add_argument("--catalog", default=None, metavar="FILE",
                         help="the table list the routing is graded against (catalog-list's file): "
                              "a routed table outside it is dropped before the top-N cut, and the "
                              "dropped ones are named")
    route_p.add_argument("--search-pattern", default="{question} type=table", metavar="PATTERN",
                         help="what is sent to the catalog's search for each question; must "
                              "contain {question} (default: '{question} type=table', which keeps "
                              "glossary terms out of BigQuery's own entries)")
    route_p.add_argument("--routes-out", default=None, help="JSON, id -> routed tables (default: routes.json)")
    route_p.add_argument("--context-out", default=None,
                         help="JSON, id -> the routed tables' documents (default: context_per_question.json)")
    route_p.add_argument("--routing-out", default=None,
                         help="id, question, gold_table (primary table of gold_sql), pred_table "
                              "(default: routing.csv)")
    route_p.set_defaults(func=_cmd_catalog_route)

    review_p = sub.add_parser(
        "review", help="the human review between mine and gate: prepare the sheet and "
                       "its document, let a model draft it (--draft), or finish it into "
                       "golds (refuses while any row is undecided)")
    review_p.add_argument("--candidates", default=None, help="candidates.csv from mine: prepare")
    review_p.add_argument("--sheet", default=None, help="the review.csv: finish, or --draft")
    review_p.add_argument("--out", default=None,
                          help="directory or .csv path for the sheet (prepare), or the golds CSV (finish); "
                               "not used with --draft")
    review_p.add_argument(
        "--harvest", action="store_true",
        help="turn the reviewer's `comment` cells into candidate rule lines "
             "and print them as a DRAFT a person approves. Never written to "
             "the spec on its own: this is an LLM stage and gets the same "
             "treatment as every other one. Pass --golds and every drafted "
             "line is checked by the leak gate first, because a comment on a "
             "scored question can quote its answer")
    review_p.add_argument(
        "--golds", default=None, metavar="FILE",
        help="the scored questions, so --harvest can refuse a drafted line "
             "that quotes one")
    review_p.add_argument(
        "--agreement", action="store_true",
        help="print how often the person and the model agreed, on rows a person "
             "decided (source reviewed) and the model drafted. On one estate two "
             "models kept 25.4%% and 53.1%% of the same candidates; only a person "
             "correcting rows settles which. Untouched drafts report 0 "
             "human-reviewed rows, never a rate")
    review_p.add_argument(
        "--html", action="store_true",
        help="also write steward_review.html beside the sheet: one offline file a "
             "business steward reads (the answer in plain words, a masked preview, "
             "the SQL folded away) and fills in, saving decisions.json. With "
             "--candidates it is written at prepare time; with --sheet alone it is "
             "written for an existing sheet")
    review_p.add_argument(
        "--db", default=None,
        help=f"{DB_HELP}; optional with --html to run read-only 5-row masked result previews")
    review_p.add_argument(
        "--domain", default=None, metavar="NAME",
        help="filter or label the steward review pack for one business domain")
    review_p.add_argument(
        "--import-decisions", default=None, metavar="decisions.json",
        help="read a steward's decisions.json back into --sheet: approve becomes "
             "keep yes, a wrong definition becomes keep no with the steward's note "
             "in comment, and every imported row is marked reviewed by a person, so "
             "--agreement and --harvest read it")
    review_p.add_argument("--draft", action="store_true",
                          help="a model decides the empty keep rows of --sheet, accept or reject "
                               "with a reason, never the SQL or the question; the sheet is "
                               "rewritten in place and every verdict carries a caveat until a "
                               "person re-reviews")
    review_p.add_argument(
        "--question-model", default=None, metavar="NAME",
        help="the model that DRAFTED the questions. --draft refuses when it "
             "is the same family as --model, because a family checking its "
             "own work shares its blind spots")
    review_p.add_argument(
        "--allow-self-review", action="store_true",
        help="draft anyway when the reviewer may not be independent. The "
             "refusal exists because the drafter's mistake is the one the "
             "reviewer is least likely to see")
    review_p.add_argument("--batch", type=int, default=10, help="rows per model call (--draft)")
    review_p.add_argument("--backend", choices=["gemini", "echo"], default="gemini")
    review_p.add_argument("--echo-response", default="")
    review_p.add_argument("--model", default="gemini-2.5-flash",
                          help="the reviewer; pick a different family from the agent under test")
    review_p.add_argument("--project", default=os.environ.get("CONTEXTLIFT_PROJECT"),
                          help="Vertex project (default: $CONTEXTLIFT_PROJECT)")
    review_p.add_argument("--estimate-only", action="store_true",
                          help="count the prompts, print the cost estimate, make no model call")
    review_p.add_argument("--yes", action="store_true",
                          help="say yes in writing instead of typing RUN at a "
                               "terminal; needs --budget, and is recorded in "
                               "the run manifest with the argv that carried it")
    review_p.add_argument("--budget", type=float, default=None, metavar="USD",
                          help="refuse to start when the estimate is above this; stop at it")
    review_p.add_argument("--input-price", type=float, default=None, metavar="USD_PER_MILLION",
                          help="override the input token price for --model")
    review_p.add_argument("--output-price", type=float, default=None, metavar="USD_PER_MILLION",
                          help="override the output token price for --model")
    review_p.add_argument(
        "--diff", nargs=2, default=None, metavar=("CONTROL.csv", "TREATMENT.csv"),
        help="blinded changed-answer adjudication: run both prediction CSVs read-only, "
             "filter to changed answers via symmetric compare(), and write blinded diff.csv "
             "plus hidden .diff_key.json (zero control/treatment labels in CSV or HTML)")
    review_p.add_argument(
        "--floor", default=None, metavar="CONTROL_RERUN.csv",
        help="with --diff: second run of the control arm to measure baseline instability floor")
    review_p.add_argument(
        "--verdict", action="store_true",
        help="unblind adjudicated diff.csv decisions (standalone or with --import-decisions), "
             "write golds_exhaust.csv and needs_gold.csv, and print paired ADJUDICATED verdict")
    review_p.add_argument(
        "--target", type=float, default=10.0, metavar="POINTS",
        help="with --verdict: target lift in points for UNDERPOWERED check (default 10.0)")
    review_p.add_argument(
        "--timeout", type=float, default=None, metavar="SECONDS",
        help="per-statement read-only timeout in seconds for --html previews or --diff")
    review_p.add_argument(
        "--db-role", default=None, metavar="ROLE",
        help="explicit warehouse caller role / identity for RLS & masking")
    review_p.set_defaults(func=_cmd_review)

    rules_p = sub.add_parser(
        "draft-rules", help="draft the business rules one failure bucket asks for, gold beside "
                            "prediction, each rule citing its questions (one model call)")
    rules_p.add_argument("--report", required=True, help="a saved score report")
    rules_p.add_argument("--predictions", required=True, help="the predictions CSV the report scored")
    rules_p.add_argument("--bucket", default=None, help="triage bucket (default: the largest)")
    rules_p.add_argument("--ids", default=None, metavar="FILE",
                         help="one question id per line, e.g. curate_ids.txt; the holdout never goes in")
    rules_p.add_argument("--limit", type=int, default=12, help="questions shown to the model")
    rules_p.add_argument("--max-rules", type=int, default=8)
    rules_p.add_argument("--out", default="rules_draft.md")
    rules_p.add_argument("--backend", choices=["gemini", "echo"], default="gemini")
    rules_p.add_argument("--echo-response", default="")
    rules_p.add_argument("--model", default="gemini-2.5-flash")
    rules_p.add_argument("--project", default=os.environ.get("CONTEXTLIFT_PROJECT"),
                         help="Vertex project (default: $CONTEXTLIFT_PROJECT)")
    rules_p.add_argument("--estimate-only", action="store_true",
                         help="count the one prompt, print the cost estimate, make no model call")
    rules_p.add_argument("--budget", type=float, default=None, metavar="USD",
                         help="refuse to start when the estimate is above this")
    rules_p.add_argument("--input-price", type=float, default=None, metavar="USD_PER_MILLION",
                         help="override the input token price for --model")
    rules_p.add_argument("--output-price", type=float, default=None, metavar="USD_PER_MILLION",
                         help="override the output token price for --model")
    rules_p.add_argument("--yes", action="store_true",
                         help="say yes in writing instead of typing RUN at a "
                              "terminal; needs --budget, and is recorded with "
                              "the argv that carried it")
    rules_p.set_defaults(func=_cmd_draft_rules)

    list_p = sub.add_parser(
        "catalog-list", help="the tables a Knowledge Catalog entry group holds, one dataset.table per "
                             "line, by the parentEntry rule (free)")
    list_p.add_argument("--project", required=True, help="project id or number that owns the catalog")
    list_p.add_argument("--location", required=True,
                        help="the dataset's location, e.g. us; one list per region on a "
                             "multi-region estate")
    list_p.add_argument("--entry-group", default="@bigquery",
                        help="the entry group to list (default @bigquery, BigQuery's own entries)")
    list_p.add_argument("--datasets", default=None, metavar="A,B", help="keep only these datasets")
    list_p.add_argument("--out", default=None, help="the catalog file to write (default catalog.txt)")
    list_p.set_defaults(func=_cmd_catalog_list)

    push_p = sub.add_parser(
        "catalog-push", help="reviewed pages, rule lines and worked examples into Knowledge Catalog; "
                             "every write is read back through the call a reader uses (free; never deletes)")
    push_p.add_argument("--project", required=True, help="project id or number that owns the catalog")
    push_p.add_argument("--entry-group", default="@bigquery",
                        help="the entry group the tables' entries live in (default @bigquery, BigQuery's own "
                             "entries; a custom group takes its id shape from --entry-id)")
    push_p.add_argument("--entry-id", default=None, metavar="TEMPLATE",
                        help="the entry id inside the group as a template of {dataset}, {table} and {project}; "
                             "default for @bigquery is BigQuery's own shape; with it nothing is searched "
                             "(the custom groups measured: '{dataset}__{table}')")
    push_p.add_argument("--location", required=True,
                        help="the dataset's location, e.g. us; one push per region on a "
                             "multi-region estate")
    push_p.add_argument("--docs", required=True, metavar="DIR",
                        help="<dataset>.<table>.md or <dataset>__<table>.md pages (draft-context, catalog-pull, or hand-written)")
    push_p.add_argument("--rules", default=None, metavar="FILE",
                        help='rule lines; those shaped - "phrase" -> meaning become glossary terms linked to the table they name')
    push_p.add_argument("--examples", default=None, metavar="FILE",
                        help="the worked-example bank curate-examples wrote (the leak-checked bank, not the pool)")
    push_p.add_argument("--tables", default=None, metavar="A.B,C.D", help="push only these tables' pages")
    push_p.add_argument("--glossary", default="contextlift", help="glossary id for the terms (default contextlift)")
    push_p.add_argument("--query-group", default="contextlift-verified-queries",
                        help="entry group for verified-query entries when the queries aspect is not writable")
    push_p.add_argument("--holdout", default=None, metavar="FILE",
                        help="reserved questions (id, question, gold_sql) that must not be in what is pushed; "
                             "default: the workspace's newest split")
    push_p.add_argument("--entry-pattern", default="name:{table} type=table",
                        help="the search term for a table, used only when no entry id shape is known "
                             "(a custom group without --entry-id); on the auto group "
                             "name:{dataset}.{table} returns nothing, use {table}")
    push_p.add_argument("--budget", type=int, default=60000,
                        help="the read budget a catalog lookup truncates at; pages over it are named (default 60000)")
    push_p.add_argument("--attempts", type=int, default=4, help="reads before a write counts as failed (default 4)")
    push_p.add_argument("--dry-run", action="store_true", help="print the plan; write nothing (previous bytes are still kept)")
    push_p.add_argument("--verify-only", action="store_true",
                        help="write nothing; re-read every page as a reader sees it now (after an index lag)")
    push_p.add_argument("--allow-draft", action="store_true",
                        help="push pages that still carry draft-context's not-reviewed marker")
    push_p.add_argument("--manifest-out", default=None, metavar="FILE",
                        help="the push manifest, one record per entry (default: push_manifest.json in the run)")
    push_p.add_argument("--previous-out", default=None, metavar="DIR",
                        help="where replaced overviews that contextlift did not write are kept (default: previous/ in the run)")
    push_p.set_defaults(func=_cmd_catalog_push)

    log_p = sub.add_parser(
        "log", help="pull the query history mine reads from BigQuery's "
                    "INFORMATION_SCHEMA.JOBS_BY_PROJECT; dry-runs and prices it first")
    log_p.add_argument("--db", required=True,
                       help="bq://PROJECT: the project whose job history to read; a job is "
                            "listed where it RAN and was billed, not where its tables live "
                            "(SQLite keeps no log)")
    log_p.add_argument("--days", type=int, default=90,
                       help="look back this many days; raise --limit with it, or a longer "
                            "window loses human queries behind dashboard traffic")
    log_p.add_argument("--region", default="us",
                       help="the region qualifier of the JOBS view, e.g. us, eu, us-central1")
    log_p.add_argument("--limit", type=int, default=400,
                       help="keep the top N query shapes by times_seen, then distinct_users. "
                            "A shape is the text with string and number literals masked, "
                            "whitespace collapsed and case folded: coarser than mine's "
                            "fingerprint, which also strips comments. The ranking is a "
                            "heuristic: one person's ad-hoc query is often the question "
                            "wanted, and many-user shapes are rare where dashboards run as "
                            "service accounts")
    log_p.add_argument("--dataset", default=None,
                       help="keep only jobs that touched this dataset (by referenced "
                            "table or by name in the query text); defaults to the "
                            "dataset in --db when one is given")
    log_p.add_argument("--datasets", default=None, metavar="A,B",
                       help="keep jobs that touched any of these datasets, in one query "
                            "(added to --dataset)")
    log_p.add_argument("--demand", action="store_true",
                       help="instead of query shapes, one row per dataset the window's jobs "
                            "referenced (every dataset, or only --datasets A,B): jobs, "
                            "distinct_shapes, distinct_accounts, bytes_billed_total, "
                            "jobs_per_account_day, top_account_share. Where the demand is, "
                            "before a scope is chosen. Most accounts first, then most jobs: "
                            "where pipelines run under personal accounts, distinct accounts "
                            "separate demand from repetition and job counts do not. Accounts "
                            "are counted, never stored. share is of every job in the window, "
                            "listed or not, from a total in the same statement. A job counts "
                            "once per dataset it touched, however many of that dataset's "
                            "tables it read, so jobs sums above the window's job count while "
                            "the window totals count each job once. --limit and "
                            "--hash-accounts do not apply")
    log_p.add_argument("--include-service-accounts", action="store_true",
                       help="keep the jobs run by service accounts (an address ending "
                            "gserviceaccount.com). They are dropped by default: they run on a "
                            "timer, so they hold most of a window (one estate: 7 of them ran "
                            "169,789 of 184,301 jobs in 30 days, and 2,592 of the 3,000 shapes "
                            "a --limit 3000 pull returned), and the cut is theirs before a "
                            "person's question reaches it. --demand counts them either way")
    log_p.add_argument("--exclude-accounts", default="", metavar="A,B",
                       help="drop these accounts' jobs in SQL, before any hashing, so an "
                            "engineer's own eval traffic never reaches the CSV. Plain "
                            "addresses, matched lower-cased; mine --exclude-accounts still "
                            "works on a pulled log, hashed or not")
    log_p.add_argument("--out", default=None,
                       help="CSV to write (default: query_log.csv, or demand.csv with --demand)")
    log_p.add_argument(
        "--only-accounts", default="", metavar="A,B",
        help="keep ONLY these accounts' jobs, the inverse of "
             "--exclude-accounts. A team's own queries make a gold set about "
             "that team's questions, which is the only way to ask whether "
             "the sales rules helped the sales team rather than whether they "
             "helped on average. The blanket service-account exclusion steps "
             "aside when this is given, because naming one service account "
             "and getting nothing back is the kind of silence nobody debugs. "
             "Plain addresses, matched lower-cased")
    log_p.add_argument(
        "--labels", default="", metavar="K=V,K2",
        help="keep only jobs carrying these BigQuery job labels. `team=sales` "
             "needs that key and value; a bare `ca-bq-job` needs the key "
             "whatever its value. dbt, Looker and the Conversational "
             "Analytics API all label their own jobs, so a team that labels "
             "its scheduled work can select it here without naming a single "
             "person, which is also the version that survives somebody "
             "leaving")
    log_p.add_argument(
        "--min-tables", type=int, default=1, metavar="N",
        help="keep only shapes naming at least N different tables. `mine` has "
             "this flag too and having it only there is one stage too late: "
             "this command keeps the top --limit shapes BY TRAFFIC, and a "
             "dashboard runs hundreds of times for one viewer. On one estate "
             "29,684 of 1,205,904 queries joined two tables and aggregated, "
             "2.5%%, so a top-2,000 pull held about fifty of them and mine's "
             "own filter then cut 446 candidates down to 2. Filtering here "
             "makes the same 2,000 rows 2,000 usable ones and costs nothing, "
             "because the view is scanned either way")
    log_p.add_argument(
        "--require-analytical", action="store_true",
        help="keep only shapes that group or aggregate. A single-value lookup "
             "(`SELECT ANY_VALUE(latest_week_text) ... WHERE timeframe = ...`) "
             "is a dashboard tile, and no written business rule can change "
             "the answer to it: 25 of 75 gate-clean candidates on one estate "
             "were that, and they dilute a lift rather than measure it")
    log_p.add_argument(
        "--keep-machine-sql", action="store_true",
        help="keep shapes carrying a tool's own JSON header (dbt, Looker, "
             "GitHub Actions). They are model builds and deployment checks, "
             "not questions, and they run under a person's credentials so "
             "--exclude-accounts never sees them: 80,904 of 1,205,904 queries "
             "on one estate, and one of them passed every gate clean and would "
             "have become a gold")
    log_p.add_argument("--timeout", type=float, default=300.0)
    log_p.add_argument(
        "--max-bytes", type=_byte_size, default=DEFAULT_MAX_BYTES, metavar="SIZE",
        help="the cap BigQuery puts on the job's billed bytes (default 1 GB, written "
             "with a unit or as plain bytes: 50GB, 500MB, 50000000000); the job "
             "fails free above it, and that is when to raise this. The dry run on the "
             "job-history view overstates (10x on one estate), so it is printed as a "
             "ceiling and nothing is refused on it; the view is billed by bytes like "
             "any table")
    log_p.add_argument("--estimate-only", action="store_true",
                       help="dry-run, print the ceiling and its price, pull nothing")
    log_p.add_argument("--budget", type=float, default=None, metavar="USD",
                       help="BigQuery: refuse to start when the capped worst-case cost is above this")
    log_p.add_argument("--yes", action="store_true",
                       help="BigQuery: confirm billed log scan without a TTY; needs --budget")
    log_p.add_argument("--hash-accounts", action="store_true",
                       help="store TO_HEX(MD5(LOWER(user_email))) in ran_by instead of the "
                            "address, one hash per account: the MD5 of the LOWER-CASED "
                            "address, written as lower-case hex. Hashing an address as typed "
                            "matches nothing and says nothing, so give mine "
                            "--exclude-accounts the plain address and let it hash")
    log_p.set_defaults(func=_cmd_log)
    write_p.add_argument(
        "--add", action="store_true",
        help="keep what is already in --to and add this draft's new rule lines under it, "
             "instead of replacing the file. A rule line already there is not added twice. "
             "This is how round 2 keeps round 1: draft-rules writes one failure bucket at a "
             "time, so without it the only way to hold both rounds is editing the file by hand")
    write_p.add_argument(
        "--allow-no-rules", action="store_true",
        help="install a file with no '- ' rule lines; without this a draft that parses "
             "to zero rules is refused as a probable wrong file")
    write_p.set_defaults(func=_cmd_context_write)



    import_p = sub.add_parser(
        "import", help="record predictions made elsewhere as an arm in --workspace")
    import_p.add_argument(
        "--predictions", required=True,
        help="CSV with columns id, question, gold_sql, pred_sql")
    import_p.add_argument(
        "--context", default=None,
        help="the context file those predictions were made with, if any")
    import_p.add_argument(
        "--examples", default=None,
        help="the example bank those predictions were made with, if any")
    import_p.add_argument(
        "--out", default=None,
        help="where the copy lands (default: the run directory)")
    import_p.set_defaults(func=_cmd_import)

    score = sub.add_parser("score", help="grade predictions against gold SQL")
    score.add_argument("--db", required=True, help=DB_HELP)
    score.add_argument(
        "--predictions",
        required=True,
        help="CSV with columns id, question, gold_sql, pred_sql",
    )
    score.add_argument("--row-cap", type=int, default=DEFAULT_ROW_CAP,
                       help=f"max rows fetched per query (default "
                            f"{DEFAULT_ROW_CAP:,}); only a capped answer key is "
                            "excluded from the score, while a capped prediction "
                            "is graded wrong as PRED_ROW_CAP_EXCEEDED. 0 for no cap")
    score.add_argument(
        "--extra-columns", choices=["reject", "tolerate"], default="reject",
        help="tolerate: a prediction whose columns are a superset of the gold's "
             "counts as correct (verdict MATCH_EXTRA_COLUMNS, reported beside the "
             "strict count). Default reject, comparable with Spider and BIRD.")
    score.add_argument(
        "--confidence", type=float, default=0.95, help="CI confidence level"
    )
    score.add_argument(
        "--judge-gemini",
        action="store_true",
        help="run the LLM judge on disagreements (needs the [gemini] extra)",
    )
    score.add_argument(
        "--checkpoint", metavar="FILE",
        help="write each question's result as it is scored, and on a restart skip "
             "the ones already in the file. A long warehouse run that dies - a "
             "dropped shell, a stalled connection, a killed process - resumes "
             "instead of paying for the same queries twice. Under --workspace "
             "defaults into the run directory; pass that path to resume.")
    score.add_argument("--judge-model", default="gemini-2.5-pro")
    score.add_argument("--judge-project", default=None)
    score.add_argument(
        "--judge-allow-rows", action="store_true",
        help="explicit opt-in to send raw query result rows to the external LLM judge "
             "(default: withhold raw cell values and send only SQL and column metadata)")
    score.add_argument("--holdout-ledger", default=None, metavar="FILE",
                       help="JSON file counting how many times reserved questions were read")
    score.add_argument("--force", action="store_true",
                       help="override a second holdout read guard; recorded in the manifest")
    _add_run_flags(score)
    score.add_argument("--yes", action="store_true",
                       help="say yes in writing instead of typing RUN at a "
                            "terminal; needs --budget, and is recorded with the "
                            "argv that carried it")
    score.set_defaults(func=_cmd_score)

    gate_p = sub.add_parser(
        "gate",
        help="audit a gold set for defects: a gold that does not run, returns nothing, names "
             "a project --db does not read, or hands back the whole row (a SELECT * gold is "
             "someone browsing a table, not a question, and no answer matches it unless the "
             "agent guesses the same column list)")
    gate_p.add_argument("--db", required=True, help=DB_HELP)
    gate_p.add_argument(
        "--write-manifest", metavar="FILE",
        help="record the shape of every table the golds read, so a later "
             "`--since` can say what moved. Metadata only, close to free, and "
             "it hashes a view's DEFINITION as well as its columns because a "
             "view replaced with the same columns is the change nothing else "
             "catches")
    gate_p.add_argument(
        "--since", metavar="FILE",
        help="a manifest from an earlier `--write-manifest`. Reports what "
             "moved under the gold set and re-gates ONLY the golds whose "
             "tables changed. `gate` executes gold SQL, which costs money, so "
             "re-running the whole set to find the two that drifted is the "
             "expensive way to learn a cheap fact")
    gate_p.add_argument(
        "--spec", metavar="DIR",
        help="the spec repo the agent's context will come from. Only the "
             "MISSING_LITERAL warning uses it, and it makes that warning "
             "accurate instead of noisy: a value the written context "
             "documents is answerable, so it is not a defect. On the "
             "committed thelook set the warning fired on 40 golds without "
             "this and 2 with it, and those 2 were real defects that have "
             "since been fixed")
    gate_p.add_argument(
        "--data-projects", default=None, metavar="A,B",
        help="every project the agent under test can read, beyond --db's. A "
             "gold naming one of these is not cross-project. A real estate "
             "spans several and --db names exactly one, so without this a "
             "gold set spanning production and pre-production is flagged "
             "whichever way --db is pointed")
    gate_p.add_argument(
        "--golds", required=True, help="CSV with columns id, gold_sql"
    )
    gate_p.add_argument("--row-cap", type=int, default=DEFAULT_ROW_CAP,
                       help=f"max rows fetched per query (default "
                            f"{DEFAULT_ROW_CAP:,}); only a capped answer key is "
                            "excluded from the score, while a capped prediction "
                            "is graded wrong as PRED_ROW_CAP_EXCEEDED. 0 for no cap")
    gate_p.add_argument(
        "--check-stability",
        action="store_true",
        help="run each gold twice to catch non-deterministic results (2x cost)",
    )
    gate_p.add_argument(
        "--clean-out", default=None,
        help="write the golds that passed to this CSV, ready for split/score")
    gate_p.add_argument(
        "--flagged-out", default=None,
        help="write the flagged golds to this CSV, for the human fixing them")
    gate_p.add_argument(
        "--junit-out", default=None, metavar="FILE.xml",
        help="write JUnit XML test results for CI systems")
    _add_run_flags(gate_p)
    gate_p.add_argument("--yes", action="store_true",
                        help="BigQuery: confirm billed gold execution without a TTY; needs --budget")
    gate_p.set_defaults(func=_cmd_gate)

    gate_p.add_argument(
        "--exit-zero-on-defects", action="store_true",
        help="exit 0 even when golds are flagged. The default is non-zero so a CI step can "
             "guard on the answer key; use this when you are chaining `gate && next` and want "
             "the report rather than the exit code")
    routing_gate_p = sub.add_parser(
        "routing-gate",
        help="audit a routing answer key before spending on it: concentration on one gold, "
             "golds with one question, golds not in the catalog, empty golds, duplicate ids")
    routing_gate_p.add_argument("--golds", required=True,
                                help="CSV with at least id and gold_table (a predictions file works)")
    routing_gate_p.add_argument("--catalog", default=None,
                                help="one valid dataset.table per line, to count golds it lacks")
    routing_gate_p.add_argument("--json", action="store_true", help="the report as JSON")
    routing_gate_p.set_defaults(func=_cmd_routing_gate)

    routing = sub.add_parser(
        "score-routing", help="grade table-routing predictions"
    )
    routing.add_argument(
        "--predictions",
        required=True,
        help="CSV with columns id, question, gold_table, pred_table",
    )
    routing.add_argument(
        "--catalog",
        default=None,
        help="file with one valid dataset.table per line; snaps near-miss "
        "predictions to the closest entry and reports how many",
    )
    routing.add_argument(
        "--confidence", type=float, default=0.95, help="CI confidence level"
    )
    routing.add_argument(
        "--multi", action="store_true",
        help="gold_table and pred_table are |-separated table SETS "
             "(enterprise questions route to 2-7 tables, not one); prints "
             "precision and F1 beside recall, so naming every table cannot "
             "score 100%%")
    routing.add_argument(
        "--json", action="store_true",
        help="print the report as JSON instead of prose")
    routing.add_argument(
        "--save-report", metavar="FILE",
        help="write the per-question results in the shape score writes, so two routing "
             "runs compare with `ablate --without-report/--with-report` - the same paired "
             "test, clustered line and fixed/broke count as two SQL arms. With --multi a "
             "question counts as right only when the predicted set equals the gold set")
    routing.set_defaults(func=_cmd_score_routing)

    rewrite_p = sub.add_parser(
        "rewrite-questions",
        help="redraft the questions of existing golds, no warehouse, no re-mining")
    rewrite_p.add_argument("--golds", required=True, metavar="FILE",
                           help="a golds CSV with id, gold_sql and (usually) question")
    rewrite_p.add_argument("--out", required=True, metavar="FILE",
                           help="where the rewritten key goes; question_owes says what "
                                "each row still leaves out")
    rewrite_p.add_argument("--backend", choices=("gemini", "echo"), default="gemini")
    rewrite_p.add_argument("--echo-response", default="")
    rewrite_p.add_argument("--model", default="gemini-2.5-flash")
    rewrite_p.add_argument("--project", default=os.environ.get("CONTEXTLIFT_PROJECT"),
                           help="Vertex project (default: $CONTEXTLIFT_PROJECT)")
    rewrite_p.add_argument("--estimate-only", action="store_true",
                           help="count the prompts, print the ceiling, make no model call")
    rewrite_p.add_argument("--budget", type=float, default=None, metavar="USD")
    rewrite_p.add_argument("--yes", action="store_true",
                         help="say yes in writing instead of typing RUN at a "
                              "terminal; needs --budget, and is recorded with "
                              "the argv that carried it")
    rewrite_p.set_defaults(func=_cmd_rewrite_questions)

    mine_p = sub.add_parser(
        "mine", help="turn query history into candidate golds for human review"
    )
    # timeout only: mine's output is a CSV file, so --json has nothing to print
    mine_p.add_argument(
        "--timeout", type=float, default=None, metavar="SECONDS",
        help="abort any single candidate query that runs longer than this")
    mine_p.add_argument("--db", required=True, help=DB_HELP)
    mine_p.add_argument(
        "--all-datasets", action="store_true",
        help="mine the whole log rather than named datasets. Deliberate, and "
             "named so it reads as a choice: without --datasets this command "
             "refuses, because a scope chosen by traffic alone produced three "
             "rounds that measured the split instead of the context and one "
             "gold set where 6 of 43 questions touched a dataset anybody had "
             "written about (docs/PRACTICES.md practices 1 and 2)")
    # the estimate is measured once the shapes are ranked, right before
    # gating; --budget and --estimate-only apply at that moment
    mine_p.add_argument(
        "--keep-migration-checks", action="store_true",
        help="keep queries that compare one copy of the data to another (a "
             "table against its backup, staging against the data mart). They "
             "are dropped by default: they join and aggregate like real "
             "questions, and no written rule changes the answer to 'compare "
             "these and say pass or fail'. 36%% of usable candidates on one "
             "estate")
    _add_warehouse_flags(mine_p, estimate=True, live_stop=True)
    mine_p.add_argument(
        "--queries", required=True, nargs="+", action="extend", metavar="FILE",
        help="CSV with columns sql[, times_seen]; list several files or repeat the flag "
             "to mine them as one (a job log is per billing project, the data may span "
             "several)")
    mine_p.add_argument("--out", default="candidates.csv", help="review file to write")
    mine_p.add_argument("--limit", type=int, default=50, help="keep the top N shapes")
    mine_p.add_argument("--datasets", default=None, metavar="A,B",
                        help="mine only shapes whose primary table is in these datasets; "
                             "without it the whole log is mined and the summary says so. A "
                             "kept shape that also joins a table outside the scope, or in "
                             "another project, keeps it in the out_of_scope column: the "
                             "question may need data the agent cannot read, and a reviewer "
                             "decides that, not the miner")
    mine_p.add_argument("--no-spread", action="store_true",
                        help="raw top-N by traffic instead of round-robin across tables "
                             "(the default keeps the busiest table from filling the sample)")
    mine_p.add_argument(
        "--min-times-seen", type=int, default=1, help="drop shapes seen fewer times"
    )
    mine_p.add_argument("--row-cap", type=int, default=DEFAULT_ROW_CAP,
                       help=f"max rows fetched per query (default "
                            f"{DEFAULT_ROW_CAP:,}); only a capped answer key is "
                            "excluded from the score, while a capped prediction "
                            "is graded wrong as PRED_ROW_CAP_EXCEEDED. 0 for no cap")
    mine_p.add_argument(
        "--exclude-accounts", default="",
        help="comma-separated accounts to skip. ALWAYS include your own eval "
        "account: mining your agent's own traffic makes its SQL the gold it is "
        "scored against. Plain addresses either way: they are matched lower-cased "
        "against every account in ran_by (log joins them with ';') and against the "
        "MD5 of the lower-cased address, which is what log --hash-accounts stored, "
        "so nothing has to be hashed by hand",
    )
    mine_p.add_argument(
        "--rank-by", choices=("frequency", "users"), default="frequency",
        help="'users' when the log is dashboard-heavy: a scheduled refresh runs "
        "hundreds of times for one viewer, so executions rank machines and "
        "distinct users rank people",
    )
    mine_p.add_argument(
        "--min-tables", type=int, default=1,
        help="keep only queries naming at least N tables; 2 skips single-table "
        "KPI tiles",
    )
    mine_p.add_argument(
        "--data-projects", default=None, metavar="A,B",
        help="every project the agent under test can read, beyond --db's. "
             "`mine` runs the gold gate itself, so without this a mined set "
             "spanning production and pre-production comes back flagged "
             "CROSS_PROJECT whichever way --db is pointed: 191 of 400 on one "
             "estate, and 169 clean instead of 71 with it",
    )
    mine_p.add_argument(
        "--keep-machine-sql", action="store_true",
        help="keep queries carrying a tool's own JSON header (dbt, Looker, "
             "GitHub Actions). They are model builds and deployment checks, "
             "not questions, and excluding service accounts does not catch "
             "them because they run under a person's credentials",
    )
    mine_p.add_argument(
        "--max-question-literals", type=int, default=2, metavar="N",
        help="drop a drafted question carrying more than N quoted values: "
             "that is one analyst's own lookup, six product codes and an "
             "order number, not a question anyone else asks. 0 turns it off",
    )
    mine_p.add_argument(
        "--rules-in-context", action="store_true",
        help="a drafted question leaves OUT the values its gold filters on, "
             "because the business rule belongs in the context. Without this, "
             "10 of 25 mined golds named a rule in the question, which hands "
             "the bare arm the rule for free and makes a lift impossible to show")
    mine_p.add_argument(
        "--write-questions", action="store_true",
        help="draft the question column with Gemini, one short call per kept "
        "shape (a draft for review, never a gold; needs the [gemini] extra)")
    mine_p.add_argument("--model", default="gemini-2.5-flash",
                        help="Gemini model for --write-questions")
    mine_p.add_argument("--project", default=os.environ.get("CONTEXTLIFT_PROJECT"),
                        help="Vertex project for --write-questions (default: $CONTEXTLIFT_PROJECT)")
    mine_p.add_argument(
        "--require-analytical", action="store_true",
        help="drop queries with no aggregation or join (lookups and exports)",
    )
    mine_p.add_argument("--yes", action="store_true",
                         help="say yes in writing instead of typing RUN at a "
                              "terminal; needs --budget, and is recorded with "
                              "the argv that carried it")
    mine_p.set_defaults(func=_cmd_mine)

    mine_context_p = sub.add_parser(
        "mine-context",
        help="business conventions counted out of a query log: arithmetic "
             "many queries agree on, and inline code mappings. Free, no "
             "model call, no warehouse query",
        description=(
            "Reads a query log and writes the conventions its own analysts "
            "already agree on. A round on one estate measured an agent at 2 "
            "right of 18, and its failures were arithmetic rather than "
            "vocabulary: asked for the final shipping amount it wrote "
            "SUM(shipping_charge), where the answer key computed "
            "sum(line_total_shipping_amt) - sum(line_shipping_disc_amt). No "
            "glossary entry fixes that, and the formula was already in the "
            "history, written by the analysts fourteen times over.\n\n"
            "Nothing here is authored. A line appears only when that many "
            "DIFFERENT query shapes contain it, so a reviewer disagrees with "
            "the count rather than with an author. Pass --golds so every "
            "scored question's own SQL is excluded BEFORE counting: a "
            "reserved question's statement is in this log, and counting it "
            "would put a held-out answer into the context where the ordinary "
            "leak gate cannot see it."))
    mine_context_p.add_argument("--queries", required=True, metavar="CSV",
                               help="the query log, as `log` writes it")
    mine_context_p.add_argument("--out", required=True, metavar="DIR",
                               help="the spec directory; writes rules/ and vocabulary/")
    mine_context_p.add_argument(
        "--golds", default=None, metavar="CSV",
        help="the gold set, so every scored question's SQL is excluded before "
             "counting. Leaving this off is how a held-out answer reaches the "
             "context")
    mine_context_p.add_argument(
        "--exclude-ids", default=None, metavar="FILE",
        help="one id per line: exclude only these golds instead of all of "
             "them, e.g. holdout_ids.txt. Excluding ALL golds is the safe "
             "default and costs a little evidence")
    mine_context_p.add_argument(
        "--min-times", type=int, default=CONVENTION_MIN_TIMES, metavar="N",
        help=f"how many different query shapes must contain a line before it "
             f"is a convention (default {CONVENTION_MIN_TIMES}). Two is one "
             "analyst; three is a practice")
    mine_context_p.set_defaults(func=_cmd_mine_context)

    audit_p = sub.add_parser(
        "audit-golds",
        help="where does the answer key DISAGREE with what this warehouse's "
             "own queries usually do? Free, no model call, no warehouse query",
        description=(
            "An answer key is one analyst's query, and one analyst's query is "
            "not the same thing as the warehouse's convention. A round "
            "measured +0.0 with EVERY reserved answer changed by the written "
            "context, which means the context was read and used. One failure "
            "read like this: the rule said a quarter means fiscal_quarter, "
            "the agent obeyed it exactly, and the answer key used a calendar "
            "quarter. The agent did what it was told and scored worse.\n\n"
            "WHAT THIS IS NOT. A frequent pattern in the query log is "
            "EVIDENCE, not an authority, and this command cannot tell the two "
            "apart. If most queries use `fiscal_quarter` and one question asks "
            "for a CALENDAR quarter, then `DATE_TRUNC(..., QUARTER)` is the "
            "right answer and the disagreement here is a false alarm. Read "
            "every row before acting on it. Nothing is removed unless you ask "
            "for it.\n\n"
            "The project's methodology cites BIRD Mini-Dev, where an audit "
            "found 52.8% of its question-and-SQL pairs carried an annotation "
            "error. Not all of those are wrong SQL: the count includes "
            "ambiguous questions and missing specifications, which are faults "
            "in the PAIR rather than in the query. This command sees three "
            "kinds of disagreement a machine can check and says nothing about "
            "the rest."))
    audit_p.add_argument("--golds", required=True, metavar="CSV")
    audit_p.add_argument("--queries", required=True, metavar="CSV",
                        help="the query log, as `log` writes it")
    audit_p.add_argument("--out", default=None, metavar="CSV",
                        help="write only the golds that carry no "
                             "disagreement. Read the report first: this "
                             "changes which questions the benchmark contains, "
                             "on observational evidence, and a false alarm "
                             "here deletes a correct answer key. Re-run "
                             "`split` on it, because the halves change when "
                             "the set does")
    audit_p.add_argument("--min-times", type=int, default=CONVENTION_MIN_TIMES,
                        metavar="N")
    audit_p.set_defaults(func=_cmd_audit_golds)

    semantic_p = sub.add_parser(
        "semantic", help="read a BI model for business rules already written down"
    )
    semantic_source = semantic_p.add_mutually_exclusive_group(required=True)
    semantic_source.add_argument(
        "--lookml", help="a LookML project directory")
    semantic_source.add_argument(
        "--ossie", help="an Apache Ossie semantic model file (.yaml or .json)")
    semantic_source.add_argument(
        "--dbt", help="a dbt project directory, schema/MetricFlow YAML file, or target/manifest.json")
    semantic_source.add_argument(
        "--snowflake-semantic", dest="snowflake_semantic",
        help="a Snowflake Semantic View specification file (.yaml or .json)")
    semantic_p.add_argument(
        "--allow-untested-version", action="store_true",
        help="read an Ossie file whose spec version this reader was not tested "
             "against; the spec is before 1.0 and field names still move")
    semantic_p.add_argument(
        "--context-out", default=None,
        help="write the rules as a context bundle for the with-context arm")
    semantic_p.add_argument(
        "--candidates-out", default=None,
        help="write candidate questions; gold_sql is left empty for a human")
    semantic_p.set_defaults(func=_cmd_semantic)

    arms_p = sub.add_parser(
        "arms", help="read a spec repo and build the control and treatment arms"
    )
    arms_p.add_argument("--spec", default=None,
                        help="the spec repo directory (rules/, schema/, vocabulary/, "
                             "examples/, relationships.yaml)")
    arms_p.add_argument("--tables", nargs="+", default=None,
                        help="only these tables; the default is every table the spec describes")
    arms_p.add_argument("--model", default="LATEST_GA_MODEL",
                        help="the model alias both arms use")
    arms_p.add_argument("--out", default=None,
                        help="write each arm's request body here, named by its hash")
    arms_p.add_argument("--catalog", action="store_true",
                        help="read the context out of Knowledge Catalog "
                             "instead of a spec repo. Needs --tables and "
                             "--project; the same content from either "
                             "source builds the same request, which a test "
                             "asserts")
    arms_p.add_argument("--eval-room", default=None, metavar="PROJECT.DATASET",
                        help="build the arm about the evaluation room's views instead of the tables the spec names. The spec keeps naming the business's own tables, because asking a team to rewrite their documentation to match a room is asking them to keep two copies of the truth")
    arms_p.add_argument("--project", default=None,
                        help="the project whose Knowledge Catalog to read (--catalog)")
    arms_p.add_argument("--catalog-location", default="us",
                        help="the region the entries live in, which is the "
                             "dataset's region, not the chat API's (default us)")
    arms_p.add_argument("--served", action="store_true",
                        help="build the arm from what lookupContext SERVES rather than from the spec, as prose in one instruction. Its difference from the ordinary arm is what serving through the catalog adds or loses (Preview API)")
    arms_p.add_argument("--entry-group", default="@bigquery")
    arms_p.set_defaults(func=_cmd_arms)

    round_p = sub.add_parser(
        "round", help="two arms, the same questions, one verdict"
    )
    round_p.add_argument(
        "--target-lift", type=float, default=None, metavar="POINTS",
        help="the effect in accuracy points this round is paying to see. "
             "The reserved half is checked against it BEFORE anything is "
             "spent: a set expected to move fewer than 6 questions cannot "
             "reach a verdict however the context is written, because 6 "
             "unanimous disagreements is the cheapest significant result "
             "that exists. Default 6.9, the largest deployable "
             "written-context effect this tool has measured on an "
             "enterprise warehouse (docs/CASE_STUDY.md). Declare a bigger "
             "number only if you really expect a bigger effect")
    round_p.add_argument("--golds", required=True, help="the gold set CSV")
    round_p.add_argument("--spec", default=None,
                         help="the spec repo directory, or --catalog to read "
                              "the context out of Knowledge Catalog instead")
    round_p.add_argument("--db", default=None,
                         help="where to run the gold and predicted SQL, e.g. bq://project")
    round_p.add_argument(
        "--data-projects", default=None, metavar="A,B",
        help="every project the agent can read beyond --db's; golds naming "
             "these projects are not classified as cross-project")
    round_p.add_argument("--project", default=None,
                         help="the project the chat calls are billed to")
    round_p.add_argument("--location", default="global")
    round_p.add_argument("--predictions-control", default=None, metavar="FILE.csv",
                         help="score predictions made elsewhere: the control "
                              "arm's answers, as id and pred_sql")
    round_p.add_argument("--predictions-treatment", default=None, metavar="FILE.csv",
                         help="the treatment arm's answers. Both are needed: "
                              "one file alone is a score, not a comparison")
    round_p.add_argument("--eval-room", default=None, metavar="PROJECT.DATASET",
                         help="build the arm about the evaluation room's views instead of the tables the spec names. The spec keeps naming the business's own tables, because asking a team to rewrite their documentation to match a room is asking them to keep two copies of the truth")
    round_p.add_argument("--served", action="store_true",
                         help="build the arm from what lookupContext SERVES rather than from the spec, as prose in one instruction. Its difference from the ordinary arm is what serving through the catalog adds or loses (Preview API)")
    round_p.add_argument("--catalog-location", default="us",
                         help="the region the catalog entries live in, which "
                              "is the dataset's region, not the chat API's "
                              "(default us)")
    round_p.add_argument(
        "--model", default=None,
        help="model alias (defaults to LATEST_GA_MODEL for ca-api, or "
             "gemini-2.5-flash for --backend gemini)")
    round_p.add_argument("--tables", nargs="+", default=None)
    round_p.add_argument("--k", type=int, default=1,
                         help="repeats per question per arm; the repeat check "
                              "says whether more than one buys anything")
    round_p.add_argument("--holdout-share", type=float, default=0.3)
    round_p.add_argument(
        "--external-context", metavar="REASON", default="",
        help="reserve EVERY gold, because nobody in this loop wrote the "
             "context. Takes a reason, which is recorded: the case it exists "
             "for is a semantic layer or a catalog authored before the "
             "questions existed, where a reserved half protects against "
             "nothing. It removes the fit estimate and the OVERFIT check, so "
             "the reason has to be attributable")
    round_p.add_argument("--seed", default=SPLIT_SEED,
                         help="the split seed; hashing means adding questions "
                              "never moves an existing one across the line")
    round_p.add_argument("--target", type=float, default=None, metavar="POINTS",
                         help="the lift this round wants to be able to see; "
                              "below it the verdict reads UNDERPOWERED and prints "
                              "how many questions would resolve it")
    round_p.add_argument("--allow-sql", action="store_true",
                         help="waive the pasted-SQL gate; recorded, not hidden")
    round_p.add_argument("--yes", action="store_true",
                         help="say yes in writing instead of typing RUN; needs --budget")
    round_p.add_argument("--budget", type=float, default=None, metavar="USD")
    round_p.add_argument("--usd-per-call", type=float, default=None, metavar="USD",
                         help="measured per-call rate so --budget can bound chat calls")
    round_p.add_argument("--force", action="store_true",
                         help="override a second holdout read guard; recorded in the manifest")
    round_p.add_argument("--max-billed-bytes", type=int, default=None)
    round_p.add_argument("--max-bytes", type=_byte_size, default=None,
                         metavar="SIZE",
                         help="the byte ceiling on each chat's query: 50GB, 500MB, or "
                              "plain bytes")
    round_p.add_argument("--timeout", type=float, default=None)
    round_p.add_argument(
        "--gold-cache", metavar="FILE",
        help="reuse answer-key results between scoring arms, keyed by gold SQL")
    round_p.add_argument(
        "--hash-only-cache", action="store_true",
        help="store canonical SHA-256 row digests instead of raw rows in the gold cache")
    round_p.add_argument(
        "--extra-columns", choices=["reject", "tolerate"], default="reject",
        help="tolerate prediction columns beyond the gold columns, as score does")
    round_p.add_argument(
        "--save-report", default=None, metavar="FILE",
        help="write the treatment working-set score for offline triage")
    round_p.add_argument("--dry-run", action="store_true",
                         help="print the arms, the gates and the cost, ask nothing")
    round_p.add_argument("--checkpoint", default=None,
                         help="record each answer as it arrives, and reuse it "
                              "on a later attempt. An answer costs money and a "
                              "wait; a transient failure should not throw the "
                              "finished ones away")
    round_p.add_argument("--run-out", default=None,
                         help="write one row per scored question: what was "
                              "asked, what came back, whether it was right. A "
                              "committed run is what lets a number in a "
                              "document be recomputed with no warehouse and no "
                              "model")
    round_p.add_argument(
        "--cost", action="store_true",
        help="read what this round's SQL cost from the warehouse's job "
             "ledger and print it beside the verdict, per arm, as cost per "
             "answer AND cost per correct answer. A metadata read: no gold "
             "SQL runs and no table is scanned, so it costs nothing. The "
             "`spent:` lines count MODEL calls and cannot count this, which "
             "is how per-command totals reached about $74 against $149.61 in "
             "the ledger. Also writes bytes_billed and query_cost_usd onto "
             "--run-out, so a committed run keeps its own cost after the "
             "ledger's 180-day window closes")
    round_p.add_argument("--out", default=None, help="write the verdict JSON here")
    round_p.add_argument("--catalog", action="store_true",
                        help="read the context out of Knowledge Catalog "
                             "instead of a spec repo. Needs --tables and "
                             "--project; the same content from either "
                             "source builds the same request, which a test "
                             "asserts")
    round_p.add_argument("--entry-group", default="@bigquery")
    round_p.add_argument(
        "--curate-ids", default=None, metavar="FILE",
        help="the working ids, one per line, as `split` writes them. Found "
             "automatically beside --golds when it is not given; pass it to "
             "override. A round that makes its own split instead of using the "
             "one you built worked examples from will put reserved answers in "
             "the context")
    round_p.add_argument(
        "--holdout-ids", default=None, metavar="FILE",
        help="the reserved ids, one per line. Goes with --curate-ids")
    round_p.add_argument(
        "--holdout-ledger", default=None, metavar="FILE",
        help="JSON file counting how many times each reserved question has "
             "been scored. Pass the same file every round on a gold set and "
             "the re-read gate can finally fire: it took a count that nothing "
             "ever supplied, so it read 'first read' on every round and the "
             "run record wrote holdout_reads: 1 forever. Without this flag "
             "the record now says null, which is 'not tracked' rather than a "
             "made-up 1")
    round_p.add_argument(
        "--row-cap", type=int, default=DEFAULT_ROW_CAP, metavar="N",
        help=f"max rows fetched per query (default {DEFAULT_ROW_CAP:,}). "
             "This one is not optional in spirit: a round executes SQL the "
             "model wrote, and untrusted SQL with no cap is how one run "
             "reached 6.5 GB of memory fetching a prediction's result. A "
             "capped ANSWER KEY is excluded from the score as ROW_CAP_HIT, "
             "because the full truth is unknown. A capped prediction beside "
             "a complete answer key is WRONG (PRED_ROW_CAP_EXCEEDED): an "
             "unguarded join that blows past the cap is a regression, and "
             "excluding it would hide it from the broke count. 0 for no cap")
    round_p.add_argument(
        "--canary-baseline", default=None, metavar="ROUND.json",
        help="an earlier round's --out file. Its control-arm rate is compared "
             "with this round's (the model canary): the control arm should not "
             "move between rounds, and when it moves outside its earlier "
             "interval the model alias may have moved and the round is INVALID")
    round_p.add_argument(
        "--positive-control", action="store_true",
        help="allow an arm whose predictions are the gold statement on every "
             "question. Without it such an arm is a copy of the answer key and "
             "the round is INVALID; with it the check passes and says so")
    round_p.add_argument("--runner", default="ca-api",
                         metavar="ca-api|openai:MODEL|anthropic:MODEL|command|echo|gemini|MODULE:ATTR",
                         help="runner implementation (default: ca-api; supports stdlib openai:MODEL, anthropic:MODEL, command, echo, gemini)")
    round_p.add_argument("--backend", default=None,
                         choices=["ca-api", "command", "echo", "gemini", "openai", "anthropic"],
                         help="runner backend alias (overrides --runner)")
    round_p.add_argument("--base-url", default=None, metavar="URL",
                         help="with openai:/anthropic: runner: custom OpenAI-compatible or proxy API base URL (Ollama, vLLM, OpenRouter, LiteLLM)")
    round_p.add_argument("--allow-private-endpoint", action="store_true", default=False,
                         help="with --base-url: allow non-loopback private or link-local endpoint hosts (blocked by default for SSRF protection)")
    round_p.add_argument("--command", dest="runner_command", default=None, metavar="PROGRAM",
                         help="with --backend command / --runner command: external agent executable")
    round_p.add_argument("--max-turns", type=int, default=1, metavar="N",
                         help="with --runner command: maximum clarification turns answered from arm context (default: 1)")
    round_p.add_argument("--clarifier-cmd", default=None, metavar="PROGRAM",
                         help="with --max-turns > 1: optional external program answering agent clarification prompts (never receives gold_sql)")
    round_p.add_argument("--pass-env", action="append", default=None, metavar="VAR[,VAR...]",
                         help="with --runner command: environment variable names to forward to the child process")
    round_p.add_argument("--runner-version", default=None, metavar="TEXT",
                         help="agent version label recorded on workspace arms")
    round_p.add_argument("--dialect", default=None, help="SQL dialect for prompt runners")
    round_p.add_argument("--schema", default=None, metavar="FILE",
                         help="optional schema file for prompt runners")
    round_p.add_argument("--echo-response", default="", help="fixed SQL for --backend echo")
    round_p.add_argument(
        "--allow-lint-refusals", action="store_true",
        help="run even when `contextlift lint` refuses the spec. Off by default: "
             "a round lints its context first and stops, at no cost, on a hard "
             "refusal. The waiver and the refused findings are recorded in the "
             "run manifest and the --out file")
    round_p.add_argument(
        "--domain", default=None, metavar="NAME",
        help="scope a multi-domain spec repo to spec/domains/NAME: the org rules "
             "plus that domain's rules, with peer domains left out")
    round_p.add_argument(
        "--db-role", default=None, metavar="ROLE",
        help="explicit warehouse caller role / identity for RLS & masking")
    round_p.add_argument(
        "--attestation-out", default=None, metavar="FILE",
        help="write deterministic hash-chained (optionally signed) attestation.json here")
    round_p.add_argument(
        "--sign-key", default=None, metavar="SECRET",
        help="optional HMAC-SHA256 signing key for attestation.json (or set CONTEXTLIFT_SIGN_KEY)")
    round_p.add_argument(
        "--otel-out", default=None, metavar="FILE",
        help="write OpenTelemetry OTLP-compatible JSON metrics and spans here")
    round_p.add_argument(
        "--junit-out", default=None, metavar="FILE.xml",
        help="write JUnit XML gate, verdict, and policy results for CI systems")
    round_p.set_defaults(func=_cmd_round)

    examples_p = sub.add_parser(
        "build-examples",
        help="worked examples from the working questions, refusing any that "
             "hand over a held-out one")
    examples_p.add_argument("--golds", required=True,
                            help="CSV with id, question, gold_sql")
    examples_p.add_argument("--out", required=True, metavar="FILE.jsonl",
                            help="the bank, one {question, sql} per line")
    examples_p.add_argument("--holdout-share", type=float, default=0.3,
                            help="must match the round's, or the bank is built "
                                 "against the wrong held-out questions")
    examples_p.add_argument("--seed", default=SPLIT_SEED,
                            help="must match the round's, for the same reason")
    examples_p.set_defaults(func=_cmd_build_examples)

    spec_push_p = sub.add_parser(
        "spec-push",
        help="a spec repo into Knowledge Catalog, then read back and compared "
             "(the inverse of round --catalog). The APPLY step; --dry-run is "
             "the PLAN and the DRIFT check",
        description=(
            "Write a spec repo into Knowledge Catalog, then read every entry "
            "back and compare it, because a write that reports success can "
            "still store something different.\n\n"
            "This one verb is the APPLY step. Pass --dry-run and it writes "
            "nothing: it reads each entry, compares it against the spec, and "
            "prints what would change, what is already identical and what "
            "would be refused. Run that before a push and it is a PLAN. Run "
            "it after a push and it is a DRIFT check. The command is the "
            "same; only when you run it differs.\n\n"
            "The UNDO step is a separate verb, catalog-rollback, and it only "
            "works if this push was given --previous-out."),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    spec_push_p.add_argument("--spec", required=True, metavar="DIR")
    spec_push_p.add_argument("--project", required=True,
                             help="the project holding the catalog entries")
    spec_push_p.add_argument("--catalog-location", default="us",
                             help="the region the entries live in, which is "
                                  "the dataset's region (default us)")
    spec_push_p.add_argument("--tables", nargs="+", default=None,
                             help="default: every table the spec names")
    spec_push_p.add_argument("--eval-room", default=None, metavar="PROJECT.DATASET",
                             help="build the arm about the evaluation room's views instead of the tables the spec names. The spec keeps naming the business's own tables, because asking a team to rewrite their documentation to match a room is asking them to keep two copies of the truth")
    spec_push_p.add_argument("--model", default="LATEST_GA_MODEL")
    spec_push_p.add_argument("--entry-group", default="@bigquery")
    spec_push_p.add_argument("--no-examples", action="store_true",
                             help="overviews only; leave the queries aspect alone")
    spec_push_p.add_argument("--no-served-check", action="store_true",
                             help="skip the lookupContext read that says what "
                                  "a reader actually gets (Preview API)")
    spec_push_p.add_argument("--glossary", default="contextlift", metavar="ID",
                             help="the glossary the spec's business terms are "
                                  "written to and read back from (default "
                                  "contextlift). A term whose tier is not 'org' "
                                  "goes into a category of that name inside it. "
                                  "Pass an empty value to write no terms")
    spec_push_p.add_argument("--prune-terms", action="store_true",
                             help="delete terms this tool wrote that the spec "
                                  "no longer has. Off by default: a glossary is "
                                  "shared, so removing anything from it is "
                                  "something you ask for. Terms nobody here "
                                  "wrote are never touched, with or without it")
    spec_push_p.add_argument("--provenance", action="store_true",
                             help="stamp each entry with the hashes this push "
                                  "wrote, so a number quoted later can be "
                                  "shown as stale when the page has changed")
    spec_push_p.add_argument("--round-id", default=None,
                             help="the name this measurement is filed under")
    spec_push_p.add_argument("--previous-out", default=None, metavar="DIR",
                             help="save what each entry held BEFORE the write, "
                                  "which is the only thing that makes a "
                                  "rollback possible: the catalog keeps no "
                                  "version of its own")
    spec_push_p.add_argument("--dry-run", action="store_true",
                             help="write nothing. Read every entry, compare it "
                                  "against the spec, and print what would be "
                                  "written, what is already identical and "
                                  "what would be refused. Run before a push "
                                  "it is a PLAN; run after one it is a DRIFT "
                                  "check, and the difference is only when you "
                                  "run it")
    spec_push_p.set_defaults(func=_cmd_spec_push)

    rollback_p = sub.add_parser(
        "catalog-rollback",
        help="push back what a spec-push replaced: the UNDO step",
        description=(
            "The UNDO step for spec-push.\n\n"
            "Knowledge Catalog keeps no version history of its own, so there "
            "is nothing here to roll back TO unless the push that overwrote "
            "an entry was given --previous-out. That directory holds the "
            "bytes each entry carried before the write, and this verb pushes "
            "them back.\n\n"
            "Without it, a spec-push cannot be undone at all."),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    rollback_p.add_argument("--previous", required=True, metavar="DIR",
                            help="the directory spec-push --previous-out wrote")
    rollback_p.add_argument("--project", required=True)
    rollback_p.add_argument("--catalog-location", default="us")
    rollback_p.add_argument("--entry-group", default="@bigquery")
    rollback_p.add_argument("--dry-run", action="store_true")
    rollback_p.set_defaults(func=_cmd_catalog_rollback)

    classes_p = sub.add_parser(
        "classes",
        help="what each class of context would cost to price, and which are "
             "too small for this many questions")
    classes_p.add_argument("--spec", default=None, metavar="DIR")
    classes_p.add_argument("--golds", default=None,
                           help="to count the working questions")
    classes_p.add_argument("--curate-ids", default=None, metavar="FILE",
                           help="sealed working-question id file written by `split` "
                                "(auto-detected in --workspace when omitted)")
    classes_p.add_argument("--k", type=int, default=1, metavar="N",
                           help="repetitions per question per class arm (default 1)")
    classes_p.add_argument("--working", type=int, default=None,
                           help="the working question count, if there is no golds file")
    classes_p.add_argument("--tables", nargs="+", default=None)
    classes_p.add_argument("--model", default="LATEST_GA_MODEL")
    classes_p.add_argument("--holdout-share", type=float, default=0.3)
    classes_p.add_argument("--seed", default=SPLIT_SEED)
    classes_p.add_argument("--catalog", action="store_true")
    classes_p.add_argument("--served", action="store_true")
    classes_p.add_argument("--project", default=None)
    classes_p.add_argument("--catalog-location", default="us")
    classes_p.add_argument("--entry-group", default="@bigquery")
    classes_p.add_argument("--eval-room", default=None, metavar="PROJECT.DATASET")
    classes_p.add_argument(
        "--cost", action="store_true",
        help="also read what each arm's SQL cost from the warehouse's job "
             "ledger, per class, as cost per answer AND cost per correct "
             "answer. A metadata read, so it costs nothing beyond the round "
             "itself. This is the second axis of value: an agent without good "
             "context explores more, so a class can pay for itself in query "
             "bill even when its accuracy verdict reads NOT PROVEN")
    classes_p.add_argument("--run", action="store_true",
                           help="actually ask the questions and price each "
                                "class, rather than printing the plan")
    classes_p.add_argument("--db", default=None,
                           help="where the gold and predicted SQL run")
    classes_p.add_argument("--location", default="global")
    classes_p.add_argument("--row-cap", type=int, default=DEFAULT_ROW_CAP, metavar="N",
                           help=f"max rows fetched per query (default {DEFAULT_ROW_CAP:,}; 0 for no cap)")
    classes_p.add_argument("--timeout", type=float, default=None, metavar="SECONDS",
                           help="per-statement timeout in seconds (unset: 60 s; 0 for no bound)")
    classes_p.add_argument("--max-bytes", type=_byte_size, default=None, metavar="SIZE",
                           help="byte ceiling for warehouse queries")
    classes_p.add_argument("--max-billed-bytes", type=int, default=None)
    classes_p.add_argument("--usd-per-call", type=float, default=None, metavar="USD",
                           help="measured per-call rate so --budget can bound chat calls")
    classes_p.add_argument("--budget", type=float, default=None)
    classes_p.add_argument("--yes", action="store_true")
    classes_p.add_argument(
        "--save-report", default=None, metavar="FILE",
        help="with --run, write the priced classes as JSON to FILE: each "
             "class's lift, interval, raw p-value and Holm-Bonferroni adjusted "
             "p-value across every class priced in the run")
    classes_p.add_argument("--checkpoint", default=None, metavar="FILE.jsonl",
                           help="answers already paid for; the full arm's are "
                                "reused from a round's checkpoint")
    classes_p.add_argument("--runner", default="ca-api", metavar="ca-api|command|echo|gemini|MODULE:ATTR")
    classes_p.add_argument("--backend", default=None, choices=["ca-api", "command", "echo", "gemini"])
    classes_p.add_argument("--command", dest="runner_command", default=None, metavar="PROGRAM")
    classes_p.add_argument("--runner-version", default=None, metavar="TEXT")
    classes_p.add_argument("--dialect", default=None)
    classes_p.add_argument("--schema", default=None, metavar="FILE")
    classes_p.add_argument("--echo-response", default="")
    classes_p.set_defaults(func=_cmd_classes)

    history_p = sub.add_parser(
        "history", help="one question across every round: what broke it, and when"
    )
    history_p.add_argument("--out", default=None,
                           help="write the full table here as CSV. One row per "
                                "question, one column per round")
    history_p.add_argument("--show", type=int, default=12,
                           help="how many questions to list in the terminal "
                                "(default 12). The file carries all of them")
    history_p.set_defaults(func=_cmd_history)

    worklist_p = sub.add_parser(
        "worklist", help="which context item to look at first, and why"
    )
    worklist_p.add_argument("--run", required=True,
                            help="the CSV `round --run-out` wrote")
    worklist_p.add_argument("--spec", required=True,
                            help="the spec repo the treatment arm was built from")
    worklist_p.add_argument("--tables", nargs="+", default=None)
    worklist_p.set_defaults(func=_cmd_worklist)

    share_p = sub.add_parser(
        "share", help="the only export: counts, lengths and outcomes, no customer text"
    )
    share_p.add_argument("--verdict", required=True,
                         help="the round's verdict JSON")
    share_p.add_argument("--out", required=True,
                         help="where to write the shareable file")
    share_p.add_argument("--map", default=None,
                         help="the real-name to alias map. Keep it out of the "
                              "repository: a map back to the real names is the "
                              "leak the aliases prevent")
    share_p.add_argument("--forbid", nargs="+", default=None,
                         help="strings that must not appear anywhere in the "
                              "output, beyond the table names")
    share_p.add_argument("--forbid-file", default=None,
                         help="a file of forbidden strings, one per line, # for "
                              "comments")
    share_p.set_defaults(func=_cmd_share)

    leak_p = sub.add_parser(
        "leak", help="does the context bundle contain the questions being scored?"
    )
    leak_p.add_argument(
        "--predictions", required=True, help="CSV with id, question, gold_sql"
    )
    leak_p.add_argument(
        "--context", default=None,
        help="file holding everything the agent is given at runtime",
    )
    leak_p.add_argument(
        "--context-per-question", metavar="FILE.json", default=None,
        help="JSON {question_id: context_text} when a retriever chose the context. "
             "Each question is checked against its own retrieved text, and any "
             "question the retriever did not serve - a reserved one - is checked "
             "against everything retrieved, because an answer can sit in a document "
             "fetched for some other question.")
    leak_p.set_defaults(func=_cmd_leak)

    bisect_p = sub.add_parser(
        "bisect",
        help="which rule broke that question: halve the rule set, do not "
             "serialise",
        description=(
            "Five rules went in, the safety line says two reserved questions "
            "broke, and somebody has to say WHICH rule did it.\n\n"
            "One rule per round is the naive answer and it is wrong twice: it "
            "costs about five times the answers, and one rule moves accuracy "
            "so little that a customer-size gold set returns five UNDERPOWERED "
            "verdicts instead of one usable round. This asks only the broken "
            "questions, against halves of the rule set, in ceil(log2(R)) arms "
            "rather than R.\n\n"
            "WHAT IT COSTS IS THE QUESTIONS. Asking a reserved question again "
            "is a second read of it, so a bisected question is spent: it joins "
            "the working half and never counts in a reported number again. "
            "The trade is printed before anything is asked, and --spent-out "
            "records it for `split --spent`."))
    bisect_p.add_argument("--run", required=True, metavar="RUN.csv",
                          help="the round's scored rows. The broken questions "
                               "are read from here, not retyped")
    bisect_p.add_argument("--golds", required=True, metavar="FILE",
                          help="the gold set the run scored against")
    bisect_p.add_argument("--spec", default=None, metavar="DIR")
    bisect_p.add_argument(
        "--db", required=True, metavar="SPEC",
        help="the warehouse the answers are scored against, e.g. "
             "sqlite:///shop.db or bq://PROJECT. REQUIRED: bisect scores every "
             "arm it asks, and without this it accepted the cost sheet and "
             "then raised AttributeError after the money was approved")
    bisect_p.add_argument(
        "--timeout", type=int, default=None,
        help="seconds per statement; unset means 60 on BigQuery, because "
             "predicted SQL is untrusted model output")
    # DEFAULT_ROW_CAP, not None. Two multi-hour hangs in one day came from an
    # unbounded cap, and bisect executes PREDICTED SQL -- written by a model,
    # so untrusted by definition. A guard in tests/test_cli.py refused the
    # None I first wrote here.
    bisect_p.add_argument("--row-cap", type=int, default=DEFAULT_ROW_CAP,
                          help="rows per statement before a result is called "
                               "truncated: a truncated answer key is excluded, "
                               "a truncated prediction is wrong; 0 for no cap")
    bisect_p.add_argument("--project", default=None,
                          help="the project the CA API chat calls are billed "
                               "to; required with the default --runner ca-api")
    bisect_p.add_argument("--location", default="us")
    bisect_p.add_argument("--tables", nargs="+", default=None)
    bisect_p.add_argument("--model", default="LATEST_GA_MODEL")
    bisect_p.add_argument(
        "--runner", default="ca-api", metavar="ca-api|MODULE:ATTR",
        help="who answers the narrowed arms: ca-api (default), or MODULE:ATTR "
             "naming any Runner (a class with a no-argument constructor, an "
             "instance, or a callable taking the parsed arguments). The same "
             "row cap, timeout, byte ceiling and budget apply to every runner")
    bisect_p.add_argument(
        "--k", type=int, default=None, metavar="N",
        help="answers per arm, decided by a strict majority (default 3). One "
             "answer is a sample, and a single flaky draw would blame the "
             "wrong half")
    bisect_p.add_argument(
        "--control-arm", default=None, metavar="LABEL",
        help="the run's control arm label, when the labels in --run do not "
             "say which is which")
    bisect_p.add_argument(
        "--treatment-arm", default=None, metavar="LABEL",
        help="the run's treatment arm label, when the labels in --run do not "
             "say which is which")
    bisect_p.add_argument("--questions", default=None, metavar="IDS",
                          help="comma separated, to bisect fewer than all of "
                               "them. Every id must be one the context "
                               "actually broke")
    bisect_p.add_argument("--spent-out", default=None, metavar="FILE",
                          help="append the bisected ids here, so `split "
                               "--spent` can keep them out of the reserved "
                               "half for good")
    bisect_p.add_argument("--estimate-only", action="store_true",
                          help="price it and stop")
    bisect_p.add_argument("--max-bytes", type=_byte_size, default=None, metavar="SIZE",
                          help="byte ceiling for warehouse queries")
    bisect_p.add_argument("--max-billed-bytes", type=int, default=None)
    bisect_p.add_argument("--usd-per-call", type=float, default=None, metavar="USD",
                          help="measured per-call rate so --budget can bound chat calls")
    bisect_p.add_argument("--budget", type=float, default=None)
    bisect_p.add_argument("--yes", action="store_true")
    bisect_p.add_argument("--backend", default=None, choices=["ca-api", "command", "echo", "gemini"])
    bisect_p.add_argument("--command", dest="runner_command", default=None, metavar="PROGRAM")
    bisect_p.add_argument("--runner-version", default=None, metavar="TEXT")
    bisect_p.add_argument("--dialect", default=None)
    bisect_p.add_argument("--schema", default=None, metavar="FILE")
    bisect_p.add_argument("--echo-response", default="")
    bisect_p.set_defaults(func=_cmd_bisect)

    split_p = sub.add_parser("split", help="stable curate/holdout split of a gold set")
    split_p.add_argument("--golds", required=True, help="CSV with an id column")
    split_p.add_argument("--holdout-fraction", type=float, default=0.3)
    split_p.add_argument("--seed", default=SPLIT_SEED)
    split_p.add_argument("--out-curate", default=None,
                         help="id list (default: curate_ids.txt)")
    split_p.add_argument("--out-holdout", default=None,
                         help="id list (default: holdout_ids.txt)")
    split_p.add_argument(
        "--out-curate-csv", default=None, metavar="FILE",
        help="the curate rows of --golds, every column kept (written under "
             "--workspace by default)")
    split_p.add_argument(
        "--out-holdout-csv", default=None, metavar="FILE",
        help="the holdout rows of --golds, every column kept")
    split_p.add_argument(
        "--spent", default=None, metavar="FILE",
        help="ids that may never be reserved again, one per line. `bisect` "
             "writes this file: asking a reserved question a second time is a "
             "second read of it, so a bisected question joins the working "
             "half for good. Without this flag the discipline would be "
             "something a person had to remember")
    split_p.set_defaults(func=_cmd_split)

    ablate_p = sub.add_parser(
        "ablate", help="paired comparison of two arms: what was the context worth"
    )
    ablate_p.add_argument(
        "--db", default=None,
        help=DB_HELP + "; needed only when an arm is given as predictions CSVs "
             "rather than saved reports")
    ablate_p.add_argument(
        "--without-context", nargs="+", action="extend",
        help="baseline predictions CSV; list several or repeat the flag for repeated runs")
    ablate_p.add_argument(
        "--with-context", nargs="+", action="extend",
        help="predictions CSV with the context added; list several or repeat the flag")
    ablate_p.add_argument(
        "--without-report", nargs="+", action="extend",
        help="saved report (score --save-report) for the baseline arm; list several or "
             "repeat the flag for repeated runs, same as --without-context")
    ablate_p.add_argument(
        "--with-report", nargs="+", action="extend",
        help="saved report for the context arm; list several or repeat the flag")
    ablate_p.add_argument(
        "--row-cap", type=int, default=DEFAULT_ROW_CAP,
        help="max rows fetched per query (does not bound time; see --timeout)")
    ablate_p.add_argument(
        "--confidence", type=float, default=0.95,
        help="confidence level for the two accuracy intervals (default 0.95)")
    ablate_p.add_argument("--adjusted", action="store_true",
                          help="compare judge-adjusted correctness instead of raw execution")
    ablate_p.add_argument("--ids", default=None, metavar="FILE",
                          help="restrict both arms to these question ids (one per line, as "
                               "split writes): the curate half for a training reading, the "
                               "holdout half for the number")
    ablate_p.add_argument(
        "--show", action="store_true",
        help="name every question the context broke or fixed")
    ablate_p.add_argument("--holdout-ledger", default=None, metavar="FILE",
                          help="JSON file counting how many times reserved questions were read")
    ablate_p.add_argument("--force", action="store_true",
                          help="override a second holdout read guard; recorded in the manifest")
    ablate_p.add_argument(
        "--canary-baseline", default=None, metavar="FILE",
        help="the earlier control arm, as its saved score report or a round --out "
             "file. The model canary compares this run's control arm against it, "
             "question by question, and the word is INVALID when it moved outside "
             "its earlier interval")
    ablate_p.add_argument(
        "--positive-control", action="store_true",
        help="allow an arm whose predictions are the gold statement on every "
             "question (read from predictions CSVs). Without it such an arm is a "
             "copy of the answer key and the word is INVALID")
    _add_run_flags(ablate_p)
    ablate_p.set_defaults(func=_cmd_ablate)

    attribute_p = sub.add_parser(
        "attribute",
        help="name the context rules behind an ablation's broken/fixed questions",
    )
    attribute_p.add_argument(
        "--db", default=None,
        help=DB_HELP + " Not needed when both arms are given as saved reports.")
    attribute_p.add_argument(
        "--without-context", "--without", dest="without_context",
        required=True, nargs="+", action="extend",
        help="baseline predictions CSV; list several or repeat the flag. Always "
             "needed: a saved report keeps the verdict, not the SQL, and the SQL is "
             "what a rule is credited against. Reading it costs nothing.")
    attribute_p.add_argument(
        "--with-context", "--with", dest="with_context",
        required=True, nargs="+", action="extend",
        help="predictions CSV with the context added; list several or repeat the flag")
    attribute_p.add_argument(
        "--without-report", nargs="+", action="extend",
        help="saved report (score --save-report) for the baseline arm, so the scoring "
             "is not repeated; list several or repeat the flag")
    attribute_p.add_argument(
        "--with-report", nargs="+", action="extend",
        help="saved report for the context arm; list several or repeat the flag")
    attribute_p.add_argument(
        "--context", required=True,
        help="the context file whose rules get suspected, one "
             '`- "phrase" -> meaning` line per rule; a rule is matched by the '
             "table.column its meaning names, lines with none are counted")
    attribute_p.add_argument("--row-cap", type=int, default=DEFAULT_ROW_CAP)
    attribute_p.add_argument("--confidence", type=float, default=0.95)
    _add_run_flags(attribute_p)
    attribute_p.set_defaults(func=_cmd_attribute)

    generate_p = sub.add_parser(
        "generate",
        help="produce predictions: same prompt, arms differ only by context",
    )
    generate_p.add_argument(
        "--questions", required=True,
        help="CSV with id, question, gold_sql (gold rides along, never sent)")
    generate_p.add_argument(
        "--schema", default=None, help="schema text file")
    generate_p.add_argument("--out", required=True, help="predictions CSV path")
    generate_p.add_argument(
        "--context", default=None,
        help="the context under test (glossary/rules file); omit for baseline")
    generate_p.add_argument(
        "--examples", default=None,
        help="JSON {id: examples_text} from curate-examples")
    generate_p.add_argument(
        "--context-per-question", metavar="FILE.json", default=None,
        help='JSON {question_id: context_text}, which is what a retriever emits. '
             'Use it when the whole documentation does not fit in a prompt and a '
             'router picks what each question sees. Merges with --examples. The arm '
             'is named after what was retrieved rather than after the file, so the '
             'same retriever over a source that changed is a different arm.')
    generate_p.add_argument(
        "--backend", choices=["gemini", "echo", "command"], default="gemini",
        help="echo returns --echo-response verbatim, for offline runs/tests; command "
             "runs --command once per question with JSON on stdin and reads SQL from stdout")
    generate_p.add_argument("--echo-response", default="SELECT 1;")
    generate_p.add_argument("--command", dest="runner_command", default=None, metavar="PROGRAM",
                            help="with --backend command: the agent under test. stdin gets "
                                 '{"id","question","rep","schema","context"}; stdout is the SQL, '
                                 'or {"sql","table"} with the routed table; non-zero exit or '
                                 "--timeout is an empty answer")
    generate_p.add_argument("--pass-env", action="append", default=None, metavar="VAR[,VAR...]",
                            help="with --backend command: environment variable names to forward to the child process")
    generate_p.add_argument("--runner-version", default=None, metavar="TEXT",
                            help="with --backend command: the agent's version, recorded in the "
                                 "run manifest so the arm can be named later")
    generate_p.add_argument(
        "--model", default="gemini-2.5-flash",
        help="Gemini model for --backend gemini (default: gemini-2.5-flash)")
    generate_p.add_argument("--project", default=os.environ.get("CONTEXTLIFT_PROJECT"),
                            help="Vertex project (default: $CONTEXTLIFT_PROJECT); when "
                                 "$GEMINI_API_KEY is set, use the Google AI Studio "
                                 "Developer API instead")
    generate_p.add_argument(
        "--reps", type=int, default=1,
        help="repetitions; >1 writes out_rep1.csv.. (one run is a sample)")
    generate_p.add_argument("--workers", type=int, default=4)
    generate_p.add_argument("--dialect", default=None,
                            help="the SQL dialect named in the prompt (default: BigQuery when "
                                 "--db or the workspace's bigquery.txt is a bq:// spec, else SQLite)")
    generate_p.add_argument(
        "--retry", action="store_true",
        help="check each draft without running it (BigQuery dry run, SQLite EXPLAIN), run a "
             "clean one once, and feed an error or empty result back once: a prompt backend "
             "gets it appended, a command runner gets attempt/previous_sql/error in its JSON")
    generate_p.add_argument("--db", default=None, help="database for --retry: " + DB_HELP)
    generate_p.add_argument(
        "--timeout", type=float, default=30.0,
        help="per-query bound for the --retry execution")
    _add_warehouse_flags(generate_p, estimate=False)
    generate_p.add_argument(
        "--estimate-only", action="store_true",
        help="count the real prompts, print the cost estimate, make no "
             "model call")
    generate_p.add_argument(
        "--budget", type=float, default=None, metavar="USD",
        help="refuse to start when the estimate is above this, and stop "
             "answering (EMPTY predictions) once spend reaches it")
    generate_p.add_argument(
        "--input-price", type=float, default=None, metavar="USD_PER_MILLION",
        help="override the input token price for --model")
    generate_p.add_argument(
        "--output-price", type=float, default=None, metavar="USD_PER_MILLION",
        help="override the output token price for --model")
    generate_p.add_argument(
        "--json", action="store_true",
        help="with --estimate-only, print the estimate as JSON")
    generate_p.add_argument("--yes", action="store_true",
                         help="say yes in writing instead of typing RUN at a "
                              "terminal; needs --budget, and is recorded with "
                              "the argv that carried it")
    generate_p.add_argument("--holdout-ledger", default=None, metavar="FILE",
                            help="JSON file counting how many times reserved questions were read")
    generate_p.add_argument("--force", action="store_true",
                            help="override a second holdout read guard; recorded in the manifest")
    generate_p.add_argument(
        "--checkpoint", default=None, metavar="FILE",
        help="append each generated prediction to a JSONL checkpoint file and skip "
             "already-completed question ids on resume")
    generate_p.set_defaults(func=_cmd_generate)

    curate_p = sub.add_parser(
        "curate-examples",
        help="build a leak-checked worked-example bank from a gold pool",
    )
    curate_p.add_argument(
        "--pool", required=True,
        help="CSV (id, question, gold_sql) examples may come from")
    curate_p.add_argument(
        "--targets", required=True,
        help="CSV (id, question, gold_sql) that will be scored; their answers "
             "are banned from the bank")
    curate_p.add_argument("--out", required=True, help="bank JSON path")
    curate_p.add_argument("--per-question", type=int, default=3)
    curate_p.set_defaults(func=_cmd_curate_examples)

    climb_p = sub.add_parser(
        "climb", help="track accuracy across rounds of context enrichment"
    )
    climb_p.add_argument("--db", default=None,
                         help=DB_HELP + " (needed only when a round is a predictions CSV)")
    climb_p.add_argument("--adjusted", action="store_true",
                         help="compare judge-adjusted correctness instead of raw execution")
    climb_p.add_argument(
        "--round",
        nargs="+",
        action="extend",
        required=True,
        metavar="LABEL=PATH",
        help="one per round, baseline first; list them or repeat the flag. PATH is a "
             "predictions CSV "
             "(scored here) or a saved score report (free); repeat a label with one "
             "report per repetition to pool them",
    )
    climb_p.add_argument(
        "--holdout",
        action="store_true",
        help="these questions were held out of curation, so suppress the "
        "overfitting warning",
    )
    climb_p.add_argument("--row-cap", type=int, default=DEFAULT_ROW_CAP)
    climb_p.add_argument("--confidence", type=float, default=0.95)
    climb_p.add_argument("--ids", default=None, metavar="FILE",
                         help="restrict every round to these question ids (one per line)")
    climb_p.add_argument(
        "--show", action="store_true",
        help="name what each round broke and fixed vs the round before")
    climb_p.add_argument("--holdout-ledger", default=None, metavar="FILE",
                         help="JSON file counting how many times reserved questions were read")
    climb_p.add_argument("--force", action="store_true",
                         help="override a second holdout read guard; recorded in the manifest")
    _add_run_flags(climb_p)
    climb_p.set_defaults(func=_cmd_climb)

    lint_p = sub.add_parser(
        "lint", help="refuse written context with a defect, before a round is "
                     "paid for")
    lint_p.add_argument("--spec", default=None,
                        help="the spec repo directory (rules/, schema/, "
                             "examples/)")
    lint_p.add_argument("--dbt", default=None, metavar="PATH",
                        help="dbt project dir, schema/MetricFlow YAML, or target/manifest.json")
    lint_p.add_argument("--snowflake-semantic", dest="snowflake_semantic", default=None, metavar="PATH",
                        help="Snowflake Semantic View YAML/JSON specification")
    lint_p.add_argument("--ossie", default=None, metavar="PATH",
                        help="Apache Ossie semantic model YAML/JSON file")
    lint_p.add_argument("--lookml", default=None, metavar="PATH",
                        help="LookML project directory")
    lint_p.add_argument("--allow-untested-version", action="store_true",
                        help="with --ossie: read an untested Ossie spec version")
    lint_p.add_argument(
        "--golds", default=None,
        help="the gold set CSV. Without it the checks that need to know what "
             "the questions touch are SKIPPED and the report says so, rather "
             "than passing by default")
    lint_p.add_argument(
        "--domain", default=None, metavar="NAME",
        help="lint one domain of a multi-domain spec repo (spec/domains/NAME) "
             "together with the org rules it inherits; the Conflict Radar still "
             "warns about peer domains that define the same term differently")
    lint_p.add_argument(
        "--db", default=None, metavar="SPEC",
        help="also check every quoted enum literal in the rules against the live "
             "column values (SQLite, DuckDB or bq://). Off by default, so plain "
             "lint stays free and offline")
    lint_p.add_argument(
        "--db-role", default=None, metavar="ROLE",
        help="Explicit warehouse caller role / identity for RLS & masking policy honoring "
             "(Postgres SET ROLE, Snowflake role=, Databricks caller header, BigQuery metadata)")
    lint_p.add_argument("--json", action="store_true")
    lint_p.add_argument("--format", dest="fmt", choices=("text", "sarif"), default="text",
                        help="output format: text (default) or sarif (SARIF v2.1.0 JSON)")
    lint_p.set_defaults(func=_cmd_lint)

    triage_p = sub.add_parser(
        "triage", help="sort failures by shape, so curation has a target"
    )
    triage_p.add_argument("--db", default=None, help=DB_HELP)
    triage_p.add_argument("--predictions", default=None, help="predictions CSV")
    triage_p.add_argument(
        "--report", default=None, metavar="FILE",
        help="a saved score report (score --save-report); with it, no SQL "
             "runs and --db/--predictions are not needed")
    triage_p.add_argument(
        "--show", action="store_true", help="list every failing question"
    )
    triage_p.add_argument(
        "--execution-only",
        action="store_true",
        help="triage raw execution failures, ignoring judge upgrades",
    )
    triage_p.add_argument("--row-cap", type=int, default=DEFAULT_ROW_CAP)
    _add_run_flags(triage_p)
    triage_p.add_argument("--confidence", type=float, default=0.95)
    triage_p.set_defaults(func=_cmd_triage)


    from ..packaged_tools import DOC_MANIFEST_ENV

    estate_shape_p = sub.add_parser(
        "estate-shape",
        help="report question/table redundancy and split shared-ground over gold CSVs",
    )
    estate_shape_p.add_argument(
        "csv_files", nargs="+", metavar="CSV",
        help="gold or candidate CSV files carrying a gold_sql column",
    )
    estate_shape_p.set_defaults(func=_cmd_estate_shape)

    doc_cov_p = sub.add_parser(
        "doc-coverage",
        help="count how many candidate or gold rows read a documented dataset",
    )
    doc_cov_p.add_argument(
        "--manifest", default=os.environ.get(DOC_MANIFEST_ENV), metavar="YAML",
        help=f"catalog manifest listing documented datasets (or set {DOC_MANIFEST_ENV})",
    )
    doc_cov_p.add_argument(
        "csv_files", nargs="+", metavar="CSV",
        help="candidate or gold CSV files carrying a gold_sql column",
    )
    doc_cov_p.set_defaults(func=_cmd_doc_coverage)

    res_lift_p = sub.add_parser(
        "resolvable-lift",
        help="compute exact McNemar resolvable lift floors and sample-size planning",
    )
    res_lift_p.add_argument(
        "--n", type=int, default=None,
        help="optional question count to evaluate directly",
    )
    res_lift_p.add_argument(
        "--no-plan", action="store_true",
        help="omit the sample-size planning section",
    )
    res_lift_p.set_defaults(func=_cmd_resolvable_lift)

    spec_schema_p = sub.add_parser(
        "spec-schema",
        help="write one spec/schema YAML file per table from BigQuery INFORMATION_SCHEMA",
    )
    spec_schema_p.add_argument(
        "--project", required=True,
        help="the BILLING project for the query",
    )
    spec_schema_p.add_argument(
        "--out", required=True,
        help="the spec/schema directory to write into",
    )
    spec_schema_p.add_argument("--tables-file", default=None, help="one table name per line")
    spec_schema_p.add_argument("--tables", default=None, help="comma-separated table names")
    spec_schema_p.add_argument(
        "--search-projects", default="",
        help="comma-separated projects to look a two-part name up in, in order. Defaults to --project alone",
    )
    spec_schema_p.set_defaults(func=_cmd_spec_schema)

    pr_summary_p = sub.add_parser(
        "pr-summary",
        help="one pull-request comment from a run's saved outputs: verdict, safety, "
             "strict against tolerant accuracy, conflicts, cost per correct answer",
    )
    pr_summary_p.add_argument("--format", dest="fmt", choices=("markdown", "json"),
                              default="markdown",
                              help="markdown for a PR comment (default), or json")
    pr_summary_p.add_argument("--report", default=None, metavar="FILE",
                              help="a saved ablate or round JSON report, scored strictly (use '-' or pipe JSON on stdin)")
    pr_summary_p.add_argument("--tolerate-report", default=None, metavar="FILE",
                              help="the same comparison scored with --extra-columns tolerate")
    pr_summary_p.add_argument("--lint", default=None, metavar="FILE",
                              help="saved `contextlift lint --json` output (the Conflict Radar)")
    pr_summary_p.add_argument("--attribution", default=None, metavar="FILE",
                              help="saved `contextlift attribute --json` output")
    pr_summary_p.add_argument("--cost", default=None, metavar="FILE",
                              help="JSON with baseline and candidate spend and correct counts")
    pr_summary_p.add_argument("--safety", default=None, metavar="FILE",
                              help="JSON with leak, gate and holdout safety metadata")
    pr_summary_p.add_argument("--domain", default=None, metavar="NAME",
                              help="the domain this pull request changes")
    pr_summary_p.add_argument("--out", default=None, metavar="FILE",
                              help="write the summary here instead of standard output")
    pr_summary_p.set_defaults(func=_cmd_pr_summary)

    verify_att_p = sub.add_parser(
        "verify-attestation",
        help="verify tamper-evident hash, HMAC signature, and chain on an attestation.json",
    )
    verify_att_p.add_argument("file", help="path to attestation.json")
    verify_att_p.add_argument("--sign-key", default=None, metavar="SECRET",
                              help="HMAC-SHA256 key to verify signature (or CONTEXTLIFT_SIGN_KEY)")
    verify_att_p.add_argument("--require-signature", action="store_true",
                              help="fail if the attestation is unsigned")
    verify_att_p.add_argument("--prev", default=None, metavar="FILE",
                              help="previous attestation.json to verify the hash chain against")
    verify_att_p.add_argument("--spec", default=None, metavar="DIR",
                              help="verify that the attestation matches the current spec directory")
    verify_att_p.add_argument("--domain", default=None, metavar="NAME",
                              help="domain scope when checking against --spec")
    verify_att_p.add_argument("--require-certified", action="store_true",
                              help="fail unless signed, matches --spec, REAL GAIN, fresh holdout, and policy passed")
    verify_att_p.add_argument("--max-age-seconds", type=float, default=None, metavar="SECONDS",
                              help="fail if the attestation timestamp is older than SECONDS")
    verify_att_p.set_defaults(func=_cmd_verify_attestation)

    otel_p = sub.add_parser(
        "export-otel",
        help="export a saved attestation or round JSON as OpenTelemetry OTLP JSON",
    )
    otel_p.add_argument("--input", required=True, metavar="FILE",
                        help="attestation.json or round output JSON")
    otel_p.add_argument("--out", default=None, metavar="FILE",
                        help="write OTLP JSON here instead of stdout")
    otel_p.add_argument("--service-name", default="contextlift", metavar="NAME")
    otel_p.set_defaults(func=_cmd_export_otel)

    ingest_p = sub.add_parser(
        "ingest-failures",
        help="ingest production agent failures JSONL into a PII-redacted Steward review sheet",
    )
    ingest_p.add_argument("--input", required=True, metavar="FILE.jsonl",
                          help="production failures JSONL file")
    ingest_p.add_argument("--out", required=True, metavar="FILE.csv",
                          help="output review.csv ready for `contextlift review --html`")
    ingest_p.add_argument("--db", default=None, help=DB_HELP)
    ingest_p.add_argument("--db-role", default=None, metavar="ROLE")
    ingest_p.add_argument("--force", action="store_true",
                          help="overwrite existing review.csv rows instead of preserving prior steward decisions")
    ingest_p.set_defaults(func=_cmd_ingest_failures)

    init_p = sub.add_parser(
        "init",
        help="detect local DuckDB/SQLite/dbt assets and bootstrap contextlift.yaml + starter spec",
    )
    init_p.add_argument("--dir", default=".", metavar="DIR",
                        help="target project directory (default: current directory)")
    init_p.add_argument("--db", default=None, help=DB_HELP)
    init_p.add_argument("--dbt", default=None, metavar="PATH",
                        help="optional dbt project directory, schema/MetricFlow YAML, or target/manifest.json")
    init_p.add_argument("--sql-dir", default=None, metavar="DIR",
                        help="optional folder of .sql files to bootstrap initial gold candidates")
    init_p.add_argument("--force", action="store_true",
                        help="overwrite existing contextlift.yaml")
    init_p.set_defaults(func=_cmd_init)

    compile_p = sub.add_parser(
        "compile",
        help="compile a verified spec to ossie, snowflake-yaml, or dbt-yaml with proof metadata",
    )
    compile_p.add_argument("--spec", required=True, metavar="DIR",
                           help="source contextlift spec directory")
    compile_p.add_argument("--target", required=True,
                           choices=["ossie", "snowflake-yaml", "dbt-yaml"],
                           help="output semantic format")
    compile_p.add_argument("--out", default=None, metavar="FILE",
                           help="write compiled output here (default: stdout)")
    compile_p.add_argument("--attestation", default=None, metavar="FILE",
                           help="optional attestation.json whose arm_id and verdict are stamped into the header")
    compile_p.add_argument("--sign-key", default=None, metavar="SECRET",
                           help="optional HMAC-SHA256 signing key to verify --attestation (or set CONTEXTLIFT_SIGN_KEY)")
    compile_p.add_argument("--require-signature", action="store_true",
                           help="fail closed unless --attestation carries a verified HMAC-SHA256 signature")
    compile_p.add_argument("--domain", default=None, metavar="NAME")
    compile_p.set_defaults(func=_cmd_compile)

    mcp_p = sub.add_parser(
        "serve-mcp",
        help="serve a certified Arm over JSON-RPC 2.0 stdio MCP (zero extra deps)",
    )
    mcp_p.add_argument("--spec", required=True, metavar="DIR",
                       help="certified spec directory to expose over MCP")
    mcp_p.add_argument("--db", default=None, help=DB_HELP)
    mcp_p.add_argument("--attestation", default=None, metavar="FILE",
                       help="optional signed attestation.json exposed by get_attestation_status")
    mcp_p.add_argument("--sign-key", default=None, metavar="SECRET")
    mcp_p.add_argument("--require-signature", action="store_true",
                       help="refuse to start unless --attestation carries a verified HMAC-SHA256 signature")
    mcp_p.add_argument("--require-certified", action="store_true",
                       help="refuse to start unless attestation is signed, matches spec, is REAL GAIN, and passes policy")
    mcp_p.add_argument("--max-age-seconds", type=float, default=None, metavar="SECONDS",
                       help="refuse to start if --attestation is older than SECONDS")
    mcp_p.add_argument("--audit-log", default=None, metavar="FILE.jsonl",
                       help="append JSONL tool-call audit records to FILE.jsonl")
    mcp_p.add_argument("--domain", default=None, metavar="NAME")
    mcp_p.set_defaults(func=_cmd_serve_mcp)

    suggest_p = sub.add_parser(
        "suggest",
        help="propose lint- and leak-screened rule patches strictly from curate-set failures",
    )
    suggest_p.add_argument("--report", required=True, metavar="FILE.json",
                           help="saved curate-set score report JSON (holdout IDs are refused)")
    suggest_p.add_argument("--spec", required=True, metavar="DIR",
                           help="context spec directory to screen proposals against")
    suggest_p.add_argument("--curate-ids", default=None, metavar="FILE",
                           help="working-set question IDs file")
    suggest_p.add_argument("--holdout-ids", default=None, metavar="FILE",
                           help="reserved holdout IDs file (hard-refused if overlapping --report)")
    suggest_p.add_argument("--holdout-golds", default=None, metavar="FILE.csv",
                           help="reserved holdout golds CSV for leakage screening")
    suggest_p.add_argument("--attribution", default=None, metavar="FILE.json",
                           help="optional `attribute --json` output to tighten regressed rules")
    suggest_p.add_argument("--db", default=None, help=DB_HELP)
    suggest_p.add_argument("--proposer-cmd", default=None, metavar="PROGRAM",
                           help="optional external command proposing candidate patches from curate failures")
    suggest_p.add_argument("--out", default=None, metavar="FILE.md",
                           help="write reviewable Markdown diff pack here")
    suggest_p.set_defaults(func=_cmd_suggest)

    xray_p = sub.add_parser(
        "xray",
        help="find live SQL traps and disagreements read-only (0 LLM calls) and write xray/forks.csv",
    )
    xray_p.add_argument("--db", required=True, help=DB_HELP)
    xray_p.add_argument("--spec", default=None, metavar="DIR",
                        help="optional spec directory for dead-enum and cross-layer checks")
    xray_p.add_argument("--dbt", default=None, metavar="PATH",
                        help="optional dbt project dir, schema/MetricFlow YAML, or target/manifest.json")
    xray_p.add_argument("--snowflake-semantic", dest="snowflake_semantic", default=None, metavar="PATH",
                        help="optional Snowflake Semantic View YAML/JSON specification")
    xray_p.add_argument("--ossie", default=None, metavar="PATH",
                        help="optional Apache Ossie semantic model YAML/JSON file")
    xray_p.add_argument("--lookml", default=None, metavar="PATH",
                        help="optional LookML project directory")
    xray_p.add_argument("--allow-untested-version", action="store_true",
                        help="with --ossie: read an untested Ossie spec version")
    xray_p.add_argument("--golds", default=None, metavar="FILE",
                        help="optional gold CSV/JSON to audit which discovered forks hit existing golds")
    xray_p.add_argument("--all", action="store_true",
                        help="show every discovered fork without the default limit and include ID columns")
    xray_p.add_argument("--limit", type=int, default=10, metavar="N",
                        help="maximum forks to print and write (default 10; ignored with --all)")
    xray_p.add_argument("--out", default="xray/forks.csv", metavar="FILE.csv",
                        help="where to write Steward-ready forks CSV (default: xray/forks.csv)")
    xray_p.add_argument("--no-write", action="store_true",
                        help="inspect and report only; do not write forks.csv")
    xray_p.add_argument("--timeout", type=float, default=None, metavar="SECONDS",
                        help="per-statement read-only timeout in seconds")
    xray_p.add_argument("--db-role", default=None, metavar="ROLE",
                        help="explicit warehouse caller role / identity for RLS & masking")
    xray_p.set_defaults(func=_cmd_xray)

    for _subparser in sub.choices.values():
        if not any("--json" in _act.option_strings for _act in _subparser._actions):
            _subparser.add_argument(
                "--json", action="store_true",
                help="emit machine-readable JSON output",
            )

    parser.epilog = HELP_EPILOG.format(total=len(sub.choices))

    # Listed in the order a person RUNS them, not the order they were
    # registered. Registration order put `bundle` (read the result) above
    # `round` (produce the result), which teaches the loop backwards.
    #
    # `_choices_actions` is private, so this is guarded: if a future argparse
    # drops it, the help falls back to registration order, which is merely
    # worse and not broken. A display detail must never raise.
    try:
        order = {name: i for i, name in enumerate(CORE_VERBS)}
        sub._choices_actions.sort(
            key=lambda a: order.get(a.dest, len(order)))
    except (AttributeError, TypeError):  # pragma: no cover -- argparse changed
        pass
    return parser


def _config_has_dest(config: dict, dest: str) -> bool:
    """True if `config` (contextlift.yaml) supplies a non-None default for `dest`."""
    from ..config import _RUNNER_TO_ARG, _TOP_LEVEL_TO_ARG

    for cfg_key, arg_names in _TOP_LEVEL_TO_ARG.items():
        cands = (arg_names,) if isinstance(arg_names, str) else tuple(arg_names)
        if dest in cands and config.get(cfg_key) is not None:
            return True
    runner = config.get("runner")
    if isinstance(runner, dict):
        for r_key, candidates in _RUNNER_TO_ARG.items():
            if dest in candidates and runner.get(r_key) is not None:
                return True
    return False


def _config_search_dirs(given: list[str]) -> list[pathlib.Path]:
    """Candidate directories to search for contextlift.yaml ([--workspace, --spec, CWD])."""
    from ..config import discover_config_search_dirs

    return discover_config_search_dirs(argv=given)


def _parse_with_project_config(parser: argparse.ArgumentParser, given: list[str]) -> argparse.Namespace:
    """Parse `given` with optional `contextlift.yaml` defaults; CLI flags always win."""
    from ..config import apply_config_defaults, load_project_config

    wants_help = any(t in ("-h", "--help", "-V", "--version") for t in given)
    config: dict = {}
    if not wants_help:
        config = load_project_config(search_dirs=_config_search_dirs(given))
    choices = parser._subparsers._group_actions[0].choices
    subcommand = None
    skip_next = False
    for token in given:
        if skip_next:
            skip_next = False
            continue
        if token == "--workspace":
            skip_next = True
            continue
        if token.startswith("-"):
            continue
        if token in choices:
            subcommand = token
            break

    relaxed: list[argparse.Action] = []
    subparser = choices.get(subcommand) if subcommand else None
    if config and subparser is not None and not any(t in ("-h", "--help") for t in given):
        for action in subparser._actions:
            if action.required and _config_has_dest(config, action.dest):
                action.required = False
                relaxed.append(action)

    try:
        args = parser.parse_args(given)
    finally:
        for action in relaxed:
            action.required = True

    explicit_keys: set[str] = {"command"}
    if os.environ.get("CONTEXTLIFT_WORKSPACE"):
        explicit_keys.add("workspace")
    opt_map: dict[str, str] = {}
    for act in parser._actions:
        for opt in act.option_strings:
            opt_map[opt] = act.dest
    chosen_sub = choices.get(getattr(args, "command", None) or "")
    if chosen_sub is not None:
        for act in chosen_sub._actions:
            for opt in act.option_strings:
                opt_map[opt] = act.dest
    for token in given:
        if not token.startswith("-"):
            continue
        flag = token.split("=", 1)[0]
        if flag in opt_map:
            explicit_keys.add(opt_map[flag])
    # Explicit --runner on the CLI selects the runner backend and must
    # prevent contextlift.yaml's runner.backend from populating --backend
    # and silently overriding --runner.
    if "runner" in explicit_keys:
        explicit_keys.add("backend")
    if "backend" in explicit_keys:
        explicit_keys.add("runner")
    args._explicit_keys = explicit_keys

    if config:
        choices_map: dict[str, set] = {}
        if chosen_sub is not None:
            for act in chosen_sub._actions:
                if act.choices is not None:
                    choices_map[act.dest] = set(act.choices)
        apply_config_defaults(
            args,
            config,
            explicit_keys=explicit_keys,
            trust_config=bool(getattr(args, "trust_config", False)),
            choices_map=choices_map,
        )
        for action in relaxed:
            if getattr(args, action.dest, None) is None:
                opt_label = "/".join(action.option_strings) or action.dest
                parser.error(f"the following arguments are required: {opt_label}")
    return args


def _wrap_json_handler(handler):
    """Ensure stdout is valid parseable JSON when --json is passed to any verb."""

    def _wrapped(args: argparse.Namespace) -> int:
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                rc = int(handler(args) or 0)
        except FileNotFoundError as exc:
            from ..workspace import missing_file_message

            msg = missing_file_message(exc)
            print(msg, file=sys.stderr)
            raw = buf.getvalue()
            payload = {
                "command": getattr(args, "command", ""),
                "exit_code": 2,
                "ok": False,
                "error": msg,
                "output": raw.rstrip("\n"),
                "lines": raw.splitlines(),
            }
            sys.stdout.write(json.dumps(payload, indent=1) + "\n")
            return 2
        except ModuleNotFoundError as exc:
            from ..doctor import missing_extra_message

            msg = missing_extra_message(exc)
            print(msg, file=sys.stderr)
            raw = buf.getvalue()
            payload = {
                "command": getattr(args, "command", ""),
                "exit_code": 2,
                "ok": False,
                "error": msg,
                "output": raw.rstrip("\n"),
                "lines": raw.splitlines(),
            }
            sys.stdout.write(json.dumps(payload, indent=1) + "\n")
            return 2
        except SystemExit as exc:
            code = int(exc.code or 0) if (exc.code is None or isinstance(exc.code, int)) else 2
            err_msg = "" if (exc.code is None or isinstance(exc.code, int)) else str(exc.code)
            if err_msg:
                print(err_msg, file=sys.stderr)
            raw = buf.getvalue()
            payload = {
                "command": getattr(args, "command", ""),
                "exit_code": code,
                "ok": code == 0,
                "error": err_msg or None,
                "output": raw.rstrip("\n"),
                "lines": raw.splitlines(),
            }
            extra = getattr(args, "_json_extra", None)
            if isinstance(extra, dict):
                for k, v in extra.items():
                    if k not in payload:
                        payload[k] = v
            sys.stdout.write(json.dumps(payload, indent=1) + "\n")
            return code

        raw = buf.getvalue()
        stripped = raw.strip()
        if stripped:
            try:
                json.loads(stripped)
            except ValueError:
                pass
            else:
                sys.stdout.write(raw if raw.endswith("\n") else raw + "\n")
                return rc
        payload = {
            "command": getattr(args, "command", ""),
            "exit_code": rc,
            "ok": rc == 0,
            "output": raw.rstrip("\n"),
            "lines": raw.splitlines(),
        }
        extra = getattr(args, "_json_extra", None)
        if isinstance(extra, dict):
            for k, v in extra.items():
                if k not in payload:
                    payload[k] = v
        sys.stdout.write(json.dumps(payload, indent=1) + "\n")
        return rc

    return _wrapped


def main(argv: list[str] | None = None) -> int:
    """Parse args and dispatch; returns the process exit code.

    With --workspace (or $CONTEXTLIFT_WORKSPACE) the same handler runs inside a
    recorded run directory; without it, nothing about a command changes.
    """
    given = list(argv) if argv is not None else sys.argv[1:]
    if "--help-all" in given:
        parser = _build_parser(show_all=True)
        # Grouped, not a flat list of 48. The families are the answer to "why
        # are there so many", and a braced list of 48 hides it.
        choices = parser._subparsers._group_actions[0].choices
        parser.epilog = (f"all {len(choices)} verbs, by what they are for:\n\n"
                         + grouped_verbs(choices))
        parser.print_help()
        return 0
    parser = _build_parser()
    try:
        args = _parse_with_project_config(parser, given)
    except ValueError as exc:
        print(f"invalid contextlift.yaml: {exc}", file=sys.stderr)
        return 2
    args._raw_argv = list(given)
    # The command name, onto every BigQuery job this process runs as a
    # label. Taken from the handler rather than from argv because a handler
    # has exactly one name and argv has global flags in front of it. See
    # identity.py.
    handler = getattr(args, "func", None)
    identity.set_stage(getattr(handler, "__name__", "").removeprefix("_cmd_"))
    if (
        getattr(args, "json", False)
        and handler is not None
        and getattr(args, "command", None) != "serve-mcp"
    ):
        args.func = _wrap_json_handler(handler)
    from ..workspace import missing_file_message, record_run
    if not args.workspace:
        try:
            return args.func(args)
        except FileNotFoundError as exc:
            print(missing_file_message(exc), file=sys.stderr)
            return 2
        except ModuleNotFoundError as exc:
            # An optional extra reached for and absent. Caught here rather
            # than at each lazy import, because there are a dozen of those
            # and one of them will always be the one that was missed.
            from ..doctor import missing_extra_message
            print(missing_extra_message(exc), file=sys.stderr)
            return 2
    return record_run(args, argv if argv is not None else sys.argv[1:])
