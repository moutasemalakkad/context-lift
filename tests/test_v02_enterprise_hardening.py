# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Adversarial end-to-end v0.2.0 enterprise hardening regression suite (M0 to M5)."""
from __future__ import annotations

import concurrent.futures
import csv
import datetime as dt
import importlib.util
import json
import os
import pathlib
import pty
import re
import select
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import types

import duckdb
import pytest

from context_lift import ablate as ablate_mod
from context_lift import bisect as bisect_mod
from context_lift import bundle, cli, conventions, harness, history, lint, loop, review
from context_lift import round as round_mod
from context_lift.backends import _raw_cost_usd, gemini_backend
from context_lift.backends_db import describe_tables
from context_lift.compare import compare, has_order_by
from context_lift.confirm import confirm_holdout_read, confirm_paid
from context_lift.executor import DuckDBExecutor, ExecResult, SQLiteExecutor, is_read_only
from context_lift.export import read_spec
from context_lift.harness import (
    PRED_ROW_CAP_EXCEEDED,
    EvalReport,
    Prediction,
    QuestionResult,
    evaluate,
)
from context_lift.metrics import cluster_sign_flip_p
from context_lift.profile import profile_values
from context_lift.round import Arm, Gold
from context_lift.runners import CostSheet, Prediction as RunnerPrediction

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _write_csv(path: pathlib.Path, header: list[str], rows: list[tuple]) -> pathlib.Path:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)
    return path


def _score_worker(args: tuple[str, str, str]) -> int:
    ws, db, pred_csv = args
    return cli.main([
        "--workspace", ws,
        "score",
        "--db", db,
        "--predictions", pred_csv,
        "--hash-only-cache",
    ])


# ---------------------------------------------------------------------------
# 1. SQL Sandbox & Lexer (M1)
# ---------------------------------------------------------------------------


def test_duckdb_sandbox_blocks_evasions_and_allows_keyword_identifiers(tmp_path):
    db_file = tmp_path / "adv.duckdb"
    con = duckdb.connect(str(db_file))
    con.execute('CREATE TABLE t ("id" INT, "update" INT, "create" INT)')
    con.execute("INSERT INTO t VALUES (1, 2, 3)")
    con.close()

    evasions = [
        "SELECT 1 /* outer /* nested */ comment */ ; DROP TABLE t",
        "SELECT /* /* */ */ 1; INSERT INTO t VALUES (9, 9, 9)",
        "SELECT $$hello$$; COPY t TO '/tmp/out.csv'",
        "SELECT $tag$hello$tag$; DROP TABLE t",
        "SELECT E'foo\\''; DROP TABLE t",
        "SET enable_external_access = false",
        "SET lock_configuration = true",
        "SELECT * FROM duckdb_secrets()",
        "SET threads=1",
    ]
    executor = DuckDBExecutor(str(db_file))
    for sql in evasions:
        assert not is_read_only(sql, dialect="duckdb"), f"expected lexer block: {sql}"
        res = executor.execute(sql)
        assert not res.ok, f"expected executor refusal: {sql}"

    ok_sql = 'SELECT "id", "update", "create" AS replace FROM t'
    assert is_read_only(ok_sql, dialect="duckdb")
    res = executor.execute(ok_sql)
    assert res.ok
    assert res.rows == [{"id": 1, "update": 2, "replace": 3}]


def test_sqlite_sandbox_rejects_missing_file_and_blocks_attach_pragma(tmp_path):
    missing = tmp_path / "never_created.db"
    assert not missing.exists()

    executor = SQLiteExecutor(str(missing))
    res = executor.execute("SELECT 1")
    assert not res.ok
    assert not missing.exists(), "missing SQLite path must fail closed without creating a file"

    real_db = tmp_path / "real.db"
    con = sqlite3.connect(real_db)
    con.execute("CREATE TABLE t (x INT)")
    con.execute("INSERT INTO t VALUES (7)")
    con.close()

    real_exec = SQLiteExecutor(str(real_db))
    for blocked in (
        "ATTACH DATABASE ':memory:' AS aux",
        "PRAGMA table_info(t)",
        "PRAGMA database_list",
    ):
        assert not is_read_only(blocked, dialect="sqlite")
        out = real_exec.execute(blocked)
        assert not out.ok


# ---------------------------------------------------------------------------
# 2. SQL Comparator & DuckDB Enterprise Core (M2)
# ---------------------------------------------------------------------------


def test_comparator_k30_identical_and_null_columns_fast(tmp_path):
    cols = [f"c{i}" for i in range(30)]
    null_rows = [tuple([None] * 30) for _ in range(10)]
    ident_rows = [tuple([r_idx + 1] * 30) for r_idx in range(10)]
    mismatch_rows = [tuple([r_idx + 1] * 29 + [999]) for r_idx in range(10)]
    sql = "SELECT " + ", ".join(cols) + " FROM wide"

    for extra_mode in ("reject", "tolerate"):
        for col_order in (False, True):
            t0 = time.perf_counter()
            assert compare(
                null_rows, null_rows, sql,
                column_order_matters=col_order,
                extra_columns=extra_mode,
                gold_columns=cols, pred_columns=cols,
            ) == "MATCH"
            assert compare(
                ident_rows, ident_rows, sql,
                column_order_matters=col_order,
                extra_columns=extra_mode,
                gold_columns=cols, pred_columns=cols,
            ) == "MATCH"
            assert compare(
                ident_rows, mismatch_rows, sql,
                column_order_matters=col_order,
                extra_columns=extra_mode,
                gold_columns=cols, pred_columns=cols,
            ) == "MISMATCH"
            elapsed = time.perf_counter() - t0
            assert elapsed < 0.1, f"k=30 compare exceeded 0.1s ({elapsed:.4f}s)"


