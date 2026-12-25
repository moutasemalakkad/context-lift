# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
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

from .backends_db import executor_dialect
from .csv_safe import csv_safe_row, strip_csv_guard_row
from .executor import Executor, read_only_violation
from .io_atomic import atomic_write_text
from .review import COLUMN_ORDER
from .workspace import redact_uri_secrets

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_CARD_SEP_RE = re.compile(
    r"(?<!\d)\d{4}(?:[ -]\d{4}){2,3}(?:[ -]\d{1,3})?(?!\d)"
    r"|(?<!\d)3[47]\d{2}[ -]\d{6}[ -]\d{5}(?!\d)"
    r"|(?<!\d)3(?:0[0-5]|[68]\d)\d[ -]\d{6}[ -]\d{4}(?!\d)"
)
_CARD_BARE_RE = re.compile(r"(?<!\d)\d{13,19}(?!\d)")
# Only exempt unquoted bare numeric literals when directly compared against an
# explicit safe ID/timestamp column (e.g. `WHERE payment_txn_id = 17332900001234`
# or `WHERE txn_id IN (17332900001234)`), never broad `=` or `,` contexts like
# `WHERE pan = 4111...` or `alice, 4111...`.
_SAFE_ID_COLUMN_BEFORE_RE = re.compile(
    r"(?:\b[A-Za-z_][A-Za-z0-9_]*\.)?"
    r"\b(?:id|timestamp|epoch|[A-Za-z0-9_]+_(?:id|pk|fk|sk|key|ts|timestamp|epoch|ms|us|ns))\b"
    r"\s*(?:(?:=|!=|<>|<=|>=|<|>)\s*|\bIN\s*\(\s*(?:\d+\s*,\s*)*)$",
    re.I,
)
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)"
    r"|(?<!\d)\+[2-9]\d{0,2}[-.\s]?\d{2,4}[-.\s]?\d{3,4}[-.\s]?\d{3,4}(?!\d)"
)
_PEM_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
    r"|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----",
    re.IGNORECASE,
)
_TOKEN_RE = re.compile(
    r"(?:"
    r"\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{12,}"
    r"|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
    r"|\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{12,}|sk_(?:live|test)_[A-Za-z0-9]{16,}|"
    r"AIza[A-Za-z0-9_-]{20,}|ya29\.[A-Za-z0-9_-]{20,}|"
    r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"xox[baprs]-[A-Za-z0-9-]{10,}|(?:AKIA|ASIA)[0-9A-Z]{16}|"
    r"hf_[A-Za-z0-9]{20,}|npm_[A-Za-z0-9]{36}|pypi-[A-Za-z0-9_-]{32,}|"
    r"dapi[a-f0-9]{16,})\b"
    r")"
)


def _luhn_valid(digits: str) -> bool:
    if not digits.isdigit() or not (13 <= len(digits) <= 19):
        return False
    total = 0
    parity = len(digits) % 2
    for idx, ch in enumerate(digits):
        d = ord(ch) - 48
        if idx % 2 == parity:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return (total % 10) == 0


def _redact_cards(text: str) -> str:
    def _replace_sep(match: re.Match[str]) -> str:
        raw = match.group(0)
        digits = re.sub(r"\D", "", raw)
        if _luhn_valid(digits):
            return "[REDACTED_CARD]"
        # A 16-digit PAN followed by a space/hyphen and a 1-3 digit CVV or expiry month
        # (e.g. `4111 1111 1111 1111 123` or `4111-1111-1111-1111 12/27`) can have that
        # trailing group absorbed by the optional tail used for 13-19 digit PANs.
        tail_m = re.search(r"([ -]\d{1,3})$", raw)
        if tail_m:
            prefix_digits = re.sub(r"\D", "", raw[: tail_m.start()])
            if _luhn_valid(prefix_digits):
                return "[REDACTED_CARD]" + tail_m.group(1)
        return raw

    def _replace_bare(match: re.Match[str]) -> str:
        digits = match.group(0)
        if not _luhn_valid(digits):
            return digits
        # Preserve unquoted numeric IDs/timestamps on explicitly named safe ID columns
        # (e.g. `WHERE payment_txn_id = 17332900001234`) without carving out PANs or CSV lists.
        prefix = text[: match.start()]
        if _SAFE_ID_COLUMN_BEFORE_RE.search(prefix):
            return digits
        return "[REDACTED_CARD]"

    s = _CARD_SEP_RE.sub(_replace_sep, text)
    s = _CARD_BARE_RE.sub(_replace_bare, s)
    return s


