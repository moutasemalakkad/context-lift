# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""v0.2.1 polish regression tests for engine performance, CLI ergonomics,
comparator/gate robustness, structural SQL leakage recall, release workflow,
and docs hygiene.
"""
from __future__ import annotations

import csv
import io
import json
import os
import pathlib
import pty
import select
import shlex
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from typing import Any

import pytest
import yaml

from context_lift import __version__ as PKG_VERSION
from context_lift import cli, demo
from context_lift.compare import compare
from context_lift.confirm import (
    APPROVAL_EXPECTED_ENV,
    APPROVAL_SECRET_ENV,
    APPROVAL_TOKEN_ENV,
    RUN_WORD,
    confirm_paid,
)
from context_lift.executor import DuckDBExecutor, ExecResult
from context_lift.gate import DEGENERATE, TEXT_AGGREGATE, _is_degenerate, _text_aggregates, gate_one
from context_lift.leakage import check_leakage, normalize_sql

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"


def _seed_duckdb(tmp_path: pathlib.Path, name: str = "bench.duckdb") -> pathlib.Path:
    duckdb = pytest.importorskip("duckdb")
    db_path = tmp_path / name
    con = duckdb.connect(str(db_path))
    try:
        con.execute("CREATE TABLE items (id INTEGER, grp INTEGER, val DOUBLE)")
        con.execute("INSERT INTO items SELECT i, i % 10, i * 1.5 FROM range(1000) t(i)")
    finally:
        con.close()
    return db_path


# ---------------------------------------------------------------------------
# 1. DuckDB thread-local connection reuse, eviction, sandbox, and benchmark
# ---------------------------------------------------------------------------

def test_duckdb_thread_local_connection_reuse_and_lifecycle(tmp_path):
    pytest.importorskip("duckdb")
    db_path = _seed_duckdb(tmp_path)

    with DuckDBExecutor(str(db_path)) as ex:
        r1 = ex.execute("SELECT COUNT(*) AS n FROM items")
        assert r1.ok and r1.rows == [{"n": 1000}]
        con1 = ex._local.con
        assert con1 is not None

        # Subsequent execute() and check() on the same thread reuse the exact cursor
        r2 = ex.execute("SELECT SUM(grp) AS s FROM items")
        assert r2.ok
        assert ex._local.con is con1
        assert ex.check("SELECT id FROM items LIMIT 5") is None
        assert ex._local.con is con1
        assert len(ex._thread_conns) == 1

        # Independent _connect() handle stays sandboxed and can be closed safely
        direct = ex._connect()
        try:
            assert direct is not con1
            assert direct.execute("SELECT COUNT(*) FROM items").fetchone() == (1000,)
            with pytest.raises(Exception):
                direct.execute("SET threads = 1")
            with pytest.raises(Exception):
                direct.execute("SELECT * FROM read_csv('/etc/hosts')")
        finally:
            direct.close()

        # Pooled cursor still works after closing direct handle
        r3 = ex.execute("SELECT MIN(id) AS lo FROM items")
        assert r3.ok and r3.rows == [{"lo": 0}]
        assert ex._local.con is con1

    # Context manager exit closes and clears all tracked connections
    assert ex._base_con is None
    assert ex._thread_conns == set()
    assert ex._local.con is None


def test_duckdb_evicts_thread_connection_on_timeout_and_connection_error(tmp_path):
    pytest.importorskip("duckdb")
    db_path = _seed_duckdb(tmp_path)

    with DuckDBExecutor(str(db_path), timeout_seconds=0.15) as ex:
        assert ex.execute("SELECT 1 AS ok").ok
        con_before = ex._local.con
        assert con_before is not None

        # Trigger a real interrupt timeout via a heavy cross-join query
        slow = ex.execute(
            "SELECT COUNT(*) FROM range(50000000) a CROSS JOIN range(200) b"
        )
        assert not slow.ok
        assert (slow.error or "").startswith("timeout:")
        assert ex._local.con is None
        assert con_before not in ex._thread_conns

        # Next query transparently opens a fresh cursor and succeeds
        after_timeout = ex.execute("SELECT COUNT(*) AS n FROM items")
        assert after_timeout.ok and after_timeout.rows == [{"n": 1000}]
        con_after = ex._local.con
        assert con_after is not None and con_after is not con_before

        # Simulate a broken/closed cursor on this thread
        con_after.close()
        failed = ex.execute("SELECT 1")
        assert not failed.ok
        assert ex._local.con is None
        assert con_after not in ex._thread_conns

        recovered = ex.execute("SELECT MAX(id) AS hi FROM items")
        assert recovered.ok and recovered.rows == [{"hi": 999}]
        assert ex._local.con is not None and ex._local.con is not con_after


def test_duckdb_reused_connection_keeps_sandbox_locked_down(tmp_path):
    pytest.importorskip("duckdb")
    db_path = _seed_duckdb(tmp_path)
    secret = tmp_path / "secret.csv"
    secret.write_text("k,v\n1,SECRET_TOKEN_XYZ\n", encoding="utf-8")

    with DuckDBExecutor(str(db_path)) as ex:
        assert ex.execute("SELECT COUNT(*) FROM items").ok
        for blocked in (
            "SET threads = 1",
            "SET enable_external_access = true",
            "SELECT * FROM duckdb_secrets()",
            f"SELECT * FROM read_csv('{secret}')",
        ):
            res = ex.execute(blocked)
            assert not res.ok, f"expected refusal for: {blocked}"
            assert "SECRET_TOKEN_XYZ" not in (res.error or "")

        # Verify engine-level lock on the reused thread-local cursor directly
        reused = ex._local.con
        for raw_blocked in (
            "SET threads = 1",
            "SET lock_configuration = false",
            f"SELECT * FROM read_csv('{secret}')",
        ):
            with pytest.raises(Exception) as exc_info:
                reused.execute(raw_blocked)
            assert "SECRET_TOKEN_XYZ" not in str(exc_info.value)


def test_duckdb_400_query_benchmark_fast_at_w1_and_w4(tmp_path):
    pytest.importorskip("duckdb")
    db_path = _seed_duckdb(tmp_path)
    queries = [
        f"SELECT grp, COUNT(*), SUM(val) FROM items WHERE grp = {i % 10} GROUP BY grp"
        for i in range(400)
    ]

    timings: dict[int, float] = {}
    for workers in (1, 4):
        with DuckDBExecutor(str(db_path)) as ex:
            t0 = time.perf_counter()
            if workers == 1:
                results = [ex.execute(q) for q in queries]
            else:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    results = list(pool.map(ex.execute, queries))
            elapsed = time.perf_counter() - t0
            assert all(r.ok for r in results), [r.error for r in results if not r.ok][:3]
            assert len(ex._thread_conns) <= workers
            timings[workers] = elapsed

    # With thread-local connection reuse, 400 queries finish well under 2s at both w=1 and w=4
    assert timings[1] < 2.0, f"DuckDB workers=1 too slow: {timings[1]:.3f}s"
    assert timings[4] < 2.0, f"DuckDB workers=4 too slow: {timings[4]:.3f}s"


def test_duckdb_concurrent_multi_executor_same_file_and_timeout_stress(tmp_path):
    """8 threads concurrently open fresh DuckDBExecutor instances on the same
    file behind a barrier, run queries, trigger timeout eviction, verify
    engine-level lockdown, and close/reopen without PermissionException,
    InvalidInputException, or RuntimeError."""
    pytest.importorskip("duckdb")
    from context_lift.executor import _DUCKDB_PATH_LOCKS, _DUCKDB_SANDBOXED_FILES

    db_path = _seed_duckdb(tmp_path, name="concurrent_race.duckdb")
    secret = tmp_path / "race_secret.csv"
    secret.write_text("k,v\n1,RACE_SECRET_999\n", encoding="utf-8")
    resolved = str(db_path.resolve())

    errors: list[str] = []
    err_lock = threading.Lock()
    n_threads = 8

    for trial in range(5):
        barrier = threading.Barrier(n_threads)
        executors: list[DuckDBExecutor | None] = [None] * n_threads

        def worker(idx: int) -> None:
            try:
                barrier.wait()
                ex = DuckDBExecutor(str(db_path), timeout_seconds=0.12)
                executors[idx] = ex

                res = ex.execute("SELECT COUNT(*) AS n FROM items")
                if not res.ok or res.rows != [{"n": 1000}]:
                    with err_lock:
                        errors.append(
                            f"trial={trial} t={idx} count failed: {res.error!r} {res.rows!r}"
                        )
                    return

                # Verify sandbox stays locked down on every thread's live cursor.
                live_cur = ex._local.con
                assert live_cur is not None
                for blocked in (
                    "SET threads = 1",
                    "SET lock_configuration = false",
                    f"SELECT * FROM read_csv('{secret}')",
                ):
                    try:
                        live_cur.execute(blocked)
                    except Exception as blocked_exc:
                        if "RACE_SECRET_999" in str(blocked_exc):
                            with err_lock:
                                errors.append(f"trial={trial} t={idx} secret leaked: {blocked_exc}")
                    else:
                        with err_lock:
                            errors.append(f"trial={trial} t={idx} raw cursor allowed: {blocked}")

                for exec_blocked in (
                    "SET threads = 1",
                    "SELECT * FROM duckdb_secrets()",
                    f"SELECT * FROM read_csv('{secret}')",
                ):
                    bres = ex.execute(exec_blocked)
                    if bres.ok or "RACE_SECRET_999" in (bres.error or ""):
                        with err_lock:
                            errors.append(
                                f"trial={trial} t={idx} execute allowed {exec_blocked}: {bres}"
                            )

                # Trigger concurrent timeout eviction and recovery on half the threads.
                if (trial + idx) % 2 == 0:
                    slow = ex.execute(
                        "SELECT COUNT(*) FROM range(50000000) a CROSS JOIN range(200) b"
                    )
                    if slow.ok or not (slow.error or "").startswith("timeout:"):
                        with err_lock:
                            errors.append(
                                f"trial={trial} t={idx} expected timeout, got: {slow.error!r}"
                            )
                    recovered = ex.execute("SELECT SUM(grp) AS s FROM items")
                    if not recovered.ok or recovered.rows != [{"s": 4500}]:
                        with err_lock:
                            errors.append(
                                f"trial={trial} t={idx} recovery failed: "
                                f"{recovered.error!r} {recovered.rows!r}"
                            )

                # Close half the executors concurrently while peers are still active.
                if idx % 2 == 1:
                    ex.close()
                    executors[idx] = None
            except Exception as exc:
                with err_lock:
                    errors.append(f"trial={trial} t={idx} exception {type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        for ex in executors:
            if ex is not None:
                ex.close()

    assert errors == [], "\n".join(errors[:10])
    assert all(k[0] != resolved for k in _DUCKDB_SANDBOXED_FILES)
    assert resolved not in _DUCKDB_PATH_LOCKS

    # Re-opening fresh after full teardown works and keeps the sandbox active.
    with DuckDBExecutor(str(db_path)) as reopened:
        ok = reopened.execute("SELECT MAX(id) AS hi FROM items")
        assert ok.ok and ok.rows == [{"hi": 999}]
        assert not reopened.execute(f"SELECT * FROM read_csv('{secret}')").ok
    assert all(k[0] != resolved for k in _DUCKDB_SANDBOXED_FILES)
    assert resolved not in _DUCKDB_PATH_LOCKS


def test_duckdb_concurrent_sandbox_fails_closed_for_unregistered_key(tmp_path):
    """A brand-new key not registered in _DUCKDB_SANDBOXED_FILES must fail closed
    when DuckDB's shared DatabaseInstance is already locked."""
    duckdb = pytest.importorskip("duckdb")
    db_path = _seed_duckdb(tmp_path, name="unregistered_failclosed.duckdb")

    # Case 1: different memory_limit on same file is a distinct unregistered key.
    with DuckDBExecutor(str(db_path), memory_limit="2GB") as ex1:
        assert ex1.execute("SELECT COUNT(*) AS n FROM items").ok
        with DuckDBExecutor(str(db_path), memory_limit="1GB") as ex2:
            with pytest.raises(RuntimeError, match="fail-closed"):
                ex2._connect()
            res = ex2.execute("SELECT COUNT(*) AS n FROM items")
            assert not res.ok and "fail-closed" in (res.error or "").lower()

    # Case 2: external caller locked configuration without registering via DuckDBExecutor.
    ext = duckdb.connect(str(db_path), read_only=True)
    try:
        ext.execute("SET lock_configuration = true")
        with DuckDBExecutor(str(db_path)) as ex3:
            with pytest.raises(RuntimeError, match="fail-closed"):
                ex3._connect()
            res = ex3.execute("SELECT COUNT(*) AS n FROM items")
            assert not res.ok and "fail-closed" in (res.error or "").lower()
    finally:
        ext.close()


