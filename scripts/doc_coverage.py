# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Thin wrapper delegating to `context_lift.packaged_tools.doc_coverage_*`."""
from __future__ import annotations

import pathlib
import sys

_SRC = str(pathlib.Path(__file__).resolve().parent.parent / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from context_lift.packaged_tools import (  # noqa: E402
    DOC_MANIFEST_ENV as MANIFEST_ENV,
    coverage_for_file,
    doc_coverage_main as main,
    documented_datasets,
)

__all__ = ["MANIFEST_ENV", "documented_datasets", "coverage_for_file", "main"]


if __name__ == "__main__":
    raise SystemExit(main())
