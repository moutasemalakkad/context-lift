# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for all 13 RC4 micro-fixes and attribution polish items."""
from __future__ import annotations

import argparse
import csv
import io
import json
import pathlib
import re
import sqlite3
import subprocess
import sys

import pytest

from context_lift import (
    attest,
    bundle,
    compiler,
    ingest,
    pr_summary,
    secret_scan,
    steward_review,
    workspace,
)
from context_lift.cli import _build_parser, main
from context_lift.commands.parser import _parse_with_project_config
from context_lift.executor import read_only_violation
from context_lift.export import read_spec

REPO = pathlib.Path(__file__).resolve().parent.parent


def _make_sqlite_db(path: pathlib.Path) -> pathlib.Path:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, amount INTEGER, status TEXT)")
    con.executemany(
        "INSERT INTO orders VALUES (?, ?, ?)",
        [(i, i * 10, "paid" if i % 2 == 0 else "void") for i in range(1, 21)],
    )
    con.commit()
    con.close()
    return path


def _make_spec(path: pathlib.Path) -> pathlib.Path:
    (path / "rules").mkdir(parents=True, exist_ok=True)
    (path / "schema").mkdir(parents=True, exist_ok=True)
    (path / "schema" / "orders.json").write_text(
        json.dumps({
            "description": "Order records",
            "columns": {
                "id": {"description": "Order ID"},
                "amount": {"description": "Order amount"},
                "status": {"description": "paid or void"},
            },
        }),
        encoding="utf-8",
    )
    (path / "rules" / "00-revenue.md").write_text(
        '- "Paid Revenue" -> On `orders`: `SUM(amount)` where `status = \'paid\'`.\n',
        encoding="utf-8",
    )
    return path


def _write_csv(path: pathlib.Path, fieldnames: list[str], rows: list[tuple]) -> pathlib.Path:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(fieldnames)
        w.writerows(rows)
    return path


# ---------------------------------------------------------------------------
# Item 1 [P0-A]: Newest round wins bundle headline; OVERFIT/INVALID hide gain prose
# ---------------------------------------------------------------------------


