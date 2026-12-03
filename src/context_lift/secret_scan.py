# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Refuse a commit or working tree that carries a customer string.

A customer's material number reached a committed test this way: a question was
quoted verbatim out of a field report into an assertion, and nobody read it as
a customer value before it landed. Reading every string before committing is
not a control, because it failed the one time it mattered.

The patterns live OUTSIDE the repo, in `_personal/secret_patterns.txt`, one
regex per line, `#` for comments. That file is gitignored, so the list of a
customer's names never ships with the code that hides them. With no such file
this prints how to make one and passes, so a fresh clone is never blocked by a
control it cannot see.

Extracted into `context_lift.secret_scan` so both `scripts/scan_for_secrets.py`
and the packaged `contextlift scan` CLI verb run the exact same scanner.
"""
from __future__ import annotations

import os
import pathlib
import re
import subprocess
import sys
from typing import Callable, TextIO

EXAMPLE = """# One regex per line, case-insensitive. Lines starting with # are ignored.
# This file is gitignored: the names never ship with the code that hides them.
#
# acme-analytics
# \\bACME\\b
# view_xyz_
# 00000-00000000
"""


def default_patterns_path(repo: pathlib.Path) -> pathlib.Path:
    """Default gitignored pattern file path under `repo`."""
    return pathlib.Path(repo) / "_personal" / "secret_patterns.txt"


def load_patterns(patterns_path: pathlib.Path) -> list[re.Pattern]:
    """Load compiled case-insensitive regex patterns from `patterns_path`."""
    path = pathlib.Path(patterns_path)
    if not path.is_file():
        return []
    found: list[re.Pattern] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            found.append(re.compile(line, re.I))
    return found


def since_ref(argv: list[str] | None = None) -> str | None:
    """The `--since REF` argument from `argv`, or None when not given."""
    args = sys.argv if argv is None else argv
    if "--since" not in args:
        return None
    where = args.index("--since") + 1
    return args[where] if where < len(args) else None


def tree_hits(
    rules: list[re.Pattern],
    repo: pathlib.Path,
) -> list[tuple[str, str]]:
    """Scan every tracked file as it stands now, not as a diff.

    Uses `git ls-files -z` (NUL-delimited, unquoted) so tracked filenames
    containing spaces or non-ASCII characters are read intact rather than
    split on whitespace and silently skipped.
    """
    root = pathlib.Path(repo)
    listed = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=root,
        capture_output=True,
    )
    if listed.returncode:
        err = listed.stderr.decode("utf-8", errors="replace").strip()[:200]
        raise SystemExit(
            f"cannot list tracked files: {err}\n"
            f"A scan that cannot read the tree must not report clean."
        )
    names = [os.fsdecode(raw_name) for raw_name in listed.stdout.split(b"\x00") if raw_name]
    if not names:
        raise SystemExit(
            "git index has 0 tracked files (git ls-files returned empty).\n"
            "A scan over an empty git index must not report clean."
        )
    found: list[tuple[str, str]] = []
    for name in names:
        path = root / name
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue  # binary or unreadable: a .sqlite is not authored text
        for number, line in enumerate(text.splitlines(), 1):
            for rule in rules:
                if rule.search(line):
                    found.append((rule.pattern, f"{name}:{number}: {line.strip()[:100]}"))
                    break
    return found


def text_to_scan(
    repo: pathlib.Path,
    *,
    scan_all: bool = False,
    since: str | None = None,
) -> str:
    """Return the git diff text to scan for the selected mode.

    - `scan_all=True`: full git history (`git log --all -p --unified=0`).
    - `since=REF`: range `REF..HEAD` (refuses with SystemExit if unresolved).
    - default: staged diff (`git diff --cached`), or working tree (`git diff HEAD`).
    """
    root = pathlib.Path(repo)
    if scan_all:
        return subprocess.run(
            ["git", "log", "--all", "-p", "--unified=0"],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        ).stdout
    if since:
        done = subprocess.run(
            ["git", "diff", "--unified=0", f"{since}..HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if done.returncode:
            raise SystemExit(
                f"cannot diff against {since!r}: {done.stderr.strip()[:200]}\n"
                f"A scan that cannot read its range must not report clean."
            )
        return done.stdout
    staged = subprocess.run(
        ["git", "diff", "--cached"],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    ).stdout
    return staged or subprocess.run(
        ["git", "diff", "HEAD"],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    ).stdout


def diff_hits(
    rules: list[re.Pattern],
    diff_text: str,
    *,
    scan_all: bool = False,
) -> list[tuple[str, str]]:
    """Find pattern matches in diff lines (added lines only unless `scan_all`)."""
    hits: list[tuple[str, str]] = []
    for line in diff_text.splitlines():
        if not line.startswith("+") and not scan_all:
            continue  # only what this change ADDS
        for rule in rules:
            if rule.search(line):
                hits.append((rule.pattern, line.strip()[:120]))
                break
    return hits


def run_scan(
    repo: pathlib.Path,
    patterns_path: pathlib.Path,
    *,
    scan_all: bool = False,
    since: str | None = None,
    tree: bool = False,
    out: TextIO | None = None,
    rules: list[re.Pattern] | None = None,
    tree_fn: Callable[[list[re.Pattern]], list[tuple[str, str]]] | None = None,
    text_fn: Callable[[bool, str | None], str] | None = None,
) -> int:
    """Execute a secret scan and report findings. Returns 0 (clean) or 1 (hits)."""
    stream = sys.stdout if out is None else out
    root = pathlib.Path(repo)
    pat_path = pathlib.Path(patterns_path)
    active_rules = load_patterns(pat_path) if rules is None else rules

    if not active_rules:
        try:
            where = pat_path.relative_to(root)
        except ValueError:
            where = pat_path
        print(f"no pattern file at {where}, nothing scanned.", file=stream)
        print("to turn this on, write one regex per line there:", file=stream)
        print(EXAMPLE, file=stream)
        return 0

    if tree:
        hits = tree_fn(active_rules) if tree_fn is not None else tree_hits(active_rules, root)
    else:
        diff_text = (
            text_fn(scan_all, since)
            if text_fn is not None
            else text_to_scan(root, scan_all=scan_all, since=since)
        )
        hits = diff_hits(active_rules, diff_text, scan_all=scan_all)

    if not hits:
        where = (
            "every tracked file" if tree
            else "history" if scan_all
            else f"{since}..HEAD" if since else "this change"
        )
        print(f"scanned {where} against {len(active_rules)} pattern(s): clean", file=stream)
        return 0

    print(f"REFUSING: {len(hits)} line(s) match a customer pattern\n", file=stream)
    for pattern, line in hits[:20]:
        print(f"  /{pattern}/  {line}", file=stream)
    if len(hits) > 20:
        print(f"  ... and {len(hits) - 20} more", file=stream)
    print(
        "\nRewrite the value rather than committing it. A shape carries the "
        "mechanism; the estate does not need to come with it.",
        file=stream,
    )
    return 1
