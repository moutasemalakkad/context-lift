# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Targeted enterprise security and scientific soundness regression tests."""
from __future__ import annotations

import decimal
import json
import math
import sqlite3

import pytest

from context_lift.ablate import ablate, generalization_gap
from context_lift.attest import (
    attestation_spec_match,
    build_attestation,
    evaluate_policy,
    parse_verify_keyring,
    verify_attestation,
)
from context_lift.ci_formats import (
    gate_to_junit_xml,
    lint_to_sarif,
    round_to_junit_xml,
    scan_hits_to_sarif,
)
from context_lift.cli import main
from context_lift.compare import compare
from context_lift.config import apply_config_defaults, load_project_config
from context_lift.csv_safe import csv_safe_cell
from context_lift.doctor import explain, preflight
from context_lift.executor import ExecResult, read_only_violation
from context_lift.export import read_spec
from context_lift.gate import gate
from context_lift.gates import model_canary
from context_lift.harness import EvalReport, QuestionResult, evaluate
from context_lift.leakage import question_content_tokens
from context_lift.mcp_server import CertifiedContextMCPServer
from context_lift.metrics import (
    cluster_paired_interval,
    cluster_sign_flip_p,
    independent_difference_interval,
    proportion,
)
from context_lift.mine import qualified_tables_named
from context_lift.power import can_resolve
from context_lift.semantic import read_dbt
from context_lift.steward_review import compute_human_model_agreement


# ---------------------------------------------------------------------------
# Wave 1: SQL sandbox dialect parity and read-only rails
# ---------------------------------------------------------------------------


def test_sql_sandbox_blocks_dialect_escapes_and_dangerous_functions():
    # Postgres dollar-quoted strings and nested block comments
    assert read_only_violation("SELECT $$hello$$", dialect="postgres") is None
    assert read_only_violation("SELECT $$DROP TABLE x$$; DELETE FROM x", dialect="postgres") is not None
    assert read_only_violation("SELECT /* outer /* nested */ still comment */ 1", dialect="postgres") is None
    assert read_only_violation("SELECT /* a /* b */ c */ 1; DROP TABLE x", dialect="postgres") is not None
    # Standard SQL '' escaping on postgres/sqlite/duckdb: \' does NOT escape the quote
    assert read_only_violation("SELECT '\\'; DROP TABLE users --'", dialect="postgres") is not None
    assert read_only_violation("SELECT '\\'; DROP TABLE users --'", dialect="sqlite") is not None
    assert read_only_violation("SELECT '\\'; DROP TABLE users --'", dialect="duckdb") is not None
    # Postgres blocks all SHOW (prevents SHOW ALL / credential config disclosure)
    assert read_only_violation("SHOW ALL", dialect="postgres") is not None
    assert read_only_violation("SHOW search_path", dialect="postgres") is not None
    # DuckDB blocks query(), query_table(), getenv(), getvariable(), bare file scans
    assert read_only_violation("SELECT * FROM query('DELETE FROM t')", dialect="duckdb") is not None
    assert read_only_violation("SELECT getenv('AWS_SECRET_ACCESS_KEY')", dialect="duckdb") is not None
    assert read_only_violation("DESCRIBE '/etc/passwd'", dialect="duckdb") is not None
    # Snowflake // line comments
    assert read_only_violation("SELECT 1 // trailing comment\nFROM t", dialect="snowflake") is None
    assert read_only_violation("SELECT 1 // comment\n; DROP TABLE t", dialect="snowflake") is not None


# ---------------------------------------------------------------------------
# Wave 2: CSV Unicode bypass, keyring attestation rotation, MCP JSON-RPC
# ---------------------------------------------------------------------------


def test_csv_safe_neutralizes_unicode_bom_and_zero_width_formula_prefixes():
    assert csv_safe_cell("\ufeff=1+1").startswith("'")
    assert csv_safe_cell("\u200b=CMD|' /C calc'!A0").startswith("'")
    assert csv_safe_cell("\u2060+2+2").startswith("'")
    assert csv_safe_cell("normal text") == "normal text"