# ---------------------------------------------------------------------------
# 2. CLI ergonomics: --version/-V, generate --checkpoint, attribute --without,
#    round non-ca-api model label, and interactive PTY confirm_paid budget=None
# ---------------------------------------------------------------------------

def test_cli_version_flag_long_and_short(capsys, monkeypatch):
    import importlib.metadata

    try:
        expected_installed = importlib.metadata.version("contextlift")
    except importlib.metadata.PackageNotFoundError:
        expected_installed = PKG_VERSION

    for flag in ("--version", "-V"):
        with pytest.raises(SystemExit) as exc:
            cli.main([flag])
        assert exc.value.code == 0
        out = capsys.readouterr().out.strip()
        assert out == f"contextlift {expected_installed}"

    # Verify fallback to context_lift.__version__ when package metadata is absent
    def _missing(_name: str) -> str:
        raise importlib.metadata.PackageNotFoundError("contextlift")

    monkeypatch.setattr(importlib.metadata, "version", _missing)
    for flag in ("--version", "-V"):
        with pytest.raises(SystemExit) as exc:
            cli.main([flag])
        assert exc.value.code == 0
        out = capsys.readouterr().out.strip()
        assert out == f"contextlift {PKG_VERSION}"


def test_cli_generate_checkpoint_resumes_without_re_calling_backend(tmp_path, monkeypatch, capsys):
    questions = tmp_path / "questions.csv"
    with questions.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["id", "question", "gold_sql"])
        writer.writerow(["q1", "count rows", "SELECT 1"])
        writer.writerow(["q2", "sum rows", "SELECT 2"])
        writer.writerow(["q3", "max rows", "SELECT 3"])

    schema = tmp_path / "schema.txt"
    schema.write_text("CREATE TABLE t (id INT);\n", encoding="utf-8")
    ckpt = tmp_path / "gen_ckpt.jsonl"
    out_csv = tmp_path / "preds.csv"

    # Pre-seed q1 in the checkpoint so only q2 and q3 should hit the backend
    ckpt.write_text(
        json.dumps({"id": "q1", "rep": 1, "pred_sql": "SELECT 111", "table": "", "note": ""}) + "\n",
        encoding="utf-8",
    )

    calls: list[str] = []

    class RecordingEchoBackend:
        structured = False
        prices = None
        budget_usd = None
        usage = {
            "calls": 0,
            "prompt_tokens": 0,
            "output_tokens": 0,
            "thought_tokens": 0,
            "stopped_at_budget": False,
        }

        def count_tokens(self, prompt: str) -> int:
            return len(prompt) // 4

        def __call__(self, prompt: str) -> str:
            calls.append(prompt)
            self.usage["calls"] += 1
            return "SELECT 222"

    rec = RecordingEchoBackend()
    monkeypatch.setattr("context_lift.backends.echo_backend", lambda _resp: rec)

    rc = cli.main([
        "generate",
        "--questions", str(questions),
        "--schema", str(schema),
        "--backend", "echo",
        "--workers", "1",
        "--checkpoint", str(ckpt),
        "--out", str(out_csv),
    ])
    capsys.readouterr()
    assert rc == 0
    assert len(calls) == 2, f"q1 should have resumed from checkpoint, got {len(calls)} calls"

    rows = list(csv.DictReader(out_csv.open(encoding="utf-8")))
    by_id = {r["id"]: r["pred_sql"] for r in rows}
    assert by_id == {"q1": "SELECT 111", "q2": "SELECT 222", "q3": "SELECT 222"}

    # Re-running against the completed checkpoint makes zero backend calls
    calls.clear()
    out_csv2 = tmp_path / "preds2.csv"
    rc2 = cli.main([
        "generate",
        "--questions", str(questions),
        "--schema", str(schema),
        "--backend", "echo",
        "--workers", "1",
        "--checkpoint", str(ckpt),
        "--out", str(out_csv2),
    ])
    capsys.readouterr()
    assert rc2 == 0
    assert calls == []


