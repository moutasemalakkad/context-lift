#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""How much of a candidate or gold set reads a dataset the customer documented.

    python scripts/doc_coverage.py --manifest catalog/in_scope.yaml \
                                   candidates.csv golds.csv

Or set CONTEXTLIFT_DOC_MANIFEST=/path/to/in_scope.yaml and omit --manifest.

Free, no cloud call. The documented datasets are the `dataset:` entries of
the hand-maintained catalog manifest, one per data product, each of which
carries a human-written doc file. A gold that reads an UNDOCUMENTED dataset
cannot be moved by that documentation, so it measures model-mined prose and
nothing else, which is the mistake this script exists to make visible.
"""
from __future__ import annotations

import argparse
import csv
import os
import pathlib
import re
import sys

MANIFEST_ENV = "CONTEXTLIFT_DOC_MANIFEST"


def documented_datasets(manifest: str | pathlib.Path) -> list[str]:
    text = pathlib.Path(manifest).read_text(encoding="utf-8")
    return sorted(set(re.findall(r"^\s*dataset:\s*(\S+)", text, re.M)))


def coverage_for_file(path: str | pathlib.Path, datasets: list[str]) -> tuple[int, int, int]:
    """Return (total_rows, documented_hits, passing_documented_hits) for a CSV."""
    with pathlib.Path(path).open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    hit = [
        r for r in rows
        if any("." + d + "." in (r.get("gold_sql") or "") for d in datasets)
    ]
    passing = [
        r for r in hit
        if (r.get("gate_status") or "ok").startswith("ok")
    ]
    return len(rows), len(hit), len(passing)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Count how many candidate or gold rows read a documented dataset."
    )
    parser.add_argument(
        "--manifest",
        default=os.environ.get(MANIFEST_ENV),
        metavar="YAML",
        help=f"catalog manifest listing documented datasets (or set {MANIFEST_ENV})",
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
            f"a catalog manifest is required: pass --manifest PATH or set {MANIFEST_ENV}"
        )

    manifest_path = pathlib.Path(args.manifest)
    if not manifest_path.is_file():
        print(f"error: manifest not found: {manifest_path}", file=sys.stderr)
        return 2

    datasets = documented_datasets(manifest_path)
    print(f"{len(datasets)} documented datasets in {manifest_path}")
    for path in args.csv_files:
        total, hit_count, passing_count = coverage_for_file(path, datasets)
        print(
            f"{path}: {total} rows, {hit_count} read a documented "
            f"dataset, {passing_count} of those pass the gate"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