def test_attestation_keyring_rotation_ttl_and_enterprise_policy_gates(tmp_path, monkeypatch):
    spec = tmp_path / "spec"
    spec.mkdir()
    (spec / "rules.md").write_text("# Rules\n- Active customers have status = 'active'.\n")

    att = build_attestation(
        spec_path=spec,
        verdict="REAL GAIN",
        safety="MIXED",
        control_arm_id="arm-0d",
        treatment_arm_id="arm-1",
        holdout_n=40,
        lift_points=15.0,
        lift_ci_points=[3.5, 26.5],
        mcnemar_p=0.012,
        fixed=8,
        broke=2,
        sign_key="old-secret-key",
        key_id="k1",
        k_reps=3,
        cost_delta_usd=0.002,
        latency_delta_ms=120.0,
    )
    assert att["signature"]["key_id"] == "k1"
    assert att["signature"]["algorithm"] == "hmac-sha256"
    assert att["metrics"]["k_reps"] == 3
    assert att["metrics"]["cost_delta_usd"] == 0.002
    assert att["metrics"]["latency_delta_ms"] == 120.0

    # Keyring verification resolves k1 even when k2 is active
    keyring = parse_verify_keyring("k2=new-secret-key,k1=old-secret-key")
    assert keyring == {"k2": "new-secret-key", "k1": "old-secret-key"}
    monkeypatch.setenv("CONTEXTLIFT_VERIFY_KEYS", "k2=new-secret-key,k1=old-secret-key")
    ok_v, errs_v = verify_attestation(att, require_signature=True)
    assert ok_v and errs_v == []
    matched, _, _, _ = attestation_spec_match(read_spec(spec), "arm-1", att)
    assert matched is True

    # Unknown key fails closed
    monkeypatch.setenv("CONTEXTLIFT_VERIFY_KEYS", "k2=new-secret-key")
    ok_bad, errs_bad = verify_attestation(att, require_signature=True)
    assert not ok_bad and errs_bad

    # TTL check rejects expired attestation (re-sign with old timestamp so hash/sig are valid)
    monkeypatch.setenv("CONTEXTLIFT_VERIFY_KEYS", "k1=old-secret-key")
    stale_att = build_attestation(
        spec_path=spec,
        verdict="REAL GAIN",
        safety="SAFE",
        control_arm_id="arm-0d",
        treatment_arm_id="arm-1",
        holdout_n=40,
        lift_points=15.0,
        lift_ci_points=[3.5, 26.5],
        mcnemar_p=0.012,
        fixed=6,
        broke=0,
        sign_key="old-secret-key",
        key_id="k1",
        timestamp="2020-01-01T00:00:00Z",
    )
    ok_stale, errs_stale = verify_attestation(stale_att, require_signature=True, max_age_seconds=3600)
    assert not ok_stale and any("older" in e.lower() or "age" in e.lower() for e in errs_stale)

    # Policy gates enforce k_reps, cost, latency, and require_signed without corrupting hash
    monkeypatch.delenv("CONTEXTLIFT_SIGN_KEY", raising=False)
    monkeypatch.delenv("CONTEXTLIFT_VERIFY_KEYS", raising=False)
    att_pol = build_attestation(
        spec_path=spec,
        verdict="REAL GAIN",
        safety="SAFE",
        control_arm_id="arm-0d",
        treatment_arm_id="arm-1",
        holdout_n=40,
        lift_points=15.0,
        lift_ci_points=[3.5, 26.5],
        mcnemar_p=0.012,
        fixed=6,
        broke=0,
        k_reps=3,
        cost_delta_usd=0.002,
        latency_delta_ms=120.0,
        policy={
            "min_k_reps": 5,
            "max_cost_delta_usd": 0.001,
            "max_latency_delta_ms": 50.0,
            "require_signed": True,
        },
    )
    # Unsigned attestation with require_signed=True fails policy AND preserves valid content_sha256
    assert att_pol["policy"]["passed"] is False
    joined = " | ".join(att_pol["policy"]["violations"])
    assert "k_reps" in joined
    assert "cost_delta_usd" in joined
    assert "latency_delta_ms" in joined
    assert "signed" in joined.lower()
    ok_unsigned_hash, errs_unsigned = verify_attestation(att_pol, require_signature=False)
    assert ok_unsigned_hash and errs_unsigned == []

    # evaluate_policy direct check
    pol = evaluate_policy(att["metrics"], {"min_k_reps": 3, "max_cost_delta_usd": 0.01})
    assert pol["passed"] is True