def test_cli_attribute_disambiguates_without_and_without_report():
    parser = cli._build_parser()
    args = parser.parse_args([
        "attribute",
        "--without", "base.csv",
        "--with", "ctx.csv",
        "--without-report", "base.json",
        "--with-report", "ctx.json",
        "--context", "rules.md",
    ])
    assert args.without_context == ["base.csv"]
    assert args.with_context == ["ctx.csv"]
    assert args.without_report == ["base.json"]
    assert args.with_report == ["ctx.json"]

    # Full long flags continue to parse identically
    args_long = parser.parse_args([
        "attribute",
        "--without-context", "b1.csv", "b2.csv",
        "--with-context", "c1.csv", "c2.csv",
        "--without-report", "b1.json", "b2.json",
        "--with-report", "c1.json", "c2.json",
        "--context", "rules.md",
    ])
    assert args_long.without_context == ["b1.csv", "b2.csv"]
    assert args_long.with_context == ["c1.csv", "c2.csv"]


def test_round_offline_csv_does_not_stamp_latest_ga_model(tmp_path, capsys):
    demo_dir = tmp_path / "demo_ws"
    ws = tmp_path / "workspace"
    printed: list[str] = []
    assert demo.run(printed.append, workdir=demo_dir) == 0

    commands = [
        shlex.split(line.strip())[1:]
        for line in printed
        if line.strip().startswith("contextlift ")
        and not line.strip().startswith("contextlift demo")
    ]
    round_cmd = commands[1]
    round_out = tmp_path / "round.json"

    capsys.readouterr()
    rc = cli.main(["--workspace", str(ws)] + round_cmd + ["--out", str(round_out)])
    capsys.readouterr()
    assert rc == 0

    payload = json.loads(round_out.read_text(encoding="utf-8"))
    assert payload["round"]["model_alias"] == "custom / offline predictions"
    assert payload["round"]["model_alias"] != "LATEST_GA_MODEL"

    gen_manifests = [
        json.loads(p.read_text(encoding="utf-8"))
        for p in sorted((ws / "runs").glob("*-generate/manifest.json"))
    ]
    assert gen_manifests, "expected recorded generate manifests from round --workspace"
    for manifest in gen_manifests:
        assert manifest["options"]["model"] == "custom / offline predictions"
        assert manifest["options"]["model"] != "LATEST_GA_MODEL"

    # Explicit --model override is still honored
    parser = cli._build_parser()
    args_ca = parser.parse_args(["round", "--golds", "g.csv"])
    assert args_ca.model is None
    from context_lift.commands.eval_cmds import _round_model_label
    assert _round_model_label(args_ca) == "LATEST_GA_MODEL"

    args_explicit = parser.parse_args([
        "round", "--golds", "g.csv",
        "--predictions-control", "a.csv", "--predictions-treatment", "b.csv",
        "--model", "claude-sonnet-4",
    ])
    assert _round_model_label(args_explicit) == "claude-sonnet-4"


