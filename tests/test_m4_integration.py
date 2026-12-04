# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Milestone 4 integration tests: Track A/B unification, concurrency, and SDK wiring."""
from __future__ import annotations

import concurrent.futures
import csv
import json
import os
import pathlib
import sqlite3
import stat
import sys
import threading
import time

import pytest

from context_lift import cli, identity, loop, triage, workspace
from context_lift.ablate import ablate
from context_lift.backends import echo_backend
from context_lift.bundle import collect as collect_bundle
from context_lift.harness import REFUSED, VERDICT_MEANINGS, evaluate
from context_lift.history import build as build_history
from context_lift.round import Arm, Gold, _tables_of, run as run_round
from context_lift.runners import CommandRunner, Prediction, PromptRunner, Runner


def _seed_emp_db(path: pathlib.Path) -> str:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE orders (id INT, status TEXT, amount REAL)")
    con.executemany(
        "INSERT INTO orders VALUES (?, ?, ?)",
        [
            (1, "Complete", 100.0),
            (2, "Cancelled", 50.0),
            (3, "Complete", 25.0),
        ],
    )
    con.commit()
    con.close()
    return str(path)


def _write_csv(path: pathlib.Path, header: list[str], rows: list[tuple]) -> pathlib.Path:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)
    return path


def _make_spec(
    root: pathlib.Path,
    rule_line: str = '- Revenue excludes status = "Cancelled" and includes status = "Complete".',
) -> pathlib.Path:
    spec = root / "spec"
    (spec / "rules").mkdir(parents=True, exist_ok=True)
    (spec / "rules" / "00-revenue.md").write_text(
        f"# Business Rules\n\n{rule_line}\n",
        encoding="utf-8",
    )
    (spec / "schema").mkdir(parents=True, exist_ok=True)
    (spec / "schema" / "orders.json").write_text(
        json.dumps({
            "description": "Customer orders",
            "columns": {
                "id": {"description": "Order identifier"},
                "status": {"description": "Order status"},
                "amount": {"description": "Order amount"},
            },
        }),
        encoding="utf-8",
    )
    return spec


# ---------------------------------------------------------------------------
# 1. Track A/B unification: round --workspace populates next/bundle/history/climb/triage
# ---------------------------------------------------------------------------

def test_round_in_workspace_populates_arms_reports_next_bundle_history_climb_and_triage(
    tmp_path, capsys,
):
    db = _seed_emp_db(tmp_path / "shop.db")
    spec = _make_spec(tmp_path)
    rows = [
        (f"q{i}", f"valid revenue {i}", "SELECT SUM(amount) AS total FROM orders WHERE status != 'Cancelled'")
        for i in range(20)
    ]
    golds = _write_csv(tmp_path / "golds.csv", ["id", "question", "gold_sql"], rows)
    ctrl = _write_csv(
        tmp_path / "ctrl.csv",
        ["id", "pred_sql"],
        [(qid, "SELECT SUM(amount) AS total FROM orders") for qid, _, _ in rows],
    )
    treat = _write_csv(
        tmp_path / "treat.csv",
        ["id", "pred_sql"],
        [(qid, gsql) for qid, _, gsql in rows],
    )
    ws = tmp_path / "ws"

    rc = cli.main([
        "--workspace", str(ws),
        "round",
        "--db", db,
        "--spec", str(spec),
        "--golds", str(golds),
        "--predictions-control", str(ctrl),
        "--predictions-treatment", str(treat),
        "--target-lift", "100",
        "--yes", "--budget", "1", "--positive-control",
    ])
    capsys.readouterr()
    assert rc == 0

    arms_files = list((ws / "arms").glob("round_*.csv"))
    report_files = sorted((ws / "reports").glob("round_*curate*.json"))
    assert arms_files, "expected standard prediction CSVs under workspace/arms/"
    assert len(report_files) >= 2, "expected control & treatment reports under workspace/reports/"
    assert (ws / "arms" / "curate.csv").is_file()
    assert (ws / "arms" / "holdout.csv").is_file()

    # rebuild_index / bundle / history / next / climb / triage all read round outputs natively.
    index = workspace.rebuild_index(ws)
    assert index["pins"]["baseline"]
    assert index["pins"]["candidate"]
    assert index["holdout_looks"] == 1

    bundle_data = collect_bundle(ws)
    assert bundle_data["verdict"]["word"]
    assert bundle_data["holdout_readings"]

    hist = build_history(ws)
    assert hist["rounds"]
    assert len(hist["rows"]) > 0

    nxt = loop.api_next(ws)
    assert nxt["state"] == "need_triage"
    assert nxt["command"][0] == "triage"
    assert "--report" in nxt["command"]

    ctrl_curate = next(p for p in report_files if "control" in p.name)
    treat_curate = next(p for p in report_files if "treatment" in p.name)
    assert cli.main(["--workspace", str(ws), "triage", "--report", str(ctrl_curate)]) == 0
    assert cli.main([
        "--workspace", str(ws),
        "climb",
        "--round", f"base={ctrl_curate}",
        "--round", f"rules={treat_curate}",
        "--show",
    ]) == 0
    capsys.readouterr()


