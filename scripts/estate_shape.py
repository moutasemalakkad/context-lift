# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Thin wrapper delegating to `context_lift.packaged_tools.estate_shape_*`."""
from __future__ import annotations

import pathlib
import sys

_SRC = str(pathlib.Path(__file__).resolve().parent.parent / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from context_lift.packaged_tools import (  # noqa: E402
    estate_shape_main as main,
    estate_shape_report as report,
    estate_shape_tables_of as tables_of,
)

__all__ = ["tables_of", "report", "main"]


if __name__ == "__main__":
    raise SystemExit(main())