def test_confirm_paid_budget_none_shows_warning_in_prompt_and_preserves_non_tty_refusal():
    prompts: list[str] = []
    out = io.StringIO()

    def fake_tty(prompt: str) -> str:
        prompts.append(prompt)
        return RUN_WORD

    decision = confirm_paid(
        "100 calls, ~$0.42",
        budget=None,
        yes=False,
        estimated_usd=0.42,
        ask=fake_tty,
        out=out,
    )
    assert decision.allowed is True
    assert decision.budget is None
    assert prompts and "WARNING: no --budget ceiling is set" in prompts[0]
    assert "$0.4200" in prompts[0]
    assert "without a budget cap" in prompts[0]
    assert "WARNING: no --budget ceiling is set" in out.getvalue()

    # Non-TTY still refuses cleanly with the exact expected message
    refused = confirm_paid("100 calls", budget=None, yes=False, ask=lambda _p: "")
    assert refused.allowed is False
    assert "no controlling terminal" in refused.reason


@pytest.mark.skipif(os.name == "nt", reason="POSIX PTY test")
def test_confirm_paid_real_pty_budget_none_prints_warning_notice():
    child_code = (
        "import fcntl, json, sys, termios\n"
        "fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
        f"sys.path.insert(0, {str(SRC_DIR)!r})\n"
        "from context_lift.confirm import confirm_paid\n"
        "d = confirm_paid('cost $0.50', budget=None, estimated_usd=0.50)\n"
        "print('RESULT:' + json.dumps(d.manifest_entry()))\n"
    )
    env = dict(os.environ)
    env.pop(APPROVAL_TOKEN_ENV, None)
    env.pop(APPROVAL_SECRET_ENV, None)
    env.pop(APPROVAL_EXPECTED_ENV, None)

    master_fd, slave_fd = pty.openpty()
    try:
        proc = subprocess.Popen(
            [sys.executable, "-c", child_code],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            start_new_session=True,
            env=env,
            close_fds=True,
        )
        os.close(slave_fd)
        slave_fd = -1

        captured = bytearray()
        sent = False
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            rlist, _, _ = select.select([master_fd], [], [], 0.1)
            if rlist:
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                captured.extend(chunk)
                if not sent and b"type RUN" in captured:
                    os.write(master_fd, b"RUN\n")
                    sent = True
            elif proc.poll() is not None:
                break
        proc.wait(timeout=5)
        text = captured.decode("utf-8", errors="replace")
        assert proc.returncode == 0, text
        assert "WARNING: no --budget ceiling is set" in text
        assert "$0.5000" in text
        marker_line = [ln for ln in text.splitlines() if ln.startswith("RESULT:")][-1]
        entry = json.loads(marker_line.removeprefix("RESULT:"))
        assert entry["allowed"] is True
        assert entry["approval"] == "tty"
        assert "budget_usd" not in entry
    finally:
        if slave_fd >= 0:
            os.close(slave_fd)
        os.close(master_fd)


