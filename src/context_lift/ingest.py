# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Ingest production SQL-agent failures into a Steward-ready review sheet.

Implements the vendor-neutral JSONL production-failure contract:
    {id, question, pred_sql, user_feedback, thumbs_down, expected_note,
     warehouse_dialect, timestamp}

Deduplicates rows, redacts PII (emails, SSNs, phone numbers, credit cards, API
keys), validates SQL read-only via `executor.read_only_violation` (and optionally
executes read-only against `--db`), and writes a `review.csv` directly accepted
by `contextlift review --sheet ... --html` so business stewards turn production
failures into certified regression golds.
"""
from __future__ import annotations

import csv
import json
import pathlib
import re
from dataclasses import dataclass
from typing import Any

from .csv_safe import csv_safe_row
from .executor import Executor, read_only_violation
from .io_atomic import atomic_write_text
from .review import COLUMN_ORDER

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_CARD_RE = re.compile(r"\b(?:\d[ -]*?){13,16}\b")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)")
_TOKEN_RE = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{12,}|AIza[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|dapi[a-f0-9]{16,})\b")


def redact_pii(text: str) -> str:
    """Redact common PII and credential patterns from free text or SQL literals."""
    s = str(text or "")
    s = _TOKEN_RE.sub("[REDACTED_TOKEN]", s)
    s = _EMAIL_RE.sub("[REDACTED_EMAIL]", s)
    s = _SSN_RE.sub("[REDACTED_SSN]", s)
    s = _PHONE_RE.sub("[REDACTED_PHONE]", s)
    s = _CARD_RE.sub("[REDACTED_CARD]", s)
    return s


@dataclass(frozen=True)
class IngestSummary:
    input_rows: int
    kept_rows: int
    duplicates_dropped: int
    read_only_blocked: int
    db_checked: int
    db_failed: int
    out_path: str


def ingest_failures(
    input_path: str | pathlib.Path,
    out_path: str | pathlib.Path,
    *,
    executor: Executor | None = None,
    dialect: str | None = None,
) -> IngestSummary:
    """Read production failure JSONL and write a Steward-compatible `review.csv`."""
    src = pathlib.Path(input_path)
    if not src.is_file():
        raise SystemExit(f"input JSONL not found: {src}")

    raw_records: list[dict[str, Any]] = []
    for lineno, line in enumerate(src.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"{src}:{lineno}: invalid JSON ({exc})") from exc
        if isinstance(obj, dict):
            raw_records.append(obj)

    seen_keys: set[tuple[str, str]] = set()
    duplicates = 0
    ro_blocked = 0
    db_checked = 0
    db_failed = 0
    out_rows: list[dict[str, str]] = []

    for idx, rec in enumerate(raw_records, start=1):
        rid = str(rec.get("id") or f"pf{idx:04d}").strip()
        question = redact_pii(str(rec.get("question") or "").strip())
        pred_sql = redact_pii(
            str(
                rec.get("corrected_sql")
                or rec.get("pred_sql")
                or rec.get("sql")
                or rec.get("failed_sql")
                or ""
            ).strip()
        )
        feedback = redact_pii(str(rec.get("user_feedback") or "").strip())
        expected = redact_pii(str(rec.get("expected_note") or "").strip())
        thumbs_down = bool(rec.get("thumbs_down", True))
        rec_dialect = str(rec.get("warehouse_dialect") or dialect or "").strip() or None
        ts = str(rec.get("timestamp") or "").strip()

        dedup_key = (
            re.sub(r"\s+", " ", question.lower()),
            re.sub(r"\s+", " ", pred_sql.lower()),
        )
        if dedup_key in seen_keys:
            duplicates += 1
            continue
        seen_keys.add(dedup_key)

        notes: list[str] = []
        if thumbs_down:
            notes.append("production thumbs_down")
        if feedback:
            notes.append(f"user feedback: {feedback}")
        if expected:
            notes.append(f"expected: {expected}")
        if ts:
            notes.append(f"seen: {ts}")

        gold_sql_candidate = pred_sql
        if pred_sql:
            violation = read_only_violation(pred_sql, dialect=rec_dialect)
            if violation:
                ro_blocked += 1
                notes.append(f"BLOCKED (not read-only): {violation}")
                gold_sql_candidate = ""
            elif executor is not None:
                db_checked += 1
                res = executor.execute(pred_sql)
                if not res.ok:
                    db_failed += 1
                    notes.append(f"db check failed: {res.error}")
                else:
                    notes.append(f"db check ok: {len(res.rows)} row(s)")

        row: dict[str, str] = {col: "" for col in COLUMN_ORDER}
        row["id"] = rid
        row["question"] = question
        row["gold_sql"] = gold_sql_candidate
        if "keep" in row:
            row["keep"] = ""
        if "comment" in row:
            row["comment"] = "; ".join(notes)
        if "source" in row:
            row["source"] = "prod_failure"
        out_rows.append(row)

    import io

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(COLUMN_ORDER))
    writer.writeheader()
    for row in out_rows:
        writer.writerow(csv_safe_row(row, skip_columns=("gold_sql",)))

    dst = pathlib.Path(out_path)
    if str(out_path).endswith(("/", "\\")) or dst.is_dir() or dst.suffix.lower() != ".csv":
        dst.mkdir(parents=True, exist_ok=True)
        dst = dst / "review.csv"
    atomic_write_text(dst, buf.getvalue())
    return IngestSummary(
        input_rows=len(raw_records),
        kept_rows=len(out_rows),
        duplicates_dropped=duplicates,
        read_only_blocked=ro_blocked,
        db_checked=db_checked,
        db_failed=db_failed,
        out_path=str(dst),
    )