# ---------------------------------------------------------------------------
# 2. --workspace before & after subcommands + history CWD safety
# ---------------------------------------------------------------------------

def test_workspace_flag_works_before_and_after_and_history_never_polls_cwd(
    tmp_path, monkeypatch, capsys,
):
    cwd_dir = tmp_path / "empty_cwd"
    cwd_dir.mkdir()
    monkeypatch.chdir(cwd_dir)

    ws = tmp_path / "my_ws"
    db = _seed_emp_db(tmp_path / "shop.db")
    golds = _write_csv(tmp_path / "golds.csv", ["id", "gold_sql"], [("q1", "SELECT id FROM orders")])

    # Without --workspace, history refuses cleanly rather than reading CWD.
    rc_no_ws = cli.main(["history"])
    assert rc_no_ws == 2
    assert "history needs --workspace DIR" in capsys.readouterr().out
    assert not any(cwd_dir.iterdir())

    # --workspace AFTER subcommand works identically to BEFORE subcommand.
    assert cli.main(["gate", "--db", db, "--golds", str(golds), "--workspace", str(ws)]) == 0
    capsys.readouterr()
    assert (ws / "index.json").is_file()
    assert not any(cwd_dir.iterdir())

    # history --workspace DIR and --workspace DIR history both work and never touch CWD.
    assert cli.main(["history", "--workspace", str(ws)]) == 0
    out1 = capsys.readouterr().out
    assert cli.main(["--workspace", str(ws), "history"]) == 0
    out2 = capsys.readouterr().out
    assert out1 == out2
    assert not any(cwd_dir.iterdir())


# ---------------------------------------------------------------------------
# 3. *_routing.csv exclusion, ENAMETOOLONG safety, SCHEMA_VERSION validation
# ---------------------------------------------------------------------------

def test_routing_sidecars_do_not_break_fully_scored_bundle_or_history(tmp_path, capsys):
    db = _seed_emp_db(tmp_path / "shop.db")
    spec = _make_spec(tmp_path)
    questions = _write_csv(
        tmp_path / "q.csv",
        ["id", "question", "gold_sql"],
        [
            ("q1", "count orders", "SELECT COUNT(*) AS n FROM orders"),
            ("q2", "sum amount", "SELECT SUM(amount) AS s FROM orders"),
        ],
    )
    schema = tmp_path / "schema.txt"
    schema.write_text("CREATE TABLE orders (id INT, status TEXT, amount REAL);", encoding="utf-8")

    router_script = tmp_path / "cmd_router.py"
    router_script.write_text(
        "import json, sys\n"
        "req = json.load(sys.stdin)\n"
        "sql = 'SELECT COUNT(*) AS n FROM orders' if 'count' in req['question'] else 'SELECT SUM(amount) AS s FROM orders'\n"
        "print(json.dumps({'sql': sql, 'table': 'orders'}))\n",
        encoding="utf-8",
    )
    cmd = f"{sys.executable} {router_script}"
    ws = tmp_path / "ws"
    W = ["--workspace", str(ws)]
    rules = spec / "rules" / "00-revenue.md"

    base_out = tmp_path / "base.csv"
    ctx_out = tmp_path / "ctx.csv"
    assert cli.main(W + [
        "generate", "--questions", str(questions), "--schema", str(schema),
        "--backend", "command", "--command", cmd, "--out", str(base_out),
    ]) == 0
    assert (tmp_path / "base_routing.csv").is_file()
    assert cli.main(W + ["score", "--db", db, "--predictions", str(base_out)]) == 0

    assert cli.main(W + [
        "generate", "--questions", str(questions), "--schema", str(schema),
        "--context", str(rules),
        "--backend", "command", "--command", cmd, "--out", str(ctx_out),
    ]) == 0
    assert (tmp_path / "ctx_routing.csv").is_file()
    assert cli.main(W + ["score", "--db", db, "--predictions", str(ctx_out)]) == 0
    capsys.readouterr()

    index = workspace.rebuild_index(ws)
    assert len(index["arms"]) == 2
    for arm in index["arms"]:
        assert len(arm["predictions"]) == 1
        assert workspace.fully_scored(arm)
    assert index["pins"]["baseline"]
    assert index["pins"]["candidate"]

    assert cli.main(W + ["bundle"]) == 0
    assert cli.main(W + ["history"]) == 0
    capsys.readouterr()


