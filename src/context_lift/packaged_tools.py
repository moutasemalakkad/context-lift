# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Packaged utility tools extracted from scripts/ for installed CLI access.

Pure Python 3.10+ stdlib core (BigQuery client imported lazily only inside
`spec_schema_main`). Hosts the core implementations of:
- `estate_shape`: question/table redundancy and split shared-ground report.
- `doc_coverage`: count gold/candidate rows reading documented datasets.
- `resolvable_lift`: exact McNemar power floor and sample-size planning report.
- `spec_schema`: generate empty-description `spec/schema/*.yaml` files from
  BigQuery INFORMATION_SCHEMA.
"""
from __future__ import annotations

import argparse
import collections
import csv
import math
import os
import pathlib
import re
import sys
from typing import Callable

from .backends_db import quote_bq_ident, quote_bq_literal
from .gates import shared_ground
from .leakage import split_golds
from .mine import tables_named
from .power import (
    expected_disagreements,
    floor_on_disagreements,
    power,
    questions_needed,
    smallest_resolvable,
    two_sided_p,
)


# ---------------------------------------------------------------------------
# 1. estate_shape
# ---------------------------------------------------------------------------

def estate_shape_tables_of(sql: str) -> set[str]:
    """Qualified table names only. A one-part name is a CTE alias."""
    return {n.lower() for n in tables_named(sql) if "." in n}


def estate_shape_report(path: str | pathlib.Path, out: Callable[[str], None] = print) -> None:
    """Print redundancy and split shared-ground statistics for a gold CSV."""
    p = pathlib.Path(path)
    with p.open(newline="", encoding="utf-8") as handle:
        golds = list(csv.DictReader(handle))
    per_gold = {g["id"]: estate_shape_tables_of(g["gold_sql"]) for g in golds}

    by_table: dict[str, list[str]] = collections.defaultdict(list)
    for gid, tables in per_gold.items():
        for table in tables:
            by_table[table].append(gid)
    all_tables = set(by_table)

    out(f"\n{p}")
    out(f"  {len(golds)} questions over {len(all_tables)} tables")
    if all_tables:
        per_table = len(golds) / len(all_tables)
        note = (
            "  <- under 2.00: most tables cannot appear on both sides of a split"
            if per_table < 2
            else ""
        )
        out(f"  {per_table:.2f} questions per table{note}")
    lonely = [t for t, ids in by_table.items() if len(ids) == 1]
    out(f"  {len(lonely)} of {len(all_tables)} tables carry exactly ONE question")

    by_dataset: dict[str, set[str]] = collections.defaultdict(set)
    for gid, tables in per_gold.items():
        for table in tables:
            by_dataset[table.split(".")[0]].add(gid)
    thin = [d for d, ids in by_dataset.items() if len(ids) == 1]
    out(f"  {len(thin)} of {len(by_dataset)} datasets carry exactly ONE question")

    family_of = {
        gid: (sorted(tables)[0].split(".")[0] if tables else "?")
        for gid, tables in per_gold.items()
    }
    for label, kwargs in (
        ("hash the id", {}),
        ("stratify by dataset", {"family_of": family_of}),
    ):
        curate, holdout = split_golds(list(per_gold), **kwargs)
        curate_tables = set().union(*(per_gold[g] for g in curate)) if curate else set()
        gate = shared_ground(curate_tables, {g: per_gold[g] for g in holdout})
        out(f"  {label}: {len(curate)} working, {len(holdout)} reserved")
        out(f"    [{'ok  ' if gate.passed else 'FAIL'}] {gate.detail}")


def estate_shape_main(argv: list[str] | None = None, out: Callable[[str], None] = print) -> int:
    raw_args = sys.argv[1:] if argv is None else list(argv)
    paths = [pathlib.Path(p) for p in raw_args]
    if not paths:
        out("usage: estate-shape <golds.csv> [more.csv ...]")
        return 1
    for path in paths:
        if not path.is_file():
            out(f"no gold file at {path}")
            return 1
        estate_shape_report(path, out=out)
    out("")
    return 0


# ---------------------------------------------------------------------------
# 2. doc_coverage
# ---------------------------------------------------------------------------

DOC_MANIFEST_ENV = "CONTEXTLIFT_DOC_MANIFEST"


def documented_datasets(manifest: str | pathlib.Path) -> list[str]:
    """Return sorted unique `dataset:` names declared in a catalog manifest."""
    text = pathlib.Path(manifest).read_text(encoding="utf-8")
    return sorted(set(re.findall(r"^\s*(?:-\s+)?dataset:\s*(\S+)", text, re.M)))


def coverage_for_file(path: str | pathlib.Path, datasets: list[str]) -> tuple[int, int, int]:
    """Return (total_rows, documented_hits, passing_documented_hits) for a CSV."""
    with pathlib.Path(path).open(newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))
    ds_lower = {d.strip().lower() for d in datasets if d.strip()}

    def _touches_documented(sql: str) -> bool:
        for tname in tables_named(sql):
            parts = tname.lower().split(".")
            if len(parts) >= 2 and parts[-2] in ds_lower:
                return True
        return False

    hit = [r for r in rows if _touches_documented(r.get("gold_sql") or "")]
    passing = [
        r for r in hit
        if (r.get("gate_status") or "ok").startswith("ok")
    ]
    return len(rows), len(hit), len(passing)


def doc_coverage_main(argv: list[str] | None = None, out: Callable[[str], None] = print) -> int:
    parser = argparse.ArgumentParser(
        description="Count how many candidate or gold rows read a documented dataset."
    )
    parser.add_argument(
        "--manifest",
        default=os.environ.get(DOC_MANIFEST_ENV),
        metavar="YAML",
        help=f"catalog manifest listing documented datasets (or set {DOC_MANIFEST_ENV})",
    )
    parser.add_argument(
        "csv_files",
        nargs="+",
        metavar="CSV",
        help="candidate or gold CSV files carrying a gold_sql column",
    )
    args = parser.parse_args(argv)

    if not args.manifest:
        parser.error(
            f"a catalog manifest is required: pass --manifest PATH or set {DOC_MANIFEST_ENV}"
        )

    manifest_path = pathlib.Path(args.manifest)
    if not manifest_path.is_file():
        print(f"error: manifest not found: {manifest_path}", file=sys.stderr)
        return 2

    datasets = documented_datasets(manifest_path)
    out(f"{len(datasets)} documented datasets in {manifest_path}")
    for path in args.csv_files:
        total, hit_count, passing_count = coverage_for_file(path, datasets)
        out(
            f"{path}: {total} rows, {hit_count} read a documented "
            f"dataset, {passing_count} of those pass the gate"
        )
    return 0


# ---------------------------------------------------------------------------
# 3. resolvable_lift
# ---------------------------------------------------------------------------

RESOLVABLE_LIFT_SETS = [
    ("Enterprise reserved sample", 29),
    ("Enterprise full gold set", 43),
    ("thelook", 104),
    ("BEAVER DW holdout (CASE_STUDY.md)", 596),
]

RESOLVABLE_LIFT_LADDER = [
    ("iterated glossary", 3.8, 5.7),
    ("stronger model", 5.7, 8.1),
    ("oracle per-question hints", 8.1, 13.3),
    ("worked-example bank", 13.3, 20.2),
    ("whole ladder, schema-only to examples", 3.8, 20.2),
]


def resolvable_lift_report(out: Callable[[str], None] = print) -> None:
    """Print the exact McNemar floor and smallest resolvable lift per benchmark set."""
    floor = floor_on_disagreements()
    out("THE HARD FLOOR")
    out(f"  fewest disagreements that can ever reach p <= 0.05: {floor}")
    for d in range(3, 8):
        out(f"    {d} disagreements, all one way -> p = {two_sided_p(d, 0):.4f}")
    out("")
    out(
        "  small sample illustration: 1 fixed, 3 broke, "
        f"p = {two_sided_p(1, 3):.4f}"
    )
    out("  four disagreements cannot reach 0.05 in any arrangement.")
    out("")

    out("SMALLEST LIFT EACH SET CAN RESOLVE (80% power, alpha 0.05,")
    out("break rate 2% as measured on the BEAVER holdout)")
    out(f"  {'set':38s} {'n':>5s} {'exact':>8s} {'100/sqrt(n)':>12s}")
    for name, n in RESOLVABLE_LIFT_SETS:
        exact = smallest_resolvable(n)
        rule = 100 / math.sqrt(n)
        shown = f"{exact:.0f} pts" if exact else "nothing"
        out(f"  {name:38s} {n:5d} {shown:>8s} {rule:11.1f}")
    out("")

    out("CAN 29 RESERVED QUESTIONS SEE THE EFFECTS THIS TOOL ALREADY")
    out("MEASURED ON AN ENTERPRISE WAREHOUSE? (docs/CASE_STUDY.md)")
    n = 29
    for name, before, after in RESOLVABLE_LIFT_LADDER:
        points = after - before
        fix_rate = points / 100 + 0.02
        p = power(n, fix_rate, 0.02)
        out(
            f"  {name:40s} {points:+5.1f} pts -> power {p:5.1%}"
            f"  {'sees it' if p >= 0.80 else 'CANNOT see it'}"
        )
    out("")
    out("  So the reserved set could not resolve the whole ladder, let")
    out("  alone one rung of it. NOT PROVEN was fixed before payment.")


def resolvable_lift_plan(out: Callable[[str], None] = print) -> None:
    """Print sample-size requirements to detect target lifts."""
    out("")
    out("=" * 68)
    out("WHAT WOULD IT TAKE TO SEE A LIFT ON THIS ESTATE?")
    out("=" * 68)
    out("")
    out("Questions needed for 80% power, 2% break rate, alpha 0.05.")
    out("Yield column: candidates to mine at the 10.5% end-to-end rate")
    out("this project measured (344 candidates -> 36 golds).")
    out("")
    out(f"  {'effect being measured':40s} {'lift':>6s} {'n needed':>9s} {'candidates':>11s}")
    for name, points in (
        ("iterated glossary (BEAVER rung)", 1.9),
        ("oracle per-question hints", 5.2),
        ("worked-example bank", 6.9),
        ("whole ladder, schema to examples", 16.4),
    ):
        need = questions_needed(points)
        if need is None:
            out(f"  {name:40s} {points:+6.1f} {'>1500':>9s} {'-':>11s}")
            continue
        golds = math.ceil(need / (29 / 43))
        out(f"  {name:40s} {points:+6.1f} {need:9d} {golds / 0.105:11,.0f}")
    out("")
    out("AND THE REASON IT IS THIS BAD: nothing disagrees.")
    out("Expected count of questions that move at all, n = 29:")
    for name, points in (
        ("iterated glossary", 1.9),
        ("worked-example bank", 6.9),
        ("whole ladder", 16.4),
    ):
        d = expected_disagreements(29, points)
        verdict = "above the floor of 6" if d >= 6 else "BELOW the floor of 6"
        out(f"  {name:34s} {points:+5.1f} pts -> {d:4.1f} disagreements   {verdict}")
    out("")
    out("At 9.3% accuracy a context cannot fix what it cannot reach, so")
    out("the disagreement count stays tiny and the test stays silent.")
    out("")
    out("THE OTHER DIRECTION: score a sub-outcome instead of the answer.")
    out("End-to-end correctness is all-or-nothing, which BEAVER's own")
    out("paper calls the reason error diagnosis is hard. A sub-outcome")
    out("like 'did it pick the right tables' sits at a far higher base")
    out("rate, so far more questions can move.")
    out("")
    out(f"  {'outcome scored':34s} {'fixes':>7s} {'breaks':>7s} {'disagree':>9s} {'power n=29':>11s}")
    for name, fix, brk in (
        ("end-to-end answer, example bank", 0.069, 0.02),
        ("table selection, plausible", 0.20, 0.05),
        ("table selection, weak", 0.10, 0.05),
        ("join keys, plausible", 0.24, 0.07),
    ):
        out(
            f"  {name:34s} {fix:7.0%} {brk:7.0%} "
            f"{29 * (fix + brk):9.1f} {power(29, fix, brk):11.1%}"
        )


def resolvable_lift_main(argv: list[str] | None = None, out: Callable[[str], None] = print) -> int:
    parser = argparse.ArgumentParser(
        description="Compute exact McNemar resolvable lift floors and sample sizes."
    )
    parser.add_argument(
        "--n",
        type=int,
        default=None,
        help="optional question count to evaluate directly",
    )
    parser.add_argument(
        "--no-plan",
        action="store_true",
        help="omit the sample-size planning section",
    )
    args = parser.parse_args(argv)
    if args.n is not None:
        exact = smallest_resolvable(args.n)
        shown = f"{exact:.1f} pts" if exact is not None else "nothing"
        out(f"n={args.n}: smallest resolvable lift at 80% power (alpha=0.05) = {shown}")
        return 0
    resolvable_lift_report(out=out)
    if not args.no_plan:
        resolvable_lift_plan(out=out)
    return 0


# ---------------------------------------------------------------------------
# 4. spec_schema
# ---------------------------------------------------------------------------

def spec_schema_rows_for(client, project: str, dataset: str, tables: list[str]) -> dict:
    """Return `{table: [(column, type)]}` for one BigQuery dataset in one query."""
    names = ", ".join(quote_bq_literal(t) for t in tables)
    ds_ident = quote_bq_ident(f"{project}.{dataset}")
    sql = (
        f"SELECT table_name, column_name, data_type "
        f"FROM {ds_ident}.INFORMATION_SCHEMA.COLUMNS "
        f"WHERE table_name IN ({names}) "
        f"ORDER BY table_name, ordinal_position"
    )
    out: dict[str, list[tuple[str, str]]] = {}
    for row in client.query(sql).result():
        out.setdefault(row.table_name, []).append((row.column_name, row.data_type))
    return out


def spec_schema_write_one(
    out_dir: pathlib.Path,
    project: str,
    dataset: str,
    table: str,
    columns: list[tuple[str, str]],
) -> pathlib.Path:
    path = out_dir / f"{project}.{dataset}.{table}.yaml"
    lines = [
        "# columns read from INFORMATION_SCHEMA. No descriptions: this file",
        "# exists so the ARM carries the table, which is what the golds need.",
        "# Descriptions are the authored context and belong in authored/.",
        "columns:",
    ]
    for name, kind in columns:
        lines.append(f"  {name}:")
        lines.append(f"    description: ''   # {kind}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def spec_schema_build(
    wanted: list[str],
    search: list[str],
    out_dir: pathlib.Path,
    reader,
    out: Callable[[str], None] = print,
) -> tuple[list[pathlib.Path], set[str]]:
    """Write `spec/schema/*.yaml` files using injected `reader(project, dataset, tables)`."""
    todo: dict[tuple[str, str], list[str]] = {}
    two_part: list[tuple[str, str]] = []
    for name in wanted:
        parts = name.split(".")
        if len(parts) == 3:
            todo.setdefault((parts[0], parts[1]), []).append(parts[2])
        elif len(parts) == 2:
            two_part.append((parts[0], parts[1]))
        else:
            out(f"  skipped {name!r}: not dataset.table or project.dataset.table")

    written: list[pathlib.Path] = []
    missing = set(wanted)
    done: set[tuple[str, str]] = set()

    for (project, dataset), tables in sorted(todo.items()):
        for table, columns in reader(project, dataset, sorted(set(tables))).items():
            written.append(spec_schema_write_one(out_dir, project, dataset, table, columns))
            done.add((dataset, table))
            missing.discard(f"{dataset}.{table}")
            missing.discard(f"{project}.{dataset}.{table}")

    for project in search:
        remaining: dict[str, list[str]] = {}
        for dataset, table in two_part:
            if (dataset, table) not in done:
                remaining.setdefault(dataset, []).append(table)
        if not remaining:
            break
        for dataset, tables in sorted(remaining.items()):
            for table, columns in reader(project, dataset, sorted(set(tables))).items():
                if (dataset, table) in done:
                    continue
                written.append(spec_schema_write_one(out_dir, project, dataset, table, columns))
                done.add((dataset, table))
                missing.discard(f"{dataset}.{table}")
    return written, missing


def spec_schema_main(argv: list[str] | None = None, out: Callable[[str], None] = print) -> int:
    ap = argparse.ArgumentParser(
        description="Write one spec/schema YAML file per table from BigQuery INFORMATION_SCHEMA.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--project", required=True, help="the BILLING project for the query")
    ap.add_argument("--out", required=True, help="the spec/schema directory to write into")
    ap.add_argument("--tables-file", help="one table name per line")
    ap.add_argument("--tables", help="comma-separated table names")
    ap.add_argument(
        "--search-projects",
        default="",
        help="comma-separated projects to look a two-part name up in, in order. "
             "Defaults to --project alone",
    )
    args = ap.parse_args(argv)

    wanted: list[str] = []
    if args.tables_file:
        wanted += [
            line.strip()
            for line in pathlib.Path(args.tables_file).read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")
        ]
    if args.tables:
        wanted += [t.strip() for t in args.tables.split(",") if t.strip()]
    if not wanted:
        out("no tables asked for: pass --tables-file or --tables")
        return 1

    search = [p.strip() for p in args.search_projects.split(",") if p.strip()]
    search = search or [args.project]
    out_dir = pathlib.Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    from google.cloud import bigquery
    from .identity import client_info

    client = bigquery.Client(project=args.project, client_info=client_info())

    def reader(project: str, dataset: str, tables: list[str]) -> dict:
        try:
            return spec_schema_rows_for(client, project, dataset, tables)
        except Exception as error:  # noqa: BLE001
            out(f"  {project}.{dataset}: {type(error).__name__}")
            return {}

    written, missing = spec_schema_build(wanted, search, out_dir, reader, out=out)

    out(f"{len(written)} schema file(s) -> {out_dir}")
    for path in written[:40]:
        out(f"  {path.name}")
    if len(written) > 40:
        out(f"  ... and {len(written) - 40} more")
    if missing:
        out(f"\n{len(missing)} table(s) NOT found in any searched project:")
        for name in sorted(missing):
            out(f"  {name}")
        out("  a gold needing one of these cannot be answered by any arm; "
            "drop the gold or grant access")
    return 0


PACKAGED_TOOLS: dict[str, Callable[..., int]] = {
    "estate-shape": estate_shape_main,
    "doc-coverage": doc_coverage_main,
    "resolvable-lift": resolvable_lift_main,
    "spec-schema": spec_schema_main,
}