def test_mcp_server_silences_notifications_and_rejects_empty_required_args(tmp_path):
    spec_dir = tmp_path / "spec"
    spec_dir.mkdir()
    (spec_dir / "rules.md").write_text("# Rules\n- Orders exclude cancelled.\n")
    server = CertifiedContextMCPServer(read_spec(spec_dir))

    # JSON-RPC 2.0 notifications (no "id") MUST produce no response
    assert server.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None

    # Non-2.0 jsonrpc version rejected
    bad_ver = server.handle_request({"jsonrpc": "1.0", "id": 1, "method": "ping"})
    assert bad_ver is not None and bad_ver["error"]["code"] == -32600

    # Empty required argument on search_schema must fail instead of dumping full spec
    empty_search = server.handle_request({
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "search_schema", "arguments": {"query": "   "}},
    })
    assert empty_search is not None and (
        "error" in empty_search or empty_search.get("result", {}).get("isError") is True
    )


# ---------------------------------------------------------------------------
# Wave 3: Scientific & statistical soundness
# ---------------------------------------------------------------------------


def test_cluster_statistics_and_mover_gap_prevent_false_significance_and_zero_collapse():
    # Fractional identical nonzero diffs must NOT collapse CI to zero width
    lo, hi = cluster_paired_interval([1.0 / 3.0] * 10)
    pt = 1.0 / 3.0
    assert lo < pt < hi

    # Exact sign-flip p-value for 6 unanimous flips is 2 / 2^6 = 0.03125
    assert math.isclose(cluster_sign_flip_p([1.0] * 6), 2.0 / 64.0, rel_tol=1e-9)
    # Fractional tiny deltas must not raise ZeroDivisionError
    p_tiny = cluster_sign_flip_p([1e-6] * 8)
    assert 0.0 < p_tiny <= 1.0

    # MOVER independent difference CI on identical paired counts does NOT collapse to 0
    g_lo, g_hi = independent_difference_interval((4, 0, 20), (4, 0, 20))
    assert g_lo < 0.0 < g_hi

    # Under H0 (identical arms on curate and holdout), generalization_gap includes zero
    def _mk_report(hits: list[bool]) -> EvalReport:
        res = [
            QuestionResult(f"q{i}", "?", "MATCH" if h else "MISMATCH", h, h, False, None, None)
            for i, h in enumerate(hits)
        ]
        c = sum(hits)
        return EvalReport(res, len(hits), len(hits), 0, proportion(c, len(hits)), proportion(c, len(hits)))

    c_base = _mk_report([False] * 10 + [True] * 10)
    c_cand = _mk_report([True] * 20)
    h_base = _mk_report([False] * 10 + [True] * 10)
    h_cand = _mk_report([True] * 20)
    ab_c = ablate(c_base, c_cand)
    ab_h = ablate(h_base, h_cand)
    gap_pt, gap_lo, gap_hi = generalization_gap(ab_c, ab_h)
    assert math.isclose(gap_pt, 0.0, abs_tol=1e-9)
    assert gap_lo < 0.0 < gap_hi