def redact_pii(text: str) -> str:
    """Redact common PII and credential patterns from free text or SQL literals."""
    s = str(text or "")
    s = _PEM_KEY_RE.sub("[REDACTED_KEY]", s)
    s = redact_uri_secrets(s)
    s = _TOKEN_RE.sub("[REDACTED_TOKEN]", s)
    s = _EMAIL_RE.sub("[REDACTED_EMAIL]", s)
    s = _SSN_RE.sub("[REDACTED_SSN]", s)
    s = _PHONE_RE.sub("[REDACTED_PHONE]", s)
    s = _redact_cards(s)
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
    preserved_existing: int = 0


def ingest_failures(
    input_path: str | pathlib.Path,
    out_path: str | pathlib.Path,
    *,
    executor: Executor | None = None,
    dialect: str | None = None,
    force: bool = False,
) -> IngestSummary:
    """Read production failure JSONL and write a Steward-compatible `review.csv`."""
    src = pathlib.Path(input_path)
    if not src.is_file():
        raise SystemExit(f"input JSONL not found: {src}")

    dst = pathlib.Path(out_path)
    if str(out_path).endswith(("/", "\\")) or dst.is_dir() or dst.suffix.lower() != ".csv":
        dst.mkdir(parents=True, exist_ok=True)
        dst = dst / "review.csv"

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

    existing_rows: list[dict[str, str]] = []
    existing_ids: set[str] = set()
    seen_keys: set[tuple[str, str]] = set()
    if dst.is_file() and not force:
        with dst.open(encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            for raw_row in reader:
                clean = strip_csv_guard_row(dict(raw_row))
                normalized: dict[str, str] = {col: str(clean.get(col) or "") for col in COLUMN_ORDER}
                for extra_k, extra_v in clean.items():
                    if extra_k and extra_k not in normalized:
                        normalized[extra_k] = str(extra_v or "")
                existing_rows.append(normalized)
                eid = normalized.get("id", "").strip()
                if eid:
                    existing_ids.add(eid)
                q_norm = re.sub(r"\s+", " ", normalized.get("question", "").strip().lower())
                s_norm = re.sub(r"\s+", " ", normalized.get("gold_sql", "").strip().lower())
                if q_norm or s_norm:
                    seen_keys.add((q_norm, s_norm))

    duplicates = 0
    ro_blocked = 0
    db_checked = 0
    db_failed = 0
    new_rows: list[dict[str, str]] = []

    for idx, rec in enumerate(raw_records, start=1):
        rid = redact_pii(str(rec.get("id") or f"pf{idx:04d}").strip())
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
        # Prioritize the connected executor's real dialect (or explicit CLI dialect)
        # over untrusted JSONL `warehouse_dialect`, preventing dialect confusion bypasses.
        exec_dialect = executor_dialect(executor) if executor is not None else ""
        if exec_dialect == "unknown":
            exec_dialect = ""
        rec_dialect = (
            exec_dialect
            or str(dialect or "").strip()
            or str(rec.get("warehouse_dialect") or "").strip()
            or None
        )
        ts = redact_pii(str(rec.get("timestamp") or "").strip())

        dedup_key = (
            re.sub(r"\s+", " ", question.lower()),
            re.sub(r"\s+", " ", pred_sql.lower()),
        )
        if rid in existing_ids or dedup_key in seen_keys:
            duplicates += 1
            continue
        existing_ids.add(rid)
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
                notes.append(f"BLOCKED (not read-only): {redact_pii(violation)}")
                gold_sql_candidate = ""
            elif executor is not None:
                db_checked += 1
                res = executor.execute(pred_sql)
                if not res.ok:
                    db_failed += 1
                    notes.append(f"db check failed: {redact_pii(res.error or '')}")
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
        new_rows.append(row)

    all_rows = existing_rows + new_rows
    fieldnames = list(COLUMN_ORDER)
    for row in all_rows:
        for k in row:
            if k not in fieldnames:
                fieldnames.append(k)

    import io

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    for row in all_rows:
        writer.writerow(csv_safe_row(row, skip_columns=("gold_sql",)))

    atomic_write_text(dst, buf.getvalue())
    return IngestSummary(
        input_rows=len(raw_records),
        kept_rows=len(new_rows),
        duplicates_dropped=duplicates,
        read_only_blocked=ro_blocked,
        db_checked=db_checked,
        db_failed=db_failed,
        out_path=str(dst),
        preserved_existing=len(existing_rows),
    )
