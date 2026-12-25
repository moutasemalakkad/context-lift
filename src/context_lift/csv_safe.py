# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Spreadsheet CSV formula injection neutralization (OWASP CSV injection).

Spreadsheet applications (Excel, LibreOffice Calc, Google Sheets) interpret
cells starting with `=`, `+`, `-`, `@`, tab (`\\t`), or carriage return (`\\r`),
as well as formulas preceded by leading whitespace, as executable formulas or
DDE commands. Customer query logs, business questions, review notes, and model
outputs are untrusted text that lands in spreadsheet-facing exports such as
`review.csv`, `history.csv`, `query_log.csv`, and `run.csv`.

Prefixing a single leading apostrophe (`'`) neutralizes formula execution in
spreadsheet software without mutating safe text. `strip_csv_guard` removes that
single guard prefix on re-import only when followed by a formula trigger, so
ordinary single-quoted text and SQL literals are never altered.
"""
from __future__ import annotations

from collections.abc import Collection
from typing import Any
import unicodedata

FORMULA_TRIGGERS = ("=", "+", "-", "@")
LEADING_TRIGGERS = ("=", "+", "-", "@", "\t", "\r", "\n")
GUARD_PREFIX = "'"


def _strip_leading_ignorable(text: str) -> str:
    """Strip leading whitespace, Unicode format chars (Cf: BOM, zero-width), and control chars."""
    idx = 0
    n = len(text)
    while idx < n:
        ch = text[idx]
        if ch.isspace() or unicodedata.category(ch) in ("Cf", "Cc"):
            idx += 1
        else:
            break
    return text[idx:]


def needs_csv_guard(text: str) -> bool:
    """Return True if `text` would be interpreted as a spreadsheet formula.

    Matches OWASP CSV injection vectors after NFKC normalization and stripping
    leading whitespace, Unicode format characters (BOM `\\ufeff`, zero-width
    space `\\u200b`, word joiner `\\u2060`), and control characters.
    """
    if not text:
        return False
    normalized = unicodedata.normalize("NFKC", text)
    if not normalized:
        return False
    if normalized[0] in LEADING_TRIGGERS:
        return True
    stripped = _strip_leading_ignorable(normalized)
    return bool(stripped) and stripped[0] in FORMULA_TRIGGERS


def csv_safe_cell(value: Any, *, guard_numbers: bool = False) -> Any:
    """Neutralize a single CSV cell for spreadsheet-facing exports.

    - `None` becomes `""`.
    - Numeric `int` and `float` values (excluding `bool`) are preserved as
      numbers by default so numeric metric columns (for example negative
      `lift_pp`) stay numeric; pass `guard_numbers=True` to guard them too.
    - Strings (and other values converted to `str`) whose leading character or
      first non-whitespace character triggers spreadsheet formula evaluation are
      prefixed with a single `'`.
    """
    if value is None:
        return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if guard_numbers and needs_csv_guard(str(value)):
            return GUARD_PREFIX + str(value)
        return value
    text = value if isinstance(value, str) else str(value)
    if needs_csv_guard(text):
        return GUARD_PREFIX + text
    return text


def csv_safe_row(
    row: dict[str, Any] | list[Any] | tuple[Any, ...],
    *,
    skip_columns: Collection[str] = (),
    guard_numbers: bool = False,
) -> dict[str, Any] | list[Any]:
    """Apply `csv_safe_cell` across a dict row or sequence row.

    For dict rows, `skip_columns` names columns (such as raw SQL columns in
    machine-parsed exports) that must pass through verbatim without prefixing.
    """
    if isinstance(row, dict):
        skip = set(skip_columns)
        return {
            key: (val if key in skip else csv_safe_cell(val, guard_numbers=guard_numbers))
            for key, val in row.items()
        }
    return [csv_safe_cell(val, guard_numbers=guard_numbers) for val in row]


def strip_csv_guard(value: str) -> str:
    """Remove a single leading guard quote when re-importing spreadsheet text.

    Only removes one leading `'` if the remainder itself satisfies
    `needs_csv_guard`, so legitimate quoted notes (such as `'Complete'`) and
    SQL string literals are returned unchanged.
    """
    if not isinstance(value, str):
        return value
    if value.startswith(GUARD_PREFIX) and needs_csv_guard(value[1:]):
        return value[1:]
    return value


def strip_csv_guard_row(
    row: dict[str, Any],
    *,
    columns: Collection[str] | None = None,
) -> dict[str, Any]:
    """Strip single guard quotes from selected (or all) string cells in a row."""
    target = set(columns) if columns is not None else None
    out: dict[str, Any] = {}
    for key, val in row.items():
        if isinstance(val, str) and (target is None or key in target):
            out[key] = strip_csv_guard(val)
        else:
            out[key] = val
    return out
