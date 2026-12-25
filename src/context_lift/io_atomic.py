# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Atomic file I/O, kernel file locking, and O(1) JSONL checkpoints.

Pure Python 3.10+ stdlib. Protects shared workspace state (caches, manifests,
locks, checkpoints) against torn reads, lost concurrent updates, PID-file
TOCTOU races, PID-1 container lock wedges, and O(N^2) checkpoint rewrites.
"""
from __future__ import annotations

import errno
import json
import os
import pathlib
import tempfile
import threading
import time
from typing import Any, Callable, Iterator

# Lock a single sentinel byte beyond any lock-file JSON metadata so Windows
# mandatory byte-range locks serialize processes without blocking metadata reads.
_WIN_LOCK_OFFSET = 1 << 30

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]


def atomic_write_text(
    path: str | pathlib.Path,
    text: str,
    *,
    mode: int | None = None,
    encoding: str = "utf-8",
) -> pathlib.Path:
    """Write `text` atomically via temp file in the same directory + fsync + os.replace."""
    target = pathlib.Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=target.parent,
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    fd_owned = True
    try:
        if mode is not None and os.name != "nt":
            if hasattr(os, "fchmod"):
                os.fchmod(fd, mode)
            else:
                os.chmod(tmp_name, mode)
        with os.fdopen(fd, "w", encoding=encoding) as handle:
            fd_owned = False
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None and os.name != "nt":
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, target)
    except BaseException:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def atomic_write_json(
    path: str | pathlib.Path,
    data: Any,
    *,
    mode: int | None = None,
    indent: int = 2,
    ensure_ascii: bool = False,
    sort_keys: bool = False,
) -> pathlib.Path:
    """Serialize `data` as JSON and write it atomically."""
    payload = json.dumps(data, indent=indent, ensure_ascii=ensure_ascii, sort_keys=sort_keys) + "\n"
    return atomic_write_text(path, payload, mode=mode)


class FileLock:
    """Advisory exclusive file lock backed by `fcntl.flock()`.

    Works across both threads and processes (each acquisition opens its own
    file description). Never unlinks the lock file while held, avoiding
    inode-replacement dual-lock races and PID-1 permission wedges.
    """

    def __init__(
        self,
        lock_path: str | pathlib.Path,
        *,
        non_blocking: bool = False,
        mode: int = 0o600,
    ):
        self.path = pathlib.Path(lock_path)
        self.non_blocking = non_blocking
        self.mode = mode
        self._fd: int | None = None

    @property
    def acquired(self) -> bool:
        return self._fd is not None

    def acquire(self) -> FileLock:
        if self._fd is not None:
            return self
        self.path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR
        fd = os.open(str(self.path), flags, self.mode)
        try:
            if fcntl is not None:
                op = fcntl.LOCK_EX | (fcntl.LOCK_NB if self.non_blocking else 0)
                fcntl.flock(fd, op)
            elif msvcrt is not None:  # pragma: no cover - Windows locking
                deadline = time.monotonic() + 60.0
                while True:
                    os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
                    lock_mode = msvcrt.LK_NBLCK if self.non_blocking else msvcrt.LK_LOCK
                    try:
                        msvcrt.locking(fd, lock_mode, 1)
                        break
                    except (PermissionError, OSError) as exc:
                        if self.non_blocking and (
                            isinstance(exc, PermissionError)
                            or exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK)
                        ):
                            raise BlockingIOError(errno.EAGAIN, "lock busy") from exc
                        if (
                            not self.non_blocking
                            and exc.errno == errno.EDEADLK
                            and time.monotonic() < deadline
                        ):
                            time.sleep(0.05)
                            continue
                        raise
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        return self

    def write_metadata(self, text: str) -> None:
        """Overwrite lock-file metadata in place while holding the lock inode."""
        if self._fd is None:
            raise RuntimeError("cannot write metadata to an unacquired FileLock")
        data = text.encode("utf-8")
        os.lseek(self._fd, 0, os.SEEK_SET)
        os.ftruncate(self._fd, 0)
        written = 0
        while written < len(data):
            written += os.write(self._fd, data[written:])
        os.fsync(self._fd)

    def read_metadata(self) -> str:
        """Read current lock-file metadata."""
        if self._fd is not None:
            os.lseek(self._fd, 0, os.SEEK_SET)
            chunks: list[bytes] = []
            while True:
                chunk = os.read(self._fd, 65536)
                if not chunk:
                    break
                chunks.append(chunk)
            return b"".join(chunks).decode("utf-8", errors="replace")
        try:
            return self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""

    def release(self) -> None:
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
            elif msvcrt is not None:  # pragma: no cover - Windows locking
                try:
                    os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        finally:
            os.close(fd)

    def __enter__(self) -> FileLock:
        return self.acquire()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def locked_json_update(
    path: str | pathlib.Path,
    update_fn: Callable[[Any], Any],
    *,
    default_factory: Callable[[], Any] = dict,
    mode: int | None = None,
    lock_path: str | pathlib.Path | None = None,
    indent: int = 2,
    ensure_ascii: bool = False,
) -> Any:
    """Atomically read-modify-write a JSON file under an exclusive `FileLock`.

    `update_fn(current)` may return the updated object or mutate `current` in
    place and return `None`. Guarantees zero lost updates and zero torn reads
    under concurrent multi-thread and multi-process writers.
    """
    target = pathlib.Path(path)
    lock_file = pathlib.Path(lock_path) if lock_path is not None else pathlib.Path(f"{target}.lock")
    with FileLock(lock_file):
        if target.exists():
            raw = target.read_text(encoding="utf-8")
            current = json.loads(raw) if raw.strip() else default_factory()
        else:
            current = default_factory()
        updated = update_fn(current)
        if updated is None:
            updated = current
        atomic_write_json(
            target,
            updated,
            mode=mode,
            indent=indent,
            ensure_ascii=ensure_ascii,
        )
        return updated


class JsonlCheckpoint:
    """O(1) append-only JSONL checkpoint with crash recovery and legacy JSON support.

    Each appended record is flushed and fsynced as a single JSON line. On read,
    a truncated or corrupt trailing line left by SIGINT or sudden exit is
    safely ignored without losing prior rows, and legacy JSON-object/list
    checkpoint files are still decoded cleanly.
    """

    def __init__(self, path: str | pathlib.Path, *, mode: int | None = None):
        self.path = pathlib.Path(path)
        self.mode = mode
        self._lock = threading.Lock()
        self._tail_cleaned = False
        self.recovered_corrupt_lines = 0

    def _decode_legacy_json(self, text: str) -> list[dict] | None:
        stripped = text.strip()
        if not stripped:
            return []
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                return None
            if isinstance(parsed, list):
                return [r for r in parsed if isinstance(r, dict)]
            return None
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                return None
            if isinstance(parsed, dict):
                for key in ("results", "records", "predictions", "rows"):
                    val = parsed.get(key)
                    if isinstance(val, list):
                        return [r for r in val if isinstance(r, dict)]
                if "id" not in parsed and "question_id" not in parsed and parsed:
                    if all(isinstance(v, dict) for v in parsed.values()):
                        return [
                            {"id": k, **v} if "id" not in v else v
                            for k, v in parsed.items()
                        ]
                if "\n" in stripped:
                    return [parsed]
        return None

    def read_records(self) -> list[dict]:
        """Read all valid records, recovering cleanly from a partial trailing line."""
        if not self.path.exists():
            return []
        text = self.path.read_text(encoding="utf-8", errors="replace")
        legacy = self._decode_legacy_json(text)
        if legacy is not None:
            return legacy

        records: list[dict] = []
        corrupt = 0
        raw_lines = text.splitlines()
        for idx, line in enumerate(raw_lines):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except ValueError:
                # Trailing partial/corrupt line from crash or SIGINT is recovered cleanly.
                corrupt += 1
                if idx == len(raw_lines) - 1:
                    break
                continue
            if isinstance(obj, dict):
                records.append(obj)
        self.recovered_corrupt_lines = corrupt
        return records

    def iter_records(self) -> Iterator[dict]:
        yield from self.read_records()

    def load_map(self, key_field: str = "id") -> dict[str, dict]:
        """Return `{str(record[key_field]): record}` with later lines winning."""
        out: dict[str, dict] = {}
        for rec in self.read_records():
            if key_field in rec:
                out[str(rec[key_field])] = rec
        return out

    def truncate_corrupt_tail(self) -> bool:
        """Rewrite/truncate away any partial or corrupt trailing line or convert legacy JSON.

        Returns True if the file was repaired.
        """
        if not self.path.exists():
            return False
        text = self.path.read_text(encoding="utf-8", errors="replace")
        if not text:
            return False
        legacy = self._decode_legacy_json(text)
        if legacy is not None:
            rebuilt = "".join(
                json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n"
                for r in legacy
            )
            atomic_write_text(self.path, rebuilt, mode=self.mode)
            return True

        ends_with_newline = text.endswith("\n")
        raw_lines = text.splitlines()
        valid_lines: list[str] = []
        repaired = not ends_with_newline
        for line in raw_lines:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except ValueError:
                repaired = True
                continue
            if isinstance(obj, dict):
                valid_lines.append(stripped)
            else:
                repaired = True
        if repaired:
            rebuilt = "".join(line + "\n" for line in valid_lines)
            atomic_write_text(self.path, rebuilt, mode=self.mode)
        return repaired

    def append(self, record: dict) -> None:
        """Append one JSON record in O(1) time with flush, fsync, and cross-process locking."""
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        lock_file = pathlib.Path(f"{self.path}.lock")
        with self._lock, FileLock(lock_file):
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if not self._tail_cleaned:
                if self.path.exists():
                    self.truncate_corrupt_tail()
                self._tail_cleaned = True
            flags = os.O_CREAT | os.O_WRONLY | os.O_APPEND
            file_mode = self.mode if self.mode is not None else 0o644
            fd = os.open(str(self.path), flags, file_mode)
            try:
                if self.mode is not None and os.name != "nt":
                    if hasattr(os, "fchmod"):
                        os.fchmod(fd, self.mode)
                    else:
                        os.chmod(self.path, self.mode)
                data = line.encode("utf-8")
                written = 0
                while written < len(data):
                    written += os.write(fd, data[written:])
                os.fsync(fd)
            finally:
                os.close(fd)
