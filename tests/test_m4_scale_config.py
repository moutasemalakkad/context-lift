# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Milestone 4 tests: atomic I/O, flock concurrency, lazy estimate, JSONL checkpoints,
declarative project config, and packaged utility tools.

Covers defects: F-07, F-08, F-10, F-12, SA-03, SA-12, SA-13.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import pathlib
import stat
import subprocess
import sys
import time
import tracemalloc

import pytest

from context_lift.config import (
    apply_config_defaults,
    find_project_config,
    load_project_config,
)
from context_lift.generate import estimate_run, generate_predictions, write_predictions
from context_lift.io_atomic import (
    FileLock,
    JsonlCheckpoint,
    atomic_write_json,
    atomic_write_text,
    locked_json_update,
)
from context_lift.packaged_tools import (
    PACKAGED_TOOLS,
    doc_coverage_main,
    estate_shape_main,
    resolvable_lift_main,
    spec_schema_rows_for,
)
from context_lift.push import (
    PushAlreadyRunning,
    PushLock,
    PushResult,
    release_push_lock,
    take_push_lock,
    write_manifest,
)

REPO = pathlib.Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# F-08: Atomic writes and locked_json_update under multi-thread & multi-process contention
# ---------------------------------------------------------------------------

def test_atomic_write_text_and_json_enforce_mode_and_clean_up_on_error(tmp_path):
    target = tmp_path / "nested" / "secret.json"
    atomic_write_json(target, {"ok": True}, mode=0o600)
    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True}
    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600

    # Verify failed replace cleans up temp files
    dir_target = tmp_path / "as_dir"
    dir_target.mkdir()
    with pytest.raises(OSError):
        atomic_write_text(dir_target, "cannot overwrite directory")
    leftovers = [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_locked_json_update_has_zero_lost_updates_across_threads(tmp_path):
    target = tmp_path / "shared_index.json"
    n_threads = 8
    per_thread = 25

    def worker(tid: int) -> None:
        for step in range(per_thread):
            def bump(data: dict) -> dict:
                data["count"] = data.get("count", 0) + 1
                data.setdefault("items", []).append(f"{tid}-{step}")
                return data
            locked_json_update(target, bump)

    with concurrent.futures.ThreadPoolExecutor(max_workers=n_threads) as pool:
        futs = [pool.submit(worker, i) for i in range(n_threads)]
        for fut in futs:
            fut.result()

    final = json.loads(target.read_text(encoding="utf-8"))
    assert final["count"] == n_threads * per_thread
    assert len(final["items"]) == n_threads * per_thread
    assert len(set(final["items"])) == n_threads * per_thread


def test_locked_json_update_has_zero_lost_updates_across_processes(tmp_path):
    target = tmp_path / "mp_index.json"
    n_procs = 8
    per_proc = 15
    worker_code = (
        "import sys\n"
        "from context_lift.io_atomic import locked_json_update\n"
        "path, wid, iters = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])\n"
        "for step in range(iters):\n"
        "    def bump(d):\n"
        "        d['count'] = d.get('count', 0) + 1\n"
        "        d.setdefault('entries', []).append(f'{wid}:{step}')\n"
        "        return d\n"
        "    locked_json_update(path, bump)\n"
    )
    env = {**os.environ, "PYTHONPATH": str(REPO / "src")}
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", worker_code, str(target), str(wid), str(per_proc)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for wid in range(n_procs)
    ]
    for proc in procs:
        out, err = proc.communicate(timeout=30)
        assert proc.returncode == 0, f"worker failed: {out}\n{err}"

    final = json.loads(target.read_text(encoding="utf-8"))
    assert final["count"] == n_procs * per_proc
    assert len(final["entries"]) == n_procs * per_proc
    assert len(set(final["entries"])) == n_procs * per_proc


# ---------------------------------------------------------------------------
# F-07, SA-13: flock-backed push lock (zero TOCTOU dual-lock, zero PID-1 wedge)
# ---------------------------------------------------------------------------