def test_power_edge_cases_and_infeasible_parameters():
    assert can_resolve(0, 10.0) == (False, 0.0, 0.0)
    assert can_resolve(-5, 10.0) == (False, 0.0, 0.0)
    # Impossible: points + 200*break_rate > 100 must return infeasible, not silently clamp
    ok, pwr, _ = can_resolve(100, 90.0, break_rate=0.2)
    assert ok is False and pwr == 0.0


def test_comparator_bipartite_float_and_extreme_decimal_and_postgres_operator():
    # Non-transitive float chain: greedy exact cancel on b=1.0 would leave (1.0-eps, 1.0+eps) failing tol
    eps = 8e-6
    g = ExecResult(columns=("v",), rows=[{"v": 1.0}, {"v": 1.0 + eps}], positional_rows=((1.0,), (1.0 + eps,)))
    p = ExecResult(columns=("v",), rows=[{"v": 1.0 - eps}, {"v": 1.0}], positional_rows=((1.0 - eps,), (1.0,)))
    assert compare(g, p, gold_sql="SELECT v FROM t") == "MATCH"

    # Extreme exponent Decimal does not crash Decimal->float conversion
    big = decimal.Decimal("1E+5000")
    g_big = ExecResult(columns=("v",), rows=[{"v": big}], positional_rows=((big,),))
    p_big = ExecResult(columns=("v",), rows=[{"v": big}], positional_rows=((big,),))
    assert compare(g_big, p_big, gold_sql="SELECT v FROM t") == "MATCH"

    # Postgres JSONB #>> operator must not be stripped as a # line comment before ORDER BY
    g_ord = ExecResult(columns=("v",), rows=[{"v": "a"}, {"v": "b"}], positional_rows=(("a",), ("b",)))
    p_ord = ExecResult(columns=("v",), rows=[{"v": "b"}, {"v": "a"}], positional_rows=(("b",), ("a",)))
    assert compare(g_ord, p_ord, gold_sql="SELECT data #>> '{name}' AS v FROM t") == "MATCH"
    assert compare(g_ord, p_ord, gold_sql="SELECT data #>> '{name}' AS v FROM t ORDER BY 1") == "MISMATCH"


def test_harness_excludes_gold_empty_unconditionally_and_steward_kappa(tmp_path):
    db = tmp_path / "t.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE items (id INT, status TEXT)")
    con.execute("INSERT INTO items VALUES (1, 'active')")
    con.commit()
    con.close()

    from context_lift.executor import SQLiteExecutor
    ex = SQLiteExecutor(str(db))
    preds = [
        ("q1", "empty gold, non-empty pred", "SELECT id FROM items WHERE status = 'none'",
         "SELECT id FROM items WHERE status = 'active'"),
        ("q2", "empty gold, empty pred", "SELECT id FROM items WHERE status = 'none'",
         "SELECT id FROM items WHERE status = 'missing'"),
    ]
    rep = evaluate(ex, preds)
    assert rep.n_excluded == 2 and rep.n_scored == 0
    assert {r.verdict for r in rep.results} == {"GOLD_EMPTY", "EMPTY_BOTH"}
    assert all(r.execution_correct is None for r in rep.results)

    # Steward agreement computes Cohen's kappa and Gwet's AC1
    agg = compute_human_model_agreement(
        [
            {"id": "q1", "source": "reviewed", "keep": "yes", "model_keep": "yes"},
            {"id": "q2", "source": "reviewed", "keep": "yes", "model_keep": "yes"},
            {"id": "q3", "source": "reviewed", "keep": "no", "model_keep": "no"},
            {"id": "q4", "source": "reviewed", "keep": "no", "model_keep": "no"},
        ],
    )
    assert agg["cohen_kappa"] == pytest.approx(1.0)
    assert agg["gwet_ac1"] == pytest.approx(1.0)
    assert (agg["both_kept"], agg["person_only_kept"], agg["model_only_kept"], agg["both_rejected"]) == (2, 0, 0, 2)


