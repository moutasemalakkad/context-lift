# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""The two confirmations a person must type, and nothing else may.

These live in the command-line tool rather than in any wrapper around it,
because that is the only place a guard cannot be walked around. The framework
is driven by a person, by Gemini CLI, or by Claude Code, and a host agent on
auto-approve would answer a prompt on the caller's behalf. So the question is
not asked of the caller at all: it is read from the controlling terminal.

Two of them:

    money      a paid verb prints its cost, then needs the word RUN
    holdout    reading the reserved questions again needs the workspace name

Two properties do the work.

`/dev/tty`, never stdin. Piped input can carry the word RUN, and
`echo RUN | contextlift ...` must not be a way to spend money. Reading the
controlling terminal means the answer came from a terminal attached to the
session rather than piped stdin.

No terminal means no. A non-PTY host agent shell, a cron job, and a
continuous-integration runner all have no controlling terminal, so all three
are refused rather than trusted. `--yes` together with `--budget` is the
deliberate way to say yes in writing, and it is recorded with the argv that
carried it, so a later reader can see the guard was waived rather than passed.

For non-interactive CI pipelines that need out-of-band approval verification,
set `CONTEXTLIFT_APPROVAL_SECRET` (for HMAC-SHA256 tokens bound to the exact
budget or workspace scope via `make_approval_token`) or
`CONTEXTLIFT_APPROVAL_EXPECTED`, and pass the token in
`CONTEXTLIFT_APPROVAL_TOKEN`.
"""
from __future__ import annotations

import hashlib
import hmac
import math
import os
import shlex
import sys
from dataclasses import dataclass, field

# Typed exactly. No trimming beyond line endings, no case folding: a
# confirmation that accepts "run " or "Run" is one that can be given by
# accident.
RUN_WORD = "RUN"

# Environment variables for optional out-of-band CI approval tokens.
APPROVAL_TOKEN_ENV = "CONTEXTLIFT_APPROVAL_TOKEN"
APPROVAL_SECRET_ENV = "CONTEXTLIFT_APPROVAL_SECRET"
APPROVAL_EXPECTED_ENV = "CONTEXTLIFT_APPROVAL_EXPECTED"


def make_approval_token(secret: str, scope: str) -> str:
    """Compute an HMAC-SHA256 approval token bound to `scope`.

    Scopes:
      - paid runs:    `f"paid:{budget:.2f}"`
      - holdout read: `f"holdout:{workspace_name}"`
    """
    if not secret:
        raise ValueError("approval secret must not be empty")
    if not scope:
        raise ValueError("approval scope must not be empty")
    return hmac.new(
        secret.encode("utf-8"),
        scope.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def verify_approval_token(
    token: str | None,
    *,
    secret: str | None = None,
    scope: str = "",
    expected_token: str | None = None,
) -> bool:
    """Constant-time verification of an out-of-band CI approval token.

    Never accepts an unverified token: either `expected_token` or both
    `secret` and `scope` must be non-empty.
    """
    if not token or not isinstance(token, str):
        return False
    candidate = token.strip()
    if not candidate:
        return False
    if expected_token:
        return hmac.compare_digest(candidate, expected_token.strip())
    if secret and scope:
        expected = make_approval_token(secret, scope)
        return hmac.compare_digest(candidate, expected)
    return False


def validate_budget(budget: float) -> float:
    """Validate that `budget` is a finite, strictly positive USD amount.

    Raises ValueError for bools, non-numbers, NaN, infinities, zero, and
    negative amounts.
    """
    if isinstance(budget, bool) or not isinstance(budget, (int, float)):
        raise ValueError(
            f"invalid --budget {budget!r}: must be a finite positive USD amount")
    value = float(budget)
    if not math.isfinite(value):
        raise ValueError(
            f"invalid --budget {budget!r}: must be a finite positive USD amount")
    if value <= 0.0:
        raise ValueError(
            f"invalid --budget ${value:.2f}: budget must be greater than $0.00")
    return value


def _validate_non_negative_usd(value: float, label: str) -> float:
    """Validate a finite, non-negative USD amount (allows 0.0 for free runs)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(
            f"invalid {label} {value!r}: must be a finite non-negative USD amount")
    amount = float(value)
    if not math.isfinite(amount) or amount < 0.0:
        raise ValueError(
            f"invalid {label} {value!r}: must be a finite non-negative USD amount")
    return amount


