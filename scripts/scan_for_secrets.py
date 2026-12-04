#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Refuse a commit that carries a customer string.

Thin CLI wrapper delegating to `context_lift.secret_scan` so the same scanner
powers both `make scan` / `scripts/scan_for_secrets.py` and `contextlift scan`.

    make scan          the staged changes, or the working tree if nothing is staged
    make scan ALL=1    every commit in history, which is slower
    make scan TREE=1   every tracked file as it stands now
"""
from __future__ import annotations

import pathlib
import re
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent
_SRC = REPO / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from context_lift import secret_scan  # noqa: E402

PATTERNS = secret_scan.default_patterns_path(REPO)
EXAMPLE = secret_scan.EXAMPLE


def patterns() -> list[re.Pattern]:
    return secret_scan.load_patterns(PATTERNS, include_builtin=True)


def since_ref() -> str | None:
    """The `--since REF` argument, or None when it was not given."""
    return secret_scan.since_ref(sys.argv)


def tree_hits(rules: list[re.Pattern]) -> list[tuple[str, str]]:
    """Every tracked file as it stands now, not as a diff."""
    return secret_scan.tree_hits(rules, REPO)


def text_to_scan(scan_all: bool, since: str | None = None) -> str:
    """The diff this run should read."""
    return secret_scan.text_to_scan(REPO, scan_all=scan_all, since=since)


def main() -> int:
    scan_all = "--all" in sys.argv
    tree = "--tree" in sys.argv
    since = since_ref()
    return secret_scan.run_scan(
        REPO,
        PATTERNS,
        scan_all=scan_all,
        since=since,
        tree=tree,
        rules=patterns(),
        tree_fn=tree_hits,
        text_fn=text_to_scan,
    )


if __name__ == "__main__":
    raise SystemExit(main())