# ---------------------------------------------------------------------------
# 3. Gate positional-row support and Comparator exact int/Decimal equality
# ---------------------------------------------------------------------------

def test_gate_is_degenerate_and_text_aggregates_handle_positional_rows():
    # Positional tuples, positional lists, and positional-only ExecResults
    assert _is_degenerate([(None,)]) is True
    assert _is_degenerate([[0]]) is True
    assert _is_degenerate([(Decimal("0.00"),)]) is True
    assert _is_degenerate([(42,)]) is False
    assert _is_degenerate([(0, 0)]) is False
    assert _is_degenerate(
        ExecResult(rows=[], columns=("v",), positional_rows=((None,),))
    ) is True
    # Duplicate column name `SELECT 0 AS a, 0 AS a` is 2 columns, never degenerate
    assert _is_degenerate(
        ExecResult(rows=[{"a": 0}], columns=("a", "a"), positional_rows=((0, 0),))
    ) is False

    class PositionalSQLiteStub:
        kind = "sqlite"

        def execute(self, sql: str) -> ExecResult:
            if "typeof(" in sql:
                return ExecResult(
                    rows=[],
                    columns=("not_numeric", "total"),
                    positional_rows=((8, 10),),
                )
            return ExecResult(
                rows=[],
                columns=("s",),
                positional_rows=((0,),),
            )

    stub = PositionalSQLiteStub()
    assert _text_aggregates("SELECT SUM(name) FROM items", stub) == ["name"]
    finding = gate_one("g_pos", "SELECT SUM(name) FROM items", stub)
    assert DEGENERATE in finding.defects
    assert TEXT_AGGREGATE in finding.defects