def ask_tty(prompt: str) -> str:
    """One line from the controlling terminal, or "" when there is none.

    Deliberately not `input()`. Piped stdin can carry the word RUN, so
    `echo RUN | contextlift ...` would otherwise be a way to spend money without
    a person present. An empty string means no terminal, which every caller
    here treats as no.

    Requires an interactive stdin (`sys.stdin.isatty()`) so redirected or
    piped invocations (`echo RUN | contextlift ...`, `< /dev/null`, captured
    test runners) fail closed immediately rather than hanging on an inherited
    controlling terminal, then opens `/dev/tty` with separate read-only
    (`O_RDONLY`) and write-only (`O_WRONLY`) descriptors rather than
    `open("/dev/tty", "r+")`: on Linux and macOS, Python's buffered `r+` mode
    expects a seekable stream and fails with `io.UnsupportedOperation` /
    `ESPIPE` even at a real controlling terminal.
    """
    try:
        if not sys.stdin.isatty():
            return ""
    except (AttributeError, OSError, ValueError):
        return ""
    try:
        in_fd = os.open("/dev/tty", os.O_RDONLY)
    except OSError:
        return ""
    try:
        out_fd = os.open("/dev/tty", os.O_WRONLY)
    except OSError:
        os.close(in_fd)
        return ""

    tty_in = None
    tty_out = None
    try:
        tty_in = os.fdopen(in_fd, "r", encoding="utf-8", errors="replace")
        in_fd = -1
        tty_out = os.fdopen(out_fd, "w", encoding="utf-8")
        out_fd = -1
        tty_out.write(prompt)
        tty_out.flush()
        return tty_in.readline().rstrip("\r\n")
    except OSError:
        return ""
    finally:
        if tty_out is not None:
            try:
                tty_out.close()
            except OSError:
                pass
        elif out_fd >= 0:
            os.close(out_fd)
        if tty_in is not None:
            try:
                tty_in.close()
            except OSError:
                pass
        elif in_fd >= 0:
            os.close(in_fd)


@dataclass
class Decision:
    """Whether the thing may proceed, and what to write in the run manifest.

    `waived` is the part that matters later. A run that went ahead because
    somebody passed `--yes` or a CI token is not the same as one a person
    confirmed at a keyboard, and six months on nobody remembers which. The argv
    is kept so the answer is on the record rather than in someone's memory.
    """

    allowed: bool
    reason: str
    budget: float | None = None
    waived: bool = False
    argv: list[str] = field(default_factory=list)
    approval: str = ""

    def __bool__(self) -> bool:
        """`if decision:` means `if decision.allowed:`.

        A dataclass is truthy by default, so `if confirm_paid(...)` would
        proceed on a REFUSAL: the object is not the answer, the field is.
        Every caller today reads `.allowed` and is correct; this exists so
        that the next one cannot be wrong in a way that spends money and
        opens a reserved set while reporting nothing.

        Found on 2026-09-12 by an agent testing whether the guard refused it,
        writing `if confirm_paid(...)` and reading "ALLOWED" from a Decision
        whose `allowed` was False. The guard was fine. The test was the bug,
        and it is exactly the bug a caller would write.
        """
        return self.allowed

    def manifest_entry(self) -> dict:
        """What the run manifest stores about this confirmation."""
        entry: dict = {
            "allowed": self.allowed,
            "reason": self.reason,
            "waived": self.waived,
        }
        if self.budget is not None and not isinstance(self.budget, bool) and math.isfinite(self.budget):
            entry["budget_usd"] = self.budget
        if self.approval:
            entry["approval"] = self.approval
        if self.waived and self.argv:
            from .workspace import _sanitize_argv

            safe_argv = _sanitize_argv(self.argv)
            entry["argv"] = "contextlift " + " ".join(shlex.quote(a) for a in safe_argv)
        return entry