def test_push_lock_prevents_concurrent_dual_acquisition_across_processes(tmp_path):
    lock_path = tmp_path / "catalog-push.lock"
    barrier_file = tmp_path / "go"
    n_procs = 8

    worker_code = (
        "import os, pathlib, sys, time\n"
        "from context_lift.push import PushAlreadyRunning, PushLock\n"
        "lock_path, barrier = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])\n"
        "while not barrier.exists():\n"
        "    time.sleep(0.005)\n"
        "try:\n"
        "    with PushLock(lock_path, {'pid': os.getpid(), 'started_at': '2026-10-01T00:00:00'}):\n"
        "        print('WON')\n"
        "        sys.stdout.flush()\n"
        "        time.sleep(0.4)\n"
        "except PushAlreadyRunning:\n"
        "    print('BUSY')\n"
    )
    env = {**os.environ, "PYTHONPATH": str(REPO / "src")}
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", worker_code, str(lock_path), str(barrier_file)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(n_procs)
    ]
    time.sleep(0.15)
    barrier_file.write_text("go", encoding="utf-8")

    results = []
    for proc in procs:
        out, err = proc.communicate(timeout=30)
        assert proc.returncode == 0, f"lock worker crashed: {err}"
        results.append(out.strip())

    assert results.count("WON") == 1, f"expected 1 lock winner, got {results}"
    assert results.count("BUSY") == n_procs - 1, f"expected {n_procs - 1} busy, got {results}"


def test_push_lock_does_not_wedge_on_container_pid1_or_permission_error(tmp_path, monkeypatch):
    lock_path = tmp_path / "catalog-push.lock"
    # Simulate crashed container leaving pid=1 in the lock file
    lock_path.write_text(
        json.dumps({"pid": 1, "started_at": "2026-09-05T08:00:00"}),
        encoding="utf-8",
    )

    with PushLock(lock_path, {"pid": os.getpid(), "started_at": "2026-09-05T09:00:00"}) as pl:
        assert pl.note is not None and "replacing a stale lock" in pl.note
        assert json.loads(lock_path.read_text(encoding="utf-8"))["pid"] == os.getpid()

    # Clean exit allows immediate re-acquisition in the same process with no stale warning
    with PushLock(lock_path, {"pid": os.getpid(), "started_at": "2026-09-05T10:00:00"}) as pl2:
        assert pl2.note is None

    # Simulate cross-user PermissionError on a leftover unlocked PID file
    lock_path.write_text(
        json.dumps({"pid": 424242, "started_at": "2026-09-05T07:00:00"}),
        encoding="utf-8",
    )

    def raise_perm(_pid: int, _sig: int) -> None:
        raise PermissionError("operation not permitted")

    monkeypatch.setattr(os, "kill", raise_perm)
    note = take_push_lock(lock_path, {"pid": os.getpid(), "started_at": "2026-09-05T11:00:00"})
    try:
        assert note is not None and "replacing a stale lock" in note
    finally:
        release_push_lock(lock_path)


def test_file_lock_windows_msvcrt_translates_permission_error_and_uses_high_offset(tmp_path, monkeypatch):
    import context_lift.io_atomic as io_atomic

    calls: list[tuple[str, int, int]] = []

    class FakeMsvcrt:
        LK_NBLCK = 2
        LK_LOCK = 1
        LK_UNLCK = 0

        @staticmethod
        def locking(fd, mode, nbytes):
            calls.append(("locking", mode, nbytes))
            if mode == FakeMsvcrt.LK_NBLCK:
                raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(io_atomic, "fcntl", None)
    monkeypatch.setattr(io_atomic, "msvcrt", FakeMsvcrt)

    lock = io_atomic.FileLock(tmp_path / "win.lock", non_blocking=True)
    with pytest.raises(BlockingIOError):
        lock.acquire()
    assert calls == [("locking", FakeMsvcrt.LK_NBLCK, 1)]
    assert not lock.acquired

    # Blocking acquire + release locks and unlocks at the high sentinel offset
    calls.clear()
    lock2 = io_atomic.FileLock(tmp_path / "win2.lock", non_blocking=False)
    lock2.acquire()
    assert lock2.acquired
    lock2.release()
    assert calls == [("locking", FakeMsvcrt.LK_LOCK, 1), ("locking", FakeMsvcrt.LK_UNLCK, 1)]


def test_write_manifest_writes_atomically(tmp_path):
    manifest = tmp_path / "sub" / "push.json"
    result = PushResult(entries=[{"kind": "page", "key": "d.t", "status": "verified"}],
                        counts={"written": 1, "verified": 1})
    write_manifest(result, manifest, {"project": "p"})
    loaded = json.loads(manifest.read_text(encoding="utf-8"))
    assert loaded["status"] == "complete"
    assert loaded["meta"] == {"project": "p"}
    assert [p for p in manifest.parent.iterdir() if p.name.endswith(".tmp")] == []