def test_compare_rejects_distinct_ids_and_decimal_cents_while_allowing_float_drift():
    no_order = "SELECT v FROM t"

    # Distinct large integer IDs never falsely match
    assert compare([{"id": 100_000}], [{"id": 100_001}], no_order) == "MISMATCH"
    assert compare([{"id": 1_000_001}], [{"id": 1_000_002}], no_order) == "MISMATCH"

    # Exact Decimal currency cents never falsely match under default rel_tol=1e-5
    assert compare(
        [{"amt": Decimal("100000.01")}],
        [{"amt": Decimal("100000.02")}],
        no_order,
    ) == "MISMATCH"
    assert compare(
        [{"amt": Decimal("250000.01")}],
        [{"amt": Decimal("250000.02")}],
        no_order,
    ) == "MISMATCH"
    assert compare(
        [{"amt": Decimal("250000.00")}],
        [{"amt": Decimal("250000.01")}],
        no_order,
    ) == "MISMATCH"
    assert compare(
        [{"amt": Decimal("250000.01")}],
        [{"amt": Decimal("250000.0100")}],
        no_order,
    ) == "MATCH"

    # Benign IEEE-754 float drift and cross-type exact equality still match
    assert compare([{"v": 0.1 + 0.2}], [{"v": 0.3}], no_order) == "MATCH"
    assert compare([{"v": 0.1 + 0.2}], [{"v": Decimal("0.30")}], no_order) == "MATCH"
    assert compare([{"v": Decimal("1.00")}], [{"v": 1}], no_order) == "MATCH"
    assert compare([{"v": Decimal("1.00")}], [{"v": 1.0}], no_order) == "MATCH"
    assert compare([{"v": 3.3333499}], [{"v": 3.3333501}], no_order) == "MATCH"

    # Deterministic ORDER BY ... LIMIT tie behavior across repeated calls
    sql = "SELECT name, amount FROM ledger ORDER BY amount DESC LIMIT 3"
    gold_tied = [
        ("alice", Decimal("250000.05")),
        ("bob", Decimal("250000.01")),
        ("carol", Decimal("250000.01")),
    ]
    pred_tied_swap = [
        ("alice", Decimal("250000.05")),
        ("carol", Decimal("250000.01")),
        ("bob", Decimal("250000.01")),
    ]
    gold_distinct_cents = [
        ("alice", Decimal("250000.05")),
        ("bob", Decimal("250000.02")),
        ("carol", Decimal("250000.01")),
    ]
    pred_swapped_cents = [
        ("alice", Decimal("250000.05")),
        ("carol", Decimal("250000.01")),
        ("bob", Decimal("250000.02")),
    ]
    for _ in range(10):
        assert compare(gold_tied, pred_tied_swap, sql) == "MATCH"
        assert compare(gold_distinct_cents, pred_swapped_cents, sql) == "MISMATCH"


# ---------------------------------------------------------------------------
# 4. Structural CTE and IN (...) leakage recall with 0/3 prefix FPs
# ---------------------------------------------------------------------------