def confirm_paid(
    cost_line: str,
    budget: float | None = None,
    yes: bool = False,
    argv: list[str] | None = None,
    ask=None,
    out=None,
    *,
    free: bool = False,
    estimated_usd: float | None = None,
    offline_replay: bool = False,
    approval_token: str | None = None,
    expected_token: str | None = None,
    approval_secret: str | None = None,
) -> Decision:
    """Before any paid call: show the cost, then require the word RUN.

    `--yes` alone is not enough. It has to come with `--budget`, because "yes"
    without a ceiling is a blank cheque, and the ceiling is the thing that
    stops a mistake being expensive rather than annoying.

    On paid paths, any non-None `budget` must be finite and strictly positive
    (`budget > 0`); zero, negative, NaN, and infinite budgets are refused.
    Explicit `$0.00` free or offline replay paths (`free=True` or
    `offline_replay=True` with `estimated_usd == 0.0`) bypass `/dev/tty` and
    `--yes --budget` without weakening paid validation.
    """
    argv = list(argv or [])

    if estimated_usd is not None:
        try:
            estimated_usd = _validate_non_negative_usd(estimated_usd, "estimated_usd")
        except ValueError as exc:
            return Decision(False, str(exc), argv=argv)

    is_free = (
        (bool(free) and (estimated_usd is None or estimated_usd == 0.0))
        or (bool(offline_replay) and estimated_usd == 0.0)
    )
    if is_free:
        clean_budget = 0.0
        if budget is not None:
            try:
                clean_budget = _validate_non_negative_usd(budget, "--budget")
            except ValueError as exc:
                return Decision(False, str(exc), argv=argv)
        return Decision(
            True,
            "free/offline run ($0.00): no confirmation needed",
            budget=clean_budget,
            waived=False,
            argv=argv,
            approval="free",
        )

    if budget is not None:
        try:
            budget = validate_budget(budget)
        except ValueError as exc:
            return Decision(False, str(exc), argv=argv)

    token = approval_token if approval_token is not None else os.environ.get(APPROVAL_TOKEN_ENV, "")
    secret = approval_secret if approval_secret is not None else os.environ.get(APPROVAL_SECRET_ENV, "")
    expected = expected_token if expected_token is not None else os.environ.get(APPROVAL_EXPECTED_ENV, "")

    if secret or expected:
        if token:
            if budget is None:
                return Decision(
                    False,
                    "approval token needs --budget: approval with no ceiling is a blank cheque",
                    argv=argv,
                )
            scope = f"paid:{budget:.2f}"
            if verify_approval_token(token, secret=secret, scope=scope, expected_token=expected):
                return Decision(
                    True,
                    f"approved by CI token with a budget of ${budget:.2f}",
                    budget=budget,
                    waived=True,
                    argv=argv,
                    approval="token",
                )
            return Decision(
                False,
                "invalid approval token; nothing was started",
                budget=budget,
                argv=argv,
            )
        if yes:
            return Decision(
                False,
                "CI approval verification is configured; --yes requires a valid "
                f"{APPROVAL_TOKEN_ENV}",
                budget=budget,
                argv=argv,
            )
    elif token:
        return Decision(
            False,
            f"{APPROVAL_TOKEN_ENV} requires {APPROVAL_SECRET_ENV} or expected_token "
            "for verification; refusing unverified token",
            budget=budget,
            argv=argv,
        )

    if yes and budget is None:
        return Decision(
            False,
            "--yes needs --budget: a yes with no ceiling is a blank cheque",
            argv=argv,
        )
    if yes:
        return Decision(
            True,
            f"--yes with a budget of ${budget:.2f}",
            budget=budget,
            waived=True,
            argv=argv,
            approval="yes",
        )

    no_budget_warning = ""
    if budget is None:
        if estimated_usd is not None:
            no_budget_warning = (
                f"WARNING: no --budget ceiling is set (estimated cost: "
                f"${estimated_usd:.4f}). Spend will not stop automatically; "
                "pass --budget USD to cap it."
            )
        else:
            no_budget_warning = (
                "WARNING: no --budget ceiling is set. Spend will not stop "
                "automatically; pass --budget USD to cap it."
            )

    if out is not None:
        print(cost_line, file=out)
        if no_budget_warning:
            print(no_budget_warning, file=out)
    ask_fn = ask_tty if ask is None else ask
    if budget is None:
        prompt = (
            f"{no_budget_warning}\n"
            f"type {RUN_WORD} to start without a budget cap, or Enter to stop: "
        )
    elif estimated_usd is not None:
        prompt = (
            f"estimated cost: ${estimated_usd:.4f} (budget cap: ${budget:.2f}). "
            f"type {RUN_WORD} to start, or Enter to stop: "
        )
    else:
        prompt = f"type {RUN_WORD} to start, or Enter to stop: "
    typed = ask_fn(prompt)
    if typed == RUN_WORD:
        reason = (
            f"{RUN_WORD} typed at the terminal (no --budget ceiling set)"
            if budget is None
            else f"{RUN_WORD} typed at the terminal"
        )
        return Decision(
            True,
            reason,
            budget=budget,
            argv=argv,
            approval="tty",
        )
    if typed == "":
        return Decision(
            False,
            "no controlling terminal and no --yes, so nothing was started. A "
            "host agent, a cron job and a CI runner all land here; pass --yes "
            "with --budget to say yes in writing",
            budget=budget,
            argv=argv,
        )
    return Decision(
        False,
        f"{RUN_WORD} not typed, so nothing was started",
        budget=budget,
        argv=argv,
    )