# ---------------------------------------------------------------------------
# F-10: JsonlCheckpoint crash recovery and legacy JSON compatibility
# ---------------------------------------------------------------------------

def test_jsonl_checkpoint_recovers_truncated_tail_and_appends_cleanly(tmp_path):
    path = tmp_path / "ckpt.jsonl"
    ckpt = JsonlCheckpoint(path)
    ckpt.append({"id": "q1", "pred_sql": "SELECT 1"})
    ckpt.append({"id": "q2", "pred_sql": "SELECT 2"})

    # Simulate crash mid-write leaving a truncated trailing line without newline
    with open(path, "ab") as handle:
        handle.write(b'{"id":"q3","pred_sql":"SELECT ')

    reader = JsonlCheckpoint(path)
    records = reader.read_records()
    assert [r["id"] for r in records] == ["q1", "q2"]
    assert reader.recovered_corrupt_lines == 1

    # Appending repairs the corrupt tail first and adds q3 cleanly
    reader.append({"id": "q3", "pred_sql": "SELECT 3"})
    final = JsonlCheckpoint(path).read_records()
    assert [r["id"] for r in final] == ["q1", "q2", "q3"]
    assert final[-1]["pred_sql"] == "SELECT 3"


def test_jsonl_checkpoint_reads_legacy_json_dict_and_list(tmp_path):
    # Legacy harness-style {"results": [...]} dict
    legacy_results = tmp_path / "legacy_results.json"
    legacy_results.write_text(
        json.dumps({"results": [{"id": "q1", "pred_sql": "SELECT 1"},
                                {"id": "q2", "pred_sql": "SELECT 2"}]}),
        encoding="utf-8",
    )
    recs = JsonlCheckpoint(legacy_results).read_records()
    assert [r["id"] for r in recs] == ["q1", "q2"]

    # Legacy id-keyed JSON dict {"q1": {"pred_sql": ...}}
    legacy_map = tmp_path / "legacy_map.json"
    legacy_map.write_text(
        json.dumps({"q1": {"pred_sql": "SELECT 10"}, "q2": {"pred_sql": "SELECT 20"}}, indent=2),
        encoding="utf-8",
    )
    recs2 = JsonlCheckpoint(legacy_map).read_records()
    assert {r["id"]: r["pred_sql"] for r in recs2} == {"q1": "SELECT 10", "q2": "SELECT 20"}


# ---------------------------------------------------------------------------
# F-12 & F-10: Lazy streaming estimate_run + checkpointed generate_predictions
# ---------------------------------------------------------------------------