def test_leakage_catches_single_use_cte_wrappers_and_single_value_in_lists():
    pairs = [
        (
            "cte_passthrough",
            "SELECT a, b FROM orders WHERE status = 'Complete'",
            "WITH c AS (SELECT a, b FROM orders WHERE status = 'Shipped') SELECT a, b FROM c",
        ),
        (
            "cte_select_star",
            "SELECT a, b FROM orders WHERE status = 'Complete'",
            "WITH c AS (SELECT a, b FROM orders WHERE status = 'Pending') SELECT * FROM c",
        ),
        (
            "cte_filter_then_agg",
            "SELECT region, SUM(amount) FROM sales WHERE year = 2025 GROUP BY region",
            "WITH base AS (SELECT region, amount FROM sales WHERE year = 2024) "
            "SELECT region, SUM(amount) FROM base GROUP BY region",
        ),
        (
            "cte_agg_then_order_limit",
            "SELECT region, SUM(amount) FROM sales WHERE year = 2025 "
            "GROUP BY region ORDER BY SUM(amount) DESC LIMIT 5",
            "WITH agg AS (SELECT region, SUM(amount) AS rev FROM sales WHERE year = 2023 GROUP BY region) "
            "SELECT region, rev FROM agg ORDER BY rev DESC LIMIT 10",
        ),
        (
            "cte_chained_two_step",
            "SELECT region, SUM(amount) FROM sales WHERE year = 2025 GROUP BY region ORDER BY region",
            "WITH s1 AS (SELECT region, amount FROM sales WHERE year = 2022), "
            "s2 AS (SELECT region, SUM(amount) AS total FROM s1 GROUP BY region) "
            "SELECT region, total FROM s2 ORDER BY region ASC",
        ),
        (
            "single_value_in_eq",
            "SELECT id, amount FROM orders WHERE status = 'Complete'",
            "SELECT id, amount FROM orders WHERE status IN ('Shipped')",
        ),
        (
            "single_value_not_in_neq",
            "SELECT id, amount FROM orders WHERE status <> 'Cancelled'",
            "SELECT id, amount FROM orders WHERE status NOT IN ('Returned')",
        ),
        (
            "single_value_in_numeric",
            "SELECT id FROM orders WHERE year = 2025",
            "SELECT id FROM orders WHERE year IN (2024)",
        ),
        (
            "combined_cte_and_single_in",
            "SELECT a, b FROM orders WHERE status = 'Complete'",
            "WITH c AS (SELECT o.a, o.b FROM retail.orders AS o WHERE o.status IN ('Shipped')) "
            "SELECT c.a, c.b FROM c",
        ),
    ]

    for name, gold_sql, leaked_sql in pairs:
        assert normalize_sql(gold_sql) == normalize_sql(leaked_sql), (
            f"{name}: {normalize_sql(gold_sql)!r} != {normalize_sql(leaked_sql)!r}"
        )
        rep = check_leakage([(name, "short", gold_sql)], f"```sql\n{leaked_sql}\n```")
        assert not rep.clean and rep.leaked_ids == {name}, f"missed {name}"


def test_leakage_preserves_zero_prefix_false_positives():
    prefix_cases = [
        ("orders_vs_archive", "SELECT id FROM orders", "SELECT id FROM orders_archive"),
        ("user_id_vs_legacy", "SELECT user_id FROM users", "SELECT user_id_legacy FROM users"),
        ("sales_vs_forecast", "SELECT amount FROM sales", "SELECT amount FROM sales_forecast"),
    ]
    fps = 0
    for name, gold_sql, other_sql in prefix_cases:
        rep_fenced = check_leakage([(name, "short", gold_sql)], f"```sql\n{other_sql}\n```")
        rep_inline = check_leakage([(name, "short", gold_sql)], f"Use {other_sql} for reporting.")
        if not rep_fenced.clean or not rep_inline.clean:
            fps += 1
    assert fps == 0