def confirm_holdout_read(
    workspace_name: str,
    reads_so_far: int,
    force: bool = False,
    argv: list[str] | None = None,
    ask=None,
    out=None,
    *,
    approval_token: str | None = None,
    expected_token: str | None = None,
    approval_secret: str | None = None,
) -> Decision:
    """Before reading the reserved questions again: require the workspace name.

    The first read of a round needs nothing typed; that read is the point of
    the round. This is for a second one. The workspace name rather than a
    word like YES, because typing the name means reading which workspace is
    about to be spent, and a habit of typing YES is worth nothing.
    """
    argv = list(argv or [])
    if isinstance(reads_so_far, bool) or not isinstance(reads_so_far, int) or reads_so_far < 0:
        raise ValueError(f"reads_so_far must be a non-negative integer, got {reads_so_far!r}")
    if reads_so_far == 0:
        return Decision(
            True,
            "first read of this round",
            argv=argv,
            approval="first_read",
        )

    token = approval_token if approval_token is not None else os.environ.get(APPROVAL_TOKEN_ENV, "")
    secret = approval_secret if approval_secret is not None else os.environ.get(APPROVAL_SECRET_ENV, "")
    expected = expected_token if expected_token is not None else os.environ.get(APPROVAL_EXPECTED_ENV, "")

    if secret or expected:
        if token:
            scope = f"holdout:{workspace_name}"
            if verify_approval_token(token, secret=secret, scope=scope, expected_token=expected):
                return Decision(
                    True,
                    f"approved by CI token: read {reads_so_far + 1} times. The later reads were "
                    "chosen knowing the earlier ones, so this is no longer a holdout",
                    waived=True,
                    argv=argv,
                    approval="token",
                )
            return Decision(
                False,
                "invalid approval token; the reserved questions were not opened",
                argv=argv,
            )
        if force:
            return Decision(
                False,
                "CI approval verification is configured; --force requires a valid "
                f"{APPROVAL_TOKEN_ENV}",
                argv=argv,
            )
    elif token:
        return Decision(
            False,
            f"{APPROVAL_TOKEN_ENV} requires {APPROVAL_SECRET_ENV} or expected_token "
            "for verification; refusing unverified token",
            argv=argv,
        )

    if force:
        return Decision(
            True,
            f"--force: read {reads_so_far + 1} times. The later reads were "
            "chosen knowing the earlier ones, so this is no longer a holdout",
            waived=True,
            argv=argv,
            approval="force",
        )

    if out is not None:
        print(
            f"These questions have already been scored {reads_so_far} time(s) "
            f"in this round. Score them again and the number becomes a "
            f"training score, permanently.",
            file=out,
        )
    ask_fn = ask_tty if ask is None else ask
    typed = ask_fn(
        f"type the workspace name ({workspace_name}) to open them, "
        "or Enter to stop: "
    )
    if typed == workspace_name:
        return Decision(
            True,
            "workspace name typed at the terminal",
            argv=argv,
            approval="tty",
        )
    if typed == "":
        is_tty = False
        try:
            is_tty = bool(sys.stdin and sys.stdin.isatty())
        except (AttributeError, OSError, ValueError):
            is_tty = False
        if not is_tty:
            return Decision(
                False,
                "no controlling terminal, so the reserved questions were not "
                "opened. Re-run interactively at a terminal to confirm "
                "spending the holdout",
                argv=argv,
            )
        return Decision(
            False,
            "workspace name not typed, so they were not opened",
            argv=argv,
        )
    return Decision(
        False,
        "workspace name not typed, so they were not opened",
        argv=argv,
    )