def test_model_canary_uses_paired_or_two_sample_difference():
    # Identical rate with paired results is OK
    same_pq = {"q1": 1.0, "q2": 1.0, "q3": 0.0, "q4": 1.0}
    res = model_canary(
        proportion(3, 4),
        proportion(3, 4),
        per_question_now=same_pq,
        per_question_before=same_pq,
    )
    assert res.passed
    # Sharp paired drop triggers refusal
    before_pq = {f"q{i}": 1.0 for i in range(20)}
    now_pq = {f"q{i}": (0.0 if i < 12 else 1.0) for i in range(20)}
    dropped = model_canary(
        proportion(8, 20),
        proportion(20, 20),
        per_question_now=now_pq,
        per_question_before=before_pq,
    )
    assert not dropped.passed and dropped.name == "model canary"


# ---------------------------------------------------------------------------
# Wave 4: CI formats (JUnit XML, SARIF 2.1.0), Doctor, Config, Semantic, Gate, Mine
# ---------------------------------------------------------------------------


def test_ci_formats_junit_and_sarif_and_cli_flags(tmp_path, capsys):
    import subprocess

    db = tmp_path / "shop.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE orders (id INT, status TEXT, amt REAL)")
    con.execute("INSERT INTO orders VALUES (1, 'paid', 100.0)")
    con.commit()
    con.close()

    golds = tmp_path / "golds.csv"
    golds.write_text("id,question,gold_sql\nq1,total paid,SELECT SUM(amt) FROM orders WHERE status = 'paid'\n")
    junit_path = tmp_path / "gate.xml"
    rc = main(["gate", "--db", str(db), "--golds", str(golds), "--junit-out", str(junit_path)])
    assert rc == 0
    xml_text = junit_path.read_text(encoding="utf-8")
    assert "<testsuites" in xml_text and 'name="q1"' in xml_text

    # Lint SARIF output
    spec = tmp_path / "spec"
    spec.mkdir()
    (spec / "rules.md").write_text("# Rules\n- Active orders use status = 'MISSING_VAL'.\n")
    capsys.readouterr()
    rc_lint = main(["lint", "--spec", str(spec), "--db", str(db), "--format", "sarif"])
    assert rc_lint in (0, 2)
    sarif = json.loads(capsys.readouterr().out)
    assert sarif["version"] == "2.1.0"
    assert sarif["runs"][0]["tool"]["driver"]["name"] == "contextlift"

    # Secret scan SARIF output against a real git repo
    scan_dir = tmp_path / "repo"
    scan_dir.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=scan_dir, check=True)
    (scan_dir / "note.txt").write_text("safe text only\n")
    subprocess.run(["git", "add", "note.txt"], cwd=scan_dir, check=True)
    capsys.readouterr()
    rc_scan = main(["scan", "--repo", str(scan_dir), "--tree", "--format", "sarif"])
    assert rc_scan == 0
    scan_sarif = json.loads(capsys.readouterr().out)
    assert scan_sarif["version"] == "2.1.0"
    assert scan_sarif["runs"][0]["results"] == []

    # Direct exporter smoke checks
    assert "<testsuite" in gate_to_junit_xml([])
    assert "<testsuite" in round_to_junit_xml({"verdict": "REAL GAIN", "safety": "SAFE", "n_scored": 10})
    assert lint_to_sarif({"issues": []})["version"] == "2.1.0"
    assert scan_hits_to_sarif([])["version"] == "2.1.0"