def test_duplicate_columns_preserved_across_sqlite_and_duckdb(tmp_path):
    sqlite_path = tmp_path / "dup.db"
    scon = sqlite3.connect(sqlite_path)
    scon.execute("CREATE TABLE dup_t (a INT, b INT)")
    scon.execute("INSERT INTO dup_t VALUES (1, 2)")
    scon.commit()
    scon.close()

    duck_path = tmp_path / "dup.duckdb"
    dcon = duckdb.connect(str(duck_path))
    dcon.execute("CREATE TABLE dup_t (a INT, b INT)")
    dcon.execute("INSERT INTO dup_t VALUES (1, 2)")
    dcon.close()

    preds = [
        ("q_match", "dup match", "SELECT a, b AS a FROM dup_t", "SELECT a, b AS a FROM dup_t"),
        ("q_diff", "dup diff", "SELECT a, b AS a FROM dup_t", "SELECT a, a AS a FROM dup_t"),
    ]
    for executor in (SQLiteExecutor(str(sqlite_path)), DuckDBExecutor(str(duck_path))):
        report = evaluate(executor, preds)
        by_id = {r.id: r.verdict for r in report.results}
        assert by_id["q_match"] == "MATCH"
        assert by_id["q_diff"] == "MISMATCH"


def test_comparator_type_precision_nan_and_blob():
    assert compare([{"v": "00100"}], [{"v": 100}], "SELECT v FROM t") == "MISMATCH"
    assert compare([{"v": 9007199254740992}], [{"v": 9007199254740993}], "SELECT v FROM t") == "MISMATCH"
    assert compare([{"v": "NAN"}], [{"v": float("nan")}], "SELECT v FROM t") == "MISMATCH"
    assert compare([{"v": float("nan")}], [{"v": float("nan")}], "SELECT v FROM t") == "MATCH"
    assert compare([{"v": b"AbC"}], [{"v": b"abc"}], "SELECT v FROM t") == "MISMATCH"
    assert compare([{"v": b"AbC"}], [{"v": b"AbC"}], "SELECT v FROM t") == "MATCH"


def test_comparator_window_order_by_and_limit_tie_handling():
    win_sql = "SELECT dept, val, ROW_NUMBER() OVER (ORDER BY val DESC) AS rn FROM emp"
    assert not has_order_by(win_sql)
    g_rows = [{"dept": "a", "val": 10, "rn": 1}, {"dept": "b", "val": 5, "rn": 2}]
    p_rows = [{"dept": "b", "val": 5, "rn": 2}, {"dept": "a", "val": 10, "rn": 1}]
    assert compare(g_rows, p_rows, win_sql) == "MATCH"

    lim_sql = "SELECT name, score FROM players ORDER BY score DESC LIMIT 2"
    assert has_order_by(lim_sql)
    tied_g = [{"name": "Alice", "score": 100}, {"name": "Bob", "score": 100}]
    tied_p = [{"name": "Bob", "score": 100}, {"name": "Alice", "score": 100}]
    bad_p = [{"name": "Carol", "score": 50}, {"name": "Alice", "score": 100}]
    assert compare(tied_g, tied_p, lim_sql) == "MATCH"
    assert compare(tied_g, bad_p, lim_sql) == "MISMATCH"


def test_duckdb_multi_schema_describe_profile_varchar_and_ansi_join_conventions(tmp_path):
    duck_path = tmp_path / "ent.duckdb"
    con = duckdb.connect(str(duck_path))
    con.execute("CREATE SCHEMA analytics")
    con.execute("CREATE SCHEMA crm")
    con.execute(
        "CREATE TABLE analytics.orders "
        "(id INT, cust_id INT, status VARCHAR, gross_amt DOUBLE, disc_amt DOUBLE)"
    )
    con.execute("INSERT INTO analytics.orders VALUES (1, 10, 'COMPLETE', 100.0, 10.0)")
    con.execute("CREATE TABLE crm.customers (id INT, segment VARCHAR)")
    con.execute("INSERT INTO crm.customers VALUES (10, 'ENTERPRISE')")
    con.close()

    executor = DuckDBExecutor(str(duck_path))
    tables = describe_tables(executor)
    names = {t.qualified for t in tables}
    assert {"analytics.orders", "crm.customers"} <= names

    profiled = profile_values(executor)
    prof_cols = {(c.table, c.column): c.values for c in profiled}
    assert ("analytics.orders", "status") in prof_cols
    assert ("crm.customers", "segment") in prof_cols
    assert prof_cols[("analytics.orders", "status")] == ("COMPLETE",)
    assert prof_cols[("crm.customers", "segment")] == ("ENTERPRISE",)

    join_sqls = [
        "SELECT o.id, SUM(o.gross_amt) - SUM(o.disc_amt) AS net "
        "FROM analytics.orders o INNER JOIN crm.customers c ON o.cust_id = c.id "
        "WHERE c.segment = 'ENTERPRISE' GROUP BY o.id",
        "SELECT o.status, SUM(o.gross_amt) - SUM(o.disc_amt) AS net "
        "FROM analytics.orders o JOIN crm.customers c ON o.cust_id = c.id "
        "WHERE c.segment = 'ENTERPRISE' GROUP BY o.status",
        "SELECT COUNT(*) AS n, SUM(o.gross_amt) - SUM(o.disc_amt) AS net "
        "FROM analytics.orders o LEFT JOIN crm.customers c ON o.cust_id = c.id "
        "WHERE c.segment = 'ENTERPRISE'",
    ]
    formulas = conventions.metric_formulas(join_sqls, min_times=3)
    mappings = conventions.code_mappings(join_sqls, min_times=3)
    assert any("gross_amt" in f and "disc_amt" in f for f, _cnt in formulas)
    assert any(col == "segment" and any(code == "ENTERPRISE" for code, _ in pairs)
               for col, pairs, _cnt in mappings)


