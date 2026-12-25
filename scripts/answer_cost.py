# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""What each answer cost to run, per arm. Reads job history, runs no SQL.

The second axis of value, and the one a buyer grasps first. An agent without
good context explores more: more schema reads, more retries, a wider scan to
reach the same row. So context can pay for itself in query bill even when the
accuracy verdict reads NOT PROVEN.

Cost needs no reserved half. It counts what the runs actually spent rather
than estimating what unseen questions would do, which makes it the same shape
as the safety line: a fact about these answers, not a claim about others.

The round's run-out CSV records `job_id` for every answer that produced SQL
and throws the cost away. BigQuery keeps `total_bytes_billed` per job for 180
days, so the number is recoverable for a round already bought.

Two confounds, both printed rather than hidden:

- A wrong answer can be cheap and a right answer expensive. So cost per
  ANSWER and cost per CORRECT answer move in opposite directions when
  accuracy falls, and both are printed.
- A job missing from history is not a free answer. It is an answer whose job
  ran under an identity this reader cannot see, or older than the retention
  window. Those rows are counted and excluded, never treated as zero.
"""
from __future__ import annotations

import csv
import re
import sys

# The price, the per-arm arithmetic and the reconciliation live in the module,
# not here. The same numbers are needed by the round that prints a cost and by
# the test that proves the two agree, and three copies of a price is how a
# published figure ends up depending on which copy somebody ran.
from context_lift.backends import refuse_forbidden_project
from context_lift.cost import per_arm, reconciliation_note

_BQ_PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_BQ_REGION_RE = re.compile(r"^[a-z0-9-]+$")


def costs(project: str, job_ids: list[str], days: int = 180, region: str = "region-us") -> dict:
    """`{job_id: (bytes_billed, slot_ms)}` from the project's own job history."""
    if not project or not _BQ_PROJECT_RE.match(project):
        raise ValueError(f"invalid BigQuery project identifier: {project!r}")
    if not _BQ_REGION_RE.match(region):
        raise ValueError(f"invalid BigQuery region identifier: {region!r}")
    if not isinstance(days, int) or isinstance(days, bool) or not (1 <= days <= 365):
        raise ValueError(f"days must be an integer between 1 and 365, got {days!r}")
    refuse_forbidden_project(project)
    clean_ids = [str(j).strip() for j in job_ids if str(j).strip()]
    if not clean_ids:
        return {}
    from google.cloud import bigquery
    client = bigquery.Client(project=project)
    try:
        sql = (
            "SELECT job_id, total_bytes_billed, total_slot_ms "
            f"FROM `{project}.{region}`.INFORMATION_SCHEMA.JOBS_BY_PROJECT "
            "WHERE creation_time > TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @days DAY) "
            "  AND job_id IN UNNEST(@job_ids)"
        )
        cfg = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("days", "INT64", days),
                bigquery.ArrayQueryParameter("job_ids", "STRING", clean_ids),
            ]
        )
        return {row.job_id: (row.total_bytes_billed or 0, row.total_slot_ms or 0)
                for row in client.query(sql, job_config=cfg).result(timeout=60)}
    finally:
        client.close()


def main(run_rows: str, project: str) -> None:
    with open(run_rows, encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    ids = [r["job_id"] for r in rows if (r.get("job_id") or "").strip()]
    print(f"{len(rows)} answers, {len(ids)} with a job_id\n")
    found = costs(project, ids)
    print(f"job history returned {len(found)} of {len(ids)}\n")

    # Only the bytes; the slot time is read above and not priced, because
    # on-demand billing is by bytes and pricing slots would double-count.
    cost = per_arm(rows, {job: billed for job, (billed, _slots) in found.items()})
    print(cost.text())
    print()
    # The ledger total is the same bytes summed a different way, so any gap
    # is a bug in the grouping rather than a real disagreement. Printed
    # anyway: this is the one place both numbers exist side by side.
    ledger = sum(billed for billed, _slots in found.values())
    from context_lift.cost import usd_for_bytes
    print(reconciliation_note(cost.total_usd, usd_for_bytes(ledger)))


if __name__ == "__main__":
    if len(sys.argv) < 3:
        raise SystemExit("usage: answer_cost.py RUN_ROWS.csv PROJECT")
    main(sys.argv[1], sys.argv[2])