def test_doctor_multi_warehouse_explain_and_json_output(capsys, monkeypatch):
    pg_hints = "\n".join(explain("permission denied for relation orders"))
    assert "GRANT USAGE ON SCHEMA" in pg_hints
    sf_hints = "\n".join(explain("SQL access control error: Insufficient privileges to operate on table 'ORDERS'"))
    assert "Snowflake" in sf_hints
    dbx_hints = "\n".join(explain("Unity Catalog: INSUFFICIENT_PERMISSIONS on catalog main"))
    assert "Databricks" in dbx_hints

    monkeypatch.setenv("CONTEXTLIFT_VERIFY_KEYS", "k1=secret")
    checks = preflight(check_env_hints=True)
    names = {c.name for c in checks}
    assert "llm api keys" in names
    assert any("signing" in n or "verify" in n for n in names)

    capsys.readouterr()
    rc = main(["doctor", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert isinstance(payload["checks"], list)


def test_config_rejects_yaml_alias_bomb_and_untrusted_budget(tmp_path):
    bomb = tmp_path / "bomb.yaml"
    bomb.write_text("a: &a [1, 2, 3]\nb: &b [*a, *a]\nc: &c [*b, *b]\n")
    with pytest.raises(ValueError, match="anchor|alias"):
        load_project_config(bomb)

    cfg_path = tmp_path / "contextlift.yaml"
    cfg_path.write_text("budget_usd: 500\n")
    cfg = load_project_config(cfg_path)
    with pytest.raises(SystemExit, match="budget_usd|trust-config"):
        apply_config_defaults({"budget": None, "yes": True}, cfg, trust_config=False)


def test_engine_edge_cases_semantic_gate_mine_leakage(tmp_path):
    # Cross-file dbt MetricFlow joins + dict filter + sources
    dbt = tmp_path / "dbt"
    (dbt / "models").mkdir(parents=True)
    (dbt / "models" / "orders.yml").write_text(
        "version: 2\n"
        "sources:\n"
        "  - name: raw\n"
        "    tables:\n"
        "      - name: raw_orders\n"
        "        columns:\n"
        "          - name: status\n"
        "            description: Raw order status\n"
        "semantic_models:\n"
        "  - name: orders\n"
        "    model: ref('fct_orders')\n"
        "    entities:\n"
        "      - name: customer\n"
        "        type: foreign\n"
        "        expr: customer_id\n"
        "    measures:\n"
        "      - name: rev\n"
        "        agg: sum\n"
        "        expr: amount\n"
        "metrics:\n"
        "  - name: paid_rev\n"
        "    type: simple\n"
        "    type_params:\n"
        "      measure: rev\n"
        "    filter:\n"
        "      where_sql_template: \"status = 'paid'\"\n"
    )
    (dbt / "models" / "customers.yml").write_text(
        "version: 2\n"
        "semantic_models:\n"
        "  - name: customers\n"
        "    model: ref('dim_customers')\n"
        "    entities:\n"
        "      - name: customer\n"
        "        type: primary\n"
        "        expr: id\n"
    )
    sm = read_dbt(dbt)
    assert len(sm.joins) == 1
    assert any("status = 'paid'" in (m.restricted_to or "") for m in sm.metrics)
    assert any("raw_orders" in d.source_table for d in sm.dimensions)

    # Gate does not crash on year 0000 literal
    db = tmp_path / "g.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE d (dt TEXT)")
    con.execute("INSERT INTO d VALUES ('2025-01-01')")
    con.commit()
    con.close()
    from context_lift.executor import SQLiteExecutor
    g_res = gate([("q0", "SELECT dt FROM d WHERE dt > '0000-01-01'")], SQLiteExecutor(str(db)))
    assert len(g_res) == 1 and g_res[0].ok

    # Mine masks IS DISTINCT FROM and parses comma joins
    tables = qualified_tables_named(
        "SELECT * FROM sales.orders o, sales.items i WHERE o.status IS DISTINCT FROM i.status"
    )
    assert "sales.orders" in tables and "sales.items" in tables

    # Leakage preserves Unicode content tokens
    tokens = question_content_tokens("Total Umsatz für München 2025?")
    assert "münchen" in tokens and "umsatz" in tokens