# ---------------------------------------------------------------------------
# 3. TTY, Spend & Holdout Guardrails (M1)
# ---------------------------------------------------------------------------


def _run_confirm_in_pty(tmp_path: pathlib.Path, reply: bytes) -> bool:
    result_file = tmp_path / "pty_result.json"
    src_dir = REPO_ROOT / "src"
    child_code = (
        "import fcntl, json, pathlib, sys, termios\n"
        "fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
        f"sys.path.insert(0, {str(src_dir)!r})\n"
        "from context_lift.confirm import confirm_paid\n"
        "d = confirm_paid('$1.00', budget=5.0)\n"
        f"pathlib.Path({str(result_file)!r}).write_text(json.dumps({{'allowed': d.allowed}}), encoding='utf-8')\n"
    )
    master_fd, slave_fd = pty.openpty()
    env = dict(os.environ)
    env["PYTHONPATH"] = str(src_dir)
    for k in ("CONTEXTLIFT_APPROVAL_TOKEN", "CONTEXTLIFT_APPROVAL_SECRET", "CONTEXTLIFT_APPROVAL_EXPECTED"):
        env.pop(k, None)

    proc = subprocess.Popen(
        [sys.executable, "-c", child_code],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        start_new_session=True,
        close_fds=True,
        env=env,
    )
    os.close(slave_fd)

    deadline = time.monotonic() + 8.0
    sent = False
    buf = b""
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master_fd], [], [], 0.1)
            if ready:
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError:
                    chunk = b""
                if not chunk:
                    break
                buf += chunk
                if not sent and (b"type RUN" in buf or b"to start" in buf):
                    os.write(master_fd, reply)
                    sent = True
            if proc.poll() is not None and not ready:
                break
        proc.wait(timeout=5)
    finally:
        os.close(master_fd)
    assert result_file.is_file(), f"PTY child did not finish: {buf.decode(errors='replace')!r}"
    return bool(json.loads(result_file.read_text(encoding="utf-8"))["allowed"])


def test_confirm_paid_works_on_real_pty(tmp_path):
    assert _run_confirm_in_pty(tmp_path, b"RUN\n") is True
    assert _run_confirm_in_pty(tmp_path, b"run\n") is False
    assert _run_confirm_in_pty(tmp_path, b"\n") is False


def test_budget_001_stops_500_dollar_round_before_spending(tmp_path, capsys):
    db = tmp_path / "shop.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE orders (id INT, amount REAL)")
    con.execute("INSERT INTO orders VALUES (1, 10.0)")
    con.commit()
    con.close()

    spec = tmp_path / "spec"
    (spec / "rules").mkdir(parents=True)
    (spec / "schema").mkdir(parents=True)
    (spec / "rules" / "00-core.md").write_text("- revenue uses orders.amount\n", encoding="utf-8")
    (spec / "schema" / "orders.json").write_text(
        json.dumps({"columns": {"id": "id", "amount": "amount"}}), encoding="utf-8"
    )
    golds = _write_csv(
        tmp_path / "golds.csv",
        ["id", "question", "gold_sql"],
        [(f"q{i}", f"sum {i}", "SELECT SUM(amount) FROM orders") for i in range(20)],
    )
    agent = tmp_path / "expensive_agent.py"
    marker = tmp_path / "agent_called.txt"
    agent.write_text(
        f"import pathlib\npathlib.Path({str(marker)!r}).write_text('called')\n",
        encoding="utf-8",
    )

    rc = cli.main([
        "round",
        "--db", str(db),
        "--spec", str(spec),
        "--golds", str(golds),
        "--backend", "command",
        "--command", f"{sys.executable} {agent}",
        "--usd-per-call", "25.0",
        "--k", "1",
        "--target-lift", "100",
        "--yes",
        "--budget", "0.01",
    ])
    out = capsys.readouterr().out
    assert rc == 2
    assert not marker.exists(), "round must stop before invoking any agent call"
    assert "budget" in out.lower()


