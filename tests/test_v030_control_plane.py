# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Offline tests for Phase 2: signed attestations, merge policy gates, OTel export,
ingest-failures -> review --html, init, bidirectional compile, stdio MCP server,
and curate-only suggest."""
from __future__ import annotations

import io
import json
import sqlite3

import pytest

from context_lift.attest import build_attestation, build_otel_export, verify_attestation, write_attestation
from context_lift.cli import main
from context_lift.export import read_spec
from context_lift.harness import EvalReport, QuestionResult, save_report
from context_lift.mcp_server import CertifiedContextMCPServer
from context_lift.metrics import proportion
from context_lift.ossie import read_ossie
from context_lift.semantic import read_dbt, read_snowflake_semantic


def _make_sample_spec(root):
    spec = root / "spec"
    (spec / "rules").mkdir(parents=True)
    (spec / "schema").mkdir(parents=True)
    (spec / "examples").mkdir(parents=True)
    (spec / "rules" / "00-finance.md").write_text(
        '- "Net revenue" -> On `orders` (`status != \'CANCELLED\'`): `SUM(amount)`.\n',
        encoding="utf-8",
    )
    (spec / "schema" / "orders.yaml").write_text(
        "description: Enterprise orders table.\n"
        "columns:\n"
        "  order_id:\n    description: Primary key.\n"
        "  status:\n    description: Order status (COMPLETE, CANCELLED).\n"
        "  amount:\n    description: Order amount in USD.\n",
        encoding="utf-8",
    )
    (spec / "examples" / "bank.jsonl").write_text(
        json.dumps({"question": "What is net revenue?", "sql": "SELECT SUM(amount) FROM orders WHERE status != 'CANCELLED'"}) + "\n",
        encoding="utf-8",
    )
    return spec


def test_attestation_signing_tamper_detection_chain_and_otel(tmp_path, capsys):
    spec = _make_sample_spec(tmp_path)
    att1 = build_attestation(
        verdict="REAL GAIN",
        safety="SAFE",
        control_arm_id="ctrl11111111",
        treatment_arm_id="trmt22222222",
        holdout_n=30,
        working_n=70,
        lift_points=18.5,
        lift_ci_points=[4.6, 32.7],
        mcnemar_p=0.0044,
        fixed=6,
        broke=0,
        spec_path=spec,
        policy={"min_lift": 5.0, "max_regressions": 0, "require_holdout": True},
        sign_key="super-secret-ci-key",
    )
    assert att1["policy"]["passed"] is True
    p1 = tmp_path / "att1.json"
    write_attestation(att1, p1)

    rc_ok = main(["verify-attestation", str(p1), "--sign-key", "super-secret-ci-key", "--require-signature", "--json"])
    out_ok = json.loads(capsys.readouterr().out)
    assert rc_ok == 0
    assert out_ok["verified"] is True

    # Chained second attestation
    att2 = build_attestation(
        verdict="REAL GAIN",
        safety="SAFE",
        control_arm_id="ctrl11111111",
        treatment_arm_id="trmt33333333",
        holdout_n=30,
        lift_points=20.0,
        fixed=6,
        broke=0,
        prev_attestation_sha256=att1["content_sha256"],
        sign_key="super-secret-ci-key",
    )
    p2 = tmp_path / "att2.json"
    write_attestation(att2, p2)
    ok_chain, errs_chain = verify_attestation(p2, sign_key="super-secret-ci-key", prev_attestation=p1)
    assert ok_chain, errs_chain

    # Tampering must be rejected
    tampered = dict(att1)
    tampered["metrics"] = dict(att1["metrics"], lift_points=99.9)
    tp = tmp_path / "tampered.json"
    write_attestation(tampered, tp)
    rc_bad = main(["verify-attestation", str(tp), "--sign-key", "super-secret-ci-key", "--json"])
    out_bad = json.loads(capsys.readouterr().out)
    assert rc_bad == 1
    assert out_bad["verified"] is False
    assert any("tampered" in e for e in out_bad["errors"])

    # Wrong HMAC key rejected
    ok_key, errs_key = verify_attestation(p1, sign_key="wrong-key")
    assert not ok_key
    assert any("HMAC" in e for e in errs_key)

    # OTel export CLI produces valid resourceMetrics + resourceSpans JSON
    otel_path = tmp_path / "otel.json"
    rc_otel = main(["export-otel", "--input", str(p1), "--out", str(otel_path)])
    capsys.readouterr()
    assert rc_otel == 0
    otel_doc = json.loads(otel_path.read_text(encoding="utf-8"))
    assert "resourceMetrics" in otel_doc and "resourceSpans" in otel_doc
    metric_names = {
        m["name"]
        for m in otel_doc["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
    }
    assert {"contextlift.eval.lift_points", "contextlift.eval.mcnemar_p", "contextlift.eval.broke_questions"} <= metric_names


def test_round_policy_gate_enforces_contextlift_yaml_policy(tmp_path, monkeypatch, capsys):
    db = tmp_path / "shop.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE orders (order_id INT, status TEXT, amount REAL)")
    con.executemany("INSERT INTO orders VALUES (?, ?, ?)", [(1, "COMPLETE", 100.0), (2, "CANCELLED", 50.0)])
    con.commit()
    con.close()

    spec = _make_sample_spec(tmp_path)
    (spec / "examples" / "bank.jsonl").unlink()
    golds = tmp_path / "golds.csv"
    ctrl = tmp_path / "ctrl.csv"
    treat = tmp_path / "treat.csv"
    golds.write_text(
        "id,question,gold_sql\n"
        "q1,Net rev?,SELECT SUM(amount) FROM orders WHERE status != 'CANCELLED'\n"
        "q2,Count?,SELECT COUNT(*) FROM orders WHERE status != 'CANCELLED'\n"
        "q3,Max?,SELECT MAX(amount) FROM orders WHERE status != 'CANCELLED'\n"
        "q4,Min?,SELECT MIN(amount) FROM orders WHERE status != 'CANCELLED'\n"
        "q5,Avg?,SELECT AVG(amount) FROM orders WHERE status != 'CANCELLED'\n"
        "q6,Distinct?,SELECT COUNT(DISTINCT order_id) FROM orders WHERE status != 'CANCELLED'\n"
        "q7,Total?,SELECT SUM(amount) + 1 FROM orders WHERE status != 'CANCELLED'\n",
        encoding="utf-8",
    )
    ctrl.write_text(
        "id,question,gold_sql,pred_sql\n"
        "q1,Net rev?,SELECT SUM(amount) FROM orders WHERE status != 'CANCELLED',SELECT SUM(amount) FROM orders\n"
        "q2,Count?,SELECT COUNT(*) FROM orders WHERE status != 'CANCELLED',SELECT COUNT(*) FROM orders WHERE status != 'CANCELLED'\n"
        "q3,Max?,SELECT MAX(amount) FROM orders WHERE status != 'CANCELLED',SELECT MAX(amount) FROM orders\n"
        "q4,Min?,SELECT MIN(amount) FROM orders WHERE status != 'CANCELLED',SELECT MIN(amount) FROM orders\n"
        "q5,Avg?,SELECT AVG(amount) FROM orders WHERE status != 'CANCELLED',SELECT AVG(amount) FROM orders\n"
        "q6,Distinct?,SELECT COUNT(DISTINCT order_id) FROM orders WHERE status != 'CANCELLED',SELECT COUNT(DISTINCT order_id) FROM orders\n"
        "q7,Total?,SELECT SUM(amount) + 1 FROM orders WHERE status != 'CANCELLED',SELECT SUM(amount) + 1 FROM orders\n",
        encoding="utf-8",
    )
    # Break q2 intentionally so max_regressions: 0 fails!
    treat.write_text(
        "id,question,gold_sql,pred_sql\n"
        "q1,Net rev?,SELECT SUM(amount) FROM orders WHERE status != 'CANCELLED',SELECT SUM(amount) FROM orders WHERE status != 'CANCELLED'\n"
        "q2,Count?,SELECT COUNT(*) FROM orders WHERE status != 'CANCELLED',SELECT COUNT(*) FROM orders\n"
        "q3,Max?,SELECT MAX(amount) FROM orders WHERE status != 'CANCELLED',SELECT MAX(amount) FROM orders WHERE status != 'CANCELLED'\n"
        "q4,Min?,SELECT MIN(amount) FROM orders WHERE status != 'CANCELLED',SELECT MIN(amount) FROM orders WHERE status != 'CANCELLED'\n"
        "q5,Avg?,SELECT AVG(amount) FROM orders WHERE status != 'CANCELLED',SELECT AVG(amount) FROM orders WHERE status != 'CANCELLED'\n"
        "q6,Distinct?,SELECT COUNT(DISTINCT order_id) FROM orders WHERE status != 'CANCELLED',SELECT COUNT(DISTINCT order_id) FROM orders WHERE status != 'CANCELLED'\n"
        "q7,Total?,SELECT SUM(amount) + 1 FROM orders WHERE status != 'CANCELLED',SELECT SUM(amount) + 1 FROM orders WHERE status != 'CANCELLED'\n",
        encoding="utf-8",
    )
    (tmp_path / "curate_ids.txt").write_text("q1\n", encoding="utf-8")
    (tmp_path / "holdout_ids.txt").write_text("q2\nq3\nq4\nq5\nq6\nq7\n", encoding="utf-8")
    (tmp_path / "contextlift.yaml").write_text(
        "policy:\n"
        "  min_lift: 10.0\n"
        "  max_regressions: 0\n"
        "  require_holdout: true\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    att_out = tmp_path / "attestation.json"
    otel_out = tmp_path / "otel.json"
    rc = main([
        "round",
        "--db", str(db),
        "--golds", str(golds),
        "--spec", str(spec),
        "--predictions-control", str(ctrl),
        "--predictions-treatment", str(treat),
        "--target-lift", "100",
        "--force",
        "--yes",
        "--budget", "1",
        "--attestation-out", str(att_out),
        "--sign-key", "ci-secret",
        "--otel-out", str(otel_out),
    ])
    stdout = capsys.readouterr().out
    assert rc == 1, stdout
    assert "merge policy FAILED" in stdout
    assert "max_regressions" in stdout
    assert att_out.is_file() and otel_out.is_file()
    ok, errs = verify_attestation(att_out, sign_key="ci-secret", require_signature=True)
    assert ok, errs


def test_ingest_failures_redacts_pii_blocks_writes_and_feeds_review_html(tmp_path, capsys):
    db = tmp_path / "prod.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE orders (order_id INT, status TEXT, amount REAL)")
    con.execute("INSERT INTO orders VALUES (1, 'COMPLETE', 250.0)")
    con.commit()
    con.close()

    jsonl = tmp_path / "prod_failures.jsonl"
    records = [
        {
            "id": "pf1",
            "question": "What is revenue for alice@corp.com (SSN 123-45-6789)?",
            "pred_sql": "SELECT SUM(amount) AS total_rev FROM orders WHERE status = 'COMPLETE'",
            "user_feedback": "Contact 555-123-4567; missed returns",
            "thumbs_down": True,
            "expected_note": "Exclude RETURNED orders",
        },
        # Exact duplicate -> dropped
        {
            "id": "pf1_dup",
            "question": "What is revenue for alice@corp.com (SSN 123-45-6789)?",
            "pred_sql": "SELECT SUM(amount) AS total_rev FROM orders WHERE status = 'COMPLETE'",
            "thumbs_down": True,
        },
        # Malicious write SQL -> blocked read-only
        {
            "id": "pf2",
            "question": "Drop old orders",
            "pred_sql": "DELETE FROM orders WHERE order_id = 1",
            "thumbs_down": True,
        },
    ]
    jsonl.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    review_csv = tmp_path / "review_pack.csv"
    rc = main(["ingest-failures", "--input", str(jsonl), "--out", str(review_csv), "--db", str(db), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["kept_rows"] == 2
    assert out["duplicates_dropped"] == 1
    assert out["read_only_blocked"] == 1
    assert out["db_checked"] == 1

    csv_text = review_csv.read_text(encoding="utf-8")
    assert "alice@corp.com" not in csv_text
    assert "123-45-6789" not in csv_text
    assert "555-123-4567" not in csv_text
    assert "[REDACTED_EMAIL]" in csv_text
    assert "DELETE FROM orders" not in csv_text

    # Feeds directly into `contextlift review --sheet ... --html --db`!
    rc_html = main(["review", "--sheet", str(review_csv), "--html", "--db", str(db)])
    capsys.readouterr()
    assert rc_html == 0
    assert (tmp_path / "steward_review.html").is_file()


def test_init_detects_sqlite_dbt_and_sql_dir(tmp_path, capsys):
    (tmp_path / "warehouse.sqlite").write_bytes(b"")
    (tmp_path / "dbt_project.yml").write_text("name: demo\n", encoding="utf-8")
    sql_dir = tmp_path / "queries"
    sql_dir.mkdir()
    (sql_dir / "monthly_revenue.sql").write_text("SELECT SUM(amount) FROM orders\n", encoding="utf-8")

    rc = main(["init", "--dir", str(tmp_path), "--sql-dir", str(sql_dir), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["detected_db"] == "sqlite:///warehouse.sqlite"
    assert out["detected_dbt"] is True
    assert out["candidates_count"] >= 1
    assert (tmp_path / "contextlift.yaml").is_file()
    assert "policy:" in (tmp_path / "contextlift.yaml").read_text(encoding="utf-8")
    assert (tmp_path / "spec" / "rules" / "00-definitions.md").is_file()


def test_compile_ossie_snowflake_and_dbt_roundtrip_with_attestation(tmp_path, capsys):
    spec = _make_sample_spec(tmp_path)
    att = build_attestation(
        verdict="REAL GAIN",
        safety="SAFE",
        control_arm_id="ctrl1111",
        treatment_arm_id="trmt2222",
        holdout_n=30,
        lift_points=15.0,
        fixed=5,
        broke=0,
    )
    att_file = tmp_path / "att.json"
    write_attestation(att, att_file)

    ossie_out = tmp_path / "compiled_ossie.yaml"
    rc1 = main(["compile", "--spec", str(spec), "--target", "ossie", "--attestation", str(att_file), "--out", str(ossie_out)])
    capsys.readouterr()
    assert rc1 == 0
    assert "REAL GAIN" in ossie_out.read_text(encoding="utf-8")
    ossie_model = read_ossie(ossie_out)
    assert any(m.name == "net_revenue" for m in ossie_model.metrics)

    sf_out = tmp_path / "compiled_sf.yaml"
    rc2 = main(["compile", "--spec", str(spec), "--target", "snowflake-yaml", "--attestation", str(att_file), "--out", str(sf_out)])
    capsys.readouterr()
    assert rc2 == 0
    sf_model = read_snowflake_semantic(sf_out)
    assert any(m.name == "net_revenue" for m in sf_model.metrics)
    assert len(sf_model.verified_queries) == 1

    dbt_out = tmp_path / "compiled_dbt.yaml"
    rc3 = main(["compile", "--spec", str(spec), "--target", "dbt-yaml", "--out", str(dbt_out)])
    capsys.readouterr()
    assert rc3 == 0
    dbt_model = read_dbt(dbt_out)
    assert any(m.name == "net_revenue" for m in dbt_model.metrics)


def test_serve_mcp_stdio_handshake_and_all_six_tools(tmp_path):
    spec_dir = _make_sample_spec(tmp_path)
    spec = read_spec(spec_dir)
    srv = CertifiedContextMCPServer(spec)
    att = build_attestation(
        verdict="REAL GAIN",
        safety="SAFE",
        control_arm_id="ctrl0000",
        treatment_arm_id=srv.arm.arm_id,
        holdout_n=25,
        lift_points=18.0,
        fixed=5,
        broke=0,
        sign_key="mcp-key",
    )
    att_path = tmp_path / "att.json"
    write_attestation(att, att_path)

    srv_signed = CertifiedContextMCPServer(spec, attestation_path=att_path, sign_key="mcp-key")

    # Test both Content-Length framing and newline-delimited JSON-RPC 2.0
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "search_schema", "arguments": {"query": "orders"}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "get_metric", "arguments": {"name": "net revenue"}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "list_rules", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "lookup_verified_example", "arguments": {"question": "net revenue"}}},
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "get_attestation_status", "arguments": {}}},
    ]
    in_buf = io.BytesIO()
    # Frame first request with Content-Length, rest as NDJSON
    first_raw = json.dumps(reqs[0]).encode("utf-8")
    in_buf.write(f"Content-Length: {len(first_raw)}\r\n\r\n".encode("ascii") + first_raw)
    for r in reqs[1:]:
        in_buf.write((json.dumps(r) + "\n").encode("utf-8"))
    in_buf.seek(0)
    out_buf = io.BytesIO()

    rc = srv_signed.serve_stdio(in_stream=in_buf, out_stream=out_buf)
    assert rc == 0
    raw_out = out_buf.getvalue().decode("utf-8")
    assert "Content-Length:" in raw_out
    assert "contextlift-mcp" in raw_out
    assert srv_signed.arm.arm_id in raw_out
    assert '"attestation_verified": true' in raw_out
    assert '"attestation_arm_matches": true' in raw_out
    assert "SELECT SUM(amount) FROM orders" in raw_out


def test_suggest_hard_refuses_holdout_and_screens_curate_patches(tmp_path, capsys):
    spec = _make_sample_spec(tmp_path)
    curate_ids = tmp_path / "curate_ids.txt"
    holdout_ids = tmp_path / "holdout_ids.txt"
    curate_ids.write_text("q1\nq2\n", encoding="utf-8")
    holdout_ids.write_text("q99\n", encoding="utf-8")

    # Report containing a holdout ID MUST be hard-refused
    bad_rep = EvalReport(
        results=[QuestionResult("q99", "Holdout Q", "MISMATCH", False, False, False, "", "different column count: gold 1, prediction 2")],
        n_total=1, n_scored=1, n_excluded=0,
        execution=proportion(0, 1), adjusted=proportion(0, 1),
    )
    bad_path = tmp_path / "bad_report.json"
    save_report(bad_rep, bad_path)
    with pytest.raises(SystemExit, match="REFUSED.*holdout"):
        main([
            "suggest", "--report", str(bad_path), "--spec", str(spec),
            "--curate-ids", str(curate_ids), "--holdout-ids", str(holdout_ids),
        ])

    # Curate-only report succeeds, screens proposals, and never modifies spec/
    before_rules = (spec / "rules" / "00-finance.md").read_text(encoding="utf-8")
    ok_rep = EvalReport(
        results=[
            QuestionResult("q1", "Revenue?", "MISMATCH", False, False, False, "", "different column count: gold 1, prediction 2"),
            QuestionResult("q2", "Orders?", "EMPTY_ONE", False, False, False, "", "pred empty"),
        ],
        n_total=2, n_scored=2, n_excluded=0,
        execution=proportion(0, 2), adjusted=proportion(0, 2),
    )
    ok_path = tmp_path / "curate_report.json"
    save_report(ok_rep, ok_path)

    rc = main([
        "suggest", "--report", str(ok_path), "--spec", str(spec),
        "--curate-ids", str(curate_ids), "--holdout-ids", str(holdout_ids), "--json",
    ])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["curate_questions_analyzed"] == 2
    assert len(out["candidates"]) >= 1
    assert all(c["leak_clean"] for c in out["candidates"])
    assert (spec / "rules" / "00-finance.md").read_text(encoding="utf-8") == before_rules