def test_rc4_01_bundle_prefers_newest_round_and_suppresses_overfit_gain_prose(tmp_path):
    db = _make_sqlite_db(tmp_path / "shop.sqlite")
    spec = _make_spec(tmp_path / "spec")
    ws = tmp_path / "ws"

    n_q = 40
    gold_rows = [
        (f"q{i:02d}", f"Paid revenue threshold {i}?",
         f"SELECT SUM(amount) FROM orders WHERE status = 'paid' AND id <= {(i % 20) + 1}", "orders")
        for i in range(1, n_q + 1)
    ]
    golds = _write_csv(tmp_path / "golds.csv", ["id", "question", "gold_sql", "table"], gold_rows)
    ctrl_preds = _write_csv(
        tmp_path / "ctrl.csv", ["id", "pred_sql"],
        [(f"q{i:02d}", f"SELECT SUM(amount) FROM orders WHERE id <= {(i % 20) + 1}") for i in range(1, n_q + 1)],
    )
    treat_good = _write_csv(
        tmp_path / "treat_good.csv", ["id", "pred_sql"],
        [(f"q{i:02d}", f"SELECT SUM(o.amount) AS rev FROM orders o WHERE o.status = 'paid' AND o.id <= {(i % 20) + 1}") for i in range(1, n_q + 1)],
    )
    treat_copy_gold = _write_csv(
        tmp_path / "treat_copy_gold.csv", ["id", "pred_sql"],
        [(f"q{i:02d}", f"SELECT SUM(amount) FROM orders WHERE status = 'paid' AND id <= {(i % 20) + 1}") for i in range(1, n_q + 1)],
    )
    ledger = tmp_path / "holdout_ledger.json"

    # Round 1: passing REAL GAIN (exit 0)
    rc1 = main([
        "--workspace", str(ws), "round",
        "--db", str(db), "--spec", str(spec), "--golds", str(golds),
        "--predictions-control", str(ctrl_preds),
        "--predictions-treatment", str(treat_good),
        "--holdout-ledger", str(ledger),
        "--holdout-share", "0.5",
        "--target", "50",
        "--out", str(tmp_path / "round1.json"),
    ])
    assert rc1 == 0

    # Round 2: newer failing INVALID round (exit 2) in the same workspace
    rc2 = main([
        "--workspace", str(ws), "round",
        "--db", str(db), "--spec", str(spec), "--golds", str(golds),
        "--predictions-control", str(ctrl_preds),
        "--predictions-treatment", str(treat_copy_gold),
        "--holdout-ledger", str(ledger),
        "--holdout-share", "0.5",
        "--target", "50", "--force",
        "--out", str(tmp_path / "round2.json"),
    ])
    assert rc2 == 2

    # Ensure Round 2 sorts strictly newer if both ran within the same second
    round_runs = sorted(p for p in (ws / "runs").iterdir() if p.name.endswith("-round") or "-round-" in p.name)
    assert len(round_runs) == 2
    r1_m = json.loads((round_runs[0] / "manifest.json").read_text(encoding="utf-8"))
    r2_m = json.loads((round_runs[1] / "manifest.json").read_text(encoding="utf-8"))
    r1_m["started_at"] = "2026-12-01T10:00:00+00:00"
    r2_m["started_at"] = "2026-12-01T11:00:00+00:00"
    (round_runs[0] / "manifest.json").write_text(json.dumps(r1_m), encoding="utf-8")
    (round_runs[1] / "manifest.json").write_text(json.dumps(r2_m), encoding="utf-8")
    workspace.rebuild_index(ws)

    verdict_html_path = tmp_path / "verdict.html"
    assert main(["--workspace", str(ws), "bundle", "--out", str(verdict_html_path)]) == 0
    verdict_json = json.loads(verdict_html_path.with_suffix(".json").read_text(encoding="utf-8"))
    verdict_html = verdict_html_path.read_text(encoding="utf-8")

    # Headline (Band 1) must reflect Round 2 (INVALID), NEVER shadowed by Round 1's exit-0 REAL GAIN
    assert verdict_json["verdict"]["word"] == "INVALID"
    band1 = verdict_html.split("<!-- /band 1 -->", 1)[0]
    assert "INVALID" in band1
    assert "REAL GAIN" not in band1
    assert "gain is bigger than luck" not in band1
    assert "a real gain:" not in band1
    # Round 2's INVALID holdout reading must also not emit "a real gain:"
    after_inv = verdict_html.split(">INVALID</span>", 1)[-1]
    assert "a real gain:" not in after_inv.split("<details", 1)[0]

    # OVERFIT verdict must also suppress positive "a real gain:" working-card & Band 3 prose
    verdict_overfit = json.loads(json.dumps(verdict_json))
    verdict_overfit["verdict"]["word"] = "OVERFIT"
    verdict_overfit["verdict_sentences"] = ["a real gain: +60.0 pts on working set"]
    verdict_overfit["holdout_readings"] = []
    verdict_overfit["verdict"]["lift"] = 0.6
    verdict_overfit["verdict"]["fixed"] = 12
    verdict_overfit["verdict"]["broke"] = 0
    html_overfit = bundle.render(verdict_overfit)
    assert "OVERFIT" in html_overfit
    assert "a real gain:" not in html_overfit


# ---------------------------------------------------------------------------
# Item 2 [P0-B]: CI workflow fixes and Windows chmod guard
# ---------------------------------------------------------------------------