def test_16_thread_concurrent_gemini_backend_never_overshoots_budget(monkeypatch):
    def fake_rpc(**kwargs):
        time.sleep(0.01)
        meta = types.SimpleNamespace(
            prompt_token_count=40,
            candidates_token_count=100,
            thoughts_token_count=0,
            cached_content_token_count=0,
        )
        return types.SimpleNamespace(text="SELECT 1", usage_metadata=meta)

    class APIError(Exception):
        def __init__(self, code: int):
            super().__init__(f"HTTP {code}")
            self.code = code

    class Models:
        def generate_content(self, **kwargs):
            return fake_rpc(**kwargs)

        def count_tokens(self, **kwargs):
            return types.SimpleNamespace(total_tokens=10)

    class Client:
        def __init__(self, **kwargs):
            self.models = Models()

    fake_genai = types.ModuleType("google.genai")
    fake_genai.Client = Client
    fake_genai.errors = types.SimpleNamespace(APIError=APIError)
    fake_genai.types = types.SimpleNamespace(
        HttpOptions=lambda **kw: kw,
        ThinkingConfig=lambda **kw: kw,
        GenerateContentConfig=lambda **kw: kw,
    )
    fake_google = types.ModuleType("google")
    fake_google.genai = fake_genai
    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)

    backend = gemini_backend(
        model="gemini-2.5-flash",
        project="test-proj",
        max_output_tokens=100,
        thinking_budget=0,
    )
    backend.prices = {
        "model": "test",
        "input_per_million_usd": 1000.0,
        "output_per_million_usd": 1000.0,
        "as_of": "2026-09-01",
    }
    backend.budget_usd = 0.45

    barrier = threading.Barrier(16)
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(lambda _i: (barrier.wait(), backend("SELECT 1")), range(16)))

    spent = _raw_cost_usd(
        backend.prices,
        backend.usage["prompt_tokens"],
        backend.usage["output_tokens"],
        backend.usage["thought_tokens"],
    )
    assert spent is not None
    assert spent <= backend.budget_usd


def test_holdout_second_read_refused_and_zero_call_preflight_keeps_ledger_clean(tmp_path, capsys):
    assert confirm_holdout_read("ws", reads_so_far=0, ask=lambda _: "").allowed is True
    assert confirm_holdout_read("ws", reads_so_far=1, ask=lambda _: "").allowed is False

    db = tmp_path / "shop.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE orders (id INT)")
    con.execute("INSERT INTO orders VALUES (1)")
    con.commit()
    con.close()

    spec = tmp_path / "spec"
    (spec / "rules").mkdir(parents=True)
    (spec / "schema").mkdir(parents=True)
    (spec / "rules" / "00-bad.md").write_text(
        '- "Revenue" -> orders.missing_col.\n', encoding="utf-8"
    )
    (spec / "schema" / "orders.json").write_text(
        json.dumps({"columns": {"id": "id"}}), encoding="utf-8"
    )
    golds = _write_csv(
        tmp_path / "golds.csv",
        ["id", "question", "gold_sql"],
        [(f"q{i}", f"count {i}", "SELECT COUNT(*) FROM orders") for i in range(20)],
    )
    ledger = tmp_path / "holdout_ledger.json"

    rc = cli.main([
        "round",
        "--db", str(db),
        "--spec", str(spec),
        "--golds", str(golds),
        "--backend", "command",
        "--command", "echo unused",
        "--holdout-ledger", str(ledger),
        "--yes", "--budget", "5",
    ])
    capsys.readouterr()
    assert rc == 2
    assert not ledger.exists() or json.loads(ledger.read_text(encoding="utf-8")) in ({}, {"reads": {}})


# ---------------------------------------------------------------------------
# 4. Statistical Integrity, Receipts & Lookups (M0 & M3)
# ---------------------------------------------------------------------------


def _eval_report(pairs: list[tuple[str, bool]]) -> EvalReport:
    results = [
        QuestionResult(
            id=qid,
            question=qid,
            verdict="MATCH" if ok else "MISMATCH",
            execution_correct=ok,
            adjusted_correct=ok,
            judged=False,
            judge_verdict="",
            detail="",
        )
        for qid, ok in pairs
    ]
    return harness._report_from_results(results)


def test_k_gt_1_ablate_zero_sign_reversal_monotone_power_and_k4_ties():
    # +7 fixed (0/3 -> 2/3) / 0 broke (3 neutral): positive lift, p <= 0.05
    qids = [f"q{i}" for i in range(10)]
    ctrl_reps = [_eval_report([(q, q in ("q7", "q8", "q9")) for q in qids]) for _ in range(3)]
    treat_rep0 = _eval_report([(q, q in qids[4:]) for q in qids])   # q4..q6 pass
    treat_rep1 = _eval_report([(q, q in ("q0", "q1", "q2", "q3", "q7", "q8", "q9")) for q in qids])
    treat_rep2 = _eval_report([(q, True) for q in qids])
    pooled_ctrl = ablate_mod.pool(ctrl_reps)
    pooled_treat = ablate_mod.pool([treat_rep0, treat_rep1, treat_rep2])
    report = ablate_mod.ablate(pooled_ctrl, pooled_treat)

    assert report.lift > 0
    assert report.clustered.c == 7 and report.clustered.b == 0
    assert report.clustered.p_value <= 0.05

    # Monotone / strictly tighter p-value with consistent replicates vs partial single-rep sample.
    p_single = ablate_mod.ablate(ctrl_reps[0], treat_rep0).mcnemar.p_value
    assert report.clustered.p_value <= p_single

    # Even K=4 preserves half-step ties cleanly in cluster_sign_flip_p.
    p_k4 = cluster_sign_flip_p([0.5] * 6)
    assert abs(p_k4 - (2.0 * 0.5 ** 6)) < 1e-12


