# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Thin wrapper delegating to `context_lift.packaged_tools.resolvable_lift_*`."""
from __future__ import annotations

import pathlib
import sys

_SRC = str(pathlib.Path(__file__).resolve().parent.parent / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from context_lift.packaged_tools import (  # noqa: E402
    RESOLVABLE_LIFT_LADDER as LADDER,
    RESOLVABLE_LIFT_SETS as SETS,
    expected_disagreements,
    floor_on_disagreements,
    power,
    questions_needed,
    resolvable_lift_main as main,
    resolvable_lift_plan as plan,
    resolvable_lift_report as report,
    smallest_resolvable,
    two_sided_p,
)

__all__ = [
    "SETS",
    "LADDER",
    "expected_disagreements",
    "floor_on_disagreements",
    "power",
    "questions_needed",
    "smallest_resolvable",
    "two_sided_p",
    "report",
    "plan",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