def test_rc4_02_ci_workflows_and_windows_mode_guard():
    test_yml = (REPO / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")
    assert "/tmp/stdlib-venv/bin/contextlift demo\n" in test_yml
    assert "contextlift demo --out" not in test_yml
    assert "tests/test_v031_rc4_polish.py" in test_yml

    m4_test = (REPO / "tests" / "test_m4_scale_config.py").read_text(encoding="utf-8")
    assert 'if os.name != "nt":' in m4_test

    pr_gate = (REPO / ".github" / "workflows" / "contextlift-pr-gate.yml").read_text(encoding="utf-8")
    assert "workflow_call" not in pr_gate.split("jobs:", 1)[1]
    assert "CL_EXTRAS_RAW: ${{ inputs.extras }}" in pr_gate
    assert '"none"' in pr_gate

    action_yml = (REPO / "action.yml").read_text(encoding="utf-8")
    m_desc = re.search(r'^description:\s*"([^"]+)"', action_yml, re.M)
    assert m_desc is not None and len(m_desc.group(1)) < 125


# ---------------------------------------------------------------------------
# Item 3 [P1]: Steward anti-join phrasing restricted to actual join key columns
# ---------------------------------------------------------------------------


def test_rc4_03_steward_anti_join_restricted_to_join_key_columns():
    # Actual join key IS NULL -> anti-join phrasing
    c_key = steward_review.summarize_sql_contract(
        "SELECT COUNT(*) FROM orders o LEFT JOIN customers c ON o.cid = c.id WHERE c.id IS NULL"
    )
    assert any("rows with no matching customers" in inc for inc in c_key.inclusions)

    # Non-key timestamp columns IS NULL -> must NOT claim "no matching <table>"
    c_churn = steward_review.summarize_sql_contract(
        "SELECT COUNT(*) FROM orders o LEFT JOIN customers c ON o.cid = c.id WHERE c.churned_at IS NULL"
    )
    assert all("no matching customers" not in inc for inc in c_churn.inclusions)
    assert any("churned_at" in inc for inc in c_churn.inclusions)

    c_del = steward_review.summarize_sql_contract(
        "SELECT COUNT(*) FROM orders o LEFT JOIN refunds r ON o.id = r.order_id WHERE r.deleted_at IS NULL"
    )
    all_clauses = list(c_del.inclusions) + list(c_del.exclusions)
    assert all("no matching refunds" not in clause for clause in all_clauses)
    assert any("deleted" in clause.lower() for clause in all_clauses)


# ---------------------------------------------------------------------------
# Item 4 [P1]: McNemar b/c counts, workspace string-output unwrap, Merge Policy
# ---------------------------------------------------------------------------


def test_rc4_04_mcnemar_bc_workspace_string_unwrap_and_merge_policy(tmp_path):
    # Pure gain in ablate.py format: c = fixed (70), b = broke (0)
    raw_ablate = {
        "without_context": {"point": 0.2, "k": 20, "n": 100},
        "with_context": {"point": 0.9, "k": 90, "n": 100},
        "lift": 0.7,
        "n_paired": 100,
        "n_questions": 100,
        "mcnemar": {"b": 0, "c": 70, "p_value": 1e-12},
    }
    # Workspace JSON envelope where "output" is a string with prose prefix + JSON object
    string_envelope = {
        "command": "ablate",
        "exit_code": 0,
        "ok": True,
        "output": "holdout: 100 questions\n" + json.dumps(raw_ablate),
    }

    # Both pr-summary and export-otel unwrap string envelopes and report SAFE (fixed=70, broke=0)
    md = pr_summary.format_pr_summary(verdict=string_envelope)
    assert "**REAL GAIN**" in md
    assert "**SAFE**" in md
    assert "fixed 70, broke 0" in md

    otel = attest.build_otel_export(string_envelope)
    attrs = {
        a["key"]: a["value"]
        for a in otel["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"]
    }
    assert attrs["contextlift.verdict"]["stringValue"] == "REAL GAIN"
    assert attrs["contextlift.safety"]["stringValue"] == "SAFE"
    assert attrs["contextlift.fixed"]["intValue"] == "70"
    assert attrs["contextlift.broke"]["intValue"] == "0"

    # Mixed regression case: b = 3 broke, c = 70 fixed -> MIXED
    mixed_ablate = dict(raw_ablate, mcnemar={"b": 3, "c": 70, "p_value": 1e-10})
    md_mixed = pr_summary.format_pr_summary(verdict=mixed_ablate)
    assert "**MIXED**" in md_mixed
    assert "fixed 70, broke 3" in md_mixed

    # verdict.json flat attestation.policy_passed / policy_violations renders Merge policy line
    verdict_json = {
        "verdict": {"word": "REAL GAIN", "lift": 0.7, "fixed": 70, "broke": 0, "p_defended": 1e-12},
        "attestation": {
            "policy_passed": False,
            "policy_violations": ["min_lift 80.0 not met"],
        },
    }
    md_pol = pr_summary.format_pr_summary(verdict=verdict_json)
    assert "Merge policy: **FAILED**" in md_pol
    assert "min_lift 80.0 not met" in md_pol

    # CLI subprocess: `contextlift pr-summary --report verdict.json` preserves summary["policy"]
    verdict_file = tmp_path / "verdict_policy.json"
    verdict_file.write_text(json.dumps(verdict_json), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "context_lift", "pr-summary", "--report", str(verdict_file)],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Merge policy: **FAILED**" in proc.stdout

    # round --out persists policy block when policy is enforced via contextlift.yaml
    db = _make_sqlite_db(tmp_path / "p.sqlite")
    spec = _make_spec(tmp_path / "spec")
    (tmp_path / "contextlift.yaml").write_text(
        "policy:\n  min_lift: 1.0\n  max_regressions: 0\n",
        encoding="utf-8",
    )
    gold_rows = [
        (f"q{i:02d}", f"Paid revenue {i}?",
         f"SELECT SUM(amount) FROM orders WHERE status = 'paid' AND id <= {(i % 20) + 1}", "orders")
        for i in range(1, 41)
    ]
    golds = _write_csv(tmp_path / "golds.csv", ["id", "question", "gold_sql", "table"], gold_rows)
    ctrl = _write_csv(
        tmp_path / "ctrl.csv", ["id", "pred_sql"],
        [(f"q{i:02d}", f"SELECT SUM(amount) FROM orders WHERE id <= {(i % 20) + 1}") for i in range(1, 41)],
    )
    treat = _write_csv(
        tmp_path / "treat.csv", ["id", "pred_sql"],
        [(f"q{i:02d}", f"SELECT SUM(o.amount) AS rev FROM orders o WHERE o.status = 'paid' AND o.id <= {(i % 20) + 1}") for i in range(1, 41)],
    )
    round_out = tmp_path / "round.json"
    rc = main([
        "round", "--db", str(db), "--spec", str(spec), "--golds", str(golds),
        "--predictions-control", str(ctrl), "--predictions-treatment", str(treat),
        "--holdout-share", "0.5", "--target", "50", "--out", str(round_out),
    ])
    assert rc == 0
    r_data = json.loads(round_out.read_text(encoding="utf-8"))
    assert r_data.get("policy", {}).get("enforced") is True
    assert r_data["policy"]["passed"] is True
    md_round = pr_summary.format_pr_summary(verdict=r_data)
    assert "Merge policy: **PASSED**" in md_round


# ---------------------------------------------------------------------------
# Item 5 [P1]: Restore default resolvable_lift floor to 6.9; explicit --target wins
# ---------------------------------------------------------------------------


def test_rc4_05_default_resolvable_lift_floor_6_9_and_explicit_target(tmp_path, capsys):
    db = _make_sqlite_db(tmp_path / "p.sqlite")
    spec = _make_spec(tmp_path / "spec")
    # 136 golds with default 0.3 holdout_share -> ~41 reserved questions (< 87 needed for +6.9, >= 14 for +45)
    gold_rows = [
        (f"q{i:03d}", f"Paid revenue item {i}?",
         f"SELECT SUM(amount) FROM orders WHERE status = 'paid' AND id <= {(i % 20) + 1}", "orders")
        for i in range(1, 137)
    ]
    golds = _write_csv(tmp_path / "golds.csv", ["id", "question", "gold_sql", "table"], gold_rows)

    # Default (no --target, no --target-lift): triggers the +6.9 floor (resolvable lift gate fails -> INVALID, rc=2)
    ctrl = _write_csv(
        tmp_path / "ctrl.csv", ["id", "pred_sql"],
        [(f"q{i:03d}", f"SELECT SUM(amount) FROM orders WHERE id <= {(i % 20) + 1}") for i in range(1, 137)],
    )
    treat = _write_csv(
        tmp_path / "treat.csv", ["id", "pred_sql"],
        [(f"q{i:03d}", f"SELECT SUM(o.amount) AS rev FROM orders o WHERE o.status = 'paid' AND o.id <= {(i % 20) + 1}") for i in range(1, 137)],
    )
    rc_default = main([
        "round", "--db", str(db), "--spec", str(spec), "--golds", str(golds),
        "--predictions-control", str(ctrl), "--predictions-treatment", str(treat),
    ])
    out_default = capsys.readouterr().out
    assert rc_default == 2
    assert "6.9" in out_default
    assert "resolvable lift gate failed" in out_default

    # Explicit --target 45: honors 45 and clears the power floor
    rc_explicit = main([
        "round", "--db", str(db), "--spec", str(spec), "--golds", str(golds),
        "--predictions-control", str(ctrl), "--predictions-treatment", str(treat),
        "--target", "45",
    ])
    out_explicit = capsys.readouterr().out
    assert rc_explicit == 0
    assert "resolvable lift gate failed" not in out_explicit
    assert "REAL GAIN" in out_explicit


# ---------------------------------------------------------------------------
# Item 6 [P1]: Unify attest._redact_db_uri with workspace.redact_uri_secrets
# ---------------------------------------------------------------------------


def test_rc4_06_attest_redact_db_uri_unified_with_workspace():
    dbx = attest._redact_db_uri("databricks://dapi0123456789@adb/sql/1.0/wh")
    assert "dapi0123456789" not in dbx
    assert dbx == "databricks://[REDACTED]@adb/sql/1.0/wh"

    pg = attest._redact_db_uri(
        "postgresql://user:toppass@db.example/prod?password=sec1&sslpassword=sec2&private_key_file_pwd=sec3"
    )
    for leaked in ("toppass", "sec1", "sec2", "sec3"):
        assert leaked not in pg
    assert "sslpassword=[REDACTED]" in pg
    assert "private_key_file_pwd=[REDACTED]" in pg


# ---------------------------------------------------------------------------
# Item 7 [P1]: Manifest redacts flag prefixes, db_input_record, and confirmations
# ---------------------------------------------------------------------------


def test_rc4_07_manifest_redacts_flag_prefixes_db_input_and_confirmations(tmp_path):
    argv = [
        "round",
        "--sign-k", "TOPSECRET1",
        "--sign=TOPSECRET2",
        "--approval-t", "TOPSECRET3",
        "--api-k=TOPSECRET4",
    ]
    sanitized = workspace._sanitize_argv(argv)
    joined = " ".join(sanitized)
    for sec in ("TOPSECRET1", "TOPSECRET2", "TOPSECRET3", "TOPSECRET4"):
        assert sec not in joined
    assert "[REDACTED]" in joined

    rec = workspace.db_input_record("postgresql://alice:s3cr3t@host/db?sslpassword=certpwd")
    assert "s3cr3t" not in rec["path"]
    assert "certpwd" not in rec["path"]
    assert "[REDACTED]" in rec["path"]

    ws = tmp_path / "ws"
    args = argparse.Namespace(
        workspace=str(ws),
        command="round",
        func=lambda a: 0,
        confirmations=[{
            "kind": "paid_spend",
            "argv": ["round", "--sign-key", "CONF_SECRET", "--sign-k", "CONF_PREFIX"],
        }],
    )
    assert workspace.record_run(args, ["round", "--sign-k", "ARGV_SECRET"]) == 0
    manifest_paths = list((ws / "runs").glob("*/manifest.json"))
    assert len(manifest_paths) == 1
    raw_manifest = manifest_paths[0].read_text(encoding="utf-8")
    for sec in ("CONF_SECRET", "CONF_PREFIX", "ARGV_SECRET"):
        assert sec not in raw_manifest


# ---------------------------------------------------------------------------
# Item 8 [P1]: secret_scan case-insensitive masking & mask-before-truncate
# ---------------------------------------------------------------------------


def test_rc4_08_secret_scan_case_insensitive_and_mask_before_truncate(tmp_path):
    # Case-insensitive masking on uppercase hit against lowercase rule
    pat = tmp_path / "patterns.txt"
    pat.write_text("acme-analytics-secret\n", encoding="utf-8")
    buf = io.StringIO()
    rc = secret_scan.run_scan(
        tmp_path,
        pat,
        out=buf,
        text_fn=lambda scan_all, since: "+tenant = 'ACME-ANALYTICS-SECRET'\n",
    )
    output = buf.getvalue()
    assert rc == 1
    assert "ACME-ANALYTICS-SECRET" not in output
    assert "[REDACTED_SECRET]" in output

    # Direct _mask_secret_hit is case-insensitive too
    masked_direct = secret_scan._mask_secret_hit("acme-analytics-secret", "f.py:1: ACME-ANALYTICS-SECRET")
    assert "ACME-ANALYTICS-SECRET" not in masked_direct
    assert "[REDACTED_SECRET]" in masked_direct

    # Secret starting at column 105 is fully masked BEFORE truncation (zero raw prefix leaked)
    fake_aws_key = "AKIA" + "IOSFODNN7EXAMPLE"
    long_line = "+" + ("x" * 104) + fake_aws_key
    buf2 = io.StringIO()
    rc2 = secret_scan.run_scan(
        tmp_path,
        pat,
        out=buf2,
        text_fn=lambda scan_all, since: long_line + "\n",
    )
    output2 = buf2.getvalue()
    assert rc2 == 1
    assert fake_aws_key not in output2
    assert ("AKIA" + "IOS") not in output2
    assert "[REDACTED_SECRET]" in output2


# ---------------------------------------------------------------------------
# Item 9 [P1]: ingest PAN + trailing CVV/expiry redaction
# ---------------------------------------------------------------------------


def test_rc4_09_ingest_pan_with_trailing_cvv_and_expiry_redacted():
    r1 = ingest.redact_pii("PAN 4111 1111 1111 1111 123")
    assert "4111" not in r1 and "[REDACTED_CARD]" in r1

    r2 = ingest.redact_pii("4111-1111-1111-1111 12/27")
    assert "4111" not in r2 and "[REDACTED_CARD]" in r2

    r3 = ingest.redact_pii("JCB 3530111333300000")
    assert "3530111333300000" not in r3 and "[REDACTED_CARD]" in r3

    r4 = ingest.redact_pii("SELECT * FROM cards WHERE pan = 4111111111111111")
    assert "4111111111111111" not in r4 and "[REDACTED_CARD]" in r4

    # Safe explicit ID column numeric literal still preserved
    r5 = ingest.redact_pii("SELECT * FROM payments WHERE payment_txn_id = 17332900001234")
    assert "17332900001234" in r5


# ---------------------------------------------------------------------------
# Item 10 [P1]: Parenthesized, XML, and double-quoted Databricks file reads blocked
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM (parquet.`/x`)",
        "SELECT * FROM ((csv.`/x`))",
        "SELECT * FROM xml.`/x`",
        'SELECT * FROM delta."/x"',
    ],
)
def test_rc4_10_databricks_parenthesized_xml_and_double_quoted_file_reads_blocked(sql):
    err = read_only_violation(sql, dialect="databricks")
    assert err is not None, f"expected Databricks file read to be blocked: {sql}"