def test_row_cap_pred_truncated_graded_wrong_not_excluded():
    class _TruncExec:
        def execute(self, sql: str) -> ExecResult:
            if "pred_big" in sql:
                return ExecResult(rows=[{"n": 1}], truncated=True)
            return ExecResult(rows=[{"n": 1}], truncated=False)

    report = evaluate(_TruncExec(), [("q1", "q?", "SELECT 1", "SELECT 1 AS pred_big")])
    assert report.n_excluded == 0
    assert report.n_scored == 1
    assert report.results[0].verdict == PRED_ROW_CAP_EXCEEDED
    assert report.results[0].execution_correct is False


def test_negative_lift_both_halves_never_overfit_and_k1_no_copies_warning(tmp_path, capsys):
    db = tmp_path / "shop.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE t (x INT)")
    con.execute("INSERT INTO t VALUES (1)")
    con.commit()
    con.close()

    golds = [Gold(f"q{i}", f"q{i}", "SELECT COUNT(*) AS x FROM t") for i in range(20)]
    ctrl = Arm(label="ctrl", tables=("t",))
    treat = Arm(label="treat", system_instruction="- rule", tables=("t",))

    def ask(qid: str, question: str, arm: Arm) -> RunnerPrediction:
        sql = "SELECT 1 AS x FROM t" if arm.arm_id == ctrl.arm_id else "SELECT 2 AS x FROM t"
        return RunnerPrediction(question_id=qid, arm_id=arm.arm_id, pred_sql=sql)

    res = round_mod.run(
        golds, ctrl, treat, ask, SQLiteExecutor(str(db)), k=1, holdout_fraction=0.5, target_lift=100.0
    )
    assert res.holdout is not None and res.curate is not None
    assert res.holdout.lift < 0 and res.curate.lift < 0
    assert res.verdict.word != "OVERFIT"
    assert res.verdict.word == "REAL LOSS"

    # K=1 reports never print "copies, not samples".
    rep_c = _eval_report([("q1", False)])
    rep_t = _eval_report([("q1", True)])
    p_c = tmp_path / "c.json"
    p_t = tmp_path / "t.json"
    harness.save_report(rep_c, p_c)
    harness.save_report(rep_t, p_t)
    assert cli.main(["ablate", "--without-report", str(p_c), "--with-report", str(p_t), "--show"]) == 0
    assert "copies, not samples" not in capsys.readouterr().out


def test_cmd_classes_applies_lookups_for_ca_api_matched_query(tmp_path, monkeypatch, capsys):
    db = tmp_path / "shop.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE t (x INT)")
    con.execute("INSERT INTO t VALUES (1)")
    con.commit()
    con.close()

    spec = tmp_path / "spec"
    (spec / "rules").mkdir(parents=True)
    (spec / "schema").mkdir(parents=True)
    (spec / "examples").mkdir(parents=True)
    (spec / "rules" / "00-r.md").write_text("- keep t.x\n", encoding="utf-8")
    (spec / "schema" / "p.d.t.json").write_text(json.dumps({"columns": {"x": "id"}}), encoding="utf-8")
    (spec / "examples" / "ex.jsonl").write_text(
        json.dumps({"question": "q0", "sql": "SELECT 1 AS x FROM t"}) + "\n", encoding="utf-8"
    )
    golds = _write_csv(
        tmp_path / "g.csv",
        ["id", "question", "gold_sql"],
        [(f"q{i}", f"q{i}", "SELECT 1 AS x FROM t") for i in range(10)],
    )

    class FakeCaApiRunner:
        def __init__(self, project=None, location="global"):
            pass

        def cost_sheet(self, n_questions, n_arms, k=1):
            return CostSheet(calls=n_questions * n_arms * k, minutes_at_quota=0.0, usd_estimate=0.0, basis="t")

        def answer(self, scored_id, question, arm):
            base = scored_id.split("#")[0]
            if arm.examples and base in ("q0", "q1"):
                return RunnerPrediction(question_id=scored_id, arm_id=arm.arm_id, pred_sql=None, matched_example=question)
            return RunnerPrediction(question_id=scored_id, arm_id=arm.arm_id, pred_sql="SELECT 1 AS x FROM t")

    monkeypatch.setattr("context_lift.runners.ca_api.CaApiRunner", FakeCaApiRunner)
    rc = cli.main([
        "classes",
        "--spec", str(spec),
        "--golds", str(golds),
        "--db", str(db),
        "--tables", "p.d.t",
        "--project", "p",
        "--run", "--yes", "--budget", "5",
    ])
    out = capsys.readouterr().out
    assert rc == 0
    assert "ran a stored example" in out
    assert "PRED_ERROR" not in out


