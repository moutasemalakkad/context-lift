# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""How many times each held-out question has been scored.

THE GUARD THIS FEEDS, AND WHY IT NEVER FIRED. `gates.holdout_reads(n)` exists
to catch the thing that quietly destroys a held-out set: scoring it again.
Read the reserved questions three times and pick the best run, and they are no
longer reserved: they are a working set with a p-value attached.

`round.build_round` took `holdout_reads_so_far: int = 0` and NOTHING EVER
PASSED IT. So the gate computed `0 + 1 = 1` on every round and the run record
wrote the literal `"holdout_reads": 1`. A guard that cannot count is a guard
that cannot fire, and this one had been reporting "first read" for every read
since it was written.

WHY A COUNT AND NOT A SET. `bisect.record_spent` already keeps a SET of ids
that may never be reserved again, which is the right shape for "this question
is burned". This is the other question: not whether a question is spent, but
how many times the reserved set has been looked at, because the answer changes
what a p-value from it is worth. A set cannot answer that.

The file is JSON, `{"question_id": count}`, and it ACCUMULATES atomically
(temp file + fsync + `os.replace`, coordinated under `fcntl.flock` where
available). Forgetting an earlier round would silently un-read it, which is
the failure the file exists to prevent. Conversely, recording before holdout
predictions are actually scored (pre-flight or 0 scored rows) would burn reads
that never happened, so `record_reads(..., scored=False)` and empty id lists
are no-ops.
"""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import tempfile
import threading
from typing import Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

DEFAULT_LEDGER_FILENAME = "holdout_ledger.json"

_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.Lock] = {}


def _thread_lock_for(path: pathlib.Path) -> threading.Lock:
    key = str(path.resolve())
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
        return lock


@contextlib.contextmanager
def _ledger_lock(target: pathlib.Path) -> Iterator[None]:
    """Serialize ledger read-modify-write across threads and processes.

    Locks a dedicated sidecar lock file rather than `target` itself so atomic
    `os.replace` swaps of `target` never split concurrent callers onto
    different inodes.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    tlock = _thread_lock_for(target)
    lock_path = target.parent / f".{target.name}.lock"
    with tlock:
        if fcntl is None:
            yield
            return
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def workspace_ledger_path(
    workspace: str | pathlib.Path | None,
    explicit_path: str | pathlib.Path | None = None,
) -> pathlib.Path | None:
    """Resolve the holdout ledger path, enabled by default inside a workspace.

    When `explicit_path` is provided, it wins. Otherwise, when `workspace` is
    set, returns `<workspace>/holdout_ledger.json` so workspace runs track
    holdout reads by default without requiring an extra flag.
    """
    if explicit_path:
        return pathlib.Path(explicit_path)
    if workspace:
        return pathlib.Path(workspace) / DEFAULT_LEDGER_FILENAME
    return None


def _parse_ledger(found: pathlib.Path) -> dict[str, int]:
    if not found.is_file():
        return {}
    try:
        loaded = json.loads(found.read_text(encoding="utf-8"))
    except ValueError as broken:
        # Reporting zero reads for a file we could not parse is the exact
        # failure this ledger exists to stop, so it refuses instead.
        raise SystemExit(
            f"{found} is not readable as a holdout ledger: {broken}. "
            f"A round must not treat an unreadable history as no history.")
    if not isinstance(loaded, dict):
        raise SystemExit(
            f"{found} holds {type(loaded).__name__}, not an object of "
            f"id -> count. Refusing to read it as an empty history.")
    parsed: dict[str, int] = {}
    for k, v in loaded.items():
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise SystemExit(
                f"{found} is not readable as a holdout ledger: invalid count "
                f"{v!r} for {k!r}. A round must not treat an unreadable "
                f"history as no history.")
        parsed[str(k)] = v
    return parsed


def read_ledger(path: str | pathlib.Path | None) -> dict[str, int]:
    """Counts so far, or {} when there is no file yet.

    A missing file is an empty ledger rather than an error: the first round on
    a gold set has no history, and refusing to run until somebody creates an
    empty file would be a guard that only annoys.
    """
    if path is None:
        return {}
    return _parse_ledger(pathlib.Path(path))


def prior_reads(ledger: dict[str, int], ids: list[str]) -> int:
    """How many times this reserved set has already been scored.

    THE MAXIMUM over the ids, not the mean and not the minimum. One question
    read four times contaminates the set it belongs to; averaging that away
    against fresh questions is how a contaminated set passes as clean.
    """
    return max((ledger.get(str(i), 0) for i in ids), default=0)


def _atomic_write_json(target: pathlib.Path, counts: dict[str, int]) -> None:
    """Write sorted JSON atomically via temp file + fsync + os.replace (0o600)."""
    payload = json.dumps(dict(sorted(counts.items())), indent=1) + "\n"
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_name = tmp.name
            if os.name != "nt":
                os.chmod(tmp_name, 0o600)
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_name, target)
        tmp_name = None
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def record_reads(
    path: str | pathlib.Path,
    ids: list[str],
    ledger: dict[str, int] | None = None,
    *,
    scored: bool = True,
) -> dict[str, int]:
    """Add one read for each scored id and write the file atomically.

    Written once holdout predictions are actually scored, even when the round
    ends in NOT PROVEN or fails a gate after scoring. When `scored=False` or
    `ids` is empty (for example a pre-flight failure or `--estimate-only` run
    with 0 scored holdout rows), returns current counts without creating or
    modifying the ledger file.
    """
    unique_ids = list(dict.fromkeys(str(one) for one in ids if str(one)))
    target = pathlib.Path(path)
    if not scored or not unique_ids:
        return dict(read_ledger(target) if ledger is None else ledger)

    with _ledger_lock(target):
        disk_counts = _parse_ledger(target)
        counts = dict(disk_counts)
        if ledger is not None:
            for k, v in ledger.items():
                key = str(k)
                counts[key] = max(counts.get(key, 0), int(v))
        for one in unique_ids:
            counts[one] = counts.get(one, 0) + 1
        _atomic_write_json(target, counts)
        return counts


def record_scored_reads(
    path: str | pathlib.Path,
    scored_ids: list[str],
    ledger: dict[str, int] | None = None,
) -> dict[str, int]:
    """Record one holdout read per id that was actually scored.

    No-op when `scored_ids` is empty so pre-flight checks or aborted runs
    never write a 0-read entry or burn a holdout read.
    """
    return record_reads(path, scored_ids, ledger=ledger, scored=bool(scored_ids))


def reads_note(ledger: dict[str, int], ids: list[str]) -> str:
    """One line a person can act on, or "" when the set is untouched."""
    counts = [ledger.get(str(i), 0) for i in ids]
    seen = [c for c in counts if c]
    if not seen:
        return ""
    return (f"{len(seen)} of {len(ids)} reserved question(s) have been scored "
            f"before, up to {max(seen)} time(s). A lift measured on questions "
            f"already read is not a held-out lift.")