def test_paths_in_and_record_run_handle_overlong_strings_without_oserror(tmp_path):
    long_arg = "x" * 600
    assert workspace._paths_in(long_arg) == []
    assert workspace._paths_in([long_arg, f"label={long_arg}"]) == []

    db = _seed_emp_db(tmp_path / "shop.db")
    q_csv = _write_csv(
        tmp_path / "q.csv",
        ["id", "question", "gold_sql"],
        [("q1", "count", "SELECT COUNT(*) AS n FROM orders")],
    )
    schema = tmp_path / "schema.txt"
    schema.write_text("CREATE TABLE orders (id INT);", encoding="utf-8")
    ws = tmp_path / "ws"
    rc = cli.main([
        "--workspace", str(ws),
        "generate",
        "--questions", str(q_csv),
        "--schema", str(schema),
        "--out", str(tmp_path / "out.csv"),
        "--backend", "echo",
        "--echo-response", f"SELECT COUNT(*) AS n FROM orders -- {'pad' * 120}",
    ])
    assert rc == 0


def test_schema_version_validation_on_read(tmp_path):
    ws = tmp_path / "ws"
    run_dir = ws / "runs" / "20260101-000000-gate"
    run_dir.mkdir(parents=True)
    (run_dir / "manifest.json").write_text(
        json.dumps({"schema_version": 999, "run_id": "20260101-000000-gate", "command": "gate"}),
        encoding="utf-8",
    )
    with pytest.raises(workspace.UnsupportedSchemaVersion):
        workspace.rebuild_index(ws)

    cache_file = tmp_path / "golds.json"
    cache_file.write_text(
        json.dumps({"schema_version": 99, "db": "x.db", "golds": {}}),
        encoding="utf-8",
    )
    with pytest.raises(workspace.UnsupportedSchemaVersion):
        workspace.load_gold_cache(cache_file, "x.db")


# ---------------------------------------------------------------------------
# 4. loop.py: fingerprint non-mutation, explicit review phase, golds > candidates, mine flags
# ---------------------------------------------------------------------------