def test_results_json_question_level_lift_consistency():
    payload = json.loads((REPO_ROOT / "docs" / "assets" / "results.json").read_text(encoding="utf-8"))
    for row in payload["results"]:
        if row.get("level") != "question":
            continue
        source = row["source"].split(":")[0].split(" ")[0]
        path = REPO_ROOT / source
        if source == "examples/bird/run.py":
            spec = importlib.util.spec_from_file_location("bird_check", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            measured = mod.ablate(
                mod.score(mod.load(mod.ROUNDS[0][1])),
                mod.score(mod.load(mod.ROUNDS[-1][1])),
            )
            c, b, n = measured.mcnemar.c, measured.mcnemar.b, measured.n_paired
        elif path.suffix == ".json":
            data = json.loads(path.read_text(encoding="utf-8"))
            n = int(data.get("targeted_questions") or data["paired_questions"])
            c, b = int(data["question_fixed"]), int(data["question_broke"])
        else:
            txt = path.read_text(encoding="utf-8")
            section = row["source"].split(":", 1)[1].strip() if ":" in row["source"] else ""
            m = re.search(r"(\d+) fixed, (\d+) broke, of (\d+) on the held-out questions", txt)
            if not m and section and f"=== {section} ===" in txt:
                block = txt.split(f"=== {section} ===", 1)[1].split("===================", 1)[0]
                q_sec = block.split("each question counted once", 1)[1].split("each answer counted separately", 1)[0]
                m = re.search(r"fixed (\d+) / broke (\d+) of (\d+) questions", q_sec)
            if not m:
                block = txt.split("POOLED, 3 databases", 1)[1]
                q_sec = block.split("each question counted once", 1)[1].split("each answer counted separately", 1)[0]
                m = re.search(r"fixed (\d+) / broke (\d+) of (\d+) questions", q_sec)
            assert m, f"missing counts in {source}"
            c, b, n = int(m.group(1)), int(m.group(2)), int(m.group(3))

        assert abs(row["lift_points"] - 100.0 * (c - b) / n) < 0.15


# ---------------------------------------------------------------------------
# 5. Architecture, Concurrency, Curation & Steward UX (M3, M4, M5)
# ---------------------------------------------------------------------------


def test_round_workspace_populates_next_bundle_history_and_history_ignores_cwd(
    tmp_path, monkeypatch, capsys,
):
    db = tmp_path / "shop.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE orders (id INT, status TEXT, amount REAL)")
    con.executemany("INSERT INTO orders VALUES (?, ?, ?)", [(1, "Complete", 100.0), (2, "Cancelled", 50.0)])
    con.commit()
    con.close()

    spec = tmp_path / "spec"
    (spec / "rules").mkdir(parents=True)
    (spec / "schema").mkdir(parents=True)
    (spec / "rules" / "00-rev.md").write_text(
        '- Revenue excludes orders.status = "Cancelled".\n', encoding="utf-8"
    )
    (spec / "schema" / "orders.json").write_text(
        json.dumps({"columns": {"id": "id", "status": "status", "amount": "amount"}}),
        encoding="utf-8",
    )
    rows = [(f"q{i}", f"rev {i}", "SELECT SUM(amount) FROM orders WHERE status != 'Cancelled'") for i in range(20)]
    golds = _write_csv(tmp_path / "g.csv", ["id", "question", "gold_sql"], rows)
    ctrl = _write_csv(tmp_path / "c.csv", ["id", "pred_sql"], [(q, "SELECT SUM(amount) FROM orders") for q, _, _ in rows])
    treat = _write_csv(tmp_path / "t.csv", ["id", "pred_sql"], [(q, s) for q, _, s in rows])

    ws = tmp_path / "ws"
    empty_cwd = tmp_path / "empty_cwd"
    empty_cwd.mkdir()
    monkeypatch.chdir(empty_cwd)

    assert cli.main(["history"]) == 2
    assert "history needs --workspace DIR" in capsys.readouterr().out
    assert not any(empty_cwd.iterdir())

    rc = cli.main([
        "--workspace", str(ws),
        "round",
        "--db", str(db),
        "--spec", str(spec),
        "--golds", str(golds),
        "--predictions-control", str(ctrl),
        "--predictions-treatment", str(treat),
        "--target-lift", "100",
        "--yes", "--budget", "1", "--positive-control",
    ])
    capsys.readouterr()
    assert rc == 0
    assert loop.api_next(ws)["state"] == "need_triage"
    assert bundle.collect(ws)["verdict"]["word"]
    assert history.build(ws)["rounds"]

    assert cli.main(["history", "--workspace", str(ws)]) == 0
    assert capsys.readouterr().out
    assert not any(empty_cwd.iterdir())


