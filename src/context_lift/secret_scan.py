# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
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


BUILTIN_SECRET_PATTERNS: tuple[re.Pattern, ...] = (
    re.compile(r"sk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}"),
    re.compile(r"AIza[0-9A-Za-z_-]{35}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{36,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"xox[baprs]-[0-9A-Za-z-]{10,}"),
    re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----"),
    re.compile(r"\bdapi[a-f0-9]{32}\b"),
    re.compile(r"Bearer\s+eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
)


def default_patterns_path(repo: pathlib.Path) -> pathlib.Path:
    """Default gitignored pattern file path under `repo`."""
    return pathlib.Path(repo) / "_personal" / "secret_patterns.txt"


def load_patterns(
    patterns_path: pathlib.Path,
    *,
    include_builtin: bool = False,
) -> list[re.Pattern]:
    """Load compiled case-insensitive regex patterns from `patterns_path`.

    When `include_builtin=True`, prepends `BUILTIN_SECRET_PATTERNS` so callers
    always screen for common API tokens and private keys even when no local
    customer pattern file exists.
    """
    found: list[re.Pattern] = list(BUILTIN_SECRET_PATTERNS) if include_builtin else []
    path = pathlib.Path(patterns_path)
    if not path.is_file():
        return found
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
                    snippet = _mask_and_truncate(rule, line, 100)
                    found.append((rule.pattern, f"{name}:{number}: {snippet}"))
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


def _mask_and_truncate(rule: re.Pattern, line: str, limit: int) -> str:
    """Mask matched secret spans on the full line before truncating to `limit`."""
    marker = "[REDACTED_SECRET]"
    masked = rule.sub(marker, line.strip())
    if len(masked) <= limit:
        return masked
    idx = masked.find(marker)
    if idx != -1 and idx + len(marker) > limit:
        head_len = max(0, limit - len(marker) - 3)
        return masked[:head_len] + "..." + marker
    return masked[:limit]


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
                hits.append((rule.pattern, _mask_and_truncate(rule, line, 120)))
                break
    return hits


def _mask_secret_hit(pattern: str, line: str) -> str:
    """Mask matched secret spans in a reported hit line while preserving path:lineno."""
    try:
        regex = re.compile(pattern, re.IGNORECASE)
    except re.error:
        return line
    # Preserve `path:lineno: ` prefix when scanning tracked trees.
    m_prefix = re.match(r"^([^:\n]+:\d+:\s*)(.*)$", line)
    if m_prefix:
        prefix, body = m_prefix.group(1), m_prefix.group(2)
        return prefix + regex.sub("[REDACTED_SECRET]", body)
    return regex.sub("[REDACTED_SECRET]", line)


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
    using_builtin_only = False
    if rules is not None:
        active_rules = list(rules)
    else:
        custom_rules = load_patterns(pat_path, include_builtin=False)
        active_rules = list(BUILTIN_SECRET_PATTERNS) + custom_rules
        using_builtin_only = len(custom_rules) == 0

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
        suffix = " (built-in secret defaults; add custom patterns in _personal/secret_patterns.txt)" if using_builtin_only else ""
        print(f"scanned {where} against {len(active_rules)} pattern(s): clean{suffix}", file=stream)
        return 0

    print(f"REFUSING: {len(hits)} line(s) match a customer pattern\n", file=stream)
    for pattern, line in hits[:20]:
        masked_line = _mask_secret_hit(pattern, line)
        print(f"  /{pattern}/  {masked_line}", file=stream)
    if len(hits) > 20:
        print(f"  ... and {len(hits) - 20} more", file=stream)
    print(
        "\nRewrite the value rather than committing it. A shape carries the "
        "mechanism; the estate does not need to come with it.",
        file=stream,
    )
    return 1