def test_loop_fingerprint_does_not_mutate_index_mtime_or_create_index(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    assert not (ws / "index.json").exists()
    fp1 = loop.fingerprint(ws)
    assert not (ws / "index.json").exists()

    idx_path = ws / "index.json"
    idx_path.write_text(json.dumps({"schema_version": 1, "arms": [], "runs": []}), encoding="utf-8")
    before_ns = idx_path.stat().st_mtime_ns
    time.sleep(0.02)
    fp2 = loop.fingerprint(ws)
    assert fp1 == fp2
    assert idx_path.stat().st_mtime_ns == before_ns


def test_next_adds_review_phase_prioritizes_golds_over_candidates_and_valid_mine(tmp_path):
    ws = tmp_path / "ws"
    (ws / "dataset").mkdir(parents=True)
    db_file = ws / "shop.db"
    _seed_emp_db(db_file)

    # 1. Empty dataset: emitted mine command carries valid --all-datasets scope flag.
    first = loop.api_next(ws)
    assert first["state"] == "need_questions"
    assert first["command"][0] == "mine"
    assert "--all-datasets" in first["command"]

    # 2. Only candidates.csv exists: next proposes explicit review step (not gate on raw candidates).
    _write_csv(
        ws / "dataset" / "candidates.csv",
        ["id", "question", "gold_sql"],
        [("c1", "total orders", "SELECT COUNT(*) AS n FROM orders")],
    )
    rev_step = loop.api_next(ws)
    assert rev_step["step"] == "review"
    assert rev_step["state"] == "need_review"
    assert rev_step["command"][:2] == ["review", "--candidates"]

    # 3. Both candidates.csv and golds.csv exist: discover prioritizes golds.csv strictly.
    _write_csv(
        ws / "dataset" / "golds.csv",
        ["id", "question", "gold_sql"],
        [("g1", "total orders", "SELECT COUNT(*) AS n FROM orders")],
    )
    found = loop.discover(ws)
    assert found["questions"] == "dataset/golds.csv"
    gate_step = loop.api_next(ws)
    assert gate_step["state"] == "need_gate"
    assert "dataset/golds.csv" in gate_step["command"]


# ---------------------------------------------------------------------------
# 5. Parallel score loses 0 golds + JSONL checkpoint tail repair
# ---------------------------------------------------------------------------

def _score_worker(args_tuple: tuple[str, str, str, bool]) -> int:
    ws_dir, db_path, preds_path, hash_only = args_tuple
    argv = ["--workspace", ws_dir, "score", "--db", db_path, "--predictions", preds_path]
    if hash_only:
        argv.append("--hash-only-cache")
    return cli.main(argv)


def test_parallel_score_processes_lose_zero_golds_in_cache_with_0o600_and_hash_only(tmp_path):
    db = _seed_emp_db(tmp_path / "shop.db")
    ws = tmp_path / "ws"

    n_workers = 6
    pred_files: list[pathlib.Path] = []
    for idx in range(n_workers):
        p = _write_csv(
            tmp_path / f"preds_{idx}.csv",
            ["id", "question", "gold_sql", "pred_sql"],
            [(
                f"q{idx}",
                f"query {idx}",
                f"SELECT {idx} + COUNT(*) AS val FROM orders",
                f"SELECT {idx} + COUNT(*) AS val FROM orders",
            )],
        )
        pred_files.append(p)

    ctx = concurrent.futures.ProcessPoolExecutor(max_workers=n_workers)
    with ctx as pool:
        codes = list(pool.map(
            _score_worker,
            [(str(ws), db, str(p), True) for p in pred_files],
        ))
    assert all(c == 0 for c in codes)

    cache_path = ws / "cache" / "golds.json"
    stored = json.loads(cache_path.read_text(encoding="utf-8"))
    assert stored["mode"] == "hash-only"
    assert len(stored["golds"]) == n_workers
    for entry in stored["golds"].values():
        assert "rows" not in entry
        assert len(entry["rows_sha256"]) == 64
    if os.name != "nt":
        assert stat.S_IMODE(cache_path.stat().st_mode) == 0o600


def test_score_and_round_recover_from_corrupt_trailing_jsonl_checkpoint_lines(tmp_path):
    from context_lift.executor import SQLiteExecutor

    db = _seed_emp_db(tmp_path / "shop.db")
    preds = [
        ("q1", "a", "SELECT 1 AS v", "SELECT 1 AS v"),
        ("q2", "b", "SELECT 2 AS v", "SELECT 2 AS v"),
    ]
    ckpt_jsonl = tmp_path / "score_ckpt.jsonl"
    first_report = evaluate(SQLiteExecutor(db), preds[:1], checkpoint=ckpt_jsonl)
    assert first_report.n_scored == 1
    # Simulate sudden SIGINT / power loss mid-line.
    with ckpt_jsonl.open("a", encoding="utf-8") as handle:
        handle.write('{"id":"q2","verdict":"MA')

    class _NoQ1Exec:
        def __init__(self):
            self.inner = SQLiteExecutor(db)
            self.seen = []

        def execute(self, sql):
            self.seen.append(sql)
            return self.inner.execute(sql)

    rec = _NoQ1Exec()
    resumed = evaluate(rec, preds, checkpoint=ckpt_jsonl)
    assert resumed.n_scored == 2
    assert resumed.execution.point == 1.0
    assert rec.seen == ["SELECT 2 AS v"]

    # Round JSONL checkpoint truncated-tail recovery.
    round_ckpt = tmp_path / "round_ckpt.jsonl"
    golds = [Gold("q1", "a?", "SELECT 1 AS v"), Gold("q2", "b?", "SELECT 2 AS v")]
    ctrl = Arm(label="ctrl")
    treat = Arm(label="treat", system_instruction="- rule")
    round_ckpt.write_text(
        json.dumps({"arm": ctrl.arm_id, "id": "q1#rep0", "pred_sql": "SELECT 1 AS v"}) + "\n"
        '{"arm": "' + ctrl.arm_id + '", "id": "q2#rep0", "pre',
        encoding="utf-8",
    )
    calls: list[tuple[str, str]] = []

    def ask(qid: str, question: str, arm: Arm) -> Prediction:
        calls.append((arm.arm_id, qid))
        return Prediction(question_id=qid, arm_id=arm.arm_id, pred_sql="SELECT 2 AS v")

    res = run_round(
        golds,
        ctrl,
        treat,
        ask,
        SQLiteExecutor(db),
        k=1,
        holdout_fraction=0.5,
        target_lift=100.0,
        force_underpowered=True,
        checkpoint=round_ckpt,
    )
    assert (ctrl.arm_id, "q1#rep0") not in calls
    assert res.holdout is not None


# ---------------------------------------------------------------------------
# 6. SDK extensibility, telemetry, REFUSED triage bucket, classes --db pre-check, config
# ---------------------------------------------------------------------------

def test_command_runner_multiturn_telemetry_and_refused_verdict_and_triage(tmp_path, capsys):
    db = _seed_emp_db(tmp_path / "shop.db")
    spec = _make_spec(tmp_path)
    gold_rows = [
        ("q1", "complete count", "SELECT COUNT(*) AS n FROM orders WHERE status = 'Complete'"),
        ("q2", "refuse me", "SELECT COUNT(*) AS n FROM orders"),
        ("q3", "sum amount", "SELECT SUM(amount) AS s FROM orders"),
        ("q4", "avg amount", "SELECT AVG(amount) AS a FROM orders"),
    ] + [
        (f"q{i}", f"sum amount {i}", "SELECT SUM(amount) AS s FROM orders")
        for i in range(5, 13)
    ]
    golds = _write_csv(
        tmp_path / "golds.csv",
        ["id", "question", "gold_sql"],
        gold_rows,
    )
    curate_ids = tmp_path / "curate_ids.txt"
    holdout_ids = tmp_path / "holdout_ids.txt"
    curate_ids.write_text("q1\nq2\nq3\nq4\nq5\nq6\n", encoding="utf-8")
    holdout_ids.write_text("q7\nq8\nq9\nq10\nq11\nq12\n", encoding="utf-8")
    agent = tmp_path / "agent.py"
    agent.write_text(
        "import json, sys\n"
        "req = json.load(sys.stdin)\n"
        "q = req['question']\n"
        "if 'refuse' in q:\n"
        "    print(json.dumps({'sql': None, 'refused': True, 'error_class': 'REFUSED', 'turns': 2, 'tool_calls': [{'name': 'inspect'}], 'clarification_asked': True, 'cost_usd': 0.015, 'note': 'ambiguous term'}))\n"
        "elif 'complete' in q:\n"
        "    print(json.dumps({'sql': \"SELECT COUNT(*) AS n FROM orders WHERE status = 'Complete'\", 'turns': 3, 'tool_calls': [{'name': 'schema'}], 'cost_usd': 0.02}))\n"
        "else:\n"
        "    print(json.dumps({'sql': 'SELECT SUM(amount) AS s FROM orders', 'turns': 1}))\n",
        encoding="utf-8",
    )
    cmd = f"{sys.executable} {agent}"
    run_csv = tmp_path / "round_rows.csv"
    save_rep = tmp_path / "treat_report.json"

    rc = cli.main([
        "round",
        "--db", db,
        "--spec", str(spec),
        "--golds", str(golds),
        "--curate-ids", str(curate_ids),
        "--holdout-ids", str(holdout_ids),
        "--backend", "command",
        "--command", cmd,
        "--target-lift", "100",
        "--yes", "--budget", "5", "--usd-per-call", "0.01",
        "--run-out", str(run_csv),
        "--save-report", str(save_rep),
    ])
    capsys.readouterr()
    assert rc == 0

    rows = list(csv.DictReader(run_csv.open(encoding="utf-8")))
    refused_rows = [r for r in rows if "q2" in r["id"]]
    assert refused_rows
    for rr in refused_rows:
        assert rr["verdict"] == REFUSED
        assert rr["correct"] == "False"
        assert rr["error_class"] == REFUSED
        assert rr["turns"] == "2"
        assert rr["clarification_asked"] == "True"
        assert float(rr["cost_usd"]) == pytest.approx(0.015)

    # Triage classifies REFUSED distinctly from DID_NOT_RUN.
    assert REFUSED in VERDICT_MEANINGS
    assert cli.main(["triage", "--report", str(save_rep), "--json"]) == 0
    triaged = json.loads(capsys.readouterr().out)
    q2_bucket = next((c["bucket"] for c in triaged["classified"] if c["id"].startswith("q2")), None)
    if q2_bucket is not None:
        assert q2_bucket == triage.REFUSED

    # classes & bisect accept PromptRunner/echo cleanly.
    assert cli.main([
        "classes",
        "--spec", str(spec),
        "--golds", str(golds),
        "--db", db,
        "--backend", "echo",
        "--echo-response", "SELECT COUNT(*) AS n FROM orders",
        "--run",
    ]) == 0
    capsys.readouterr()


def test_classes_run_validates_db_before_confirm_paid(tmp_path, monkeypatch, capsys):
    spec = _make_spec(tmp_path)
    golds = _write_csv(tmp_path / "golds.csv", ["id", "question", "gold_sql"], [("q1", "n?", "SELECT 1 AS n")])
    confirm_calls = []

    def spy_confirm(*args, **kwargs):
        confirm_calls.append(True)
        raise AssertionError("confirm_paid must NOT be called when --db is missing!")

    monkeypatch.setattr("context_lift.confirm.confirm_paid", spy_confirm)
    rc = cli.main([
        "classes",
        "--spec", str(spec),
        "--golds", str(golds),
        "--run", "--yes", "--budget", "5",
    ])
    out = capsys.readouterr().out
    assert rc == 2
    assert "needs --db" in out
    assert confirm_calls == []


def test_contextlift_yaml_supplies_defaults_while_cli_flags_override(tmp_path, monkeypatch, capsys):
    db_cfg = _seed_emp_db(tmp_path / "cfg.db")
    db_cli = _seed_emp_db(tmp_path / "cli.db")
    golds = _write_csv(
        tmp_path / "golds.csv",
        ["id", "question", "gold_sql"],
        [("q1", "count orders", "SELECT COUNT(*) AS n FROM orders")],
    )
    (tmp_path / "contextlift.yaml").write_text(
        f"db: {db_cfg}\n"
        f"golds: {golds}\n"
        "workspace: ./cfg_ws\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    # Uses db, golds, and workspace from contextlift.yaml when omitted on CLI.
    assert cli.main(["gate"]) == 0
    assert (tmp_path / "cfg_ws" / "index.json").is_file()
    capsys.readouterr()

    # Explicit CLI --db and --workspace override contextlift.yaml.
    cli_ws = tmp_path / "cli_ws"
    assert cli.main(["gate", "--db", db_cli, "--workspace", str(cli_ws)]) == 0
    assert (cli_ws / "index.json").is_file()
    capsys.readouterr()


def test_round_tables_of_supports_one_and_two_part_tables_and_drops_ctes():
    one_part_arm = Arm(label="local", tables=["orders"])
    assert _tables_of("SELECT * FROM orders", one_part_arm) == {"orders"}
    assert _tables_of(
        "WITH tmp AS (SELECT * FROM orders) SELECT * FROM tmp",
        one_part_arm,
    ) == {"orders"}
    assert _tables_of("SELECT * FROM missing_tbl", one_part_arm) == {"missing_tbl"}

    two_part_arm = Arm(label="duck", tables=["finance.orders"])
    assert _tables_of("SELECT * FROM finance.orders", two_part_arm) == {"finance.orders"}
    assert _tables_of("SELECT * FROM orders", two_part_arm) == {"finance.orders"}


def test_identity_stage_and_loop_jobs_concurrency_smoke():
    errors: list[BaseException] = []

    def hammer(i: int) -> None:
        try:
            for k in range(50):
                identity.set_stage(f"stage_{i}_{k}")
                _ = identity.stage()
                _ = identity.job_labels()
                with loop._JOBS_LOCK:
                    loop.JOBS[f"job_{i}"] = loop.Job(f"job_{i}", [["echo", "ok"]])
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=hammer, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    with loop._JOBS_LOCK:
        for i in range(6):
            loop.JOBS.pop(f"job_{i}", None)
    assert errors == []