def test_bisect_executes_cleanly_via_api_and_cli_no_attribute_error(tmp_path, capsys):
    db = tmp_path / "shop.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE orders (amount REAL)")
    con.execute("INSERT INTO orders VALUES (10.0)")
    con.commit()
    con.close()

    spec_dir = tmp_path / "spec"
    (spec_dir / "rules").mkdir(parents=True)
    (spec_dir / "schema").mkdir(parents=True)
    (spec_dir / "rules" / "00-rules.md").write_text(
        "- good rule: orders.amount is USD\n- culprit rule: multiply orders.amount by 2\n",
        encoding="utf-8",
    )
    (spec_dir / "schema" / "orders.json").write_text(
        json.dumps({"columns": {"amount": "amount"}}), encoding="utf-8"
    )
    spec = read_spec(spec_dir)
    gold = Gold("q1", "total?", "SELECT SUM(amount) FROM orders")

    class _CulpritRunner:
        def cost_sheet(self, n_questions, n_arms, k=1):
            return CostSheet(calls=n_questions * n_arms * k, minutes_at_quota=0.0, usd_estimate=0.0, basis="t")

        def answer(self, qid, question, arm):
            bad = "multiply orders.amount by 2" in arm.system_instruction
            sql = "SELECT SUM(amount) * 2 FROM orders" if bad else "SELECT SUM(amount) FROM orders"
            return RunnerPrediction(question_id=qid, arm_id=arm.arm_id, pred_sql=sql)

    res = bisect_mod.bisect_question(gold, spec, _CulpritRunner(), SQLiteExecutor(str(db)), k=1)
    assert res.culprit is not None
    assert "culprit rule" in res.culprit.text

    golds_csv = _write_csv(
        tmp_path / "golds.csv",
        ["id", "question", "gold_sql"],
        [("q1", "total?", "SELECT SUM(amount) FROM orders")],
    )
    run_csv = _write_csv(
        tmp_path / "run.csv",
        ["id", "split", "arm", "arm_id", "question", "gold_sql", "pred_sql", "verdict", "correct"],
        [
            ("q1", "holdout", "control", "c0", "total?", "SELECT SUM(amount) FROM orders",
             "SELECT SUM(amount) FROM orders", "MATCH", "True"),
            ("q1", "holdout", "treatment", "t1", "total?", "SELECT SUM(amount) FROM orders",
             "SELECT SUM(amount) * 2 FROM orders", "MISMATCH", "False"),
        ],
    )
    rc = cli.main([
        "bisect",
        "--run", str(run_csv),
        "--golds", str(golds_csv),
        "--spec", str(spec_dir),
        "--db", str(db),
        "--backend", "echo",
        "--echo-response", "SELECT SUM(amount) FROM orders",
        "--k", "1",
        "--yes", "--budget", "1",
    ])
    capsys.readouterr()
    assert rc == 0


def test_bundle_identical_hash_k3_reps_strict_csp_and_no_script(tmp_path, capsys):
    db = tmp_path / "shop.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE t (x INT)")
    con.execute("INSERT INTO t VALUES (1)")
    con.commit()
    con.close()

    ws = tmp_path / "ws"
    questions = _write_csv(
        tmp_path / "q.csv",
        ["id", "question", "gold_sql"],
        [(f"h{i}", f"q{i}?", "SELECT COUNT(*) FROM t") for i in range(6)],
    )
    schema = tmp_path / "schema.txt"
    schema.write_text("CREATE TABLE t (x INT)\n", encoding="utf-8")
    rules = tmp_path / "rules.md"
    rules.write_text("- keep t.x\n", encoding="utf-8")

    W = ["--workspace", str(ws)]
    for name, response, extra in (
        ("base", "SELECT 2 FROM t", []),
        ("cand", "SELECT 1 FROM t", ["--context", str(rules)]),
    ):
        out = str(tmp_path / f"{name}.csv")
        assert cli.main(W + [
            "generate", "--questions", str(questions), "--schema", str(schema),
            "--out", out, "--reps", "3", "--backend", "echo", "--echo-response", response,
        ] + extra) == 0
        reps = [tmp_path / f"{name}_rep{k}.csv" for k in (1, 2, 3)]
        assert len({p.read_bytes() for p in reps}) == 1
        for rep_path in reps:
            assert cli.main(W + ["score", "--db", str(db), "--timeout", "60", "--predictions", str(rep_path)]) == 0

    verdict_data = bundle.collect(ws)
    assert verdict_data["ablation"]["n_reps"] == 3
    assert len(verdict_data["baseline"]["score_runs"]) == 3
    assert len(verdict_data["candidate"]["score_runs"]) == 3

    v_html = tmp_path / "verdict.html"
    assert cli.main(W + ["bundle", "--out", str(v_html)]) == 0
    capsys.readouterr()
    html = v_html.read_text(encoding="utf-8")
    assert "<script" not in html.lower()
    assert '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\';">' in html
    assert "3 repetitions" in html