def test_rc4_10_benign_parenthesized_subquery_still_allowed():
    assert read_only_violation("SELECT * FROM (SELECT 1 AS a) sub", dialect="databricks") is None
    assert read_only_violation('SELECT * FROM delta."orders"', dialect="postgres") is None


# ---------------------------------------------------------------------------
# Item 11 [P1]: String runner: openai:* / anthropic:* allowed in contextlift.yaml
# ---------------------------------------------------------------------------


def test_rc4_11_config_string_runner_openai_anthropic_allowed_plugin_refused(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    golds = tmp_path / "golds.csv"
    golds.write_text("id,question,gold_sql\nq1,x?,SELECT 1\n", encoding="utf-8")

    for spec_str in ("openai:gpt-4o", "anthropic:claude-sonnet-4-5"):
        (tmp_path / "contextlift.yaml").write_text(f"runner: {spec_str}\n", encoding="utf-8")
        parser = _build_parser()
        args = _parse_with_project_config(parser, ["round", "--golds", str(golds)])
        assert args.runner == spec_str
        assert args.backend is None

    (tmp_path / "contextlift.yaml").write_text("runner: evil_plugin:pwn\n", encoding="utf-8")
    parser = _build_parser()
    with pytest.raises(SystemExit) as exc:
        _parse_with_project_config(parser, ["round", "--golds", str(golds)])
    assert "untrusted runner" in str(exc.value).lower()


# ---------------------------------------------------------------------------
# Item 12: NOTICE homepage & 2-line SPDX headers across src/context_lift/
# ---------------------------------------------------------------------------


def test_rc4_12_notice_homepage_and_spdx_headers():
    notice = (REPO / "NOTICE").read_text(encoding="utf-8")
    lines = notice.splitlines()
    assert lines[1] == "Copyright 2026 Moutasem Akkad <moutasemalakkad@gmail.com>"
    assert lines[2] == "Homepage: https://github.com/moutasemalakkad/context-lift"

    py_files = sorted((REPO / "src" / "context_lift").rglob("*.py"))
    assert len(py_files) >= 80
    for p in py_files:
        head = p.read_text(encoding="utf-8").splitlines()
        idx = 1 if (head and head[0].startswith("#!")) else 0
        assert head[idx : idx + 2] == [
            "# Copyright 2026 Moutasem Akkad",
            "# SPDX-License-Identifier: Apache-2.0",
        ], f"missing 2-line SPDX header in {p}"

    compare_text = (REPO / "src" / "context_lift" / "compare.py").read_text(encoding="utf-8")
    assert "taoyds/test-suite-sql-eval" in compare_text


# ---------------------------------------------------------------------------
# Item 13: Subtle repository attribution footers across artifacts
# ---------------------------------------------------------------------------


def test_rc4_13_subtle_attribution_footers_across_artifacts(tmp_path):
    repo_url = "https://github.com/moutasemalakkad/context-lift"

    # pr-summary
    md = pr_summary.format_pr_summary(verdict={"word": "REAL GAIN", "lift": 0.2})
    assert md.rstrip().endswith(f"Measured with [contextlift]({repo_url})")

    # steward_review.html
    pack = steward_review.render_steward_review_html(
        [{"id": "q1", "question": "Orders?", "gold_sql": "SELECT COUNT(*) FROM orders", "table": "orders"}],
        tmp_path / "steward.html",
    )
    s_html = pack.read_text(encoding="utf-8")
    assert f'href="{repo_url}"' in s_html
    assert "Generated by contextlift" in s_html

    # verdict.html
    db = _make_sqlite_db(tmp_path / "v.sqlite")
    spec = _make_spec(tmp_path / "spec")
    golds = _write_csv(
        tmp_path / "golds.csv", ["id", "question", "gold_sql", "table"],
        [(f"q{i:02d}", f"Revenue {i}?", f"SELECT SUM(amount) FROM orders WHERE status = 'paid' AND id <= {(i % 20) + 1}", "orders") for i in range(1, 41)],
    )
    ctrl = _write_csv(
        tmp_path / "ctrl.csv", ["id", "pred_sql"],
        [(f"q{i:02d}", f"SELECT SUM(amount) FROM orders WHERE id <= {(i % 20) + 1}") for i in range(1, 41)],
    )
    treat = _write_csv(
        tmp_path / "treat.csv", ["id", "pred_sql"],
        [(f"q{i:02d}", f"SELECT SUM(o.amount) AS rev FROM orders o WHERE o.status = 'paid' AND o.id <= {(i % 20) + 1}") for i in range(1, 41)],
    )
    ws = tmp_path / "ws"
    assert main([
        "--workspace", str(ws), "round",
        "--db", str(db), "--spec", str(spec), "--golds", str(golds),
        "--predictions-control", str(ctrl), "--predictions-treatment", str(treat),
        "--holdout-share", "0.5", "--target", "50",
    ]) == 0
    v_out = tmp_path / "verdict.html"
    assert main(["--workspace", str(ws), "bundle", "--out", str(v_out)]) == 0
    v_html = v_out.read_text(encoding="utf-8")
    assert f'href="{repo_url}"' in v_html
    assert "Generated by contextlift" in v_html

    # compile
    compiled, _ = compiler.compile_spec(read_spec(spec), "dbt-yaml", out_path=tmp_path / "dbt.yml")
    assert f"({repo_url})" in compiled.splitlines()[0]