def test_estimate_run_streams_lazily_under_25mb_peak_for_1000_large_prompts():
    big_context = "X" * 515_000  # 515 KB context; 1,000 copies would be >515 MB eagerly
    rows = [(f"q{i}", f"what is metric {i}?", f"SELECT {i}") for i in range(1000)]

    def fast_counter(prompt: str) -> int:
        return len(prompt) // 4

    tracemalloc.start()
    try:
        est = estimate_run(rows, "CREATE TABLE t(id INT)", fast_counter, context=big_context, workers=4)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert est["questions"] == 1000
    assert est["calls"] == 1000
    assert est["prompts_estimated"] == 0
    assert est["prompt_tokens"] > 1000 * (515_000 // 4)
    assert peak < 25 * 1024 * 1024, f"estimate_run peak memory was {peak / (1024 * 1024):.1f} MB (>= 25 MB)"


def test_generate_predictions_resumes_from_jsonl_checkpoint_without_re_calling_backend(tmp_path):
    ckpt = tmp_path / "gen.jsonl"
    rows = [
        ("q1", "first?", "SELECT 1"),
        ("q2", "second?", "SELECT 2"),
        ("q3", "third?", "SELECT 3"),
    ]
    calls: list[str] = []

    def partial_backend(prompt: str) -> str:
        calls.append(prompt)
        if "first?" in prompt:
            return "SELECT 1;"
        if "second?" in prompt:
            return "SELECT 2;"
        return "SELECT 3;"

    # Seed q1 and q2 + a truncated corrupt q3 tail as if interrupted mid-run
    c = JsonlCheckpoint(ckpt)
    c.append({"id": "q1", "rep": 1, "pred_sql": "SELECT 1;", "table": "d.t1", "note": ""})
    c.append({"id": "q2", "rep": 1, "pred_sql": "SELECT 2;", "table": "d.t2", "note": "ok"})
    with open(ckpt, "ab") as handle:
        handle.write(b'{"id":"q3","rep":1,"pred_sql":"TRUNCATED')

    routed: dict[str, str] = {}
    notes: dict[str, str] = {}
    out = generate_predictions(
        rows,
        "CREATE TABLE t(x INT)",
        partial_backend,
        rep=1,
        routed=routed,
        notes=notes,
        checkpoint=ckpt,
    )
    assert len(calls) == 1  # only q3 called backend
    assert "third?" in calls[0]
    assert [r[3] for r in out] == ["SELECT 1;", "SELECT 2;", "SELECT 3;"]
    assert routed == {"q1": "d.t1", "q2": "d.t2"}
    assert notes == {"q2": "ok"}

    # Different rep does not reuse rep 1 entries
    calls.clear()
    out_rep2 = generate_predictions(
        rows,
        "CREATE TABLE t(x INT)",
        partial_backend,
        rep=2,
        checkpoint=ckpt,
    )
    assert len(calls) == 3
    assert [r[3] for r in out_rep2] == ["SELECT 1;", "SELECT 2;", "SELECT 3;"]

    csv_path = write_predictions(out, tmp_path / "arms" / "base.csv", notes=notes)
    assert csv_path.is_file()
    assert csv_path.read_text(encoding="utf-8").splitlines()[0] == "id,question,gold_sql,pred_sql,note"


# ---------------------------------------------------------------------------
# SA-03: Declarative contextlift.yaml (PyYAML + pure-stdlib fallback + CLI precedence)
# ---------------------------------------------------------------------------

SAMPLE_YAML = """\
# Project config for contextlift
warehouse: duckdb://data/warehouse.duckdb
workspace: ./ws
spec: spec/
golds: golds.csv
curate: curate.csv
holdout: holdout.csv
datasets:
  - mart_sales
  - mart_finance
domains: [sales, finance]
budget: 12.5
reps: 3
timeout_seconds: 45
row_cap: 5000
on: keep-as-string
quoted_bool: "true"
quoted_list: "[1, 2]"
runner:
  backend: command
  model: gemini-2.5-flash
  command: "python my_agent.py"
  runner_version: "v1.2"
"""


@pytest.mark.parametrize("use_pyyaml", [False, True])
def test_load_project_config_matches_across_stdlib_and_pyyaml(tmp_path, use_pyyaml):
    if use_pyyaml:
        pytest.importorskip("yaml")
    cfg_path = tmp_path / "contextlift.yaml"
    cfg_path.write_text(SAMPLE_YAML, encoding="utf-8")

    loaded = load_project_config(cfg_path, use_pyyaml=use_pyyaml)
    assert loaded["db"] == "duckdb://data/warehouse.duckdb"
    assert loaded["workspace"] == "./ws"
    assert loaded["spec"] == "spec/"
    assert loaded["golds"] == "golds.csv"
    assert loaded["curate"] == "curate.csv"
    assert loaded["holdout"] == "holdout.csv"
    assert loaded["datasets"] == ["mart_sales", "mart_finance"]
    assert loaded["domains"] == ["sales", "finance"]
    assert loaded["budget_usd"] == 12.5
    assert loaded["reps"] == 3
    assert loaded["timeout"] == 45.0
    assert loaded["row_cap"] == 5000
    # YAML 1.2 safety: unquoted `on:` stays string `"on"`, quoted values stay strings
    assert loaded["on"] == "keep-as-string"
    assert loaded["quoted_bool"] == "true"
    assert loaded["quoted_list"] == "[1, 2]"
    assert loaded["runner"] == {
        "backend": "command",
        "model": "gemini-2.5-flash",
        "command": "python my_agent.py",
        "runner_version": "v1.2",
    }


def test_find_project_config_walks_upward_and_stops_at_git_root(tmp_path):
    outer = tmp_path / "outer"
    outer.mkdir()
    (outer / "contextlift.yaml").write_text("db: outer.db\n", encoding="utf-8")

    repo = outer / "repo"
    (repo / ".git").mkdir(parents=True)
    nested = repo / "a" / "b"
    nested.mkdir(parents=True)

    # Stops at .git boundary and does not leak outer config
    assert find_project_config(nested) is None

    (repo / "contextlift.yaml").write_text("db: repo.db\n", encoding="utf-8")
    assert find_project_config(nested) == (repo / "contextlift.yaml").resolve()
    assert load_project_config(start_dir=nested)["db"] == "repo.db"


def test_apply_config_defaults_never_overrides_explicit_cli_flags():
    cfg = {
        "db": "duckdb://cfg.duckdb",
        "budget_usd": 10.0,
        "reps": 3,
        "datasets": ["a", "b"],
        "runner": {"backend": "gemini", "model": "gemini-2.5-flash", "command": "run-agent"},
    }
    ns = argparse.Namespace(
        db="sqlite:///cli.db",
        budget=None,
        reps=1,
        datasets=None,
        backend=None,
        model="gemini-2.5-pro",
        command=None,
    )
    # Without trust_config=True, executable runner.command in contextlift.yaml is refused.
    with pytest.raises(SystemExit, match="trust-config"):
        apply_config_defaults(ns, cfg, explicit_keys={"db", "model"})

    apply_config_defaults(ns, cfg, explicit_keys={"db", "model"}, trust_config=True)
    assert ns.db == "sqlite:///cli.db"          # CLI wins
    assert ns.model == "gemini-2.5-pro"         # CLI wins
    assert ns.budget == 10.0                    # filled from config
    assert ns.reps == 3                         # filled from config (not explicit)
    assert ns.datasets == "a,b"                 # list normalized for CLI flag
    assert ns.backend == "gemini"               # filled from runner.backend
    assert ns.command == "run-agent"            # filled from runner.command

    # Without explicit_keys, only None fields get filled
    ns2 = argparse.Namespace(db="sqlite:///cli.db", budget=None, reps=5)
    apply_config_defaults(ns2, cfg, trust_config=True)
    assert ns2.db == "sqlite:///cli.db"
    assert ns2.reps == 5
    assert ns2.budget == 10.0


# ---------------------------------------------------------------------------
# SA-12: Packaged utility tools under context_lift.packaged_tools
# ---------------------------------------------------------------------------

def test_packaged_tools_registry_and_direct_execution(tmp_path):
    assert set(PACKAGED_TOOLS) == {
        "estate-shape",
        "doc-coverage",
        "resolvable-lift",
        "spec-schema",
    }

    # 1. estate-shape direct call
    shape_lines: list[str] = []
    rc = estate_shape_main([str(REPO / "examples" / "thelook" / "golds.csv")], out=shape_lines.append)
    assert rc == 0
    assert "104 questions over 7 tables" in "\n".join(shape_lines)

    # 2. doc-coverage direct call
    manifest = tmp_path / "m.yaml"
    manifest.write_text("products:\n  - dataset: ds_a\n", encoding="utf-8")
    golds = tmp_path / "g.csv"
    golds.write_text("id,gold_sql,gate_status\nq1,SELECT 1 FROM p.ds_a.t,ok\n", encoding="utf-8")
    cov_lines: list[str] = []
    rc2 = doc_coverage_main(["--manifest", str(manifest), str(golds)], out=cov_lines.append)
    assert rc2 == 0
    assert "1 rows, 1 read a documented dataset, 1 of those pass the gate" in "\n".join(cov_lines)

    # 3. resolvable-lift direct call
    lift_lines: list[str] = []
    rc3 = resolvable_lift_main(["--n", "596"], out=lift_lines.append)
    assert rc3 == 0
    assert "4.0 pts" in "\n".join(lift_lines)

    # 4. spec-schema SQL quoting uses dialect-safe escaping
    captured_sql: list[str] = []

    class _FakeJob:
        def result(self):
            return []

    class _FakeClient:
        def query(self, sql: str):
            captured_sql.append(sql)
            return _FakeJob()

    spec_schema_rows_for(_FakeClient(), "proj-1", "ds_1", ["tbl'injection"])
    assert len(captured_sql) == 1
    assert "`proj-1.ds_1`.INFORMATION_SCHEMA.COLUMNS" in captured_sql[0]
    assert "'tbl\\'injection'" in captured_sql[0]

    # Backticks inside identifiers are escaped so they cannot break out
    captured_sql.clear()
    spec_schema_rows_for(_FakeClient(), "proj`bad", "ds", ["t"])
    assert r"`proj\`bad.ds`.INFORMATION_SCHEMA.COLUMNS" in captured_sql[0]