def test_parallel_score_workers_preserve_all_golds_in_cache(tmp_path):
    db = tmp_path / "shop.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE orders (id INT)")
    con.execute("INSERT INTO orders VALUES (1)")
    con.commit()
    con.close()

    ws = tmp_path / "ws"
    pred_files = []
    for idx in range(6):
        p = _write_csv(
            tmp_path / f"p{idx}.csv",
            ["id", "question", "gold_sql", "pred_sql"],
            [(f"q{idx}", f"q{idx}", f"SELECT {idx} + COUNT(*) FROM orders", f"SELECT {idx} + COUNT(*) FROM orders")],
        )
        pred_files.append(p)

    with concurrent.futures.ProcessPoolExecutor(max_workers=6) as pool:
        codes = list(pool.map(_score_worker, [(str(ws), str(db), str(p)) for p in pred_files]))
    assert all(c == 0 for c in codes)

    cache_path = ws / "cache" / "golds.json"
    assert cache_path.is_file()
    mode = stat.S_IMODE(cache_path.stat().st_mode)
    assert mode == 0o600
    payload = json.loads(cache_path.read_text(encoding="utf-8"))
    assert len(payload["golds"]) == 6


def test_review_agreement_reports_zero_on_untouched_ai_drafts(tmp_path, capsys):
    sheet = _write_csv(
        tmp_path / "review.csv",
        ["id", "question", "gold_sql", "keep", "reason", "source", "model_keep", "model_reason"],
        [
            ("c1", "q1", "SELECT 1", "yes", "ok", "model-reviewed:gemini", "yes", "ok"),
            ("c2", "q2", "SELECT 2", "no", "bad", "model-reviewed:gemini", "no", "bad"),
        ],
    )
    assert cli.main(["review", "--agreement", "--sheet", str(sheet)]) == 0
    out = capsys.readouterr().out
    assert "0 human-reviewed rows" in out
    assert "100%" not in out


def test_lint_qualified_cols_db_enums_conflicts_and_round_gate(tmp_path, capsys):
    db = tmp_path / "shop.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE orders (id INT, status TEXT, amount REAL)")
    con.executemany("INSERT INTO orders VALUES (?, ?, ?)", [(1, "Complete", 50.0), (2, "Cancelled", 20.0)])
    con.commit()
    con.close()

    # Qualified table.col passes cleanly.
    spec = tmp_path / "spec"
    (spec / "rules").mkdir(parents=True)
    (spec / "schema").mkdir(parents=True)
    (spec / "rules" / "00-core.md").write_text(
        '- Revenue excludes orders.status = "Cancelled" and sums orders.amount.\n',
        encoding="utf-8",
    )
    (spec / "schema" / "orders.json").write_text(
        json.dumps({"columns": {"id": "id", "status": "status", "amount": "amount"}}),
        encoding="utf-8",
    )
    assert lint.lint(read_spec(spec), gold_sql=["SELECT SUM(amount) FROM orders"]).passed

    # Poisoned enum literal caught with --db.
    (spec / "rules" / "01-bad-enum.md").write_text(
        "- Exclude orders.status = 'ARCHIVED'.\n", encoding="utf-8"
    )
    assert cli.main(["lint", "--spec", str(spec), "--db", str(db), "--json"]) == 1
    db_rep = json.loads(capsys.readouterr().out)
    assert any(f["check"] == "invalid enum literal" and f["severity"] == "REFUSE" for f in db_rep["findings"])

    # Cross-domain conflicts detected.
    (spec / "rules" / "01-bad-enum.md").unlink()
    for dom, defn in (("sales", "open pipeline deals"), ("finance", "recognized billed revenue")):
        (spec / "domains" / dom / "rules").mkdir(parents=True)
        (spec / "domains" / dom / "rules" / f"20-{dom}.md").write_text(
            f'- "Booking" -> {defn}.\n', encoding="utf-8"
        )
    assert cli.main(["lint", "--spec", str(spec), "--domain", "finance", "--json"]) == 0
    dom_rep = json.loads(capsys.readouterr().out)
    assert any(f["severity"] == "WARN" and "sales" in (f["detail"] + f["where"]).lower()
               for f in dom_rep["findings"])

    # Hard lint REFUSE blocks round unless --allow-lint-refusals is passed.
    (spec / "rules" / "02-conflict.md").write_text(
        '- "Net Sales" -> SUM(orders.amount).\n- "Net Sales" -> COUNT(orders.id).\n',
        encoding="utf-8",
    )
    rows = [(f"q{i}", f"sales {i}", "SELECT SUM(amount) FROM orders WHERE status != 'Cancelled'") for i in range(20)]
    golds = _write_csv(tmp_path / "g.csv", ["id", "question", "gold_sql"], rows)
    ctrl = _write_csv(tmp_path / "c.csv", ["id", "pred_sql"], [(q, s) for q, _, s in rows])
    treat = _write_csv(tmp_path / "t.csv", ["id", "pred_sql"], [(q, s) for q, _, s in rows])

    blocked_rc = cli.main([
        "round", "--db", str(db), "--spec", str(spec), "--golds", str(golds),
        "--predictions-control", str(ctrl), "--predictions-treatment", str(treat),
        "--target-lift", "100", "--yes", "--budget", "1",
    ])
    capsys.readouterr()
    assert blocked_rc == 2

    waived_rc = cli.main([
        "round", "--db", str(db), "--spec", str(spec), "--golds", str(golds),
        "--predictions-control", str(ctrl), "--predictions-treatment", str(treat),
        "--target-lift", "100", "--yes", "--budget", "1", "--allow-lint-refusals",
        "--positive-control",
    ])
    capsys.readouterr()
    assert waived_rc == 0