def test_leakage_flattens_single_use_cte_joins_and_preserves_thelook_shapes():
    join_pairs = [
        (
            "cte_inner_join",
            "SELECT o.id, u.name, o.amount FROM orders o JOIN users u ON o.user_id = u.id "
            "WHERE o.status = 'Complete' AND u.country = 'US'",
            "WITH cte AS (SELECT id, user_id, amount FROM orders WHERE status = 'Shipped') "
            "SELECT cte.id, u.name, cte.amount FROM cte INNER JOIN users u ON cte.user_id = u.id "
            "WHERE u.country = 'CA'",
        ),
        (
            "cte_right_side_join",
            "SELECT u.name, SUM(o.amount) FROM users u JOIN orders o ON u.id = o.user_id "
            "WHERE o.status = 'Complete' GROUP BY u.name",
            "WITH cte AS (SELECT user_id, amount FROM orders WHERE status = 'Pending') "
            "SELECT u.name, SUM(cte.amount) FROM users u JOIN cte ON u.id = cte.user_id "
            "GROUP BY u.name",
        ),
        (
            "cte_left_join_preserved",
            "SELECT o.id, u.name FROM orders o LEFT JOIN users u ON o.user_id = u.id "
            "WHERE o.status = 'Complete'",
            "WITH cte AS (SELECT id, user_id FROM orders WHERE status = 'Shipped') "
            "SELECT cte.id, u.name FROM cte LEFT JOIN users u ON cte.user_id = u.id",
        ),
        (
            "cte_left_join_nullable_on_merge",
            "SELECT u.id, COUNT(o.id) FROM users u "
            "LEFT JOIN orders o ON u.id = o.user_id AND o.status = 'Complete' GROUP BY u.id",
            "WITH cte AS (SELECT id, user_id FROM orders WHERE status = 'Shipped') "
            "SELECT u.id, COUNT(cte.id) FROM users u LEFT JOIN cte ON u.id = cte.user_id "
            "GROUP BY u.id",
        ),
        (
            "cte_comma_join",
            "SELECT o.id, u.name FROM orders o, users u "
            "WHERE o.user_id = u.id AND o.status = 'Complete'",
            "WITH cte AS (SELECT id, user_id FROM orders WHERE status = 'Shipped') "
            "SELECT cte.id, u.name FROM cte, users u WHERE cte.user_id = u.id",
        ),
        (
            "two_ctes_joined",
            "SELECT o.id, u.name FROM orders o JOIN users u ON o.user_id = u.id "
            "WHERE o.status = 'Complete' AND u.active = 1",
            "WITH c1 AS (SELECT id, user_id FROM orders WHERE status = 'Shipped'), "
            "c2 AS (SELECT id, name FROM users WHERE active = 0) "
            "SELECT c1.id, c2.name FROM c1 JOIN c2 ON c1.user_id = c2.id",
        ),
        (
            "aggregated_cte_join_vs_derived_subquery",
            "SELECT u.name, sub.total FROM users u "
            "JOIN (SELECT user_id, SUM(amount) AS total FROM orders GROUP BY user_id) sub "
            "ON u.id = sub.user_id",
            "WITH agg AS (SELECT user_id, SUM(amount) AS rev FROM orders GROUP BY user_id) "
            "SELECT u.name, a.rev FROM users u JOIN agg a ON u.id = a.user_id",
        ),
    ]
    for name, gold_sql, cte_sql in join_pairs:
        assert normalize_sql(gold_sql) == normalize_sql(cte_sql), (
            f"{name}: {normalize_sql(gold_sql)!r} != {normalize_sql(cte_sql)!r}"
        )
        rep = check_leakage([(name, "short", gold_sql)], f"```sql\n{cte_sql}\n```")
        assert not rep.clean and rep.leaked_ids == {name}, f"missed {name}"

    # Semantics-altering variants must NOT falsely collapse into matches.
    assert normalize_sql(
        "SELECT u.id, COUNT(o.id) FROM users u LEFT JOIN orders o ON u.id = o.user_id "
        "WHERE o.status = 'Complete' GROUP BY u.id"
    ) != normalize_sql(
        "WITH cte AS (SELECT id, user_id FROM orders WHERE status = 'Complete') "
        "SELECT u.id, COUNT(cte.id) FROM users u LEFT JOIN cte ON u.id = cte.user_id GROUP BY u.id"
    )
    assert normalize_sql(
        "SELECT o.id, u.name FROM orders o JOIN users u ON o.user_id = u.id"
    ) != normalize_sql(
        "WITH cte AS (SELECT id, user_id FROM orders) "
        "SELECT cte.id, u.name FROM cte LEFT JOIN users u ON cte.user_id = u.id"
    )

    # All 104 thelook golds must preserve 104/104 unique normalized shapes.
    thelook_csv = REPO_ROOT / "examples" / "thelook" / "golds.csv"
    rows = list(csv.DictReader(thelook_csv.open(encoding="utf-8")))
    shapes = {normalize_sql(r["gold_sql"]) for r in rows}
    assert len(rows) == 104
    assert len(shapes) == 104


# ---------------------------------------------------------------------------
# 5. Release automation workflow and docs/CASE_STUDY.md hygiene
# ---------------------------------------------------------------------------

def test_release_workflow_creates_github_release_with_contents_write():
    wf_path = REPO_ROOT / ".github" / "workflows" / "release.yml"
    raw = wf_path.read_text(encoding="utf-8")
    data = yaml.safe_load(raw)
    assert isinstance(data, dict)

    release_job = data["jobs"]["release"]
    perms = release_job["permissions"]
    assert perms.get("id-token") == "write"
    assert perms.get("contents") == "write"

    steps = release_job["steps"]
    pypi_idx = next(i for i, s in enumerate(steps) if "pypi" in str(s.get("name", "")).lower())
    gh_steps = [
        (i, s)
        for i, s in enumerate(steps)
        if "gh release create" in str(s.get("run", ""))
    ]
    assert gh_steps, "missing GitHub Release creation step"
    gh_idx, gh_step = gh_steps[0]
    assert gh_idx > pypi_idx, "GitHub Release step must run after PyPI publish"
    assert "refs/tags/v" in str(gh_step.get("if", ""))
    assert "${{ github.token }}" in str((gh_step.get("env") or {}).get("GH_TOKEN", ""))
    assert "--generate-notes" in str(gh_step.get("run", ""))
    assert "\u2014" not in raw and "\u2013" not in raw


def test_case_study_no_longer_claims_quickstart_was_deleted():
    case_study = (REPO_ROOT / "docs" / "research" / "CASE_STUDY.md").read_text(encoding="utf-8")
    assert (REPO_ROOT / "docs" / "quickstart.md").is_file()
    assert "when that file was deleted" not in case_study
    assert "QUICKSTART.md" in case_study
