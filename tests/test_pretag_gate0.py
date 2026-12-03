# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Pre-tag polish Gate 0 regression tests.

Covers:
- B-1: DuckDB >= 2.0.1 engine metadata blocking (`current_setting`, `duckdb_*`)
  and `commit.gpgsign=false` on git test commits.
- B-2: Pure-stdlib `contextlift demo` JSON schema + all 3 follow-ups exit 0
  with a real scored holdout verdict (no `INVALID`, no `pyyaml`).
- NEW-VM-04 / ux NEW-05 / R2-02: `pr-summary` ingestion of real `round --out`,
  `ablate --json`, and `attribute --json` outputs, Markdown/mention/comment
  escaping, and GitHub PR gate workflow enforcement.
- N1 / CR-5 / secret_scan: SQL leakage token boundaries, schema qualifier
  stripping, BigQuery double-quoted literals, removal of lingering arXiv
  comment in `semantic.py`, and fail-closed empty git index guard in
  `secret_scan.py`.
"""
from __future__ import annotations

import csv
import dataclasses
import io
import json
import os
import pathlib
import shlex
import sqlite3
import subprocess
import sys

import pytest
import yaml

from context_lift import cli, demo
from context_lift.ablate import ablate, verdict_word
from context_lift.attribute import attribute, parse_rules
from context_lift.executor import DuckDBExecutor, read_only_violation
from context_lift.harness import EvalReport, QuestionResult, save_report
from context_lift.leakage import check_leakage, normalize_sql
from context_lift.metrics import proportion
from context_lift.pr_summary import PR_COMMENT_MARKER, format_pr_summary
from context_lift.secret_scan import load_patterns, run_scan, tree_hits

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# B-1: DuckDB >= 2.0.1 metadata/catalog lockdown & git test signing hygiene
# ---------------------------------------------------------------------------

def test_b1_duckdb_executor_blocks_current_setting_and_duckdb_catalogs(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    db_path = tmp_path / "gate0.duckdb"
    con = duckdb.connect(str(db_path))
    try:
        con.execute("CREATE TABLE emp (id INT, name VARCHAR)")
        con.execute("INSERT INTO emp VALUES (1, 'ann'), (2, 'bob')")
        con.execute("CREATE TABLE cfg (id INT, current_setting VARCHAR)")
        con.execute("INSERT INTO cfg VALUES (1, 'ok')")
    finally:
        con.close()

    ex = DuckDBExecutor(str(db_path))

    # Normal reads and ordinary columns named `current_setting` remain valid
    ok_emp = ex.execute("SELECT id, name FROM emp ORDER BY id")
    assert ok_emp.ok and len(ok_emp.rows) == 2
    ok_col = ex.execute("SELECT current_setting FROM cfg")
    assert ok_col.ok and ok_col.rows == [{"current_setting": "ok"}]

    # Engine metadata functions and duckdb_* catalog tables/functions are blocked
    for blocked_sql in (
        "SELECT current_setting('threads')",
        "SELECT main.current_setting('enable_external_access')",
        "SELECT * FROM duckdb_secrets()",
        "SELECT * FROM duckdb_tables()",
        "SELECT * FROM duckdb_tables",
        "SELECT * FROM main.duckdb_tables",
        "SELECT * FROM duckdb_columns()",
        "SELECT * FROM duckdb_columns",
        "SELECT * FROM duckdb_views()",
        "SELECT * FROM duckdb_views",
        "SELECT * FROM duckdb_schemas()",
        "SELECT * FROM emp, duckdb_tables",
        "FROM duckdb_columns",
    ):
        assert read_only_violation(blocked_sql, dialect="duckdb") is not None, (
            f"read_only_violation allowed: {blocked_sql!r}"
        )
        res = ex.execute(blocked_sql)
        assert not res.ok, f"DuckDBExecutor.execute allowed: {blocked_sql!r}"
        assert "rejected" in (res.error or "").lower()


def test_b1_git_commit_calls_in_tests_disable_signing():
    for rel in (
        "tests/test_m1_wiring.py",
        "tests/test_security_guardrails.py",
        "tests/test_workspace_git_exposure.py",
    ):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        commit_lines = [line for line in text.splitlines() if '"commit"' in line]
        assert commit_lines, f"expected git commit call in {rel}"
        for line in commit_lines:
            assert "commit.gpgsign=false" in line, (
                f"git commit in {rel} missing commit.gpgsign=false: {line.strip()}"
            )


# ---------------------------------------------------------------------------
# B-2: Dependency-free wheel demo follow-ups (no pyyaml, no INVALID verdict)
# ---------------------------------------------------------------------------

def test_b2_demo_followups_run_without_pyyaml_and_score_holdout(tmp_path, monkeypatch, capsys):
    demo_dir = tmp_path / "demo_pure_stdlib"
    stale_yaml = demo_dir / "spec" / "schema" / "demo.main.order_items.yaml"
    stale_yaml.parent.mkdir(parents=True, exist_ok=True)
    stale_yaml.write_text("description: stale yaml from older version\n", encoding="utf-8")

    # Simulate a pure-stdlib wheel install with no pyyaml available
    monkeypatch.setitem(sys.modules, "yaml", None)

    printed: list[str] = []
    assert demo.run(printed.append, workdir=demo_dir) == 0

    assert (demo_dir / "spec" / "schema" / "demo.main.order_items.json").is_file()
    assert not stale_yaml.exists()

    commands = [
        shlex.split(line.strip())[1:]
        for line in printed
        if line.strip().startswith("contextlift ")
        and not line.strip().startswith("contextlift demo")
    ]
    assert len(commands) == 3

    for idx, argv in enumerate(commands, 1):
        capsys.readouterr()
        rc = cli.main(argv)
        out = capsys.readouterr()
        assert rc == 0, f"follow-up #{idx} failed (rc={rc}):\n{out.out}\n{out.err}"
        if idx == 2:
            assert "verdict: INVALID" not in out.out
            assert ", 0 answers scored" not in out.out
            assert "verdict: REAL GAIN" in out.out
            assert "safety: SAFE" in out.out
            assert "60 answers scored" in out.out


def test_b2_makefile_check_wheel_exercises_all_three_followups():
    makefile = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
    start = makefile.index("check-wheel:")
    end = makefile.index("\nclean:", start)
    target = makefile[start:end]
    assert 'find_spec("yaml") is None' in target
    assert "len(cmds) == 3" in target
    assert "verdict: INVALID" in target


# ---------------------------------------------------------------------------
# NEW-VM-04 / ux NEW-05 / R2-02: pr-summary ingestion, escaping, PR workflow
# ---------------------------------------------------------------------------

def test_pr_summary_ingests_real_round_out_end_to_end(tmp_path, capsys):
    demo_dir = tmp_path / "demo_round"
    printed: list[str] = []
    assert demo.run(printed.append, workdir=demo_dir) == 0
    commands = [
        shlex.split(line.strip())[1:]
        for line in printed
        if line.strip().startswith("contextlift ")
        and not line.strip().startswith("contextlift demo")
    ]
    round_json = tmp_path / "round_out.json"
    capsys.readouterr()
    rc_round = cli.main(commands[1] + ["--out", str(round_json)])
    assert rc_round == 0
    assert round_json.is_file()
    round_payload = json.loads(round_json.read_text(encoding="utf-8"))
    rd = round_payload["round"]
    assert rd["without_rate"] == pytest.approx(2 / 9, abs=1e-4)
    assert rd["with_rate"] == pytest.approx(1.0, abs=1e-4)
    assert rd["holdout"]["control_rate"] == pytest.approx(2 / 9, abs=1e-4)
    assert rd["holdout"]["treatment_rate"] == pytest.approx(1.0, abs=1e-4)
    assert rd["curate"]["control_rate"] == pytest.approx(8 / 21, abs=1e-4)
    assert rd["curate"]["treatment_rate"] == pytest.approx(1.0, abs=1e-4)
    assert rd["control_rate"]["point"] == pytest.approx(10 / 30, abs=1e-4)

    capsys.readouterr()
    rc_md = cli.main(["pr-summary", "--report", str(round_json), "--format", "markdown"])
    md = capsys.readouterr().out
    assert rc_md == 0
    assert PR_COMMENT_MARKER in md
    assert "NOT RUN" not in md
    assert "**REAL GAIN**" in md
    assert "+77.8 pts" in md
    assert "95% CI:" in md
    assert "over 9 question(s)" in md
    assert "| Strict | 22.2% | 100.0% | +77.8 pts |" in md
    assert "| Strict | n/a |" not in md
    assert "Leakage check: PASS" in md
    assert "Context lint: PASS" in md

    capsys.readouterr()
    rc_json = cli.main(["pr-summary", "--report", str(round_json), "--format", "json"])
    parsed = json.loads(capsys.readouterr().out)
    assert rc_json == 0
    assert parsed["verdict"]["ruling"] == "REAL GAIN"
    assert parsed["verdict"]["without_rate"] == pytest.approx(2 / 9, abs=1e-4)
    assert parsed["verdict"]["with_rate"] == pytest.approx(1.0, abs=1e-4)
    assert parsed["verdict"]["lift"] == pytest.approx(7 / 9, abs=1e-4)
    assert parsed["verdict"]["n_questions"] == 9
    assert parsed["safety"]["leakage_clean"] is True
    assert parsed["safety"]["lint_passed"] is True
    assert parsed["accuracy"]["strict"]["without"] == pytest.approx(2 / 9, abs=1e-4)
    assert parsed["accuracy"]["strict"]["with"] == pytest.approx(1.0, abs=1e-4)
    assert parsed["accuracy"]["strict"]["lift"] == pytest.approx(7 / 9, abs=1e-4)


def test_pr_summary_round_out_zero_baseline_renders_numeric_percentages(tmp_path, capsys):
    round_json = tmp_path / "round_zero_base.json"
    round_json.write_text(
        json.dumps({
            "round": {
                "verdict": "REAL GAIN",
                "reason": "the held-out questions moved +100.0 points (p = 0.0039), and they were read once",
                "lift_pp": 100.0,
                "n_curate": 20,
                "n_holdout": 9,
                "n_scored_holdout": 9,
                "holdout": {
                    "control_rate": 0.0,
                    "treatment_rate": 1.0,
                    "lift_pp": 100.0,
                    "n_scored": 9,
                },
                "curate": {
                    "control_rate": 0.1,
                    "treatment_rate": 0.9,
                    "lift_pp": 80.0,
                    "n_scored": 20,
                },
            },
            "gates": [["leak", True, "0 leaked"], ["lint", True, "clean"]],
        }),
        encoding="utf-8",
    )

    capsys.readouterr()
    rc = cli.main(["pr-summary", "--report", str(round_json), "--format", "markdown"])
    md = capsys.readouterr().out
    assert rc == 0
    assert "| Strict | 0.0% | 100.0% | +100.0 pts |" in md
    assert "| Strict | n/a |" not in md


def test_pr_summary_stdin_piping_from_ablate_json(tmp_path, monkeypatch, capsys):
    ids = [f"q{i}" for i in range(1, 11)]
    base_report = tmp_path / "base_report.json"
    ctx_report = tmp_path / "ctx_report.json"
    save_report(_make_eval_report([(qid, qid in ("q1", "q2")) for qid in ids]), base_report)
    save_report(_make_eval_report([(qid, qid != "q10") for qid in ids]), ctx_report)

    lint_json = tmp_path / "lint.json"
    lint_json.write_text(json.dumps({"passed": True, "findings": []}), encoding="utf-8")

    # 1. Real CLI `ablate --json` output piped into `pr-summary --format markdown`
    capsys.readouterr()
    rc_ab = cli.main([
        "ablate",
        "--without-report", str(base_report),
        "--with-report", str(ctx_report),
        "--json",
    ])
    ablate_stdout = capsys.readouterr().out
    assert rc_ab == 0
    assert json.loads(ablate_stdout)["n_questions"] == 10

    monkeypatch.setattr(sys, "stdin", io.StringIO(ablate_stdout))
    capsys.readouterr()
    rc_pipe = cli.main(["pr-summary", "--lint", str(lint_json), "--format", "markdown"])
    md_pipe = capsys.readouterr().out
    assert rc_pipe == 0
    assert PR_COMMENT_MARKER in md_pipe
    assert "NOT RUN" not in md_pipe
    assert "**REAL GAIN**" in md_pipe
    assert "| Strict | 20.0% | 90.0% | +70.0 pts |" in md_pipe
    assert "95% CI:" in md_pipe
    assert "Question flips: fixed 7, broke 0" in md_pipe
    assert "Context lint: PASS" in md_pipe

    # 2. Explicit `--report -` with piped JSON
    monkeypatch.setattr(sys, "stdin", io.StringIO(ablate_stdout))
    capsys.readouterr()
    rc_dash = cli.main(["pr-summary", "--report", "-", "--format", "markdown"])
    md_dash = capsys.readouterr().out
    assert rc_dash == 0
    assert "**REAL GAIN**" in md_dash
    assert "| Strict | 20.0% | 90.0% | +70.0 pts |" in md_dash

    # 3. End-to-end subprocess pipe: `ablate --json ... | pr-summary --format markdown`
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src") + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    ab_proc = subprocess.run(
        [
            sys.executable, "-m", "context_lift.cli",
            "ablate",
            "--without-report", str(base_report),
            "--with-report", str(ctx_report),
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    pr_proc = subprocess.run(
        [sys.executable, "-m", "context_lift.cli", "pr-summary", "--format", "markdown"],
        input=ab_proc.stdout,
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    assert PR_COMMENT_MARKER in pr_proc.stdout
    assert "**REAL GAIN**" in pr_proc.stdout
    assert "| Strict | 20.0% | 90.0% | +70.0 pts |" in pr_proc.stdout

    # 4. `ablate --ids ... --json` keeps stdout pure JSON so piping works with `--ids`
    ids_file = tmp_path / "ids.txt"
    ids_file.write_text("\n".join(ids) + "\n", encoding="utf-8")
    capsys.readouterr()
    rc_ids = cli.main([
        "ablate",
        "--without-report", str(base_report),
        "--with-report", str(ctx_report),
        "--ids", str(ids_file),
        "--json",
    ])
    ids_cap = capsys.readouterr()
    assert rc_ids == 0
    assert json.loads(ids_cap.out)["n_questions"] == 10

    # 5. Backward-compatible empty non-TTY stdin and TTY stdin without `--report`
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    capsys.readouterr()
    assert cli.main(["pr-summary", "--format", "markdown"]) == 0
    assert "**NOT RUN**" in capsys.readouterr().out

    class _FakeTty:
        def isatty(self) -> bool:
            return True

        def read(self) -> str:
            raise AssertionError("pr-summary must not block reading from an interactive TTY")

    monkeypatch.setattr(sys, "stdin", _FakeTty())
    capsys.readouterr()
    assert cli.main(["pr-summary", "--format", "markdown"]) == 0
    assert "**NOT RUN**" in capsys.readouterr().out

    # 6. Explicit `--report -` fails cleanly on empty stdin, and piped bad JSON fails cleanly
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    capsys.readouterr()
    assert cli.main(["pr-summary", "--report", "-", "--format", "markdown"]) == 2
    assert "empty input" in capsys.readouterr().err.lower()

    monkeypatch.setattr(sys, "stdin", io.StringIO("not valid json"))
    capsys.readouterr()
    assert cli.main(["pr-summary", "--format", "markdown"]) == 2
    assert "parse json" in capsys.readouterr().err.lower()


def _make_eval_report(outcomes: list[tuple[str, bool]]) -> EvalReport:
    results = [
        QuestionResult(
            id=qid,
            question=f"question {qid}",
            verdict="MATCH" if ok else "MISMATCH",
            execution_correct=ok,
            adjusted_correct=ok,
            judged=False,
            judge_verdict="",
            detail="",
        )
        for qid, ok in outcomes
    ]
    k = sum(1 for _, ok in outcomes if ok)
    rate = proportion(k, len(outcomes))
    return EvalReport(
        results=results,
        n_total=len(outcomes),
        n_scored=len(outcomes),
        n_excluded=0,
        execution=rate,
        adjusted=rate,
    )


def test_pr_summary_ingests_real_ablate_and_attribute_json(tmp_path, capsys):
    # 10 questions: baseline gets 2/10, candidate fixes 7 (9/10 -> p = 0.0156 -> REAL GAIN)
    ids = [f"q{i}" for i in range(1, 11)]
    base_outcomes = [(qid, qid in ("q1", "q2")) for qid in ids]
    ctx_outcomes = [(qid, qid != "q10") for qid in ids]
    tol_base = [(qid, qid in ("q1", "q2", "q3")) for qid in ids]
    tol_ctx = [(qid, True) for qid in ids]

    strict_ab = ablate(_make_eval_report(base_outcomes), _make_eval_report(ctx_outcomes))
    tol_ab = ablate(_make_eval_report(tol_base), _make_eval_report(tol_ctx))
    expected_word, _ = verdict_word(strict_ab)
    assert expected_word == "REAL GAIN"

    strict_path = tmp_path / "ablate_strict.json"
    tol_path = tmp_path / "ablate_tol.json"
    strict_path.write_text(json.dumps(dataclasses.asdict(strict_ab), indent=2), encoding="utf-8")
    tol_path.write_text(json.dumps(dataclasses.asdict(tol_ab), indent=2), encoding="utf-8")

    # Build a real AttributionReport serialized identically to `attribute --json`
    rules_md = '- "active revenue" -> orders.status\n'
    without_sql = {qid: "SELECT SUM(sale_price) FROM orders" for qid in ids}
    with_sql = {
        qid: "SELECT SUM(sale_price) FROM orders WHERE orders.status = 'Complete'"
        for qid in ids
    }
    attr_report = attribute(strict_ab, without_sql, with_sql, parse_rules(rules_md))
    attr_path = tmp_path / "attribute.json"
    attr_path.write_text(json.dumps(dataclasses.asdict(attr_report), indent=2), encoding="utf-8")

    cost_path = tmp_path / "cost.json"
    cost_path.write_text(json.dumps({"without_usd": 0.40, "with_usd": 0.45}), encoding="utf-8")

    capsys.readouterr()
    rc = cli.main([
        "pr-summary",
        "--report", str(strict_path),
        "--tolerate-report", str(tol_path),
        "--attribution", str(attr_path),
        "--cost", str(cost_path),
        "--format", "markdown",
    ])
    md = capsys.readouterr().out
    assert rc == 0
    assert "NOT RUN" not in md
    assert "**REAL GAIN**" in md
    assert "+70.0 pts" in md
    assert "95% CI:" in md
    assert "20.0%" in md and "90.0%" in md
    assert "30.0%" in md and "100.0%" in md
    assert "Extra-column formatting gap" in md
    assert "$0.2000" in md and "$0.0500" in md
    assert "No AST-attributed rule diffs recorded." not in md
    assert "active revenue" in md
    assert "orders" in md and "status" in md


def test_pr_summary_ingests_real_gate_json_clean_and_defective(tmp_path, capsys):
    db_path = tmp_path / "gate_pr.db"
    con = sqlite3.connect(db_path)
    try:
        con.execute("CREATE TABLE orders (id INT, status TEXT, amount REAL)")
        con.executemany(
            "INSERT INTO orders VALUES (?, ?, ?)",
            [(1, "Complete", 100.0), (2, "Cancelled", 40.0), (3, "Complete", 60.0)],
        )
        con.commit()
    finally:
        con.close()

    def _write_golds(path: pathlib.Path, rows: list[tuple[str, str, str]]) -> pathlib.Path:
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["id", "question", "gold_sql"])
            writer.writerows(rows)
        return path

    # 1. Clean golds: `gate --json` exits 0 with `"defects": []` (no `"ok"` key)
    clean_golds = _write_golds(
        tmp_path / "clean_golds.csv",
        [
            ("g1", "total completed amount", "SELECT SUM(amount) AS total FROM orders WHERE status = 'Complete'"),
            ("g2", "count all orders", "SELECT COUNT(*) AS n FROM orders"),
        ],
    )
    capsys.readouterr()
    rc_clean = cli.main(["gate", "--db", str(db_path), "--golds", str(clean_golds), "--timeout", "60", "--json"])
    clean_out = capsys.readouterr().out
    assert rc_clean == 0
    clean_rows = json.loads(clean_out)
    assert isinstance(clean_rows, list) and len(clean_rows) == 2
    assert all("ok" not in row and row.get("defects") == [] for row in clean_rows)

    clean_gate_json = tmp_path / "gate_clean.json"
    clean_gate_json.write_text(clean_out, encoding="utf-8")

    capsys.readouterr()
    rc_pr_clean = cli.main(["pr-summary", "--safety", str(clean_gate_json), "--format", "markdown"])
    md_clean = capsys.readouterr().out
    assert rc_pr_clean == 0
    assert "- Answer-key gate defects flagged: 0" in md_clean

    capsys.readouterr()
    rc_pr_clean_j = cli.main(["pr-summary", "--safety", str(clean_gate_json), "--format", "json"])
    assert rc_pr_clean_j == 0
    assert json.loads(capsys.readouterr().out)["safety"]["gate_flagged"] == 0

    # 2. Defective gold: `gate --json` exits 1 with 1 clean row and 1 defective row
    bad_golds = _write_golds(
        tmp_path / "bad_golds.csv",
        [
            ("g1", "total completed amount", "SELECT SUM(amount) AS total FROM orders WHERE status = 'Complete'"),
            ("g_bad", "broken query", "SELECT SUM(amount) FROM nonexistent_orders_table"),
        ],
    )
    capsys.readouterr()
    rc_bad = cli.main(["gate", "--db", str(db_path), "--golds", str(bad_golds), "--timeout", "60", "--json"])
    bad_out = capsys.readouterr().out
    assert rc_bad == 1
    bad_rows = json.loads(bad_out)
    assert isinstance(bad_rows, list) and len(bad_rows) == 2
    assert sum(1 for row in bad_rows if row.get("defects")) == 1

    bad_gate_json = tmp_path / "gate_bad.json"
    bad_gate_json.write_text(bad_out, encoding="utf-8")

    capsys.readouterr()
    rc_pr_bad = cli.main(["pr-summary", "--safety", str(bad_gate_json), "--format", "markdown"])
    md_bad = capsys.readouterr().out
    assert rc_pr_bad == 0
    assert "- Answer-key gate defects flagged: 1" in md_bad

    capsys.readouterr()
    rc_pr_bad_j = cli.main(["pr-summary", "--safety", str(bad_gate_json), "--format", "json"])
    assert rc_pr_bad_j == 0
    assert json.loads(capsys.readouterr().out)["safety"]["gate_flagged"] == 1

    # 3. Wrapper-dict and explicit `"ok"` shapes behave identically to list-of-dicts
    wrapper_clean = tmp_path / "wrapper_clean.json"
    wrapper_clean.write_text(json.dumps({"findings": clean_rows}), encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["pr-summary", "--safety", str(wrapper_clean), "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["safety"]["gate_flagged"] == 0

    wrapper_bad = tmp_path / "wrapper_bad.json"
    wrapper_bad.write_text(json.dumps({"findings": bad_rows}), encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["pr-summary", "--safety", str(wrapper_bad), "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["safety"]["gate_flagged"] == 1

    explicit_ok_rows = [
        {"gold_id": "g1", "ok": True, "defects": ["IGNORED_WHEN_OK_TRUE"]},
        {"gold_id": "g2", "ok": False, "defects": []},
    ]
    explicit_ok_list = tmp_path / "explicit_ok_list.json"
    explicit_ok_list.write_text(json.dumps(explicit_ok_rows), encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["pr-summary", "--safety", str(explicit_ok_list), "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["safety"]["gate_flagged"] == 1

    direct_wrapped = json.loads(format_pr_summary(safety={"gate": bad_rows}, fmt="json"))
    assert direct_wrapped["safety"]["gate_flagged"] == 1
    direct_ok_wrapped = json.loads(format_pr_summary(safety={"results": explicit_ok_rows}, fmt="json"))
    assert direct_ok_wrapped["safety"]["gate_flagged"] == 1


def test_r2_02_pr_summary_escapes_mentions_html_and_comment_markers():
    md = format_pr_summary(
        fmt="markdown",
        title="Summary for @octocat <script>alert(1)</script> <!-- fake -->",
        domain="fin`ance @org/admins <!-- x -->",
        verdict={
            "ruling": "REAL GAIN <!-- spoof -->",
            "lift": 0.25,
            "n_questions": 20,
            "fixed_ids": ["q1"],
            "broke_ids": ["q2 @security-team <img src=x>"],
            "caveats": ["Notify @all & see <!-- marker -->\n### Injected"],
        },
        safety={
            "lint_passed": False,
            "lint_refusals": 1,
            "leakage_clean": False,
            "leaked_ids": ["q9 @eng-team <svg>"],
        },
        conflicts=[{
            "severity": "REFUSE",
            "check": "cross-domain conflict",
            "where": "Active @team | <a href='x'>link</a>",
            "detail": "a & b <!-- contextlift-pr-summary --> -->\n| col",
        }],
        rule_diffs=[{
            "file": "rules/@ops.md",
            "action": "modified",
            "rule": "Use @owner <tag> | <!-- end -->",
            "fixed": ["q1"],
            "broke": ["q2"],
            "tables": ["orders"],
            "columns": ["status"],
        }],
    )

    # Exactly one HTML comment open and one close: line 1 marker only
    assert md.startswith(PR_COMMENT_MARKER + "\n")
    assert md.count("<!--") == 1
    assert md.count("-->") == 1

    # No raw @mentions that would trigger GitHub notifications
    for handle in ("@octocat", "@org/admins", "@security-team", "@all", "@eng-team", "@team", "@ops", "@owner"):
        assert handle not in md, f"unescaped GitHub mention found: {handle}"

    # No raw HTML tags or injected Markdown headings
    assert "<script>" not in md
    assert "<img" not in md
    assert "<svg>" not in md
    assert "<a href" not in md
    assert "<tag>" not in md
    assert "\n### Injected" not in md
    assert "&lt;script&gt;" in md
    assert "&amp;" in md

    # Human writing style check: zero em-dashes, zero en-dashes, zero emojis
    assert "\u2014" not in md and "\u2013" not in md
    for ch in md:
        assert ord(ch) < 0x1F300


def test_r2_02_github_pr_gate_filters_bot_comments_and_enforces_gate_exit():
    workflow_path = REPO_ROOT / ".github" / "workflows" / "contextlift-pr-gate.yml"
    text = workflow_path.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    assert isinstance(data, dict)

    assert "c.user.login === 'github-actions[bot]'" in text
    assert "steps.offline_eval.outputs.gate_exit != '0'" in text
    assert 'exit "$GATE_EXIT"' in text or "exit \"${{ steps.offline_eval.outputs.gate_exit }}\"" in text
    assert "\u2014" not in text and "\u2013" not in text


# ---------------------------------------------------------------------------
# Item 6 standalone modules: leakage (N1), semantic (CR-5), secret_scan
# ---------------------------------------------------------------------------

def test_n1_leakage_enforces_token_boundaries_for_identifiers():
    gold = ("g1", "count orders", "SELECT COUNT(*) FROM orders")

    # Must NOT false-positive on identifier prefixes or suffixes
    for non_leak_sql in (
        "SELECT COUNT(*) FROM orders_archive",
        "SELECT COUNT(*) FROM orders_2025",
        "SELECT COUNT(*) FROM my_orders",
    ):
        fenced = f"Example:\n```sql\n{non_leak_sql}\n```"
        assert check_leakage([gold], fenced).clean, f"false positive on fenced {non_leak_sql!r}"
        inline = f"Use {non_leak_sql} for historical reporting."
        assert check_leakage([gold], inline).clean, f"false positive on inline {non_leak_sql!r}"

    # Real inline leak still caught on token boundary
    real_leak = "Use SELECT COUNT(*) FROM orders for reporting."
    assert not check_leakage([gold], real_leak).clean


def test_n1_leakage_strips_schema_qualifiers_and_handles_bigquery_dquote_literals():
    # Schema qualifiers stripped cleanly for 1-part, 2-part, 3-part, and backticked names
    q_bare = "SELECT COUNT(*) FROM orders WHERE status = 'Complete'"
    q_2part = "SELECT COUNT(*) FROM retail.orders WHERE status = 'Shipped'"
    q_3part = "SELECT COUNT(*) FROM `my-proj.retail.orders` WHERE status = 'Pending'"
    assert normalize_sql(q_bare) == normalize_sql(q_2part) == normalize_sql(q_3part)

    # Multi-part column qualifiers stripped alongside table qualifiers
    join_qualified = (
        "SELECT retail.orders.id, retail.items.price "
        "FROM retail.orders JOIN retail.items "
        "ON retail.orders.id = retail.items.order_id"
    )
    join_aliased = (
        "SELECT o.id, i.price "
        "FROM orders o JOIN items i "
        "ON i.order_id = o.id"
    )
    assert normalize_sql(join_qualified) == normalize_sql(join_aliased)

    # BigQuery double-quoted string literals masked identically to single-quoted literals
    bq_gold = (
        'SELECT region, SUM(amount) FROM `my-proj.sales.orders` '
        'WHERE status = "Complete" AND country NOT IN ("US", "CA") '
        'AND created_at BETWEEN "2024-01-01" AND "2024-12-31" '
        'GROUP BY region'
    )
    sq_twin = (
        "SELECT region, SUM(amount) FROM orders "
        "WHERE country NOT IN ('UK') "
        "AND created_at BETWEEN '2023-01-01' AND '2023-06-30' "
        "AND status = 'Pending' "
        "GROUP BY region"
    )
    assert normalize_sql(bq_gold) == normalize_sql(sq_twin)
    report = check_leakage([("g_bq", "short", bq_gold)], f"```sql\n{sq_twin}\n```")
    assert not report.clean and report.leaked_ids == {"g_bq"}

    # Escaped double quotes, empty double-quoted string, and raw r"..." prefix
    bq_escaped = 'SELECT id FROM notes WHERE body = "he said \\"hello\\"" AND REGEXP_CONTAINS(path, r"^/items/")'
    sq_escaped = "SELECT id FROM notes WHERE body = 'other' AND REGEXP_CONTAINS(path, '^/other/')"
    assert normalize_sql(bq_escaped) == normalize_sql(sq_escaped)

    # ANSI double-quoted identifiers still normalize as identifiers, not string literals
    ansi_a = 'SELECT product_id, COUNT(*) FROM "sales"."order_items" GROUP BY product_id'
    ansi_b = "SELECT product_id, COUNT(*) FROM order_items GROUP BY product_id"
    assert normalize_sql(ansi_a) == normalize_sql(ansi_b)

    # Honest threshold comment without overstated paraphrase recall claims
    leakage_src = (REPO_ROOT / "src" / "context_lift" / "leakage.py").read_text(encoding="utf-8")
    assert "Tuned for >80% recall on adversarial paraphrases" not in leakage_src


def test_cr5_semantic_has_no_arxiv_2408_07702_comment():
    semantic_src = (REPO_ROOT / "src" / "context_lift" / "semantic.py").read_text(encoding="utf-8")
    assert "2408.07702" not in semantic_src


def test_secret_scan_fails_closed_when_git_index_is_empty(tmp_path):
    repo = tmp_path / "empty_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "."], cwd=str(repo), check=True)
    # Untracked file present on disk, but git index has 0 tracked files
    (repo / "secret.txt").write_text("customer = ACME-SECRET-1\n", encoding="utf-8")

    pat_file = tmp_path / "patterns.txt"
    pat_file.write_text("ACME-SECRET-\\d+\n", encoding="utf-8")
    rules = load_patterns(pat_file)

    with pytest.raises(SystemExit) as exc_tree:
        tree_hits(rules, repo)
    assert "must not report clean" in str(exc_tree.value)

    with pytest.raises(SystemExit) as exc_run:
        run_scan(repo, pat_file, tree=True)
    assert "must not report clean" in str(exc_run.value)

    with pytest.raises(SystemExit) as exc_cli:
        cli.main(["scan", "--repo", str(repo), "--patterns", str(pat_file), "--tree"])
    assert "must not report clean" in str(exc_cli.value)
