# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Thin wrapper delegating to `context_lift.packaged_tools.spec_schema_*`."""
from __future__ import annotations

import pathlib
import sys

_SRC = str(pathlib.Path(__file__).resolve().parent.parent / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from context_lift.packaged_tools import (  # noqa: E402
    spec_schema_build as build,
    spec_schema_main as main,
    spec_schema_rows_for as rows_for,
    spec_schema_write_one as write_one,
)

__all__ = ["rows_for", "write_one", "build", "main"]


if __name__ == "__main__":
    raise SystemExit(main())
